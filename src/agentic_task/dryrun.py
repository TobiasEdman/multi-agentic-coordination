"""agentic-task dryrun — pre-write verification in a throwaway worktree.

The forward-looking half of the multi-agent loop: before a proposed change
is written to the real tree, apply it in an ephemeral ``git worktree`` at the
same base, run the verification command there, and report pass/fail — then
discard the worktree. The real working tree is never touched.

This is a *code-backed* dry-run, not an LLM guess about what a change would
do: the "world model" is the repo's own test suite executed against the
proposed patch in isolation. Motivated by the lessons-repo
world-model-trigger baseline (2026-08-18): the dominant averted-mistake
class was edit -> failing test -> re-edit, exactly what a pre-write test run
catches.

Daily-use hardening:
  * ``timeout`` kills a hung verification command instead of hanging the run;
  * ``patch=None`` uses the repo's working-tree diff vs ``base`` directly, so
    no patch file has to be generated first;
  * ``min_changed_lines`` skips trivial diffs (a risk-tier gate) so the suite
    doesn't run on one-line changes.

``log_path`` records each run as a ``(change -> outcome)`` row. The executable
dry-run is the *oracle* that produces ground-truth labels; that dataset is
the prerequisite for later training a cheap surrogate model that predicts the
outcome without running the suite, with the real dry-run as its fallback.

Vendor-neutral: any runtime can shell out to ``agentic-task dryrun``.
"""
from __future__ import annotations

import hashlib
import json
import subprocess
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
import os
from typing import Optional, Union

from agentic_task.surrogate import Surrogate
from agentic_task.verified_context import require_verified_repo

TAIL_LINES = 40
DATASET_SCHEMA_VERSION = 1


@dataclass
class DryRunResult:
    """Outcome of a dry-run. ``passed`` is True only if the patch applied
    cleanly AND the verification command exited 0 (or the change was skipped
    as trivial)."""

    passed: bool
    applied: bool
    exit_code: int
    output_tail: str
    detail: str
    skipped: bool = False
    source: str = "executable"  # "executable" (ran the suite) or "surrogate" (predicted)


