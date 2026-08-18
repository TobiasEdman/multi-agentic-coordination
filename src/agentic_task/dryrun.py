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

``--log`` records each run as a ``(change -> outcome)`` row. The executable
dry-run is the *oracle* that produces ground-truth labels; that dataset is
the prerequisite for later training a cheap surrogate model that predicts
the outcome without running the suite (the "train a world model of the code"
step), with the real dry-run as its fallback when the surrogate is unsure.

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
from typing import Optional

TAIL_LINES = 40
DATASET_SCHEMA_VERSION = 1


@dataclass
class DryRunResult:
    """Outcome of a dry-run. ``passed`` is True only if the patch applied
    cleanly AND the verification command exited 0."""

    passed: bool
    applied: bool
    exit_code: int
    output_tail: str
    detail: str


def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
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
    patch: Path,
    test_cmd: str,
    base: str = "HEAD",
    log_path: Optional[Path] = None,
) -> DryRunResult:
    """Apply ``patch`` at ``base`` in an ephemeral worktree of ``repo``, run
    ``test_cmd`` there, and return the result. The worktree is always removed,
    including on failure; ``repo``'s working tree is never modified. When
    ``log_path`` is given, append a ``(change -> outcome)`` row to that JSONL.
    """
    repo = Path(repo).resolve()
    patch = Path(patch).resolve()
    patch_text = patch.read_text(encoding="utf-8") if patch.is_file() else ""

    # Pin the base to a concrete sha so the sandbox is deterministic even if
    # the branch moves under us.
    sha = _git(repo, "rev-parse", base).stdout.strip()

    with tempfile.TemporaryDirectory(prefix="agentic-dryrun-") as tmp:
        wt = Path(tmp) / "wt"
        _git(repo, "worktree", "add", "--detach", str(wt), sha)
        try:
            applied = _git(wt, "apply", "--3way", str(patch), check=False)
            if applied.returncode != 0:
                result = DryRunResult(
                    passed=False,
                    applied=False,
                    exit_code=applied.returncode,
                    output_tail=_tail(applied.stderr),
                    detail=f"patch did not apply at {base} ({sha[:8]})",
                )
            else:
                proc = subprocess.run(
                    test_cmd,
                    cwd=wt,
                    shell=True,
                    capture_output=True,
                    text=True,
                )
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
            # Remove the sandbox worktree; the TemporaryDirectory cleans the rest.
            _git(repo, "worktree", "remove", "--force", str(wt), check=False)

    if log_path is not None and patch_text:
        _append_record(Path(log_path), patch_text, sha, test_cmd, result)
    return result
