"""agentic-task — vendor-neutral CLI for multi-agent task claim/list/complete.

Plan: docs/specs/tier2_multi_agent.md §A.

The three subcommands implement the lock protocol from §A.1: claim a
``pending`` task by writing JSON + committing + pushing. A push failure leaves
the local metadata commit intact for explicit recovery; the CLI never rewrites
the caller's branch or working tree. Vendor-neutral: any runtime (Claude /
Codex / Mistral) can call this CLI via its Bash-equivalent tool.

Subcommand bodies are filled in over commits 2–4. This file (commit 1)
wires the typer entrypoint and stubs the three commands.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Iterator, NoReturn, Optional

import fcntl

import typer

from agentic_task.dryrun import dry_run
from agentic_task.governance_cli import register_governance_cli
from agentic_task.installer import (
    InstallerError,
    apply_plan,
    format_human,
    plan_init,
    plan_uninit,
)
from agentic_task.schema import validate_task

_VALID_RUNTIMES = {"claude", "codex", "mistral"}


@dataclass(frozen=True)
class PushResult:
    confirmed: bool
    diagnostic: str = ""


class InstallProfile(str, Enum):
    coordination = "coordination"
    review = "review"

app = typer.Typer(
    name="agentic-task",
    help=(
        "Vendor-neutral CLI for the .agents/tasks/ task-claim protocol. "
        "Set AGENT_ID + AGENT_RUNTIME (claude|codex|mistral) before claim."
    ),
    no_args_is_help=True,
    add_completion=False,
)
register_governance_cli(app)


@app.command()
def claim(
    repo: Path = typer.Argument(
        ...,
        exists=True,
        file_okay=False,
        dir_okay=True,
        resolve_path=True,
        help="Path to a git repo containing .agents/tasks/.",
    ),
) -> None:
    """Claim the first pending task in <repo>/.agents/tasks/.

    Writes status=claimed, claimed_by=$AGENT_ID, runtime=$AGENT_RUNTIME,
    claimed_at=now. Commits + pushes. On push failure, keeps the local commit
    intact and exits non-zero for explicit recovery.
    """
    agent_id = os.environ.get("AGENT_ID", "").strip()
    agent_runtime = os.environ.get("AGENT_RUNTIME", "").strip()
    if not agent_id:
        typer.echo("AGENT_ID env var required", err=True)
        raise typer.Exit(2)
    if agent_runtime not in _VALID_RUNTIMES:
        typer.echo(
            f"AGENT_RUNTIME must be one of: {', '.join(sorted(_VALID_RUNTIMES))}",
            err=True,
        )
        raise typer.Exit(2)

    tasks_dir = repo / ".agents" / "tasks"
    if not tasks_dir.is_dir():
        typer.echo(f"{tasks_dir} not found", err=True)
        raise typer.Exit(1)

    with _coordination_lock(repo):
        _require_clean_worktree(repo)
        task_file = _find_first_pending(tasks_dir)
        if task_file is None:
            typer.echo("no pending tasks", err=True)
            raise typer.Exit(1)

        task = json.loads(task_file.read_text())
        now = _utcnow_iso()
        task["status"] = "claimed"
        task["claimed_by"] = agent_id
        task["runtime"] = agent_runtime
        task["claimed_at"] = now
        task["updated_at"] = now
        validate_task(task)
        expected = _write_task(task_file, task)

        _commit_task(repo, task_file, expected, f"task {task['id']}: claimed by {agent_id}")
        commit_sha = _head_sha(repo)
        push = _try_push(repo)
        if not push.confirmed:
            _report_unconfirmed_push("claim", task["id"], commit_sha, push)

        typer.echo(task["id"])


@app.command(name="list")
def list_tasks(
    repo: Path = typer.Argument(
        ...,
        exists=True,
        file_okay=False,
        dir_okay=True,
        resolve_path=True,
        help="Path to a git repo containing .agents/tasks/.",
    ),
    status: Optional[str] = typer.Option(
        None,
        "--status",
        help="Filter to tasks with this status (pending|claimed|in_progress|completed|blocked|abandoned).",
    ),
) -> None:
    """List tasks in <repo>/.agents/tasks/ as a plain table."""
    tasks_dir = repo / ".agents" / "tasks"
    if not tasks_dir.is_dir():
        typer.echo(f"{tasks_dir} not found", err=True)
        raise typer.Exit(1)

    rows: list[tuple[str, str, str, str, str]] = []
    for f in sorted(tasks_dir.glob("*.json")):
        try:
            t = json.loads(f.read_text())
        except json.JSONDecodeError:
            continue
        if status is not None and t.get("status") != status:
            continue
        rows.append(
            (
                str(t.get("id", "?")),
                str(t.get("status", "?")),
                str(t.get("claimed_by") or "-"),
                str(t.get("runtime") or "-"),
                str(t.get("subject", "")),
            )
        )

    if not rows:
        return

    headers = ("id", "status", "claimed_by", "runtime", "subject")
    widths = [
        max(len(headers[i]), max(len(r[i]) for r in rows)) for i in range(len(headers))
    ]
    fmt = "  ".join(f"{{:<{w}}}" for w in widths)
    typer.echo(fmt.format(*headers))
    for r in rows:
        typer.echo(fmt.format(*r))


@app.command()
def complete(
    repo: Path = typer.Argument(
        ...,
        exists=True,
        file_okay=False,
        dir_okay=True,
        resolve_path=True,
        help="Path to a git repo containing .agents/tasks/.",
    ),
    task_id: str = typer.Argument(..., help="4-digit task id, e.g. 0001."),
) -> None:
    """Mark <task_id> as completed in <repo>/.agents/tasks/."""
    tasks_dir = repo / ".agents" / "tasks"
    task_file = tasks_dir / f"{task_id}.json"
    if not task_file.is_file():
        typer.echo(f"task {task_id} not found at {task_file}", err=True)
        raise typer.Exit(1)

    with _coordination_lock(repo):
        _require_clean_worktree(repo)
        task = json.loads(task_file.read_text())
        now = _utcnow_iso()
        task["status"] = "completed"
        task["completed_at"] = now
        task["updated_at"] = now
        validate_task(task)
        expected = _write_task(task_file, task)

        _commit_task(repo, task_file, expected, f"task {task_id}: completed")
        commit_sha = _head_sha(repo)
        push = _try_push(repo)
        if not push.confirmed:
            _report_unconfirmed_push("completion", task_id, commit_sha, push)
        typer.echo(task_id)


@app.command("init")
def init_repo(
    repo: Path = typer.Argument(
        ...,
        exists=True,
        file_okay=False,
        dir_okay=True,
        resolve_path=True,
        help="Clean Git repository root to initialize.",
    ),
    profile: InstallProfile = typer.Option(
        InstallProfile.coordination,
        "--profile",
        help="Installer profile: coordination or review.",
    ),
    apply_changes: bool = typer.Option(
        False,
        "--apply",
        help="Apply the plan. Without this flag, init is a dry-run.",
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit stable JSON output."),
) -> None:
    """Plan or apply cross-runtime coordination protection."""
    try:
        plan = plan_init(repo, profile.value)
        result = apply_plan(plan) if apply_changes else plan.result(applied=False)
    except InstallerError as exc:
        _installer_failure("init", repo, json_output, exc)
    if json_output:
        typer.echo(json.dumps(result, sort_keys=True))
    else:
        typer.echo(format_human(plan, applied=apply_changes))


@app.command("uninit")
def uninit_repo(
    repo: Path = typer.Argument(
        ...,
        exists=True,
        file_okay=False,
        dir_okay=True,
        resolve_path=True,
        help="Git repository root to roll back.",
    ),
    apply_changes: bool = typer.Option(
        False,
        "--apply",
        help="Apply the rollback. Without this flag, uninit is a dry-run.",
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit stable JSON output."),
) -> None:
    """Plan or apply drift-safe rollback of installed protection."""
    try:
        plan = plan_uninit(repo)
        result = apply_plan(plan) if apply_changes else plan.result(applied=False)
    except InstallerError as exc:
        _installer_failure("uninit", repo, json_output, exc)
    if json_output:
        typer.echo(json.dumps(result, sort_keys=True))
    else:
        typer.echo(format_human(plan, applied=apply_changes))


@app.command()
def dryrun(
    repo: Path = typer.Argument(
        ...,
        exists=True,
        file_okay=False,
        dir_okay=True,
        resolve_path=True,
        help="Path to the git repo to dry-run against.",
    ),
    test_cmd: str = typer.Option(
        ..., "--test", help="Verification command to run in the sandbox (shell)."
    ),
    patch: Optional[str] = typer.Option(
        None,
        "--patch",
        help="Patch file, '-' for stdin, or omit to use the repo's working-tree diff vs --base.",
    ),
    base: str = typer.Option(
        "HEAD", "--base", help="Base ref for the sandbox worktree."
    ),
    timeout: int = typer.Option(
        600, "--timeout", help="Kill the verification command after N seconds (0 = no limit)."
    ),
    min_changed_lines: int = typer.Option(
        0,
        "--min-changed-lines",
        help="Skip (treat as pass) when the diff changes fewer than N lines.",
    ),
    log: Optional[Path] = typer.Option(
        None,
        "--log",
        help="Append a (change -> outcome) row to this JSONL dataset (surrogate-model training data).",
    ),
    surrogate: Optional[Path] = typer.Option(
        None,
        "--surrogate",
        help="Trained surrogate model (JSON). A confident prediction skips the real run.",
    ),
    confidence: float = typer.Option(
        0.85, "--confidence", help="Surrogate confidence threshold to trust it (0.5-1.0)."
    ),
) -> None:
    """Apply a proposed change in a throwaway worktree, run --test there, report
    the outcome, and discard the sandbox. The real tree is never modified. The
    change is --patch (file or '-' stdin) or, by default, the working-tree diff.

    Exit 0 if verification passes or the change is skipped as trivial; 1 if it
    fails, times out, or the patch didn't apply.
    """
    if patch is None:
        patch_path: Optional[Path] = None  # dry_run uses the working-tree diff
    elif patch == "-":
        data = sys.stdin.read()
        if not data.strip():
            typer.echo("empty patch on stdin", err=True)
            raise typer.Exit(2)
        tf = tempfile.NamedTemporaryFile("w", suffix=".patch", delete=False)
        tf.write(data)
        tf.close()
        patch_path = Path(tf.name)
    else:
        patch_path = Path(patch)
        if not patch_path.is_file():
            typer.echo(f"patch not found: {patch_path}", err=True)
            raise typer.Exit(2)

    result = dry_run(
        repo,
        patch_path,
        test_cmd,
        base,
        log_path=log,
        timeout=None if timeout <= 0 else timeout,
        min_changed_lines=min_changed_lines,
        surrogate=surrogate,
        confidence=confidence,
    )
    if result.skipped:
        status = "SKIP"
    elif result.passed:
        status = "PASS"
    elif not result.applied:
        status = "APPLY-FAIL"
    else:
        status = "FAIL"
    via = "" if result.source == "executable" else f" via {result.source}"
    typer.echo(f"[dryrun] {status}{via} — {result.detail}")
    if result.output_tail:
        typer.echo("--- output tail ---")
        typer.echo(result.output_tail)
    raise typer.Exit(0 if result.passed else 1)


def main() -> None:
    """Console-script entrypoint. Wired via [project.scripts] in pyproject.toml."""
    app()


# --- helpers ----------------------------------------------------------------


def _utcnow_iso() -> str:
    """Return current UTC time as ``YYYY-MM-DDTHH:MM:SSZ`` (schema date-time format)."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _installer_failure(
    command: str, repo: Path, json_output: bool, error: InstallerError
) -> NoReturn:
    if json_output:
        typer.echo(
            json.dumps(
                {
                    "schema_version": "1",
                    "command": command,
                    "status": "error",
                    "repository": str(repo),
                    "error": str(error),
                },
                sort_keys=True,
            )
        )
    else:
        typer.echo(f"{command} failed: {error}", err=True)
    raise typer.Exit(1)


