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
import shlex
import stat
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Iterator, Mapping, NoReturn, Optional
from urllib.parse import urlsplit

import fcntl

import typer
from jsonschema import ValidationError

from agentic_task.acceptance_cli import acceptance_app
from agentic_task.authorship import authorship_app
from agentic_task.claim_state import (
    PreparedRecordExists,
    PreparedStateError,
    PreparedStore,
    new_operation_id,
)
from agentic_task.coordination import paths_overlap
from agentic_task.channels import load_inventory, render_inventory
from agentic_task.comms_cli import comms_app
from agentic_task.verdict_publication import verdict_app
from agentic_task.doctor import Finding, findings_as_json, run_doctor
from agentic_task.dryrun import dry_run
from agentic_task.github_integration import GitHubError, GitHubTargetMoved
from agentic_task.governance_cli import register_governance_cli
from agentic_task.installer import (
    InstallerError,
    apply_plan,
    format_human,
    plan_init,
    plan_materialize_receipt,
    plan_uninit,
)
from agentic_task.schema import MAX_ABANDON_REASON_CHARS, validate_task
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
_STALE_CLAIM_DAYS_DEFAULT = 14
_STALE_CLAIM_DAYS_ENV = "AGENTIC_STALE_CLAIM_DAYS"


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
app.add_typer(comms_app, name="comms")
app.add_typer(verdict_app, name="verdict")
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
    task_id: Optional[str] = typer.Option(
        None,
        "--task-id",
        help="Claim this pending or abandoned task only; never fall back to another task.",
    ),
    resume: Optional[str] = typer.Option(
        None,
        "--resume",
        help="Publish (or recover) the prepared claim for this task id through the App transport.",
    ),
) -> None:
    """Claim the first pending task, or the task selected by --task-id.

    --task-id may also name an abandoned task. The re-claim swaps the existing
    authority ref from the abandonment (never creates it), moves the abandoned
    claim into claim_history, and records a fresh writer goal acknowledgement.

    Writes status=claimed, claimed_by=$AGENT_ID, runtime=$AGENT_RUNTIME,
    claimed_at=now. Commits and compare-and-swap publishes a per-task ref. On
    unconfirmed publication, keeps the local commit and exits non-zero for
    explicit recovery.

    Under the verified launcher with the claim-authority binding the operation
    is two-phase: ``claim`` prepares (local commit, branch advance, durable
    record) and ``claim --resume <id>`` publishes through the App transport.
    """
    if task_id is not None:
        if re.fullmatch(r"[0-9]{4}", task_id) is None:
            typer.echo("--task-id must be exactly four ASCII digits", err=True)
            raise typer.Exit(2)
        if resume is not None:
            typer.echo("--task-id cannot be combined with --resume", err=True)
            raise typer.Exit(2)
    agent_id, agent_runtime = _require_agent_identity()
    agent_model = _require_agent_model(agent_runtime)  # fail before any local mutation

    remote = _resolve_coordination_remote(repo, coordination_remote)
    transport = _claim_transport(repo, remote)
    if resume is not None:
        if transport is None:
            typer.echo("--resume applies only to the App-backed claim path", err=True)
            raise typer.Exit(2)
        _verified_resume(repo, remote, transport, "claim", resume, agent_id, agent_runtime, agent_model)
        return
    if transport is not None:
        _verified_prepare_claim(repo, remote, transport, agent_id, agent_runtime, agent_model, task_id)
        return

    with _coordination_lock(repo):
        _require_clean_worktree(repo)
        claimed = _authoritative_claims(repo, remote)
        try:
            with _task_directory(repo) as directory:
                record = _find_first_pending(directory, set(claimed), task_id)
                if record is None:
                    typer.echo(
                        f"task {task_id} is not available to claim"
                        if task_id is not None else "no pending tasks",
                        err=True,
                    )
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
                replaced_sha: Optional[str] = None
                if task.get("status") == "abandoned":
                    replaced_sha = _require_abandoned_authority(
                        repo,
                        remote,
                        task,
                        claimed,
                        lambda sha: _task_at_claim(repo, remote, record.task_id, sha),
                    )
                for warning in _scope_overlap_warnings(directory, task):
                    typer.echo(warning, err=True)
                _mutate_task("claim", task, agent_id, agent_runtime, _utcnow_iso())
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
            expected_sha=replaced_sha,
        )
        if not publication.confirmed:
            _report_unconfirmed_publication("claim", task["id"], commit_sha, publication)

        typer.echo(task["id"])


@app.command("integrate")
def integrate_pull(
    repo: Path = typer.Argument(
        ..., exists=True, file_okay=False, dir_okay=True, resolve_path=True,
        help="Path to the git repo the pull request belongs to.",
    ),
    owner: str = typer.Option(..., "--owner", help="Repository owner."),
    repository: str = typer.Option(..., "--repo-name", help="Repository name."),
    pull: int = typer.Option(..., "--pull", min=1, help="Pull request number."),
    reviewer: str = typer.Option(
        ..., "--reviewer",
        help="Runtime whose canonical PASS authorizes this, and which must be executing.",
    ),
    human_approval: str | None = typer.Option(
        None, "--human-approval",
        help="Exact PR comment URL with a principal's SHA-bound approval; with two or more people on the base roster, the URL of a formal review approving the head from a person other than the one who directed the agent. --reviewer names the executing author runtime in this mode.",
    ),
    receipt: Path = typer.Option(
        ..., "--receipt", dir_okay=False, resolve_path=True,
        help="Where to write the outcome receipt. An existing file stops the run.",
    ),
) -> None:
    """Integrate a reviewed pull request under the Coordinator App identity.

    Authority is the canonical PASS for the work object, not this command's
    arguments: the reviewed head and base come from the verdict, and the
    authenticated gate must allow before anything is minted. The pull request
    is mutated at most once, with its reviewed head pinned.
    """
    from agentic_task.pull_integration import IntegrationRefused, integrate

    try:
        result = integrate(
            owner=owner, repository=repository, pull=pull,
            reviewer_runtime=reviewer, receipt_path=receipt,
            human_approval_ref=human_approval,
        )
    except IntegrationRefused as refusal:
        typer.echo(f"refused: {refusal}", err=True)
        raise typer.Exit(code=2) from None
    except Exception as error:  # noqa: BLE001 - the receipt carries the detail
        typer.echo(f"integration did not confirm: {type(error).__name__}", err=True)
        raise typer.Exit(code=1) from None
    typer.echo(json.dumps(
        {"integrated": result["result"]["sha"], "receipt": str(receipt)}, sort_keys=True
    ))


@app.command("queue")
def queue_command(
    repo: Path = typer.Argument(
        ..., exists=True, file_okay=False, dir_okay=True, resolve_path=True,
        help="Path to a checkout of the repository, used for ref and path reads.",
    ),
    owner: str = typer.Option(..., "--owner", help="Repository owner."),
    repository: str = typer.Option(..., "--repo-name", help="Repository name."),
    as_json: bool = typer.Option(
        False, "--json", help="Emit the rows as JSON instead of a table."
    ),
) -> None:
    """Report what blocks each open pull request, and whose move is next.

    Read-only. Nothing is written, no ref is updated, and no verdict is
    issued: this reports readings and names the earliest obstacle for each
    pull request so the next step does not have to be re-derived by hand.
    """
    from agentic_task.queue_state import QueueReadError, read_queue

    try:
        rows = read_queue(owner, repository, repo_root=str(repo))
    except QueueReadError as error:
        typer.echo(f"queue unreadable: {error}", err=True)
        raise typer.Exit(code=2) from None

    if as_json:
        typer.echo(json.dumps(rows, indent=2, sort_keys=True))
        return
    for row in rows:
        verdict = row["verdict"]
        if verdict is None:
            summary = "no verdict"
        else:
            carrier = {True: "ok", False: "BAD", None: "?"}[verdict["verified"]]
            summary = (
                f"{verdict['decision']} by {verdict['reviewer_runtime']}"
                f" carrier={carrier}"
                f" head={'ok' if verdict['head_current'] else 'stale'}"
                f" base={'ok' if verdict['base_current'] else 'stale'}"
            )
        carry = " carry-forward-candidate" if row["carry_forward_candidate"] else ""
        typer.echo(
            f"#{row['number']:<4} {row['base_ref'][:34]:<34} {summary:<44}"
            f" {row['blocker'] or 'ready'}{carry}"
        )
        typer.echo(f"      next: {row['next_action']} [{row['next_owner'] or 'unassigned'}]")


