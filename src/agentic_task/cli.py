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
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Iterator, NoReturn, Optional
from urllib.parse import urlsplit

import fcntl

import typer
from jsonschema import ValidationError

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

_VALID_RUNTIMES = {"claude", "codex", "mistral"}
_RUNTIME_COAUTHORS = {
    "claude": "Claude <noreply@anthropic.com>",
    "codex": "Codex <noreply@openai.com>",
    "mistral": "Mistral <noreply@mistral.ai>",
}
_REMOTE_CLAIM_PREFIX = "refs/heads/agentic-task/claims"
_LOCAL_CLAIM_PREFIX = "refs/agentic-task/claims"
_AGENT_ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")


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
        "Set AGENT_ID + AGENT_RUNTIME (claude|codex|mistral) before mutation."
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

    tasks_dir = repo / ".agents" / "tasks"
    if not tasks_dir.is_dir():
        typer.echo(f"{tasks_dir} not found", err=True)
        raise typer.Exit(1)
    remote = _resolve_coordination_remote(repo, coordination_remote)

    with _coordination_lock(repo):
        _require_clean_worktree(repo)
        claimed = _authoritative_claims(repo, remote)
        task_file = _find_first_pending(tasks_dir, set(claimed))
        if task_file is None:
            typer.echo("no pending tasks", err=True)
            raise typer.Exit(1)

        task = json.loads(task_file.read_text())
        try:
            validate_task(task)
        except ValidationError:
            typer.echo("pending task record is invalid", err=True)
            raise typer.Exit(1) from None
        if task.get("id") != task_file.stem:
            typer.echo("pending task filename does not match its task id", err=True)
            raise typer.Exit(1)
        _require_task_authority(repo, remote, task)
        now = _utcnow_iso()
        task["status"] = "claimed"
        task["claimed_by"] = agent_id
        task["runtime"] = agent_runtime
        task["claimed_at"] = now
        task["updated_at"] = now
        validate_task(task)
        expected = _write_task(task_file, task)

        _commit_task(
            repo,
            task_file,
            expected,
            f"task {task['id']}: claimed by {agent_id}",
            agent_runtime,
            "agentic-task claim — task schema validated",
        )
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
        help="Canonical remote whose credential-free authority ID is printed.",
    ),
) -> None:
    """Print the safe coordination_authority value for pending task records."""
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
    if re.fullmatch(r"[0-9]{4}", task_id) is None:
        typer.echo("task id must be exactly four digits", err=True)
        raise typer.Exit(2)
    tasks_dir = repo / ".agents" / "tasks"
    task_file = tasks_dir / f"{task_id}.json"
    if not task_file.is_file():
        typer.echo(f"task {task_id} not found at {task_file}", err=True)
        raise typer.Exit(1)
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
        task = json.loads(task_file.read_text())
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
        expected = _write_task(task_file, task)

        _commit_task(
            repo,
            task_file,
            expected,
            f"task {task_id}: completed",
            agent_runtime,
            "agentic-task complete — task schema validated",
        )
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
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=check,
    )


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
        if not value or value != value.strip() or "\n" in value or "\r" in value:
            raise ValueError("empty or malformed URL")
        if value.startswith("/"):
            return f"file://{Path(value).resolve()}"
        if "://" not in value:
            scp = re.fullmatch(
                r"(?:(?P<user>[A-Za-z0-9._-]+)@)?(?P<host>[A-Za-z0-9.-]+):(?P<path>.+)",
                value,
            )
            if scp is None:
                raise ValueError("unsupported remote syntax")
            path = _normalized_remote_path(scp.group("path"))
            user = f"{scp.group('user')}@" if scp.group("user") else ""
            return f"ssh-scp://{user}{scp.group('host').lower()}/{path}"

        parsed = urlsplit(value)
        if parsed.scheme == "file":
            if parsed.netloc not in {"", "localhost"} or parsed.query or parsed.fragment:
                raise ValueError("unsafe file URL")
            if not parsed.path.startswith("/"):
                raise ValueError("relative file URL")
            return f"file://{Path(parsed.path).resolve()}"
        if parsed.scheme not in {"https", "ssh"}:
            raise ValueError("unsupported URL scheme")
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
            "coordination remote URL must be absolute, credential-free HTTPS/SSH/file",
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


def _find_first_pending(tasks_dir: Path, claimed_ids: set[str]) -> Optional[Path]:
    """Return the lowest-id ``pending`` task file, ignoring archive/."""
    for f in sorted(tasks_dir.glob("*.json")):
        try:
            t = json.loads(f.read_text())
        except json.JSONDecodeError:
            continue
        if t.get("status") == "pending" and f.stem not in claimed_ids:
            return f
    return None


def _commit_task(
    repo: Path,
    task_file: Path,
    expected: str,
    message: str,
    agent_runtime: str,
    verification: str,
) -> None:
    """Commit exactly one task file and reject unexpected concurrent content."""
    if task_file.read_text() != expected:
        typer.echo(f"task changed concurrently before commit: {task_file.name}", err=True)
        raise typer.Exit(1)
    relative = task_file.relative_to(repo)
    _git(repo, "add", "--", str(relative))
    trailers = f"Verified-by: {verification}\nCo-Authored-By: {_RUNTIME_COAUTHORS[agent_runtime]}"
    _git(
        repo,
        "commit",
        "--only",
        "-m",
        message,
        "-m",
        trailers,
        "--",
        str(relative),
    )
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