def _git(
    repo: Path, *args: str, check: bool = True
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=check,
    )


def _has_remote(repo: Path) -> bool:
    return bool(_git(repo, "remote").stdout.strip())


def _try_push(repo: Path) -> PushResult:
    """Push if a remote is configured. No remote → treat as success (local-only repo)."""
    if not _has_remote(repo):
        return PushResult(True)
    result = _git(repo, "push", check=False)
    diagnostic = result.stderr.strip() or result.stdout.strip()
    return PushResult(result.returncode == 0, diagnostic)


def _report_unconfirmed_push(
    operation: str, task_id: str, commit_sha: str, push: PushResult
) -> None:
    message = (
        f"push did not confirm {operation} for task {task_id}; "
        f"local commit {commit_sha} was kept for safe manual recovery"
    )
    if push.diagnostic:
        message = f"{message}\ngit push: {push.diagnostic}"
    typer.echo(message, err=True)
    raise typer.Exit(1)


def _head_sha(repo: Path) -> str:
    return _git(repo, "rev-parse", "HEAD").stdout.strip()


@contextmanager
def _coordination_lock(repo: Path) -> Iterator[None]:
    """Serialize cooperating CLI mutations across local linked worktrees.

    Exclusive worktree ownership remains mandatory: filesystem locks cannot
    protect against an unrelated editor or process that ignores this protocol.
    """
    result = _git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
    lock_path = Path(result.stdout.strip()) / "agentic-task.lock"
    with lock_path.open("a+", encoding="utf-8") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def _require_clean_worktree(repo: Path) -> None:
    """Refuse metadata mutations when any user work is already present."""
    result = _git(repo, "status", "--porcelain=v1", "--untracked-files=all", check=False)
    if result.returncode != 0:
        typer.echo("could not inspect working tree state", err=True)
        raise typer.Exit(1)
    if result.stdout:
        typer.echo(
            "working tree is not clean; use a dedicated clean worktree",
            err=True,
        )
        raise typer.Exit(1)