@app.command("dispatch")
def dispatch_command(
    repo: Path = typer.Argument(
        ..., exists=True, file_okay=False, dir_okay=True, resolve_path=True,
        help="Path to a checkout of the repository, used for ref, policy and worktree operations.",
    ),
    owner: str = typer.Option(..., "--owner", help="Repository owner."),
    repository: str = typer.Option(..., "--repo-name", help="Repository name."),
    repository_id: Optional[int] = typer.Option(
        None, "--repo-id", help="Numeric repository id for App posts; required unless --dry-run.",
    ),
    runtime: Optional[str] = typer.Option(
        None, "--runtime", help="Only requests addressed to this runtime (claude or codex).",
    ),
    base: str = typer.Option("main", "--base", help="Base (protected) branch."),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Show the command, worktree and journal for each request; start nothing.",
    ),
    review_only: bool = typer.Option(
        False, "--review-only",
        help=(
            "Also review pull requests whose base reports a live protected: false, in a repository "
            "whose base commit's AGENTS.md declares cooperation tier 1 or 2. The verdict is "
            "evidence for a person landing the change; integrate still refuses."
        ),
    ),
    as_json: bool = typer.Option(False, "--json", help="Emit the rows as JSON instead of lines."),
) -> None:
    """Run headless reviews for every current head awaiting the other runtime (task 0117).

    One pass. A request is a pull request whose only blocker is a missing
    verdict and whose reviewer runtime the repository's declaration on the
    protected base allows to review headless. Findings and the verdict are
    posted through the Coordinator App; nothing is claimed, edited, pushed
    or integrated. Every open pull request that is not a request is listed
    with the reason, in text and in JSON. With --review-only, a pull request
    on an unprotected tier 1 or 2 base is reviewed too (docs/headless-review.md).
    """
    from agentic_task import review_dispatch as rd
    from agentic_task.queue_state import QueueReadError, read_queue

    if runtime is not None and runtime not in rd.RUNTIMES:
        typer.echo(f"unknown runtime {runtime!r}; expected one of {', '.join(rd.RUNTIMES)}", err=True)
        raise typer.Exit(code=2)
    try:
        rows = read_queue(owner, repository, repo_root=str(repo))
    except QueueReadError as error:
        typer.echo(f"queue unreadable: {error}", err=True)
        raise typer.Exit(code=2) from None
    poster = None
    installation = 0
    if not dry_run:
        if repository_id is None:
            typer.echo("--repo-id is required to post; use --dry-run to only report", err=True)
            raise typer.Exit(code=2)
        value = os.environ.get("AGENTIC_GITHUB_INSTALLATION_ID", "")
        if not value.isdecimal():
            typer.echo(
                json.dumps({"error": "missing coordination credential environment",
                            "missing": ["AGENTIC_GITHUB_INSTALLATION_ID"]}),
                err=True,
            )
            raise typer.Exit(code=2)
        installation = int(value)
        poster = rd.app_poster(owner, repository, repository_id, base)
    context = rd.DispatchContext(
        repo_root=repo, owner=owner, repository=repository, poster=poster, installation_id=installation,
    )
    try:
        results = rd.dispatch(
            context, rows=rows, runtime=runtime, dry_run=dry_run, review_only=review_only,
        )
    except rd.DispatchError as error:
        typer.echo(f"dispatch refused: {error}", err=True)
        raise typer.Exit(code=2) from None
    # Every open pull request that is not a request, and why: the answer used
    # to need the source (issue #2). Requests carry their own state above.
    reported = {row["number"] for row in results}
    explained = []
    for row in rows:
        if row.get("number") in reported:
            continue
        reason = rd.why_not_a_request(row, runtime=runtime)
        if reason is None:
            continue
        explained.append({
            "number": row["number"], "head_ref": row.get("head_ref"), "head_sha": row.get("head_sha"),
            "runtime": row.get("reviewer_runtime"), "lenses": [], "state": "not-a-request",
            "reason": reason,
        })
    if as_json:
        typer.echo(json.dumps([*results, *explained], indent=2, sort_keys=True))
        return
    if not results:
        typer.echo("no request is waiting for a headless review")
    for row in results:
        marker = " unprotected-base" if row.get("unprotected_base") else ""
        typer.echo(
            f"#{row['number']:<4} {row['runtime']}/{','.join(row['lenses'])} head={row['head_sha'][:12]}"
            f"{marker} {row['state']}: {row['reason'] or ''}"
        )
        # A pending dry-run row carries what would run (docs/headless-review.md).
        if "commands" in row:
            typer.echo(f"      journal  {row['journal']}")
            typer.echo(f"      worktree {row['worktree']}")
            for lens, command in row["commands"].items():
                typer.echo(f"      {lens}: {shlex.join(command)}")
    if explained and results:
        typer.echo("not a request:")
    for row in explained:
        ref = f" {row['head_ref']}" if row.get("head_ref") else ""
        typer.echo(f"      #{row['number']}{ref}: {row['reason']}")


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
    runtime_home: Optional[Path] = typer.Option(
        None,
        "--runtime-home",
        exists=True,
        file_okay=False,
        resolve_path=True,
        help="Also inspect installed personal runtime files and the PATH CLI without executing them.",
    ),
    runtime_cli: Optional[Path] = typer.Option(
        None,
        "--runtime-cli",
        exists=True,
        dir_okay=False,
        help="Explicit CLI to inspect, avoiding PATH changes by uv; requires --runtime-home.",
    ),
    stale_days: Optional[int] = typer.Option(
        None,
        "--stale-days",
        min=1,
        help=(
            "Report claims with no progress for more than this many days as stale "
            f"(default {_STALE_CLAIM_DAYS_DEFAULT}, or ${_STALE_CLAIM_DAYS_ENV})."
        ),
    ),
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

    Claimed tasks whose last progress is older than the stale threshold are
    reported as ``stale-claim`` warnings naming claimant and age (task 0085).
    The report is offline and read-only: it uses the task records and local
    claim refs, never the remote, and changes nothing.
    """
    if runtime_cli is not None and runtime_home is None:
        raise typer.BadParameter("requires --runtime-home", param_hint="--runtime-cli")
    threshold = _stale_claim_threshold(stale_days)
    findings = run_doctor(repo)
    findings.extend(_stale_claim_findings(repo, threshold, _doctor_now()))
    if runtime_home is not None:
        from agentic_task.runtime_doctor import inspect_runtime

        if runtime_cli is None:
            findings.extend(inspect_runtime(runtime_home))
        else:
            findings.extend(inspect_runtime(runtime_home, runtime_cli=runtime_cli))
    if json_output:
        typer.echo(findings_as_json(findings))
    else:
        typer.echo(render_inventory(load_inventory(repo)))
        typer.echo(_claim_authority_binding_line())
        typer.echo(
            f"stale claims: threshold {threshold} days; records read from local claim refs "
            "(remote-tracking refs as of the last fetch), else from the working tree; "
            "the live remote was not queried"
        )
        for finding in findings:
            typer.echo(f"{finding.severity.upper():7} {finding.code}: {finding.message}")
        errors = sum(1 for f in findings if f.severity == "error")
        warnings = sum(1 for f in findings if f.severity == "warning")
        typer.echo(f"doctor: {errors} error(s), {warnings} warning(s)")
    if any(finding.severity == "error" for finding in findings):
        raise typer.Exit(1)
    if runtime_home is not None:
        # Static matches cannot establish native enforcement or release trust.
        # Keep the existing repository-only exit contract; an opt-in runtime
        # inspection returns 3 for incomplete evidence. Exit 2 is reserved
        # for argument/usage errors where the inspection did not run.
        raise typer.Exit(3)


def _doctor_now() -> datetime:
    return datetime.now(timezone.utc)


def _stale_claim_threshold(option: Optional[int]) -> int:
    """--stale-days, else $AGENTIC_STALE_CLAIM_DAYS, else 14; whole days >= 1."""
    if option is not None:
        return option
    raw = os.environ.get(_STALE_CLAIM_DAYS_ENV, "").strip()
    if not raw:
        return _STALE_CLAIM_DAYS_DEFAULT
    if re.fullmatch(r"[0-9]{1,5}", raw) is None or int(raw) < 1:
        raise typer.BadParameter(
            "must be a whole number of days, at least 1", param_hint=_STALE_CLAIM_DAYS_ENV
        )
    return int(raw)


def _parse_utc(value: object) -> Optional[datetime]:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.astimezone(timezone.utc) if parsed.tzinfo is not None else None


@dataclass(frozen=True)
class _LocalClaimRef:
    ref: str
    sha: str
    committed: datetime


def _local_claim_refs(repo: Path) -> dict[str, _LocalClaimRef]:
    """The newest locally present claim ref per task.

    Local mirrors (refs/agentic-task/claims/<id>) and remote-tracking refs
    (refs/remotes/<remote>/agentic-task/claims/<id>) both count; between
    several for one task the newest commit wins. Offline by design: only refs
    already present locally are read, and a directory that is not a Git
    checkout simply has none.
    """
    try:
        listed = _git(
            repo,
            "for-each-ref",
            "--format=%(refname) %(objectname) %(committerdate:unix)",
            f"{_LOCAL_CLAIM_PREFIX}/",
            "refs/remotes/",
            check=False,
        )
    except (OSError, VerifiedContextError):
        return {}
    if listed.returncode != 0:
        return {}
    refs: dict[str, _LocalClaimRef] = {}
    for line in listed.stdout.splitlines():
        fields = line.split(" ")
        if len(fields) != 3 or not fields[2].isdigit():
            continue
        ref, sha, stamp = fields
        match = re.fullmatch(
            r"(?:refs/agentic-task/claims|refs/remotes/[^/]+/agentic-task/claims)/([0-9]{4})", ref
        )
        if match is None or re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", sha) is None:
            continue
        claim = _LocalClaimRef(ref, sha, datetime.fromtimestamp(int(stamp), timezone.utc))
        task_id = match.group(1)
        if task_id not in refs or claim.committed > refs[task_id].committed:
            refs[task_id] = claim
    return refs


def _claim_record_at(repo: Path, sha: str, task_id: str) -> Optional[dict[str, Any]]:
    """The validated task record a claim commit carries, or None. Read-only, no fetch."""
    shown = _git(repo, "show", f"{sha}:.agents/tasks/{task_id}.json", check=False)
    if shown.returncode != 0:
        return None
    try:
        task = json.loads(shown.stdout)
        validate_task(task)
    except (json.JSONDecodeError, ValidationError):
        return None
    if not isinstance(task, dict) or task.get("id") != task_id:
        return None
    return task


def _stale_claim_findings(repo: Path, threshold_days: int, now: datetime) -> list[Finding]:
    """Warn about live claims with no progress for longer than the threshold.

    The record that decides is the one on the task's claim ref when a local
    or remote-tracking claim ref exists: the checked-out branch may say
    something else (blocked, or no record at all) while the claim stands.
    Only tasks with no claim ref available fall back to the working-tree
    record, and every finding names its source. Progress is the newest of
    claimed_at, updated_at and the claim ref's commit time. Nothing is
    mutated, nothing is fetched, and nothing is expired: the claimant
    releases a claim with ``agentic-task abandon``.
    """
    findings: list[Finding] = []
    refs = _local_claim_refs(repo)
    candidates: list[tuple[str, Mapping[str, Any], str, Optional[datetime]]] = []
    for task_id, claim in refs.items():
        record = _claim_record_at(repo, claim.sha, task_id)
        if record is None:
            findings.append(
                Finding(
                    "warning",
                    "stale-claims-unread",
                    f"claim ref {claim.ref} does not carry a valid record for task {task_id}",
                )
            )
            continue
        candidates.append((task_id, record, f"claim ref {claim.ref}", claim.committed))
    if (repo / ".agents" / "tasks").is_dir():
        try:
            with _task_directory(repo) as directory:
                records = _task_records(directory)
        except TaskPathError as exc:
            findings.append(
                Finding("warning", "stale-claims-unread", f"task records were not read: {exc}")
            )
            records = []
        for local in records:
            if local.task_id not in refs:
                candidates.append(
                    (local.task_id, local.value, "the working tree (no claim ref available)", None)
                )
    for task_id, task, source, ref_time in sorted(candidates, key=lambda item: item[0]):
        if task.get("status") not in {"claimed", "in_progress"}:
            continue
        claimed_at = _parse_utc(task.get("claimed_at"))
        if claimed_at is None:
            continue
        progress, label = claimed_at, "claimed_at"
        for candidate, candidate_label in (
            (_parse_utc(task.get("updated_at")), "updated_at"),
            (ref_time, "the claim ref commit"),
        ):
            if candidate is not None and candidate > progress:
                progress, label = candidate, candidate_label
        age = now - progress
        if age <= timedelta(days=threshold_days):
            continue
        findings.append(
            Finding(
                "warning",
                "stale-claim",
                f"task {task_id} claimed by {task.get('claimed_by')} "
                f"({task.get('runtime')}) has shown no progress for {age.days} days "
                f"(last progress {progress.strftime('%Y-%m-%dT%H:%M:%SZ')} from {label}; "
                f"record from {source}; threshold {threshold_days} days). "
                "Only the claimant can release it, with agentic-task abandon.",
            )
        )
    return findings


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
        help="Filter to tasks with this status (pending|claimed|in_progress|completed|abandoned).",
    ),
    coordination_remote: Optional[str] = typer.Option(
        None,
        "--remote",
        help="Also show the authoritative claim ref of each task on this canonical remote.",
    ),
) -> None:
    """List tasks in <repo>/.agents/tasks/ as a plain table."""
    authority: Optional[dict[str, str]] = None
    if coordination_remote is not None:
        remote = _resolve_coordination_remote(repo, coordination_remote)
        transport = _claim_transport(repo, remote)
        authority = (
            _transport_claims(transport) if transport is not None else _authoritative_claims(repo, remote)
        )
    rows: list[tuple[str, ...]] = []
    try:
        with _task_directory(repo) as directory:
            for record in _task_records(directory):
                t = record.value
                if status is not None and t.get("status") != status:
                    continue
                row = (
                    str(t.get("id", "?")),
                    str(t.get("status", "?")),
                    str(t.get("claimed_by") or "-"),
                    str(t.get("runtime") or "-"),
                    str(t.get("subject", "")),
                )
                if authority is not None:
                    row += (authority.get(str(t.get("id", "")), "-")[:12],)
                rows.append(row)
    except TaskPathError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from None

    if not rows:
        return

    headers: tuple[str, ...] = ("id", "status", "claimed_by", "runtime", "subject")
    if authority is not None:
        headers += ("authority",)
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
    resume: bool = typer.Option(
        False,
        "--resume",
        help="Publish (or recover) the prepared completion through the App transport.",
    ),
) -> None:
    """Complete an authoritatively claimed task owned by this agent.

    Under the verified launcher with the claim-authority binding the operation
    is two-phase, like ``claim``: ``complete <id>`` prepares and
    ``complete <id> --resume`` publishes through the App transport.
    """
    agent_id, agent_runtime = _require_agent_identity()
    agent_model = _require_agent_model(agent_runtime)  # fail before any local mutation
    if re.fullmatch(r"[0-9]{4}", task_id) is None:
        typer.echo("task id must be exactly four digits", err=True)
        raise typer.Exit(2)
    remote = _resolve_coordination_remote(repo, coordination_remote)
    transport = _claim_transport(repo, remote)
    if resume:
        if transport is None:
            typer.echo("--resume applies only to the App-backed claim path", err=True)
            raise typer.Exit(2)
        _verified_resume(
            repo, remote, transport, "complete", task_id, agent_id, agent_runtime, agent_model
        )
        return
    if transport is not None:
        _verified_prepare_complete(
            repo, remote, transport, task_id, agent_id, agent_runtime, agent_model
        )
        return

    _release_claim(repo, remote, task_id, "complete", agent_id, agent_runtime)


@app.command()
def abandon(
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
    reason: Optional[str] = typer.Option(
        None,
        "--reason",
        help="Why the claim is given up (one line); recorded as abandon_reason.",
    ),
    resume: bool = typer.Option(
        False,
        "--resume",
        help="Publish (or recover) the prepared abandonment through the App transport.",
    ),
) -> None:
    """Abandon an authoritatively claimed task owned by this agent.

    The claim ends without completion: status=abandoned, abandoned_at=now and
    abandon_reason are committed and published by the same compare-and-swap
    from the current claim as ``complete``. Under the verified launcher the
    operation is two-phase: ``abandon <id> --reason ...`` prepares and
    ``abandon <id> --resume`` publishes through the App transport. An
    abandoned task can be claimed again with ``claim --task-id``.
    """
    agent_id, agent_runtime = _require_agent_identity()
    agent_model = _require_agent_model(agent_runtime)  # fail before any local mutation
    if re.fullmatch(r"[0-9]{4}", task_id) is None:
        typer.echo("task id must be exactly four digits", err=True)
        raise typer.Exit(2)
    if resume:
        if reason is not None:
            typer.echo(
                "--reason is recorded when the abandonment is prepared; --resume publishes it unchanged",
                err=True,
            )
            raise typer.Exit(2)
    else:
        reason = _require_abandon_reason(reason)
    remote = _resolve_coordination_remote(repo, coordination_remote)
    transport = _claim_transport(repo, remote)
    if resume:
        if transport is None:
            typer.echo("--resume applies only to the App-backed claim path", err=True)
            raise typer.Exit(2)
        _verified_resume(
            repo, remote, transport, "abandon", task_id, agent_id, agent_runtime, agent_model
        )
        return
    if transport is not None:
        _verified_prepare_complete(
            repo,
            remote,
            transport,
            task_id,
            agent_id,
            agent_runtime,
            agent_model,
            operation="abandon",
            reason=reason,
        )
        return
    _release_claim(repo, remote, task_id, "abandon", agent_id, agent_runtime, reason)


def _require_abandon_reason(reason: Optional[str]) -> str:
    """One non-empty line of at most MAX_ABANDON_REASON_CHARS characters."""
    text = (reason or "").strip()
    if not text:
        typer.echo("abandon requires a non-empty --reason", err=True)
        raise typer.Exit(2)
    if any(ord(char) < 32 or ord(char) == 127 for char in text):
        typer.echo("--reason must be a single line without control characters", err=True)
        raise typer.Exit(2)
    if len(text) > MAX_ABANDON_REASON_CHARS:
        typer.echo(f"--reason must be at most {MAX_ABANDON_REASON_CHARS} characters", err=True)
        raise typer.Exit(2)
    return text


def _release_claim(
    repo: Path,
    remote: Optional[str],
    task_id: str,
    operation: str,
    agent_id: str,
    agent_runtime: str,
    reason: Optional[str] = None,
) -> None:
    """Complete or abandon a claim on the Git path: commit, then CAS from the claim.

    Ownership is checked against the authoritative record and the local one,
    and the local claim identity must equal the authoritative claim. The ref
    is published with an exact lease on the claim SHA that was read, so a ref
    that moved in between is never overwritten.
    """
    noun = _OPERATION_NOUN[operation]
    with _coordination_lock(repo):
        _require_clean_worktree(repo)
        authority_sha = _authoritative_claim_sha(repo, remote, task_id)
        authoritative = _task_at_claim(repo, remote, task_id, authority_sha)
        _require_task_authority(repo, remote, authoritative)
        _require_completion_owner(authoritative, agent_id, agent_runtime, operation)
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
                f"authoritative claim is not an ancestor of this worktree; refuse {noun}",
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
                _require_completion_owner(task, agent_id, agent_runtime, operation)
                _require_same_claim_identity(task, authoritative)
                _mutate_task(operation, task, agent_id, agent_runtime, _utcnow_iso(), reason)
                expected = _write_task(directory, record, task)
                message, verification = _operation_message(operation, task_id, agent_id)
                _commit_task(
                    repo,
                    directory,
                    record.name,
                    expected,
                    message,
                    agent_runtime,
                    verification,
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
            _report_unconfirmed_publication(noun, task_id, commit_sha, publication)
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


def _require_completion_owner(
    task: dict[str, object], agent_id: str, agent_runtime: str, operation: str = "complete"
) -> None:
    """Only the claimant, under the claiming runtime, ends a live claim."""
    if task.get("status") not in {"claimed", "in_progress"}:
        state = "completable" if operation == "complete" else "claimed"
        typer.echo(f"task is not in a {state} state", err=True)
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
        "claim_history",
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


# --- App-backed claim path (verified launcher) --------------------------------
#
# docs/specs/app-backed-claim-authority.md §6. Inside the verified launcher the
# child cannot push, so a claim or completion is two-phase: *prepare* (reserve
# → commit object → pin → advance branch → mark) with a durable record under the
# Git common directory, then *publish* (`--resume`) through the App transport's
# compare-and-swap. Every boundary is recoverable from the record, never from
# HEAD or from a later winner. `_boundary` is the failure-injection seam the
# tests drive; it is inert unless a test names a boundary.

_CLAIM_AUTHORITY_ENVIRONMENT = (
    "AGENTIC_CLAIM_AUTHORITY_TOKEN",
    "AGENTIC_CLAIM_AUTHORITY_REPOSITORY_ID",
    "AGENTIC_CLAIM_AUTHORITY_REPOSITORY_NODE_ID",
    "AGENTIC_CLAIM_AUTHORITY_EXPIRES_AT",
    "AGENTIC_CLAIM_AUTHORITY_APP_ID",
)
_PREPARED_PIN_PREFIX = "refs/agentic-task/prepared"
_EXIT_PREPARED = 3
_FAULT_INJECTION: set[str] = set()


class _InjectedFault(RuntimeError):
    """Raised at a named boundary when a test has armed it."""


def _boundary(name: str) -> None:
    if name in _FAULT_INJECTION:
        raise _InjectedFault(name)


def _claim_authority_binding_line() -> str:
    if all(os.environ.get(key) for key in _CLAIM_AUTHORITY_ENVIRONMENT):
        return "claim-authority binding: present (token minted by the verified launcher)"
    if os.environ.get("AGENTIC_CLAIM_AUTHORITY_BINDING") == "verified-offline":
        return "claim-authority binding: present (verified offline by the launcher; nothing minted)"
    return "claim-authority binding: absent"


def _claim_transport(repo: Path, remote: Optional[str]) -> Optional[Any]:
    """The child's fixed-token transport, or None outside the App-backed path.

    Verified mode with a remote and no binding fails closed: the credential-free
    child cannot reach a private HTTPS remote through Git, and pretending it can
    would only produce a local-only claim that arbitrates nothing.
    """
    if remote is None or os.environ.get("AGENTIC_VERIFIED_MODE") != "1":
        return None
    values = {key: os.environ.get(key) for key in _CLAIM_AUTHORITY_ENVIRONMENT}
    if any(not value for value in values.values()):
        typer.echo(
            "verified claim requires the claim-authority binding; run through the verified "
            "launcher with the --claim-authority-* arguments",
            err=True,
        )
        raise typer.Exit(1)
    normalized = _coordination_remote_transport(repo, remote)
    match = re.fullmatch(
        r"https://github\.com/(?P<owner>[A-Za-z0-9_.-]+)/(?P<repo>[A-Za-z0-9_.-]+?)(?:\.git)?",
        normalized,
    )
    if match is None:
        typer.echo(
            "App-backed claim authority requires a github.com HTTPS canonical remote", err=True
        )
        raise typer.Exit(1)
    from agentic_task.github_app import FixedTokenClaimTransport

    try:
        return FixedTokenClaimTransport(
            owner=match.group("owner"),
            repository=match.group("repo"),
            repository_id=int(values["AGENTIC_CLAIM_AUTHORITY_REPOSITORY_ID"] or ""),
            repository_node_id=values["AGENTIC_CLAIM_AUTHORITY_REPOSITORY_NODE_ID"] or "",
            token=values["AGENTIC_CLAIM_AUTHORITY_TOKEN"] or "",
            expires_at=values["AGENTIC_CLAIM_AUTHORITY_EXPIRES_AT"] or "",
        )
    except (GitHubError, ValueError):
        typer.echo("claim-authority binding is invalid or expired", err=True)
        raise typer.Exit(1) from None


def _transport_claims(transport: Any) -> dict[str, str]:
    try:
        return dict(transport.list_claim_refs())
    except GitHubError as exc:
        typer.echo(
            "could not read the authority refs through the App transport; no mutation "
            f"performed: {exc.code}",
            err=True,
        )
        raise typer.Exit(1) from None


def _transport_task(transport: Any, task_id: str, sha: str) -> dict[str, object]:
    try:
        task = dict(transport.read_task(task_id, sha))
    except GitHubError as exc:
        typer.echo(f"could not read the authoritative task record: {exc.code}", err=True)
        raise typer.Exit(1) from None
    if task.get("id") != task_id:
        typer.echo("authoritative task identity is invalid", err=True)
        raise typer.Exit(1)
    return task


def _common_dir(repo: Path) -> Path:
    return Path(_git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir").stdout.strip())


def _repository_identity(repo: Path, remote: str) -> dict[str, str]:
    marker = repo.stat()
    return {
        "dev_ino": f"{marker.st_dev}:{marker.st_ino}",
        "authority": _coordination_remote_identity(repo, remote),
    }


def _actor(agent_id: str, agent_runtime: str, agent_model: str) -> dict[str, str]:
    return {"agent_id": agent_id, "runtime": agent_runtime, "model": agent_model}


def _mutate_task(
    operation: str,
    task: dict[str, Any],
    agent_id: str,
    agent_runtime: str,
    now: str,
    reason: Optional[str] = None,
) -> None:
    """Apply one operation to a task record and validate the result.

    Shared by the Git path and the App-backed path, including recovery from a
    reservation, so every route writes the same record for the same inputs.
    """
    if operation == "claim":
        if task.get("status") == "abandoned":
            _archive_abandoned_claim(task)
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
    elif operation == "complete":
        task["status"] = "completed"
        task["completed_at"] = now
        task["updated_at"] = now
    elif operation == "abandon":
        if reason is None:
            raise ValueError("an abandonment needs its reason")
        task["status"] = "abandoned"
        task["abandoned_at"] = now
        task["abandon_reason"] = reason
        task["updated_at"] = now
    else:
        raise ValueError(f"unknown task operation: {operation}")
    validate_task(task)


def _archive_abandoned_claim(task: dict[str, Any]) -> None:
    """Move the abandoned claim into the append-only claim history.

    The abandonment fields describe the claim being replaced, so they leave
    the top level with it. Earlier history entries are kept as they are.
    """
    abandoned_at = task.pop("abandoned_at", None)
    reason = task.pop("abandon_reason", None)
    if task.get("claimed_by") is None:
        return  # an abandoned task that was never claimed has no claim to keep
    history = list(task.get("claim_history", []))
    history.append(
        {
            "claimed_by": task["claimed_by"],
            "runtime": task["runtime"],
            "claimed_at": task["claimed_at"],
            "abandoned_at": abandoned_at,
            "abandon_reason": reason,
        }
    )
    task["claim_history"] = history


_OPERATION_STATUS = {"claim": "claimed", "complete": "completed", "abandon": "abandoned"}
_OPERATION_NOUN = {"claim": "claim", "complete": "completion", "abandon": "abandonment"}


def _operation_message(operation: str, task_id: str, agent_id: str) -> tuple[str, str]:
    if operation == "claim":
        return (
            f"task {task_id}: claimed by {agent_id}",
            "agentic-task claim — task schema validated",
        )
    if operation == "abandon":
        return (f"task {task_id}: abandoned", "agentic-task abandon — task schema validated")
    return (f"task {task_id}: completed", "agentic-task complete — task schema validated")


def _pin_prepared_commit(repo: Path, task_id: str, sha: str) -> None:
    """Create-only pin so garbage collection cannot drop the prepared object."""
    try:
        _git_plumbing(repo, "update-ref", f"{_PREPARED_PIN_PREFIX}/{task_id}", sha, "")
    except subprocess.CalledProcessError:
        raise TaskPathError(
            f"a prepared pin already exists for task {task_id}; resume adopts it, it is never replaced"
        ) from None


def _pinned_prepared_commit(repo: Path, task_id: str) -> Optional[str]:
    result = _git(
        repo, "rev-parse", "--verify", "--quiet", f"{_PREPARED_PIN_PREFIX}/{task_id}", check=False
    )
    if result.returncode != 0:
        return None
    sha = result.stdout.strip()
    return sha if re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", sha) else None


def _unpin_prepared_commit(repo: Path, task_id: str, sha: str) -> None:
    _git(repo, "update-ref", "-d", f"{_PREPARED_PIN_PREFIX}/{task_id}", sha, check=False)


def _prepared_commit_contents(repo: Path, sha: str, task_id: str) -> tuple[str, str, dict[str, Any]]:
    """(rendered record, blob, parsed task) at ``sha``; refuses anything but a valid record."""
    relative = f".agents/tasks/{task_id}.json"
    shown = _git(repo, "show", f"{sha}:{relative}", check=False)
    if shown.returncode != 0:
        raise TaskPathError(f"prepared commit {sha[:12]} does not carry task {task_id}")
    blob = _git(repo, "rev-parse", f"{sha}:{relative}").stdout.strip()
    try:
        task = json.loads(shown.stdout)
        validate_task(task)
    except (json.JSONDecodeError, ValidationError):
        raise TaskPathError(f"prepared commit {sha[:12]} carries an invalid task record") from None
    if not isinstance(task, dict) or task.get("id") != task_id:
        raise TaskPathError(f"prepared commit {sha[:12]} carries another task")
    return shown.stdout, blob, task


def _require_record_matches(record: Mapping[str, Any], task: Mapping[str, Any]) -> None:
    actor = record["actor"]
    if (
        task.get("status") != _OPERATION_STATUS[record["operation"]]
        or task.get("claimed_by") != actor["agent_id"]
        or task.get("runtime") != actor["runtime"]
        or task.get("abandon_reason") != record.get("abandon_reason")
    ):
        raise TaskPathError("prepared commit does not carry the reserved operation")


def _require_clean_except(repo: Path, relative: str) -> None:
    """At resume the prepared task path may differ from HEAD; nothing else may."""
    result = _git(repo, "status", "--porcelain=v1", "--untracked-files=all", check=False)
    if result.returncode != 0:
        typer.echo("could not inspect working tree state", err=True)
        raise typer.Exit(1)
    for line in result.stdout.splitlines():
        if line[3:] != relative:
            typer.echo(
                "working tree has changes beyond the prepared task record; use a clean worktree",
                err=True,
            )
            raise typer.Exit(1)


def _report_prepared(record: Mapping[str, Any]) -> NoReturn:
    task_id = record["task_id"]
    resume = (
        f"agentic-task claim <repo> --remote <name> --resume {task_id}"
        if record["operation"] == "claim"
        else f"agentic-task {record['operation']} <repo> {task_id} --remote <name> --resume"
    )
    typer.echo(
        f"{record['operation']} prepared on branch {record['branch']} at {record['new_sha']}; "
        f"push the branch, then run {resume}",
        err=True,
    )
    typer.echo(task_id)
    raise typer.Exit(_EXIT_PREPARED)


def _prepare_from_reservation(
    repo: Path,
    directory: TaskDirectory,
    store: PreparedStore,
    reservation: dict[str, Any],
    record: TaskRecord,
    task: dict[str, Any],
    agent_runtime: str,
) -> dict[str, Any]:
    """Steps 3–5 of §6: write, commit object, pin, mark committed, advance, mark prepared."""
    message, verification = _operation_message(
        reservation["operation"], reservation["task_id"], reservation["actor"]["agent_id"]
    )
    expected = _write_task(directory, record, task)
    _boundary("after-write")
    commit_sha, blob, relative = _create_task_commit(
        repo,
        directory,
        record.name,
        expected,
        message,
        agent_runtime,
        verification,
        expected_head=reservation["base_head"],
        expected_branch=reservation["branch"],
    )
    _boundary("after-commit-tree")
    _pin_prepared_commit(repo, reservation["task_id"], commit_sha)
    _boundary("after-pin")
    committed = store.rewrite({**reservation, "phase": "committed", "new_sha": commit_sha})
    _boundary("after-committed")
    return _advance_prepared(repo, directory, store, committed, expected, blob)


def _advance_prepared(
    repo: Path,
    directory: TaskDirectory,
    store: PreparedStore,
    committed: dict[str, Any],
    expected: str,
    blob: str,
) -> dict[str, Any]:
    task_name = f"{committed['task_id']}.json"
    _advance_branch(
        repo,
        directory,
        task_name,
        expected,
        committed["branch"],
        committed["base_head"],
        committed["new_sha"],
        blob,
        Path(".agents/tasks") / task_name,
    )
    _boundary("after-advance")
    return store.rewrite({**committed, "phase": "prepared"})


def _new_reservation(
    *,
    operation: str,
    task_id: str,
    repo: Path,
    remote: str,
    expected_authority_sha: Optional[str],
    agent_id: str,
    agent_runtime: str,
    agent_model: str,
    abandon_reason: Optional[str] = None,
) -> dict[str, Any]:
    reservation: dict[str, Any] = {
        "schema_version": "1",
        "phase": "reserved",
        "operation_id": new_operation_id(),
        "operation": operation,
        "task_id": task_id,
        "repository_identity": _repository_identity(repo, remote),
        "expected_authority_sha": expected_authority_sha,
        "branch": _head_branch(repo),
        "base_head": _head_sha(repo),
        "actor": _actor(agent_id, agent_runtime, agent_model),
        "prepared_at": _utcnow_iso(),
    }
    if operation == "abandon":
        reservation["abandon_reason"] = abandon_reason
    return reservation


def _verified_prepare_claim(
    repo: Path,
    remote: str,
    transport: Any,
    agent_id: str,
    agent_runtime: str,
    agent_model: str,
    task_id: Optional[str] = None,
) -> NoReturn:
    with _coordination_lock(repo):
        _require_clean_worktree(repo)
        store = PreparedStore(_common_dir(repo))
        claims = _transport_claims(transport)  # step 1: observe, once
        try:
            with _task_directory(repo) as directory:
                record = _find_first_pending(directory, set(claims), task_id)
                if record is None:
                    typer.echo(
                        f"task {task_id} is not available to claim"
                        if task_id is not None else "no pending tasks",
                        err=True,
                    )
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
                replaced_sha: Optional[str] = None
                if task.get("status") == "abandoned":
                    replaced_sha = _require_abandoned_authority(
                        repo,
                        remote,
                        task,
                        claims,
                        lambda sha: _transport_task(transport, record.task_id, sha),
                    )
                for warning in _scope_overlap_warnings(directory, task):
                    typer.echo(warning, err=True)
                reservation = _new_reservation(
                    operation="claim",
                    task_id=record.task_id,
                    repo=repo,
                    remote=remote,
                    expected_authority_sha=replaced_sha,
                    agent_id=agent_id,
                    agent_runtime=agent_runtime,
                    agent_model=agent_model,
                )
                reservation = store.reserve(reservation)  # step 2: exclusive, atomic
                _boundary("after-reserve")
                _mutate_task("claim", task, agent_id, agent_runtime, reservation["prepared_at"])
                prepared = _prepare_from_reservation(
                    repo, directory, store, reservation, record, task, agent_runtime
                )
        except PreparedRecordExists as exc:
            typer.echo(str(exc), err=True)
            raise typer.Exit(1) from None
        except (TaskPathError, PreparedStateError) as exc:
            typer.echo(str(exc), err=True)
            raise typer.Exit(1) from None
    _report_prepared(prepared)


def _verified_prepare_complete(
    repo: Path,
    remote: str,
    transport: Any,
    task_id: str,
    agent_id: str,
    agent_runtime: str,
    agent_model: str,
    *,
    operation: str = "complete",
    reason: Optional[str] = None,
) -> NoReturn:
    """Prepare a completion or abandonment of this agent's claim (App path)."""
    with _coordination_lock(repo):
        _require_clean_worktree(repo)
        store = PreparedStore(_common_dir(repo))
        claims = _transport_claims(transport)
        authority_sha = claims.get(task_id)
        if authority_sha is None:
            typer.echo(f"task {task_id} has no authoritative claim", err=True)
            raise typer.Exit(1)
        authoritative = _transport_task(transport, task_id, authority_sha)
        _require_task_authority(repo, remote, authoritative)
        _require_completion_owner(authoritative, agent_id, agent_runtime, operation)
        ancestor = _git(repo, "merge-base", "--is-ancestor", authority_sha, "HEAD", check=False)
        if ancestor.returncode != 0:
            typer.echo(
                "authoritative claim is not an ancestor of this worktree; "
                f"refuse {_OPERATION_NOUN[operation]}",
                err=True,
            )
            raise typer.Exit(1)
        try:
            with _task_directory(repo) as directory:
                record = _read_task_record(directory, f"{task_id}.json", missing_ok=True)
                if record is None:
                    typer.echo(f"task {task_id} not found at {repo / '.agents/tasks' / f'{task_id}.json'}", err=True)
                    raise typer.Exit(1)
                task = dict(record.value)
                try:
                    validate_task(task)
                except ValidationError:
                    typer.echo("local task record is invalid", err=True)
                    raise typer.Exit(1) from None
                _require_task_authority(repo, remote, task)
                _require_completion_owner(task, agent_id, agent_runtime, operation)
                _require_same_claim_identity(task, authoritative)
                reservation = _new_reservation(
                    operation=operation,
                    task_id=task_id,
                    repo=repo,
                    remote=remote,
                    expected_authority_sha=authority_sha,
                    agent_id=agent_id,
                    agent_runtime=agent_runtime,
                    agent_model=agent_model,
                    abandon_reason=reason,
                )
                reservation = store.reserve(reservation)
                _boundary("after-reserve")
                _mutate_task(
                    operation, task, agent_id, agent_runtime, reservation["prepared_at"], reason
                )
                prepared = _prepare_from_reservation(
                    repo, directory, store, reservation, record, task, agent_runtime
                )
        except PreparedRecordExists as exc:
            typer.echo(str(exc), err=True)
            raise typer.Exit(1) from None
        except (TaskPathError, PreparedStateError) as exc:
            typer.echo(str(exc), err=True)
            raise typer.Exit(1) from None
    _report_prepared(prepared)


