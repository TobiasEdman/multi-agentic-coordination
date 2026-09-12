"""agentic-task — vendor-neutral CLI for multi-agent task claim/list/complete.

Plan: docs/specs/tier2_multi_agent.md §A.

The three subcommands implement the lock protocol from §A.1: claim a
``pending`` task by writing JSON, committing, and atomically publishing a
deterministic per-task authority ref. A publication failure leaves the local
metadata commit intact for explicit recovery; the CLI never rewrites the
caller's branch or working tree. Vendor-neutral: any runtime (Claude / Codex /
Mistral) can call this CLI via its shell-equivalent tool.

Subcommand bodies are filled in over commits 2–4. This file (commit 1)
wires the typer entrypoint and stubs the three commands.
"""

from __future__ import annotations

import json
import hashlib
import os
import posixpath
import re
import secrets
import stat
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Iterator, Mapping, NoReturn, Optional
from urllib.parse import urlsplit

import fcntl

import typer
from jsonschema import ValidationError

from agentic_task.acceptance_cli import acceptance_app
from agentic_task.authorship import authorship_app
from agentic_task.coordination import paths_overlap
from agentic_task.channels import load_inventory, render_inventory
from agentic_task.doctor import findings_as_json, run_doctor
from agentic_task.dryrun import dry_run
from agentic_task.governance_cli import register_governance_cli
from agentic_task.installer import (
    InstallerError,
    apply_plan,
    format_human,
    plan_init,
    plan_materialize_receipt,
    plan_uninit,
)
from agentic_task.schema import validate_task
from agentic_task.verified_context import (
    VerifiedContextError,
    _reject_fd_access_controls,
    require_verified_repo,
)

_VALID_RUNTIMES = {"claude", "codex", "mistral"}
_RUNTIME_AGENT_IDENTITIES = {
    "claude": ("claude-agent", "noreply@anthropic.com"),
    "codex": ("codex-agent", "noreply@openai.com"),
    "mistral": ("mistral-agent", "noreply@mistral.ai"),
}
_RUNTIME_VENDOR_EMAILS = {
    runtime: email for runtime, (_, email) in _RUNTIME_AGENT_IDENTITIES.items()
}
# Known model families per runtime. A model naming another runtime's family
# under this runtime's vendor domain is the cross-vendor mismatch global rule
# §7 exists to prevent (the measured incident: "Codex Fable 5
# <noreply@anthropic.com>" on 82 commits). Unknown families are accepted —
# future model names cannot be enumerated — so this rejects known
# contradictions rather than proving truth.
_MODEL_FAMILY_RUNTIMES = {
    "claude": "claude",
    "opus": "claude",
    "sonnet": "claude",
    "haiku": "claude",
    "fable": "claude",
    "mythos": "claude",
    "gpt": "codex",
    "codex": "codex",
    "chatgpt": "codex",
    "mistral": "mistral",
    "mixtral": "mistral",
    "codestral": "mistral",
    "devstral": "mistral",
    "magistral": "mistral",
    "ministral": "mistral",
    "pixtral": "mistral",
}
_AGENT_MODEL_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._/-]{0,63}")


def _require_agent_model(agent_runtime: str) -> str:
    """Return the exact model for trailers; reject unsafe or cross-vendor names.

    Single-line by construction (the pattern admits no newline), which also
    forecloses trailer injection through the commit-message template.
    """
    agent_model = os.environ.get("AGENT_MODEL", "").strip()
    if _AGENT_MODEL_PATTERN.fullmatch(agent_model) is None:
        typer.echo(
            "AGENT_MODEL must name the exact running model "
            "(1-64 chars: letters, digits, space, . _ / -)",
            err=True,
        )
        raise typer.Exit(2)
    for token in re.split(r"[^a-z0-9]+", agent_model.lower()):
        expected = _MODEL_FAMILY_RUNTIMES.get(token)
        if expected is not None and expected != agent_runtime:
            typer.echo(
                f"AGENT_MODEL {agent_model!r} names a {expected} model family "
                f"but AGENT_RUNTIME is {agent_runtime}",
                err=True,
            )
            raise typer.Exit(2)
    return agent_model
_RUNTIME_VENDORS = {"claude": "anthropic", "codex": "openai", "mistral": "mistral"}
_REMOTE_CLAIM_PREFIX = "refs/heads/agentic-task/claims"
_LOCAL_CLAIM_PREFIX = "refs/agentic-task/claims"
_AGENT_ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_TASK_FILE_PATTERN = re.compile(r"(?P<id>[0-9]{4})\.json")
_MAX_TASK_BYTES = 1024 * 1024


@dataclass(frozen=True)
class PushResult:
    confirmed: bool
    diagnostic: str = ""


class TaskPathError(RuntimeError):
    """A task path failed the local no-follow trust contract."""


def _reject_writable_acl(
    descriptor: int,
    path: Path,
    *,
    error: type[RuntimeError] = TaskPathError,
) -> None:
    """Translate descriptor-bound verified ACL failures to the caller domain."""
    try:
        _reject_fd_access_controls(descriptor, path)
    except VerifiedContextError as exc:
        raise error(str(exc)) from exc


@dataclass(frozen=True)
class TaskMarker:
    dev: int
    ino: int
    mode: int
    nlink: int
    uid: int
    size: int
    mtime_ns: int
    ctime_ns: int


@dataclass(frozen=True)
class TaskRecord:
    name: str
    task_id: str
    content: bytes
    value: dict[str, Any]
    marker: TaskMarker


@dataclass(frozen=True)
class TaskDirectory:
    repo: Path
    root_fd: int
    agents_fd: int
    tasks_fd: int
    root_identity: tuple[int, int]
    agents_identity: tuple[int, int]
    tasks_identity: tuple[int, int]


class InstallProfile(str, Enum):
    coordination = "coordination"
    review = "review"


