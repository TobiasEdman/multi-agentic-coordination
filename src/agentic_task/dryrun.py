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

Vendor-neutral: any runtime can shell out to ``agentic-task dryrun``.
"""
from __future__ import annotations

import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

TAIL_LINES = 40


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


def dry_run(repo: Path, patch: Path, test_cmd: str, base: str = "HEAD") -> DryRunResult:
    """Apply ``patch`` at ``base`` in an ephemeral worktree of ``repo``, run
    ``test_cmd`` there, and return the result. The worktree is always removed,
    including on failure; ``repo``'s working tree is never modified.
    """
    repo = Path(repo).resolve()
    patch = Path(patch).resolve()

    # Pin the base to a concrete sha so the sandbox is deterministic even if
    # the branch moves under us.
    sha = _git(repo, "rev-parse", base).stdout.strip()

    with tempfile.TemporaryDirectory(prefix="agentic-dryrun-") as tmp:
        wt = Path(tmp) / "wt"
        _git(repo, "worktree", "add", "--detach", str(wt), sha)
        try:
            applied = _git(wt, "apply", "--3way", str(patch), check=False)
            if applied.returncode != 0:
                return DryRunResult(
                    passed=False,
                    applied=False,
                    exit_code=applied.returncode,
                    output_tail=_tail(applied.stderr),
                    detail=f"patch did not apply at {base} ({sha[:8]})",
                )

            proc = subprocess.run(
                test_cmd,
                cwd=wt,
                shell=True,
                capture_output=True,
                text=True,
            )
            passed = proc.returncode == 0
            combined = (proc.stdout or "") + (proc.stderr or "")
            return DryRunResult(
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