def _verified_resume(
    repo: Path,
    remote: str,
    transport: Any,
    operation: str,
    task_id: str,
    agent_id: str,
    agent_runtime: str,
    agent_model: str,
) -> None:
    if re.fullmatch(r"[0-9]{4}", task_id) is None:
        typer.echo("task id must be exactly four digits", err=True)
        raise typer.Exit(2)
    identity = _repository_identity(repo, remote)
    actor = _actor(agent_id, agent_runtime, agent_model)
    with _coordination_lock(repo):
        store = PreparedStore(_common_dir(repo))
        try:
            record = store.load(task_id)
        except PreparedStateError as exc:
            typer.echo(str(exc), err=True)
            raise typer.Exit(1) from None
        if record is None:
            _replay_tombstone(store, transport, operation, task_id, identity, actor)
            return
        if record["operation"] != operation:
            typer.echo(
                f"task {task_id} has a prepared {record['operation']}, not a {operation}; "
                f"run `{record['operation']} --resume`",
                err=True,
            )
            raise typer.Exit(1)
        if record["repository_identity"] != identity or record["actor"] != actor:
            typer.echo(
                f"prepared record for task {task_id} belongs to another repository or actor "
                f"({record['actor']['agent_id']}/{record['actor']['runtime']}); not adopted",
                err=True,
            )
            raise typer.Exit(1)
        relative = f".agents/tasks/{task_id}.json"
        _require_clean_except(repo, relative)
        try:
            with _task_directory(repo) as directory:
                if record["phase"] == "reserved":
                    pinned = _pinned_prepared_commit(repo, task_id)
                    if pinned is None:
                        record = _redo_from_reservation(
                            repo, directory, store, record, agent_id, agent_runtime
                        )
                    else:
                        record = _adopt_pinned_commit(repo, directory, store, record, pinned)
                if record["phase"] == "committed":
                    record = _finish_committed(repo, directory, store, record)
                if record["phase"] == "prepared":
                    _publish_prepared(repo, store, transport, record)
                    return
        except (TaskPathError, PreparedStateError) as exc:
            typer.echo(str(exc), err=True)
            raise typer.Exit(1) from None
    typer.echo(f"prepared record for task {task_id} is in an unexpected phase", err=True)
    raise typer.Exit(1)