def _find_first_pending(tasks_dir: Path) -> Optional[Path]:
    """Return the lowest-id ``pending`` task file, ignoring archive/."""
    for f in sorted(tasks_dir.glob("*.json")):
        try:
            t = json.loads(f.read_text())
        except json.JSONDecodeError:
            continue
        if t.get("status") == "pending":
            return f
    return None


def _commit_task(repo: Path, task_file: Path, expected: str, message: str) -> None:
    """Commit exactly one task file and reject unexpected concurrent content."""
    if task_file.read_text() != expected:
        typer.echo(f"task changed concurrently before commit: {task_file.name}", err=True)
        raise typer.Exit(1)
    relative = task_file.relative_to(repo)
    _git(repo, "add", "--", str(relative))
    _git(repo, "commit", "--only", "-m", message, "--", str(relative))
    committed = _git(repo, "show", f"HEAD:{relative.as_posix()}").stdout
    if committed != expected:
        typer.echo(
            f"committed task content did not match expected content: {task_file.name}",
            err=True,
        )
        raise typer.Exit(1)


def _write_task(path: Path, task: dict) -> str:
    """Write task JSON deterministically (sorted-ish keys, trailing newline)."""
    rendered = json.dumps(task, indent=2) + "\n"
    path.write_text(rendered)
    return rendered


if __name__ == "__main__":
    main()