app = typer.Typer(
    name="agentic-task",
    help=(
        "Vendor-neutral CLI for the .agents/tasks/ task-claim protocol. "
        "Set AGENT_ID + AGENT_RUNTIME (claude|codex|mistral) + AGENT_MODEL "
        "(exact model, e.g. 'Claude Opus 5') before mutation."
    ),
    no_args_is_help=True,
    add_completion=False,
)
receipt_app = typer.Typer(
    name="receipt",
    help="Manage machine-local installer trust receipts.",
    no_args_is_help=True,
    add_completion=False,
)
app.add_typer(receipt_app, name="receipt")
app.add_typer(authorship_app, name="author")
app.add_typer(acceptance_app, name="acceptance")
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
    coordination_remote: Optional[str] = typer.Option(
        None,
        "--remote",
        help="Canonical remote used for atomic task-claim arbitration.",
    ),
) -> None:
    """Claim the first pending task in <repo>/.agents/tasks/.

    Writes status=claimed, claimed_by=$AGENT_ID, runtime=$AGENT_RUNTIME,
    claimed_at=now. Commits and compare-and-swap publishes a per-task ref. On
    unconfirmed publication, keeps the local commit and exits non-zero for
    explicit recovery.
    """
    agent_id, agent_runtime = _require_agent_identity()
    _require_agent_model(agent_runtime)  # fail before any local mutation

    remote = _resolve_coordination_remote(repo, coordination_remote)

    with _coordination_lock(repo):
        _require_clean_worktree(repo)
        claimed = _authoritative_claims(repo, remote)
        try:
            with _task_directory(repo) as directory:
                record = _find_first_pending(directory, set(claimed))
                if record is None:
                    typer.echo("no pending tasks", err=True)
                    raise typer.Exit(1)

                task = dict(record.value)
                try:
                    validate_task(task)
                except ValidationError:
                    typer.echo("pending task record is invalid", err=True)
                    raise typer.Exit(1) from None
                if task.get("id") != record.task_id:
                    typer.echo("pending task filename does not match its task id", err=True)
                    raise typer.Exit(1)
                _require_task_authority(repo, remote, task)
                for warning in _scope_overlap_warnings(directory, task):
                    typer.echo(warning, err=True)
                now = _utcnow_iso()
                task["status"] = "claimed"
                task["claimed_by"] = agent_id
                task["runtime"] = agent_runtime
                task["claimed_at"] = now
                task["updated_at"] = now
                if "goal" in task:
                    task["writer_goal_acknowledgement"] = {
                        "agent_id": agent_id,
                        "runtime": agent_runtime,
                        "vendor": _RUNTIME_VENDORS[agent_runtime],
                        "goal_sha256": task["goal_sha256"],
                        "acknowledged_at": now,
                    }
                validate_task(task)
                expected = _write_task(directory, record, task)

                _commit_task(
                    repo,
                    directory,
                    record.name,
                    expected,
                    f"task {task['id']}: claimed by {agent_id}",
                    agent_runtime,
                    "agentic-task claim — task schema validated",
                )
        except TaskPathError as exc:
            typer.echo(str(exc), err=True)
            raise typer.Exit(1) from None
        commit_sha = _head_sha(repo)
        publication = _publish_claim(
            repo,
            remote,
            task["id"],
            commit_sha,
            expected_sha=None,
        )
        if not publication.confirmed:
            _report_unconfirmed_publication("claim", task["id"], commit_sha, publication)

        typer.echo(task["id"])


@app.command()
def doctor(
    repo: Path = typer.Argument(
        ...,
        exists=True,
        file_okay=False,
        dir_okay=True,
        resolve_path=True,
        help="Path to a repository to examine.",
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit findings as JSON."),
) -> None:
    """Verify agent-collaboration posture mechanically (task 0012).

    Checks workflow action pinning, declared reviewer profile versus granted
    workflow permissions, toolchain-lock provenance, agent branch naming,
    Verified-by / Co-Authored-By trailers on agent-branch commits, and the
    declared channel topology against the task ledger. Errors exit
    1; warnings report without failing so remediable fleet drift remains
    visible without turning every repository red during a staged rollout.

    Human output opens with the channel inventory — who participates and how
    each one is reachable — because that is the orientation a fresh session
    needs before it coordinates. ``--json`` stays a findings array so existing
    consumers keep working.
    """
    findings = run_doctor(repo)
    if json_output:
        typer.echo(findings_as_json(findings))
    else:
        typer.echo(render_inventory(load_inventory(repo)))
        for finding in findings:
            typer.echo(f"{finding.severity.upper():7} {finding.code}: {finding.message}")
        errors = sum(1 for f in findings if f.severity == "error")
        warnings = sum(1 for f in findings if f.severity == "warning")
        typer.echo(f"doctor: {errors} error(s), {warnings} warning(s)")
    if any(finding.severity == "error" for finding in findings):
        raise typer.Exit(1)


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
        help="Filter to tasks with this status (pending|claimed|in_progress|completed).",
    ),
) -> None:
    """List tasks in <repo>/.agents/tasks/ as a plain table."""
    rows: list[tuple[str, str, str, str, str]] = []
    try:
        with _task_directory(repo) as directory:
            for record in _task_records(directory):
                t = record.value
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
    except TaskPathError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from None

    if not rows:
        return

    headers = ("id", "status", "claimed_by", "runtime", "subject")
    widths = [max(len(headers[i]), max(len(r[i]) for r in rows)) for i in range(len(headers))]
    fmt = "  ".join(f"{{:<{w}}}" for w in widths)
    typer.echo(fmt.format(*headers))
    for r in rows:
        typer.echo(fmt.format(*r))


@app.command()
def authority(
    repo: Path = typer.Argument(
        ...,
        exists=True,
        file_okay=False,
        dir_okay=True,
        resolve_path=True,
        help="Path to a git repository.",
    ),
    coordination_remote: str = typer.Option(
        ...,
        "--remote",
        help="Canonical remote whose credential-free repository discriminator is printed.",
    ),
) -> None:
    """Print the repository discriminator for pending task records.

    The value is a sha256 receipt of the canonical remote transport.  It
    names *where* claim arbitration happens so forks cannot masquerade as
    the coordination repository.  It authenticates nothing: autonomous flows
    require the service-database claim authority (claim id, fencing token,
    lease, handoff binding), never this digest.
    """
    remote = _resolve_coordination_remote(repo, coordination_remote)
    if remote is None:  # pragma: no cover - required option plus configured remote
        raise typer.Exit(1)
    typer.echo(_coordination_remote_identity(repo, remote))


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
    coordination_remote: Optional[str] = typer.Option(
        None,
        "--remote",
        help="Canonical remote used for atomic task-claim arbitration.",
    ),
) -> None:
    """Complete an authoritatively claimed task owned by this agent."""
    agent_id, agent_runtime = _require_agent_identity()
    _require_agent_model(agent_runtime)  # fail before any local mutation
    if re.fullmatch(r"[0-9]{4}", task_id) is None:
        typer.echo("task id must be exactly four digits", err=True)
        raise typer.Exit(2)
    remote = _resolve_coordination_remote(repo, coordination_remote)

    with _coordination_lock(repo):
        _require_clean_worktree(repo)
        authority_sha = _authoritative_claim_sha(repo, remote, task_id)
        authoritative = _task_at_claim(repo, remote, task_id, authority_sha)
        _require_task_authority(repo, remote, authoritative)
        _require_completion_owner(authoritative, agent_id, agent_runtime)
        ancestor = _git(
            repo,
            "merge-base",
            "--is-ancestor",
            authority_sha,
            "HEAD",
            check=False,
        )
        if ancestor.returncode != 0:
            typer.echo(
                "authoritative claim is not an ancestor of this worktree; refuse completion",
                err=True,
            )
            raise typer.Exit(1)
        try:
            with _task_directory(repo) as directory:
                record = _read_task_record(directory, f"{task_id}.json", missing_ok=True)
                if record is None:
                    typer.echo(
                        f"task {task_id} not found at {repo / '.agents/tasks' / f'{task_id}.json'}",
                        err=True,
                    )
                    raise typer.Exit(1)
                task = dict(record.value)
                try:
                    validate_task(task)
                except ValidationError:
                    typer.echo("local task record is invalid", err=True)
                    raise typer.Exit(1) from None
                _require_task_authority(repo, remote, task)
                _require_completion_owner(task, agent_id, agent_runtime)
                _require_same_claim_identity(task, authoritative)
                now = _utcnow_iso()
                task["status"] = "completed"
                task["completed_at"] = now
                task["updated_at"] = now
                validate_task(task)
                expected = _write_task(directory, record, task)

                _commit_task(
                    repo,
                    directory,
                    record.name,
                    expected,
                    f"task {task_id}: completed",
                    agent_runtime,
                    "agentic-task complete — task schema validated",
                )
        except TaskPathError as exc:
            typer.echo(str(exc), err=True)
            raise typer.Exit(1) from None
        commit_sha = _head_sha(repo)
        publication = _publish_claim(
            repo,
            remote,
            task_id,
            commit_sha,
            expected_sha=authority_sha,
        )
        if not publication.confirmed:
            _report_unconfirmed_publication("completion", task_id, commit_sha, publication)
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