def _redo_from_reservation(
    repo: Path,
    directory: TaskDirectory,
    store: PreparedStore,
    reservation: dict[str, Any],
    agent_id: str,
    agent_runtime: str,
) -> dict[str, Any]:
    """Recovery row: ``reserved`` with no pin — re-run steps 3–5 from the record."""
    task_id = reservation["task_id"]
    if _head_sha(repo) != reservation["base_head"] or _head_branch(repo) != reservation["branch"]:
        raise TaskPathError(
            f"branch {reservation['branch']} is no longer at the reserved base "
            f"{reservation['base_head'][:12]}; reconcile explicitly (record kept)"
        )
    base_content = _git(repo, "show", f"{reservation['base_head']}:.agents/tasks/{task_id}.json").stdout
    record = _read_task_record(directory, f"{task_id}.json")
    assert record is not None
    if record.content != base_content.encode("utf-8"):
        # Restore the worktree copy from the reserved base before mutating it again.
        _write_task(directory, record, json.loads(base_content))
        record = _read_task_record(directory, f"{task_id}.json")
        assert record is not None
    task = dict(record.value)
    _mutate_task(
        reservation["operation"],
        task,
        agent_id,
        agent_runtime,
        reservation["prepared_at"],
        reservation.get("abandon_reason"),
    )
    return _prepare_from_reservation(repo, directory, store, reservation, record, task, agent_runtime)