def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    require_verified_repo(repo)
    return subprocess.run(
        [os.environ.get("AGENTIC_GIT_EXECUTABLE", "git"), "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=check,
    )


def _tail(text: str, n: int = TAIL_LINES) -> str:
    lines = text.splitlines()
    return "\n".join(lines[-n:])


def _diff_stats(patch_text: str) -> tuple[int, int, list[str]]:
    """Lightweight features of a unified diff: added/removed line counts and
    the set of touched files (from ``+++ b/<path>`` headers)."""
    added = removed = 0
    files: set[str] = set()
    for line in patch_text.splitlines():
        if line.startswith("+++ ") or line.startswith("--- "):
            if line.startswith("+++ ") and len(line) > 6:
                files.add(line[6:].strip())
            continue
        if line.startswith("+"):
            added += 1
        elif line.startswith("-"):
            removed += 1
    return added, removed, sorted(files)


def _append_record(
    log_path: Path, patch_text: str, base_sha: str, test_cmd: str, result: DryRunResult
) -> None:
    """Append one ``(change -> outcome)`` row to the dataset JSONL. ``passed``
    is the label (meaningful when ``applied`` is True); ``patch`` keeps the row
    self-contained as the input feature for a future surrogate model."""
    added, removed, files = _diff_stats(patch_text)
    record = {
        "schema_version": DATASET_SCHEMA_VERSION,
        "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "base": base_sha,
        "test_cmd": test_cmd,
        "patch_sha256": hashlib.sha256(patch_text.encode("utf-8")).hexdigest(),
        "lines_added": added,
        "lines_removed": removed,
        "files_changed": files,
        "applied": result.applied,
        "passed": result.passed,
        "exit_code": result.exit_code,
        "patch": patch_text,
    }
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")


def dry_run(
    repo: Path,
    patch: Optional[Path],
    test_cmd: str,
    base: str = "HEAD",
    log_path: Optional[Path] = None,
    timeout: Optional[int] = None,
    min_changed_lines: int = 0,
    surrogate: Optional[Union[Path, Surrogate]] = None,
    confidence: float = 0.85,
) -> DryRunResult:
    """Apply a proposed change at ``base`` in an ephemeral worktree of ``repo``,
    run ``test_cmd`` there, and return the result. The worktree is always
    removed; ``repo``'s working tree is never modified.

    The change is ``patch`` (a unified-diff file) or, when ``patch`` is None,
    the repo's working-tree diff vs ``base``. ``timeout`` (seconds) kills a hung
    command. ``min_changed_lines`` skips (treats as pass) diffs smaller than the
    threshold. When ``log_path`` is given, append a ``(change -> outcome)`` row.
    """
    repo = require_verified_repo(Path(repo))
    sha = _git(repo, "rev-parse", base).stdout.strip()

    if patch is None:
        patch_text = _git(repo, "diff", sha).stdout
    else:
        patch = Path(patch).resolve()
        patch_text = patch.read_text(encoding="utf-8") if patch.is_file() else ""

    # Nothing to verify, or a change too trivial to be worth a full run.
    added, removed, _ = _diff_stats(patch_text)
    if not patch_text.strip():
        return DryRunResult(True, False, 0, "", "skipped: empty diff (nothing to verify)", skipped=True)
    if min_changed_lines and (added + removed) < min_changed_lines:
        return DryRunResult(
            True, False, 0, "",
            f"skipped: {added + removed} changed line(s) < --min-changed-lines {min_changed_lines}",
            skipped=True,
        )

    # Surrogate pre-filter: consult the trained model first. When it is
    # confident (p far from 0.5) trust its prediction and skip the expensive
    # suite run; when unsure, fall through to the real dry-run. Surrogate
    # predictions are NOT ground truth, so they are never logged to the dataset.
    if surrogate is not None:
        model = Surrogate.load(surrogate) if isinstance(surrogate, (str, Path)) else surrogate
        p = model.predict_proba(patch_text)
        if p >= confidence or p <= 1 - confidence:
            passed = p >= 0.5
            return DryRunResult(
                passed=passed,
                applied=True,
                exit_code=0 if passed else 1,
                output_tail="",
                detail=(
                    f"surrogate predicts {'PASS' if passed else 'FAIL'} "
                    f"(p(pass)={p:.2f}, |p-0.5|>={confidence - 0.5:.2f}) — real dry-run skipped"
                ),
                source="surrogate",
            )

    with tempfile.TemporaryDirectory(prefix="agentic-dryrun-") as tmp:
        wt = Path(tmp) / "wt"
        patch_file = Path(tmp) / "change.patch"
        patch_file.write_text(patch_text, encoding="utf-8")
        _git(repo, "worktree", "add", "--detach", str(wt), sha)
        try:
            applied = _git(wt, "apply", "--3way", str(patch_file), check=False)
            if applied.returncode != 0:
                result = DryRunResult(
                    passed=False,
                    applied=False,
                    exit_code=applied.returncode,
                    output_tail=_tail(applied.stderr),
                    detail=f"patch did not apply at {base} ({sha[:8]})",
                )
            else:
                try:
                    proc = subprocess.run(
                        test_cmd,
                        cwd=wt,
                        shell=True,
                        capture_output=True,
                        text=True,
                        timeout=timeout,
                    )
                except subprocess.TimeoutExpired as exc:
                    partial = ""
                    if isinstance(exc.stdout, str):
                        partial += exc.stdout
                    if isinstance(exc.stderr, str):
                        partial += exc.stderr
                    result = DryRunResult(
                        passed=False,
                        applied=True,
                        exit_code=-1,
                        output_tail=_tail(partial),
                        detail=f"verification TIMED OUT after {timeout}s — treat as fail",
                    )
                else:
                    passed = proc.returncode == 0
                    combined = (proc.stdout or "") + (proc.stderr or "")
                    result = DryRunResult(
                        passed=passed,
                        applied=True,
                        exit_code=proc.returncode,
                        output_tail=_tail(combined),
                        detail=(
                            "verification PASSED against the proposed change"
                            if passed
                            else f"verification FAILED (exit {proc.returncode}) — "
                            "the change would break the tree; do not write it as-is"
                        ),
                    )
        finally:
            _git(repo, "worktree", "remove", "--force", str(wt), check=False)

    if log_path is not None:
        _append_record(Path(log_path), patch_text, sha, test_cmd, result)
    return result