@receipt_app.command("materialize")
def materialize_receipt(
    repo: Path = typer.Argument(
        ...,
        exists=True,
        file_okay=False,
        dir_okay=True,
        resolve_path=True,
        help="Clean Git repository root that already contains the installation.",
    ),
    source_receipt: Path = typer.Option(
        ...,
        "--from-receipt",
        exists=True,
        file_okay=True,
        dir_okay=False,
        resolve_path=False,
        help="Absolute trusted receipt under the target Git common directory.",
    ),
    apply_changes: bool = typer.Option(
        False,
        "--apply",
        help="Apply the plan. Without this flag, materialization is a dry-run.",
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit stable JSON output."),
) -> None:
    """Bind an authenticated installation receipt to another worktree path."""
    try:
        plan = plan_materialize_receipt(repo, source_receipt)
        result = apply_plan(plan) if apply_changes else plan.result(applied=False)
    except InstallerError as exc:
        _installer_failure("receipt materialize", repo, json_output, exc)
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
    base: str = typer.Option("HEAD", "--base", help="Base ref for the sandbox worktree."),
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


def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    require_verified_repo(repo)
    return subprocess.run(
        [_git_executable(), "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=check,
    )


def _git_executable() -> str:
    """Use the absolute Git bound by the trusted operator runtime when set."""
    return os.environ.get("AGENTIC_GIT_EXECUTABLE", "git")


def _require_agent_identity() -> tuple[str, str]:
    agent_id = os.environ.get("AGENT_ID", "").strip()
    agent_runtime = os.environ.get("AGENT_RUNTIME", "").strip()
    if _AGENT_ID_PATTERN.fullmatch(agent_id) is None:
        typer.echo(
            "AGENT_ID must be 1-64 letters, digits, dots, underscores, or hyphens",
            err=True,
        )
        raise typer.Exit(2)
    if agent_runtime not in _VALID_RUNTIMES:
        typer.echo(
            f"AGENT_RUNTIME must be one of: {', '.join(sorted(_VALID_RUNTIMES))}",
            err=True,
        )
        raise typer.Exit(2)
    return agent_id, agent_runtime


def _resolve_coordination_remote(repo: Path, requested: Optional[str]) -> Optional[str]:
    remotes = [line for line in _git(repo, "remote").stdout.splitlines() if line]
    if not remotes:
        if requested is not None:
            typer.echo("coordination remote was requested but none is configured", err=True)
            raise typer.Exit(1)
        return None
    if requested is None:
        typer.echo(
            "repository has remotes; choose the canonical coordination remote with --remote",
            err=True,
        )
        raise typer.Exit(1)
    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", requested) is None:
        typer.echo("coordination remote name is invalid", err=True)
        raise typer.Exit(1)
    if requested not in remotes:
        typer.echo(f"coordination remote is not configured: {requested}", err=True)
        raise typer.Exit(1)
    _coordination_remote_transport(repo, requested)
    return requested


def _raw_remote_values(repo: Path, remote: str, key: str) -> list[str]:
    result = _git(
        repo,
        "config",
        "--local",
        "--no-includes",
        "--get-all",
        f"remote.{remote}.{key}",
        check=False,
    )
    if result.returncode not in {0, 1}:
        typer.echo("could not inspect canonical coordination remote", err=True)
        raise typer.Exit(1)
    return result.stdout.splitlines() if result.returncode == 0 else []


def _reject_url_rewrites(repo: Path) -> None:
    rewrites = _git(
        repo,
        "config",
        "--get-regexp",
        r"^url\..*\.(insteadof|pushinsteadof)$",
        check=False,
    )
    if rewrites.returncode == 0:
        typer.echo(
            "Git URL rewrite rules are not allowed for coordination remotes",
            err=True,
        )
        raise typer.Exit(1)
    if rewrites.returncode != 1:
        typer.echo("could not inspect Git URL rewrite rules", err=True)
        raise typer.Exit(1)


def _coordination_remote_transport(repo: Path, remote: str) -> str:
    _reject_url_rewrites(repo)
    fetch_urls = _raw_remote_values(repo, remote, "url")
    push_urls = _raw_remote_values(repo, remote, "pushurl") or fetch_urls
    if len(fetch_urls) != 1 or push_urls != fetch_urls:
        typer.echo(
            "coordination remote must have one identical fetch and push URL",
            err=True,
        )
        raise typer.Exit(1)
    return _normalize_remote_url(fetch_urls[0])


def _normalized_remote_path(path: str) -> str:
    if not path or "%" in path or "\\" in path or any(ord(char) < 32 for char in path):
        raise ValueError("unsafe repository path")
    normalized = posixpath.normpath(path)
    if normalized in {".", ".."} or normalized.startswith("../"):
        raise ValueError("relative repository path")
    return normalized.rstrip("/")


def _normalize_remote_url(value: str) -> str:
    try:
        if (
            not value
            or value != value.strip()
            or "\n" in value
            or "\r" in value
            or value.startswith("ext::")
        ):
            raise ValueError("empty or malformed URL")
        if value.startswith("/"):
            if os.environ.get("AGENTIC_VERIFIED_MODE") == "1":
                raise ValueError("local remotes are outside the verified trust boundary")
            return f"file://{Path(value).resolve()}"
        if "://" not in value:
            scp = re.fullmatch(
                r"(?:(?P<user>[A-Za-z0-9._-]+)@)?(?P<host>[A-Za-z0-9.-]+):(?P<path>.+)",
                value,
            )
            if scp is None:
                raise ValueError("unsupported remote syntax")
            if os.environ.get("AGENTIC_VERIFIED_HTTPS_ONLY") == "1":
                raise ValueError("verified mode permits HTTPS remotes only")
            path = _normalized_remote_path(scp.group("path"))
            user = f"{scp.group('user')}@" if scp.group("user") else ""
            return f"ssh-scp://{user}{scp.group('host').lower()}/{path}"

        parsed = urlsplit(value)
        if parsed.scheme == "file":
            if os.environ.get("AGENTIC_VERIFIED_MODE") == "1":
                raise ValueError("local remotes are outside the verified trust boundary")
            if parsed.netloc not in {"", "localhost"} or parsed.query or parsed.fragment:
                raise ValueError("unsafe file URL")
            if not parsed.path.startswith("/"):
                raise ValueError("relative file URL")
            return f"file://{Path(parsed.path).resolve()}"
        if parsed.scheme not in {"https", "ssh"}:
            raise ValueError("unsupported URL scheme")
        if (
            os.environ.get("AGENTIC_VERIFIED_HTTPS_ONLY") == "1"
            and parsed.scheme != "https"
        ):
            raise ValueError("verified mode permits HTTPS remotes only")
        if (
            parsed.password is not None
            or parsed.query
            or parsed.fragment
            or parsed.hostname is None
        ):
            raise ValueError("credentials or URL suffix are not allowed")
        if parsed.scheme == "https" and parsed.username is not None:
            raise ValueError("HTTPS userinfo is not allowed")
        port = parsed.port
        host = parsed.hostname.lower()
        host_text = f"[{host}]" if ":" in host else host
        port_text = "" if port is None or (parsed.scheme == "https" and port == 443) else f":{port}"
        user = ""
        if parsed.scheme == "ssh" and parsed.username is not None:
            if re.fullmatch(r"[A-Za-z0-9._-]+", parsed.username) is None:
                raise ValueError("unsafe SSH user")
            user = f"{parsed.username}@"
        path = _normalized_remote_path(parsed.path)
        if not path.startswith("/"):
            raise ValueError("URL repository path must be absolute")
        return f"{parsed.scheme}://{user}{host_text}{port_text}{path}"
    except (OSError, ValueError):
        typer.echo(
            "coordination remote must be absolute, credential-free, and permitted by transport policy",
            err=True,
        )
        raise typer.Exit(1) from None


def _coordination_remote_identity(repo: Path, remote: str) -> str:
    normalized = _coordination_remote_transport(repo, remote)
    return f"sha256:{hashlib.sha256(normalized.encode()).hexdigest()}"


def _require_task_authority(repo: Path, remote: Optional[str], task: dict[str, object]) -> None:
    authority = task.get("coordination_authority")
    if remote is None:
        if authority is not None:
            typer.echo(
                "local-only task must not name a remote coordination authority",
                err=True,
            )
            raise typer.Exit(1)
        return
    expected = _coordination_remote_identity(repo, remote)
    if not isinstance(authority, str) or authority != expected:
        typer.echo(
            "task coordination authority does not match the selected remote",
            err=True,
        )
        raise typer.Exit(1)


def _claim_ref(task_id: str, *, remote: bool) -> str:
    prefix = _REMOTE_CLAIM_PREFIX if remote else _LOCAL_CLAIM_PREFIX
    return f"{prefix}/{task_id}"


def _query_remote_claims(
    repo: Path, remote: str, pattern: str = "*"
) -> tuple[Optional[dict[str, str]], str]:
    ref_pattern = f"{_REMOTE_CLAIM_PREFIX}/{pattern}"
    result = _git(
        repo,
        "ls-remote",
        "--heads",
        "--refs",
        "--",
        remote,
        ref_pattern,
        check=False,
    )
    diagnostic = result.stderr.strip() or result.stdout.strip()
    if result.returncode != 0:
        return None, diagnostic or "could not read coordination remote"
    claims: dict[str, str] = {}
    for line in result.stdout.splitlines():
        fields = line.split("\t")
        if len(fields) != 2:
            return None, "coordination remote returned malformed ref data"
        sha, ref = fields
        prefix = f"{_REMOTE_CLAIM_PREFIX}/"
        task_id = ref.removeprefix(prefix)
        if (
            not ref.startswith(prefix)
            or re.fullmatch(r"[0-9]{4}", task_id) is None
            or re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", sha) is None
            or task_id in claims
        ):
            return None, "coordination remote returned invalid claim refs"
        claims[task_id] = sha
    return claims, diagnostic


def _local_claims(repo: Path) -> dict[str, str]:
    result = _git(
        repo,
        "for-each-ref",
        "--format=%(refname) %(objectname)",
        f"{_LOCAL_CLAIM_PREFIX}/",
    )
    claims: dict[str, str] = {}
    for line in result.stdout.splitlines():
        fields = line.split()
        if len(fields) != 2:
            typer.echo("local coordination refs are malformed", err=True)
            raise typer.Exit(1)
        ref, sha = fields
        prefix = f"{_LOCAL_CLAIM_PREFIX}/"
        task_id = ref.removeprefix(prefix)
        if (
            not ref.startswith(prefix)
            or re.fullmatch(r"[0-9]{4}", task_id) is None
            or re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", sha) is None
            or task_id in claims
        ):
            typer.echo("local coordination refs are invalid", err=True)
            raise typer.Exit(1)
        claims[task_id] = sha
    return claims


def _authoritative_claims(repo: Path, remote: Optional[str]) -> dict[str, str]:
    if remote is None:
        return _local_claims(repo)
    remote_claims, diagnostic = _query_remote_claims(repo, remote)
    if remote_claims is None:
        typer.echo(
            f"could not read canonical coordination remote; no mutation performed: {diagnostic}",
            err=True,
        )
        raise typer.Exit(1)
    return remote_claims


def _authoritative_claim_sha(repo: Path, remote: Optional[str], task_id: str) -> str:
    claims = _authoritative_claims(repo, remote)
    sha = claims.get(task_id)
    if sha is None:
        typer.echo(f"task {task_id} has no authoritative claim", err=True)
        raise typer.Exit(1)
    return sha


def _task_at_claim(repo: Path, remote: Optional[str], task_id: str, sha: str) -> dict[str, object]:
    if remote is not None:
        remote_ref = _claim_ref(task_id, remote=True)
        fetched = _git(
            repo,
            "fetch",
            "--no-tags",
            "--no-write-fetch-head",
            "--recurse-submodules=no",
            "--",
            remote,
            remote_ref,
            check=False,
        )
        if fetched.returncode != 0:
            diagnostic = fetched.stderr.strip() or fetched.stdout.strip()
            typer.echo(f"could not materialize authoritative claim: {diagnostic}", err=True)
            raise typer.Exit(1)
    relative = f".agents/tasks/{task_id}.json"
    shown = _git(repo, "show", f"{sha}:{relative}", check=False)
    if shown.returncode != 0:
        typer.echo("authoritative claim does not contain its task record", err=True)
        raise typer.Exit(1)
    try:
        task = json.loads(shown.stdout)
        validate_task(task)
    except (json.JSONDecodeError, ValidationError):
        typer.echo("authoritative task record is invalid", err=True)
        raise typer.Exit(1) from None
    if task.get("id") != task_id:
        typer.echo("authoritative task identity is invalid", err=True)
        raise typer.Exit(1)
    return task


def _require_completion_owner(task: dict[str, object], agent_id: str, agent_runtime: str) -> None:
    if task.get("status") not in {"claimed", "in_progress"}:
        typer.echo("task is not in a completable state", err=True)
        raise typer.Exit(1)
    if task.get("claimed_by") != agent_id or task.get("runtime") != agent_runtime:
        typer.echo("task is owned by another agent identity or runtime", err=True)
        raise typer.Exit(1)


def _require_same_claim_identity(
    local: dict[str, object], authoritative: dict[str, object]
) -> None:
    immutable = (
        "id",
        "coordination_authority",
        "claimed_by",
        "runtime",
        "claimed_at",
        "created_at",
        "goal",
        "goal_sha256",
        "writer_goal_acknowledgement",
        "escalation_reasons",
    )
    if any(local.get(field) != authoritative.get(field) for field in immutable):
        typer.echo("local task identity differs from its authoritative claim", err=True)
        raise typer.Exit(1)


def _zero_oid(repo: Path) -> str:
    object_format = _git(repo, "rev-parse", "--show-object-format").stdout.strip()
    if object_format == "sha1":
        return "0" * 40
    if object_format == "sha256":
        return "0" * 64
    typer.echo("repository object format is unsupported", err=True)
    raise typer.Exit(1)


def _update_local_claim_ref(
    repo: Path, task_id: str, new_sha: str, expected_sha: Optional[str]
) -> PushResult:
    ref = _claim_ref(task_id, remote=False)
    current = _local_claims(repo).get(task_id)
    if current == new_sha:
        return PushResult(True)
    if current is not None and current != expected_sha:
        return PushResult(False, f"local authority already points to {current}")
    old = current or _zero_oid(repo)
    updated = _git(repo, "update-ref", ref, new_sha, old, check=False)
    if updated.returncode == 0:
        return PushResult(True)
    diagnostic = updated.stderr.strip() or updated.stdout.strip()
    return PushResult(False, diagnostic or "local authority compare-and-swap failed")


def _publish_claim(
    repo: Path,
    remote: Optional[str],
    task_id: str,
    new_sha: str,
    *,
    expected_sha: Optional[str],
) -> PushResult:
    if remote is None:
        return _update_local_claim_ref(repo, task_id, new_sha, expected_sha)

    remote_ref = _claim_ref(task_id, remote=True)
    lease = f"--force-with-lease={remote_ref}:{expected_sha or ''}"
    pushed = _git(
        repo,
        "push",
        "--porcelain",
        lease,
        "--",
        remote,
        f"{new_sha}:{remote_ref}",
        check=False,
    )
    claims, query_diagnostic = _query_remote_claims(repo, remote, task_id)
    if claims is None:
        push_diagnostic = pushed.stderr.strip() or pushed.stdout.strip()
        combined = "; ".join(value for value in (push_diagnostic, query_diagnostic) if value)
        return PushResult(False, combined or "remote claim outcome is unknown")
    confirmed = claims.get(task_id)
    if confirmed != new_sha:
        push_diagnostic = pushed.stderr.strip() or pushed.stdout.strip()
        detail = f"authoritative ref is {confirmed or 'absent'}"
        if push_diagnostic:
            detail = f"{detail}; {push_diagnostic}"
        return PushResult(False, detail)
    return PushResult(True)


def _report_unconfirmed_publication(
    operation: str, task_id: str, commit_sha: str, publication: PushResult
) -> None:
    message = (
        f"coordination ref did not confirm {operation} for task {task_id}; "
        f"local commit {commit_sha} was kept for safe manual recovery"
    )
    if publication.diagnostic:
        message = f"{message}\nauthority: {publication.diagnostic}"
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
    common_dir = Path(result.stdout.strip())
    directory_fd = _open_coordination_lock_directory(common_dir)
    flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    try:
        lock_fd = os.open("agentic-task.lock", flags, 0o600, dir_fd=directory_fd)
    except Exception:
        os.close(directory_fd)
        raise
    try:
        marker = os.fstat(lock_fd)
        lock_path = common_dir / "agentic-task.lock"
        if (
            not stat.S_ISREG(marker.st_mode)
            or marker.st_uid != os.geteuid()
            or marker.st_nlink != 1
            or marker.st_size != 0
            or stat.S_IMODE(marker.st_mode) not in {0o600, 0o644}
        ):
            raise TaskPathError(f"unsafe coordination lock: {lock_path}")
        _reject_writable_acl(lock_fd, lock_path)
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        try:
            held_lock = os.fstat(lock_fd)
            if (
                not stat.S_ISREG(held_lock.st_mode)
                or held_lock.st_uid != os.geteuid()
                or held_lock.st_nlink != 1
                or held_lock.st_size != 0
                or stat.S_IMODE(held_lock.st_mode) not in {0o600, 0o644}
            ):
                raise TaskPathError(f"unsafe coordination lock: {lock_path}")
            if stat.S_IMODE(held_lock.st_mode) == 0o644:
                os.fchmod(lock_fd, 0o600)
                os.fsync(lock_fd)
            repaired_lock = os.fstat(lock_fd)
            if (
                repaired_lock.st_dev != held_lock.st_dev
                or repaired_lock.st_ino != held_lock.st_ino
                or stat.S_IMODE(repaired_lock.st_mode) != 0o600
            ):
                raise TaskPathError(f"unsafe coordination lock: {lock_path}")
            _reject_writable_acl(lock_fd, lock_path)
            require_verified_repo(repo)
            current = os.stat(common_dir, follow_symlinks=False)
            held = os.fstat(directory_fd)
            if (current.st_dev, current.st_ino) != (held.st_dev, held.st_ino):
                raise TaskPathError("Git common directory changed while locking")
            yield
        finally:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
    finally:
        os.close(lock_fd)
        os.close(directory_fd)


def _open_coordination_lock_directory(path: Path) -> int:
    """Open the Git common directory without following any path component."""
    if not path.is_absolute() or os.fspath(path) != os.path.normpath(path):
        raise TaskPathError("Git common directory is not an absolute canonical path")
    flags = _directory_open_flags()
    descriptor = os.open(os.sep, flags)
    current = Path(os.sep)
    try:
        root = os.fstat(descriptor)
        if (
            not stat.S_ISDIR(root.st_mode)
            or root.st_uid not in {0, os.geteuid()}
            or stat.S_IMODE(root.st_mode) & 0o022
        ):
            raise TaskPathError("unsafe Git common directory root")
        _reject_writable_acl(descriptor, current)
        for component in path.parts[1:]:
            marker = os.stat(component, dir_fd=descriptor, follow_symlinks=False)
            current /= component
            if (
                not stat.S_ISDIR(marker.st_mode)
                or marker.st_uid not in {0, os.geteuid()}
                or stat.S_IMODE(marker.st_mode) & 0o022
            ):
                raise TaskPathError(f"unsafe Git common directory path: {current}")
            child = os.open(component, flags, dir_fd=descriptor)
            try:
                opened = os.fstat(child)
                if (opened.st_dev, opened.st_ino) != (marker.st_dev, marker.st_ino):
                    raise TaskPathError(
                        f"Git common directory changed while opening: {current}"
                    )
                _reject_writable_acl(child, current)
            except Exception:
                os.close(child)
                raise
            os.close(descriptor)
            descriptor = child
        return descriptor
    except Exception:
        os.close(descriptor)
        raise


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


def _directory_open_flags() -> int:
    required = ("O_DIRECTORY", "O_NOFOLLOW")
    if any(not hasattr(os, name) for name in required) or os.open not in os.supports_dir_fd:
        raise TaskPathError("task storage requires descriptor-relative no-follow support")
    return os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)


def _safe_task_directory_marker(
    marker: os.stat_result, display: Path, descriptor: int
) -> tuple[int, int]:
    if (
        not stat.S_ISDIR(marker.st_mode)
        or marker.st_uid != os.getuid()
        or stat.S_IMODE(marker.st_mode) & 0o022
    ):
        raise TaskPathError(f"unsafe task directory: {display}")
    _reject_writable_acl(descriptor, display)
    return marker.st_dev, marker.st_ino


@contextmanager
def _task_directory(repo: Path) -> Iterator[TaskDirectory]:
    """Hold the entire repo/.agents/tasks chain without following links."""
    flags = _directory_open_flags()
    descriptors: list[int] = []
    try:
        try:
            root_fd = _open_coordination_lock_directory(repo)
            descriptors.append(root_fd)
            root_marker = os.fstat(root_fd)
            root_identity = _safe_task_directory_marker(root_marker, repo, root_fd)
            agents_fd = os.open(".agents", flags, dir_fd=root_fd)
            descriptors.append(agents_fd)
            agents_identity = _safe_task_directory_marker(
                os.fstat(agents_fd), repo / ".agents", agents_fd
            )
            tasks_fd = os.open("tasks", flags, dir_fd=agents_fd)
            descriptors.append(tasks_fd)
            tasks_identity = _safe_task_directory_marker(
                os.fstat(tasks_fd), repo / ".agents" / "tasks", tasks_fd
            )
        except FileNotFoundError as exc:
            raise TaskPathError(f"{repo / '.agents/tasks'} not found") from exc
        except OSError as exc:
            raise TaskPathError(f"unsafe task directory chain: {repo / '.agents/tasks'}") from exc
        directory = TaskDirectory(
            repo=repo,
            root_fd=root_fd,
            agents_fd=agents_fd,
            tasks_fd=tasks_fd,
            root_identity=root_identity,
            agents_identity=agents_identity,
            tasks_identity=tasks_identity,
        )
        _require_task_directory_bound(directory)
        yield directory
    finally:
        for descriptor in reversed(descriptors):
            os.close(descriptor)


def _require_task_directory_bound(directory: TaskDirectory) -> None:
    """Prove held descriptors still name the repository's live path chain."""
    live_root_fd = -1
    try:
        live_root_fd = _open_coordination_lock_directory(directory.repo)
        root = os.fstat(live_root_fd)
        agents = os.stat(".agents", dir_fd=directory.root_fd, follow_symlinks=False)
        tasks = os.stat("tasks", dir_fd=directory.agents_fd, follow_symlinks=False)
    except (OSError, TaskPathError) as exc:
        raise TaskPathError("task directory changed during operation") from exc
    finally:
        if live_root_fd >= 0:
            os.close(live_root_fd)
    if (
        stat.S_ISLNK(root.st_mode)
        or stat.S_ISLNK(agents.st_mode)
        or stat.S_ISLNK(tasks.st_mode)
        or (root.st_dev, root.st_ino) != directory.root_identity
        or _safe_task_directory_marker(root, directory.repo, directory.root_fd)
        != directory.root_identity
        or (agents.st_dev, agents.st_ino) != directory.agents_identity
        or (tasks.st_dev, tasks.st_ino) != directory.tasks_identity
        or _safe_task_directory_marker(
            agents, directory.repo / ".agents", directory.agents_fd
        )
        != directory.agents_identity
        or _safe_task_directory_marker(
            tasks, directory.repo / ".agents/tasks", directory.tasks_fd
        )
        != directory.tasks_identity
    ):
        raise TaskPathError("task directory changed during operation")


def _task_marker(marker: os.stat_result, display: Path) -> TaskMarker:
    mode = stat.S_IMODE(marker.st_mode)
    if (
        not stat.S_ISREG(marker.st_mode)
        or marker.st_nlink != 1
        or marker.st_uid != os.getuid()
        or mode not in {0o600, 0o640, 0o644}
        or marker.st_size > _MAX_TASK_BYTES
    ):
        raise TaskPathError(f"unsafe task file: {display}")
    return TaskMarker(
        dev=marker.st_dev,
        ino=marker.st_ino,
        mode=mode,
        nlink=marker.st_nlink,
        uid=marker.st_uid,
        size=marker.st_size,
        mtime_ns=marker.st_mtime_ns,
        ctime_ns=marker.st_ctime_ns,
    )


def _same_task_marker(left: TaskMarker, right: TaskMarker) -> bool:
    return left == right


def _read_task_record(
    directory: TaskDirectory,
    name: str,
    *,
    missing_ok: bool = False,
) -> TaskRecord | None:
    match = _TASK_FILE_PATTERN.fullmatch(name)
    if match is None:
        raise TaskPathError(f"unsafe task filename: {name}")
    _require_task_directory_bound(directory)
    display = directory.repo / ".agents/tasks" / name
    try:
        before_raw = os.stat(name, dir_fd=directory.tasks_fd, follow_symlinks=False)
    except FileNotFoundError:
        if missing_ok:
            return None
        raise TaskPathError(f"task disappeared during operation: {name}") from None
    except OSError as exc:
        raise TaskPathError(f"unsafe task file: {display}") from exc
    before = _task_marker(before_raw, display)
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NONBLOCK", 0)
    if not hasattr(os, "O_NOFOLLOW"):
        raise TaskPathError("task storage requires no-follow file support")
    flags |= os.O_NOFOLLOW
    try:
        descriptor = os.open(name, flags, dir_fd=directory.tasks_fd)
    except OSError as exc:
        raise TaskPathError(f"unsafe task file: {display}") from exc
    try:
        opened = _task_marker(os.fstat(descriptor), display)
        _reject_writable_acl(descriptor, display)
        if not _same_task_marker(before, opened):
            raise TaskPathError(f"task changed while opening: {name}")
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(descriptor, min(65536, _MAX_TASK_BYTES + 1 - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
            if total > _MAX_TASK_BYTES:
                raise TaskPathError(f"task is too large: {name}")
        after_open = _task_marker(os.fstat(descriptor), display)
        if not _same_task_marker(opened, after_open):
            raise TaskPathError(f"task changed while reading: {name}")
    finally:
        os.close(descriptor)
    try:
        after = _task_marker(
            os.stat(name, dir_fd=directory.tasks_fd, follow_symlinks=False), display
        )
    except OSError as exc:
        raise TaskPathError(f"task changed while reading: {name}") from exc
    if not _same_task_marker(opened, after):
        raise TaskPathError(f"task changed while reading: {name}")
    content = b"".join(chunks)
    try:
        value = json.loads(content.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise TaskPathError(f"invalid task JSON: {name}") from exc
    if not isinstance(value, dict):
        raise TaskPathError(f"task JSON must be an object: {name}")
    return TaskRecord(name, match.group("id"), content, value, after)


def _task_records(directory: TaskDirectory) -> list[TaskRecord]:
    _require_task_directory_bound(directory)
    records: list[TaskRecord] = []
    for name in sorted(os.listdir(directory.tasks_fd)):
        if name.endswith(".json") and _TASK_FILE_PATTERN.fullmatch(name) is None:
            raise TaskPathError(f"unsafe task filename: {name}")
        if _TASK_FILE_PATTERN.fullmatch(name) is None:
            continue
        record = _read_task_record(directory, name)
        assert record is not None
        records.append(record)
    return records


def _find_first_pending(
    directory: TaskDirectory, claimed_ids: set[str]
) -> Optional[TaskRecord]:
    """Return the lowest-id safe ``pending`` task record, ignoring archive/."""
    for record in _task_records(directory):
        if record.value.get("status") == "pending" and record.task_id not in claimed_ids:
            return record
    return None


def _goal_scope(task: Mapping[str, object]) -> list[str]:
    goal = task.get("goal")
    scope = goal.get("scope") if isinstance(goal, Mapping) else None
    if not isinstance(scope, list):
        return []
    return [item for item in scope if isinstance(item, str) and item]


def _scope_overlap_warnings(
    directory: TaskDirectory, task: Mapping[str, object]
) -> list[str]:
    """Warn when the claimed goal scope may collide with another active task.

    Claims arbitrate tasks, not files; two claimed tasks can still race on the
    same path. This surfaces the collision at claim time using the same
    conservative glob-overlap rule as the coordination service. Advisory only:
    the claim proceeds and the agents coordinate scope explicitly.
    """

    scope = _goal_scope(task)
    if not scope:
        return []
    warnings: list[str] = []
    for record in _task_records(directory):
        other = record.value
        if other.get("id") == task.get("id"):
            continue
        if other.get("status") not in {"claimed", "in_progress"}:
            continue
        pairs = [
            (requested, active)
            for requested in scope
            for active in _goal_scope(other)
            if paths_overlap(requested, active)
        ]
        if pairs:
            sample = "; ".join(f"{a} ~ {b}" for a, b in pairs[:3])
            warnings.append(
                f"warning: goal scope of task {task.get('id')} may overlap active "
                f"task {other.get('id')} ({other.get('claimed_by') or 'unknown'}): "
                f"{sample}. Claims are task-level — coordinate file scope "
                "explicitly before writing."
            )
    return warnings


def _git_plumbing(
    repo: Path,
    *arguments: str,
    input_data: bytes | None = None,
    environment: Mapping[str, str] | None = None,
) -> subprocess.CompletedProcess[bytes]:
    """Run non-interactive Git plumbing under the verified repository binding."""

    require_verified_repo(repo)
    return subprocess.run(
        [
            _git_executable(),
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "commit.gpgSign=false",
            "-c",
            "core.fsmonitor=false",
            "-C",
            str(repo),
            *arguments,
        ],
        input=input_data,
        env=environment,
        capture_output=True,
        check=True,
    )


def _agent_commit_environment(agent_runtime: str) -> dict[str, str]:
    """Bind commit-tree identity to the runtime, not ambient human config."""

    environment = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("GIT_AUTHOR_", "GIT_COMMITTER_"))
    }
    name, email = _RUNTIME_AGENT_IDENTITIES[agent_runtime]
    environment.update(
        {
            "GIT_AUTHOR_NAME": name,
            "GIT_AUTHOR_EMAIL": email,
            "GIT_COMMITTER_NAME": name,
            "GIT_COMMITTER_EMAIL": email,
        }
    )
    return environment


def _tree_entries(repo: Path, tree_oid: str) -> dict[bytes, bytes]:
    entries: dict[bytes, bytes] = {}
    for raw in _git_plumbing(repo, "ls-tree", "-z", tree_oid).stdout.split(b"\0"):
        if not raw:
            continue
        metadata, separator, name = raw.partition(b"\t")
        if not separator or not name or name in entries:
            raise TaskPathError("repository tree contains an ambiguous entry")
        entries[name] = metadata
    return entries


def _write_tree_entries(repo: Path, entries: Mapping[bytes, bytes]) -> str:
    encoded = b"".join(
        entries[name] + b"\t" + name + b"\0" for name in sorted(entries)
    )
    return _git_plumbing(repo, "mktree", "-z", input_data=encoded).stdout.decode(
        "ascii", "strict"
    ).strip()


def _tree_with_blob(repo: Path, old_head: str, relative: Path, blob: str) -> str:
    """Build a new root tree by replacing exactly one regular-file entry."""

    components = [part.encode("utf-8") for part in relative.parts]
    tree_oid = _git_plumbing(repo, "rev-parse", f"{old_head}^{{tree}}").stdout.decode(
        "ascii", "strict"
    ).strip()
    ancestors: list[tuple[dict[bytes, bytes], bytes]] = []
    for component in components[:-1]:
        entries = _tree_entries(repo, tree_oid)
        metadata = entries.get(component)
        if metadata is None:
            raise TaskPathError("task parent is absent from the committed tree")
        fields = metadata.split(b" ")
        if len(fields) != 3 or fields[0] != b"040000" or fields[1] != b"tree":
            raise TaskPathError("task parent is not a committed directory")
        ancestors.append((entries, component))
        tree_oid = fields[2].decode("ascii", "strict")

    leaf_entries = _tree_entries(repo, tree_oid)
    leaf = components[-1]
    existing = leaf_entries.get(leaf)
    if existing is None or existing.split(b" ")[:2] != [b"100644", b"blob"]:
        raise TaskPathError("task is not a regular committed file")
    leaf_entries[leaf] = f"100644 blob {blob}".encode("ascii")
    tree_oid = _write_tree_entries(repo, leaf_entries)
    for entries, component in reversed(ancestors):
        entries[component] = f"040000 tree {tree_oid}".encode("ascii")
        tree_oid = _write_tree_entries(repo, entries)
    return tree_oid


def _commit_task(
    repo: Path,
    directory: TaskDirectory,
    task_name: str,
    expected: str,
    message: str,
    agent_runtime: str,
    verification: str,
) -> None:
    """Commit an exact blob without making Git reread the worktree pathname."""
    _require_task_directory_bound(directory)
    record = _read_task_record(directory, task_name)
    assert record is not None
    if record.content != expected.encode("utf-8"):
        typer.echo(f"task changed concurrently before commit: {task_name}", err=True)
        raise typer.Exit(1)
    relative = Path(".agents/tasks") / task_name
    old_head = _head_sha(repo)
    head_ref_result = _git(repo, "symbolic-ref", "--quiet", "HEAD", check=False)
    head_ref = head_ref_result.stdout.strip()
    if head_ref_result.returncode != 0 or re.fullmatch(r"refs/heads/[A-Za-z0-9._/-]+", head_ref) is None:
        raise TaskPathError("task commit requires a canonical attached branch")
    blob = _git_plumbing(
        repo,
        "hash-object",
        "-w",
        "--no-filters",
        "--stdin",
        input_data=expected.encode("utf-8"),
    ).stdout.decode("ascii", "strict").strip()
    tree = _tree_with_blob(repo, old_head, relative, blob)
    agent_model = _require_agent_model(agent_runtime)
    trailers = (
        f"Verified-by: {verification}\n"
        f"Co-Authored-By: {agent_model} <{_RUNTIME_VENDOR_EMAILS[agent_runtime]}>"
    )
    commit_message = f"{message}\n\n{trailers}\n".encode("utf-8")
    commit_sha = _git_plumbing(
        repo,
        "commit-tree",
        tree,
        "-p",
        old_head,
        input_data=commit_message,
        environment=_agent_commit_environment(agent_runtime),
    ).stdout.decode("ascii", "strict").strip()
    _require_task_directory_bound(directory)
    current = _read_task_record(directory, task_name)
    if current is None or current.content != expected.encode("utf-8"):
        raise TaskPathError(f"task changed before branch update: {task_name}")
    if _head_sha(repo) != old_head or _git(repo, "symbolic-ref", "--quiet", "HEAD").stdout.strip() != head_ref:
        typer.echo("repository HEAD changed concurrently before task commit", err=True)
        raise typer.Exit(1)
    try:
        _git_plumbing(repo, "update-ref", head_ref, commit_sha, old_head)
    except subprocess.CalledProcessError:
        typer.echo("repository HEAD changed concurrently before task commit", err=True)
        raise typer.Exit(1) from None
    _git_plumbing(
        repo,
        "update-index",
        "--add",
        "--cacheinfo",
        f"100644,{blob},{relative.as_posix()}",
    )
    committed = _git(repo, "show", f"HEAD:{relative.as_posix()}").stdout
    if committed != expected:
        typer.echo(
            f"committed task content did not match expected content: {task_name}",
            err=True,
        )
        raise typer.Exit(1)
    post = _read_task_record(directory, task_name)
    if post is None or post.content != expected.encode("utf-8"):
        raise TaskPathError(f"task path changed after commit: {task_name}")


def _write_task(directory: TaskDirectory, record: TaskRecord, task: dict[str, Any]) -> str:
    """Atomically replace one verified task without following its pathname."""
    rendered = json.dumps(task, indent=2) + "\n"
    content = rendered.encode("utf-8")
    _require_task_directory_bound(directory)
    current = _read_task_record(directory, record.name)
    if current is None or not _same_task_marker(current.marker, record.marker):
        raise TaskPathError(f"task changed before write: {record.name}")
    temporary = f".{record.name}.{secrets.token_hex(12)}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_CLOEXEC", 0)
    if not hasattr(os, "O_NOFOLLOW"):
        raise TaskPathError("task storage requires no-follow file support")
    flags |= os.O_NOFOLLOW
    descriptor = os.open(temporary, flags, record.marker.mode, dir_fd=directory.tasks_fd)
    replaced = False
    try:
        os.fchmod(descriptor, record.marker.mode)
        written = 0
        while written < len(content):
            written += os.write(descriptor, content[written:])
        os.fsync(descriptor)
        os.close(descriptor)
        descriptor = -1
        _require_task_directory_bound(directory)
        destination = _read_task_record(directory, record.name)
        if destination is None or not _same_task_marker(destination.marker, record.marker):
            raise TaskPathError(f"task changed before replace: {record.name}")
        os.replace(
            temporary,
            record.name,
            src_dir_fd=directory.tasks_fd,
            dst_dir_fd=directory.tasks_fd,
        )
        replaced = True
        os.fsync(directory.tasks_fd)
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        if not replaced:
            try:
                os.unlink(temporary, dir_fd=directory.tasks_fd)
            except FileNotFoundError:
                pass
    verified = _read_task_record(directory, record.name)
    if verified is None or verified.content != content:
        raise TaskPathError(f"task write verification failed: {record.name}")
    return rendered


if __name__ == "__main__":
    main()