def _adopt_pinned_commit(
    repo: Path,
    directory: TaskDirectory,
    store: PreparedStore,
    reservation: dict[str, Any],
    pinned: str,
) -> dict[str, Any]:
    """Recovery row: ``reserved`` with the pin present — adopt, never recreate."""
    task_id = reservation["task_id"]
    parents = _git(repo, "show", "-s", "--format=%P", pinned).stdout.split()
    if parents != [reservation["base_head"]]:
        raise TaskPathError(
            f"pinned commit {pinned[:12]} does not build on the reserved base; pin and record kept"
        )
    touched = _git(
        repo, "diff-tree", "--no-commit-id", "--name-only", "-r", reservation["base_head"], pinned
    ).stdout.split("\n")
    if [path for path in touched if path] != [f".agents/tasks/{task_id}.json"]:
        raise TaskPathError(
            f"pinned commit {pinned[:12]} touches more than the task record; pin and record kept"
        )
    _expected, _blob, task = _prepared_commit_contents(repo, pinned, task_id)
    _require_record_matches(reservation, task)
    author = _git(repo, "show", "-s", "--format=%an%n%ae", pinned).stdout.splitlines()
    if author != list(_RUNTIME_AGENT_IDENTITIES[reservation["actor"]["runtime"]]):
        raise TaskPathError(
            f"pinned commit {pinned[:12]} is not authored by the runtime identity; pin and record kept"
        )
    return store.rewrite({**reservation, "phase": "committed", "new_sha": pinned})


def _finish_committed(
    repo: Path, directory: TaskDirectory, store: PreparedStore, committed: dict[str, Any]
) -> dict[str, Any]:
    """Recovery rows for ``committed``: advance once, or accept an advanced branch."""
    new_sha = committed["new_sha"]
    if _git(repo, "cat-file", "-e", f"{new_sha}^{{commit}}", check=False).returncode != 0:
        raise TaskPathError(f"prepared commit {new_sha[:12]} is missing locally; record kept")
    expected, blob, task = _prepared_commit_contents(repo, new_sha, committed["task_id"])
    _require_record_matches(committed, task)
    tip = _git(repo, "rev-parse", "--verify", committed["branch"]).stdout.strip()
    relative = Path(".agents/tasks") / f"{committed['task_id']}.json"
    if tip == committed["base_head"]:
        return _advance_prepared(repo, directory, store, committed, expected, blob)
    reachable = _git(repo, "merge-base", "--is-ancestor", new_sha, tip, check=False)
    if reachable.returncode != 0:
        raise TaskPathError(
            f"branch {committed['branch']} moved from {committed['base_head'][:12]} to {tip[:12]} "
            f"without the prepared commit {new_sha[:12]}; reconcile explicitly (record and pin kept)"
        )
    if tip == new_sha:
        # The branch advanced but the index update did not run (or did not
        # finish): the record is still `committed`, HEAD and the worktree hold
        # the prepared content and the index holds the old one. Repair exactly
        # this path before calling the recovery complete.
        _sync_task_index(
            repo,
            directory,
            f"{committed['task_id']}.json",
            expected,
            blob,
            relative,
            committed["base_head"],
        )
    else:
        # The owner committed further work on top. Nothing here may touch that;
        # the task path must already be consistent or this is a reconcile case.
        status = _git(repo, "status", "--porcelain=v1", "--", relative.as_posix(), check=False)
        if status.returncode != 0 or status.stdout.strip():
            raise TaskPathError(
                f"branch {committed['branch']} advanced past the prepared commit "
                f"{new_sha[:12]} and {relative.as_posix()} is not consistent with it; "
                "reconcile explicitly (record and pin kept)"
            )
    return store.rewrite({**committed, "phase": "prepared"})


def _publish_prepared(
    repo: Path, store: PreparedStore, transport: Any, record: dict[str, Any]
) -> None:
    """Publish the recorded ``new_sha`` — never a re-derived one — by compare-and-swap."""
    task_id, new_sha, expected = record["task_id"], record["new_sha"], record["expected_authority_sha"]
    if _git(repo, "cat-file", "-e", f"{new_sha}^{{commit}}", check=False).returncode != 0:
        raise TaskPathError(f"prepared commit {new_sha[:12]} is missing locally; record kept")
    tip = _git(repo, "rev-parse", "--verify", record["branch"]).stdout.strip()
    if _git(repo, "merge-base", "--is-ancestor", new_sha, tip, check=False).returncode != 0:
        raise TaskPathError(
            f"prepared commit {new_sha[:12]} is no longer reachable from {record['branch']}; "
            "publication refused (record and pin kept)"
        )
    _expected_content, _blob, task = _prepared_commit_contents(repo, new_sha, task_id)
    _require_record_matches(record, task)
    if expected is not None:
        # Completion, abandonment and re-claim all replace an existing ref: the
        # new commit must build on the one it replaces.
        chain = _git(repo, "merge-base", "--is-ancestor", expected, new_sha, check=False)
        if chain.returncode != 0:
            raise TaskPathError(
                f"{_OPERATION_NOUN[record['operation']]} {new_sha[:12]} does not descend from "
                f"the authority {expected[:12]} it replaces"
            )
    if _finish_published_operation(repo, store, transport, record):
        return
    try:
        commit = transport.read_commit(new_sha)
    except GitHubError as exc:
        if exc.code == "not_found":
            typer.echo(
                f"prepared commit {new_sha[:12]} is not on the coordination remote; push the "
                f"branch {record['branch']} first, then resume",
                err=True,
            )
            raise typer.Exit(1) from None
        typer.echo(f"could not read the prepared commit on the remote: {exc.code}", err=True)
        raise typer.Exit(1) from None
    author = commit.get("author") if isinstance(commit, Mapping) else None
    name, email = _RUNTIME_AGENT_IDENTITIES[record["actor"]["runtime"]]
    if not isinstance(author, Mapping) or author.get("name") != name or author.get("email") != email:
        typer.echo(
            f"prepared commit {new_sha[:12]} on the remote is not authored by the runtime identity",
            err=True,
        )
        raise typer.Exit(1)
    try:
        if expected is None:
            transport.create_claim_ref(task_id, new_sha)
        else:
            transport.compare_and_swap_claim_ref(task_id, expected, new_sha)
    except GitHubTargetMoved as exc:
        typer.echo(
            f"authority ref for task {task_id} is held by {exc.observed_target_sha}; the "
            f"prepared record, pin and commit {new_sha[:12]} are kept for reconciliation",
            err=True,
        )
        raise typer.Exit(1) from None
    except GitHubError as exc:
        typer.echo(f"publication failed: {exc.code}; prepared record kept", err=True)
        raise typer.Exit(1) from None
    _boundary("after-publish")
    _finish_publication_locally(repo, store, record, new_sha, expected)
    typer.echo(task_id)


def _finish_published_operation(
    repo: Path, store: PreparedStore, transport: Any, record: Mapping[str, Any]
) -> bool:
    """Finish locally when this operation's tombstone already exists.

    The publication writes the tombstone before it removes the prepared
    record. An interruption in that window leaves the authority ref already
    correct and both files present; the retry must complete the local cleanup
    and must not mutate the authority a second time.
    """
    task_id, new_sha = record["task_id"], record["new_sha"]
    existing = [
        tombstone
        for tombstone in store.tombstones(task_id)
        if tombstone["operation_id"] == record["operation_id"]
    ]
    if not existing:
        return False
    confirmed = existing[0]["confirmed_authority_sha"]
    try:
        observed = transport.read_claim_ref(task_id)
    except GitHubError as exc:
        typer.echo(f"could not read the authority ref: {exc.code}", err=True)
        raise typer.Exit(1) from None
    if confirmed != new_sha or observed != confirmed:
        typer.echo(
            f"operation {record['operation_id']} is recorded as published at {confirmed} but "
            f"the authority ref is {observed or 'absent'}; reconcile explicitly (record kept)",
            err=True,
        )
        raise typer.Exit(1)
    _finish_publication_locally(repo, store, record, new_sha, record["expected_authority_sha"])
    typer.echo(task_id)
    return True


def _finish_publication_locally(
    repo: Path,
    store: PreparedStore,
    record: Mapping[str, Any],
    new_sha: str,
    expected: Optional[str],
) -> None:
    """Mirror the authority locally, drop the pin, and write the tombstone."""
    mirror = _update_local_claim_ref(repo, record["task_id"], new_sha, expected)
    if not mirror.confirmed:
        typer.echo(f"warning: local authority mirror not updated: {mirror.diagnostic}", err=True)
    _unpin_prepared_commit(repo, record["task_id"], new_sha)
    store.publish(record, new_sha, _utcnow_iso())


def _replay_tombstone(
    store: PreparedStore,
    transport: Any,
    operation: str,
    task_id: str,
    identity: Mapping[str, str],
    actor: Mapping[str, str],
) -> None:
    """No prepared record: a completed replay (exit 0) or never prepared (exit 2)."""
    try:
        tombstones = [t for t in store.tombstones(task_id) if t["repository_identity"] == identity]
    except PreparedStateError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from None
    mine = [t for t in tombstones if t["actor"] == actor]
    matching = [t for t in mine if t["operation"] == operation]
    if not matching:
        others = [t for t in tombstones if t["operation"] == operation and t["actor"] != actor]
        if others:
            other = others[-1]["actor"]
            typer.echo(
                f"task {task_id} {operation} was published by {other['agent_id']}/{other['runtime']}; "
                "nothing to resume for this actor",
                err=True,
            )
            raise typer.Exit(1)
        typer.echo(f"no prepared operation for task {task_id}", err=True)
        raise typer.Exit(2)
    tombstone = matching[-1]
    try:
        observed = transport.read_claim_ref(task_id)
    except GitHubError as exc:
        typer.echo(f"could not read the authority ref: {exc.code}", err=True)
        raise typer.Exit(1) from None
    confirmed = tombstone["confirmed_authority_sha"]
    if observed == confirmed:
        typer.echo(
            f"operation {tombstone['operation_id']} already published at {confirmed}", err=True
        )
        typer.echo(task_id)
        return
    if operation == "claim":
        successors = [
            t
            for t in mine
            if t["operation"] in {"complete", "abandon"} and t["confirmed_authority_sha"] == observed
        ]
        if successors:
            typer.echo(
                f"claim {tombstone['operation_id']} published at {confirmed} and since superseded "
                f"by {_OPERATION_NOUN[successors[-1]['operation']]} {observed}",
                err=True,
            )
            typer.echo(task_id)
            return
    typer.echo(
        f"authority ref is {observed or 'absent'} but the published record says {confirmed}; "
        "reconcile explicitly",
        err=True,
    )
    raise typer.Exit(1)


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
    directory: TaskDirectory, claimed_ids: set[str], task_id: Optional[str] = None
) -> Optional[TaskRecord]:
    """Select the lowest pending id, excluding archive/, or only the explicit id.

    An explicit id never falls back to another task. It may also name an
    abandoned task, which keeps its authority ref: the caller must then
    verify the authoritative abandonment and swap the ref from it.
    """
    for record in _task_records(directory):
        if task_id is not None and record.task_id != task_id:
            continue
        if record.value.get("status") == "pending" and record.task_id not in claimed_ids:
            return record
        if task_id is not None and record.value.get("status") == "abandoned":
            return record
    return None


def _require_abandoned_authority(
    repo: Path,
    remote: Optional[str],
    task: Mapping[str, Any],
    claims: Mapping[str, str],
    read_authoritative: Any,
) -> str:
    """The authority SHA a re-claim swaps from; refuses anything but its abandonment.

    A re-claim never creates the ref: the abandoned claim's ref must exist,
    carry this exact abandoned record, and be an ancestor of HEAD so the new
    claim commit builds on it.
    """
    task_id = str(task["id"])
    authority_sha = claims.get(task_id)
    if authority_sha is None:
        typer.echo(
            f"task {task_id} is abandoned but has no authority ref to swap from; "
            "it is not available to claim",
            err=True,
        )
        raise typer.Exit(1)
    authoritative = read_authoritative(authority_sha)
    _require_task_authority(repo, remote, authoritative)
    if authoritative.get("status") != "abandoned":
        typer.echo(
            f"task {task_id} is not available to claim: its authority ref records "
            f"{authoritative.get('status')}, not an abandonment",
            err=True,
        )
        raise typer.Exit(1)
    _require_same_claim_identity(dict(task), authoritative)
    if any(
        task.get(field) != authoritative.get(field)
        for field in ("status", "abandoned_at", "abandon_reason")
    ):
        typer.echo("local task record differs from its authoritative abandonment", err=True)
        raise typer.Exit(1)
    ancestor = _git(repo, "merge-base", "--is-ancestor", authority_sha, "HEAD", check=False)
    if ancestor.returncode != 0:
        typer.echo(
            "authoritative abandonment is not an ancestor of this worktree; refuse claim",
            err=True,
        )
        raise typer.Exit(1)
    return authority_sha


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


def _head_branch(repo: Path) -> str:
    """The attached branch ref, or a refusal: task commits never land detached."""
    head_ref_result = _git(repo, "symbolic-ref", "--quiet", "HEAD", check=False)
    head_ref = head_ref_result.stdout.strip()
    if head_ref_result.returncode != 0 or re.fullmatch(r"refs/heads/[A-Za-z0-9._/-]+", head_ref) is None:
        raise TaskPathError("task commit requires a canonical attached branch")
    return head_ref


def _commit_task(
    repo: Path,
    directory: TaskDirectory,
    task_name: str,
    expected: str,
    message: str,
    agent_runtime: str,
    verification: str,
) -> None:
    """Commit an exact blob without making Git reread the worktree pathname.

    One invocation of the two primitives the App-backed path runs separately:
    create the commit object, then advance the branch by compare-and-swap.
    """
    old_head = _head_sha(repo)
    head_ref = _head_branch(repo)
    commit_sha, blob, relative = _create_task_commit(
        repo,
        directory,
        task_name,
        expected,
        message,
        agent_runtime,
        verification,
        expected_head=old_head,
        expected_branch=head_ref,
    )
    _advance_branch(
        repo, directory, task_name, expected, head_ref, old_head, commit_sha, blob, relative
    )


def _create_task_commit(
    repo: Path,
    directory: TaskDirectory,
    task_name: str,
    expected: str,
    message: str,
    agent_runtime: str,
    verification: str,
    *,
    expected_head: str,
    expected_branch: str,
) -> tuple[str, str, Path]:
    """Create the task commit object on top of ``expected_head``; move no ref."""
    _require_task_directory_bound(directory)
    record = _read_task_record(directory, task_name)
    assert record is not None
    if record.content != expected.encode("utf-8"):
        typer.echo(f"task changed concurrently before commit: {task_name}", err=True)
        raise typer.Exit(1)
    relative = Path(".agents/tasks") / task_name
    if _head_sha(repo) != expected_head or _head_branch(repo) != expected_branch:
        typer.echo("repository HEAD changed concurrently before task commit", err=True)
        raise typer.Exit(1)
    blob = _git_plumbing(
        repo,
        "hash-object",
        "-w",
        "--no-filters",
        "--stdin",
        input_data=expected.encode("utf-8"),
    ).stdout.decode("ascii", "strict").strip()
    tree = _tree_with_blob(repo, expected_head, relative, blob)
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
        expected_head,
        input_data=commit_message,
        environment=_agent_commit_environment(agent_runtime),
    ).stdout.decode("ascii", "strict").strip()
    return commit_sha, blob, relative


def _advance_branch(
    repo: Path,
    directory: TaskDirectory,
    task_name: str,
    expected: str,
    head_ref: str,
    old_head: str,
    commit_sha: str,
    blob: str,
    relative: Path,
) -> None:
    """Compare-and-swap the branch onto the task commit and confirm the tree."""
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
    _sync_task_index(repo, directory, task_name, expected, blob, relative, old_head)


def _sync_task_index(
    repo: Path,
    directory: TaskDirectory,
    task_name: str,
    expected: str,
    blob: str,
    relative: Path,
    base_head: str,
) -> None:
    """Stage the committed task blob and confirm HEAD and the worktree carry it.

    The branch advance and this index update are two steps, so an
    interruption between them leaves the task record staged at its old
    content while HEAD and the worktree hold the new one. Everything is
    validated *before* the index is touched, because the owner may have staged
    their own edit to this path in the meantime: only an index that already
    holds the interrupted base blob or the prepared blob is a state this may
    repair. Anything else is theirs, and the repair refuses instead.
    """
    committed = _git(repo, "show", f"HEAD:{relative.as_posix()}").stdout
    if committed != expected:
        typer.echo(
            f"committed task content did not match expected content: {task_name}",
            err=True,
        )
        raise typer.Exit(1)
    current = _read_task_record(directory, task_name)
    if current is None or current.content != expected.encode("utf-8"):
        raise TaskPathError(f"task path changed after commit: {task_name}")
    entries = _staged_entries(repo, relative)
    if len(entries) != 1 or entries[0][1] != "0":
        # An unmerged path carries stage 1/2/3 rows. Collapsing them with
        # update-index would throw away the owner's conflict resolution state,
        # so an index that is not a single resolved entry is never repaired.
        stages = ", ".join(stage for _, stage in entries) or "none"
        raise TaskPathError(
            f"{relative.as_posix()} has an unresolved index ({len(entries)} entries, "
            f"stages {stages}); the index is left exactly as the owner has it "
            "(record and pin kept)"
        )
    staged = entries[0][0]
    base_blob = _git(
        repo, "rev-parse", f"{base_head}:{relative.as_posix()}", check=False
    ).stdout.strip()
    if staged not in {blob, base_blob}:
        raise TaskPathError(
            f"{relative.as_posix()} is staged as "
            f"{staged[:12]}, which is neither the interrupted base "
            f"{base_blob[:12] or 'unknown'} nor the prepared content {blob[:12]}; "
            "the index is left as the owner staged it (record and pin kept)"
        )
    if staged == blob:
        return  # already repaired; the recovery is idempotent
    _git_plumbing(
        repo,
        "update-index",
        "--add",
        "--cacheinfo",
        f"100644,{blob},{relative.as_posix()}",
    )
    post = _read_task_record(directory, task_name)
    if post is None or post.content != expected.encode("utf-8"):
        raise TaskPathError(f"task path changed after commit: {task_name}")


def _staged_entries(repo: Path, relative: Path) -> list[tuple[str, str]]:
    """Every index row for one path as ``(blob, stage)``.

    A resolved path has exactly one row at stage 0. An unmerged one has three
    (base, ours, theirs), and reading only the first would mistake the merge
    base for what the owner staged.
    """
    result = _git(repo, "ls-files", "--stage", "-z", "--", relative.as_posix(), check=False)
    if result.returncode != 0:
        typer.echo("could not inspect the index", err=True)
        raise typer.Exit(1)
    entries: list[tuple[str, str]] = []
    for record in result.stdout.split("\0"):
        if not record:
            continue
        metadata, separator, path = record.partition("\t")
        fields = metadata.split()
        if (
            not separator
            or path != relative.as_posix()
            or len(fields) != 3
            or re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", fields[1]) is None
            or fields[2] not in {"0", "1", "2", "3"}
        ):
            raise TaskPathError(f"index entry for {relative.as_posix()} is malformed")
        entries.append((fields[1], fields[2]))
    return entries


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
