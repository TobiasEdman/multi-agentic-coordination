"""Typer commands for protocol-v1 autonomous governance operations."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable, Mapping, Optional
from uuid import uuid4

import typer

from agentic_task.backend import PROTOCOL_VERSION
from agentic_task.governance_client import (
    ActivatedRemote,
    GovernanceClientError,
    activate_remote,
    changed_paths,
    full_sha,
    load_json_input,
    prepare_new_secret_path,
    PreparedSecretOutput,
    write_new_secret_text_file,
)
from agentic_task.remote import RemoteCoordinationError
from agentic_task.prewrite import main as prewrite_hook_main
from agentic_task.verified_context import require_verified_repo


assignment_app = typer.Typer(help="Service-selected governance assignments.", no_args_is_help=True)
review_app = typer.Typer(help="Independent review attestations.", no_args_is_help=True)
approval_app = typer.Typer(help="SHA-bound approval status.", no_args_is_help=True)
merge_app = typer.Typer(help="Exact-SHA integration authorization.", no_args_is_help=True)
revert_app = typer.Typer(help="Governed monitoring and revert proposals.", no_args_is_help=True)
governance_app = typer.Typer(
    help="Remote coordination primitives for an opted-in repository.",
    no_args_is_help=True,
)

RequestFactory = Callable[[ActivatedRemote], Mapping[str, Any]]
ResponseHandler = Callable[[Mapping[str, Any]], Mapping[str, Any]]


@governance_app.command("pre-write-hook", hidden=True)
def pre_write_hook() -> None:
    """Map a host edit event to online canonical write authorization."""

    prewrite_hook_main()


def _emit(value: Mapping[str, Any]) -> None:
    typer.echo(json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False))


def _error(exc: Exception) -> Mapping[str, Any]:
    if isinstance(exc, (GovernanceClientError, RemoteCoordinationError)):
        return exc.as_dict()
    return {
        "ok": False,
        "error": {
            "code": "governance_client_error",
            "message": "governance command could not be completed",
            "details": {"reason": type(exc).__name__},
        },
        "protocol_version": PROTOCOL_VERSION,
    }


def _call(
    operation: str,
    *,
    repo: Path,
    target_branch: Optional[str],
    session: str,
    request: Mapping[str, Any] | RequestFactory,
    mutation: bool,
    request_id: Optional[str] = None,
    response_handler: ResponseHandler | None = None,
    preflight: Callable[[], None] | None = None,
) -> None:
    """Bootstrap once, invoke one exact backend method, and emit one JSON line."""

    try:
        require_verified_repo(repo)
        if not session.strip() or session != session.strip():
            raise GovernanceClientError(
                "invalid_session", "--session must be a normalized non-empty identifier"
            )
        if preflight is not None:
            preflight()
        active = activate_remote(repo, target_branch)
        payload = dict(request(active) if callable(request) else request)
        payload["session_id"] = session
        effective_request_id = request_id or str(uuid4())
        if not effective_request_id.strip() or effective_request_id != effective_request_id.strip():
            raise GovernanceClientError(
                "invalid_request_id", "--request-id must be a normalized identifier"
            )
        payload["request_id"] = effective_request_id
        if mutation:
            payload["idempotency_key"] = effective_request_id
            # Re-resolve the protected policy and repository binding after all
            # request factories/Git reads.  No authenticated mutation consumes
            # metadata from a repository or config that changed mid-command.
            confirmed = activate_remote(repo, active.target_branch)
            if (
                confirmed.target_branch != active.target_branch
                or dict(confirmed.policy) != dict(active.policy)
            ):
                raise GovernanceClientError(
                    "governance_state_changed",
                    "protected governance policy changed while building the request",
                )
            expected_target = payload.get("target_sha")
            if (
                isinstance(expected_target, str)
                and full_sha(repo, confirmed.target_branch) != expected_target
            ):
                raise GovernanceClientError(
                    "governance_state_changed",
                    "protected target changed while building the request",
                )
            require_verified_repo(repo)
            active = confirmed
            if preflight is not None:
                preflight()
        result = getattr(active.backend, operation)(payload)
        if not isinstance(result, Mapping):
            raise GovernanceClientError(
                "invalid_remote_response", "coordination operation returned a non-object"
            )
        if result.get("ok") is False:
            failure = dict(result)
            failure.setdefault("protocol_version", PROTOCOL_VERSION)
            _emit(failure)
            raise typer.Exit(1)
        response_data = dict(result)
        if response_handler is not None:
            response_data = dict(response_handler(response_data))
        _emit(
            {
                "ok": True,
                "operation": operation,
                "data": response_data,
                "request_id": effective_request_id,
                "protocol_version": PROTOCOL_VERSION,
            }
        )
    except typer.Exit:
        raise
    except Exception as exc:
        _emit(_error(exc))
        raise typer.Exit(1) from None


def _json_list(value: str, label: str) -> list[Any]:
    return load_json_input(value, label=label, expected=list)


def _json_object(value: str, label: str) -> dict[str, Any]:
    return load_json_input(value, label=label, expected=dict)


def _submission_request(
    active: ActivatedRemote,
    *,
    repo: Path,
    task_id: str,
    handoff_id: str,
    fencing_token: int,
    head: str,
    base: Optional[str],
    paths: Optional[list[str]],
    checks_passed: bool,
    evidence: str,
    code_actors: Optional[list[str]],
    revision_of_submission_id: Optional[str],
    task_proposal: bool = False,
    action: str = "submit",
    goal_challenge_id: Optional[str] = None,
    goal_sha256: Optional[str] = None,
    acknowledge_goal: bool = False,
) -> dict[str, Any]:
    if not checks_passed:
        raise GovernanceClientError(
            "deterministic_gate_failed", "submission requires explicit --checks-passed"
        )
    head_sha = full_sha(repo, head)
    target_sha = full_sha(repo, active.target_branch)
    base_sha = full_sha(repo, base) if base is not None else target_sha
    exact_paths = sorted(set(paths or changed_paths(repo, base_sha, head_sha)))
    if not exact_paths:
        raise GovernanceClientError("invalid_paths", "submission has no changed paths")
    request = {
        "task_id": task_id,
        "handoff_id": handoff_id,
        "fencing_token": fencing_token,
        "head_sha": head_sha,
        "base_sha": base_sha,
        "target_branch": active.target_branch,
        "target_sha": target_sha,
        "policy_version": str(active.policy["policy_version"]),
        "deterministic_checks_passed": True,
        "paths": exact_paths,
        "verification_evidence": _json_object(evidence, "verification evidence"),
        "code_actor_principal_ids": list(code_actors or []),
        "action": action,
        "submission_kind": "task_proposal" if task_proposal else "implementation",
    }
    if task_proposal and revision_of_submission_id is not None:
        raise GovernanceClientError(
            "invalid_submission_kind",
            "a task proposal cannot revise an existing submission lineage",
        )
    if revision_of_submission_id is not None:
        request["revision_of_submission_id"] = revision_of_submission_id
    goal_values = (goal_challenge_id, goal_sha256)
    if action == "prepare":
        if acknowledge_goal or any(value is not None for value in goal_values):
            raise GovernanceClientError(
                "invalid_goal_acknowledgement",
                "prepare does not accept a prior goal acknowledgement",
            )
    elif acknowledge_goal or any(value is not None for value in goal_values):
        if not acknowledge_goal or not all(
            isinstance(value, str) and value.strip() for value in goal_values
        ):
            raise GovernanceClientError(
                "invalid_goal_acknowledgement",
                "goal submit requires --goal-challenge-id, --goal-sha256, and --acknowledge-goal",
            )
        request["goal_challenge_id"] = goal_challenge_id
        request["goal_acknowledgement"] = {
            "challenge_id": goal_challenge_id,
            "goal_sha256": goal_sha256,
            "verdict": "ACKNOWLEDGED",
        }
    return request


def submit_prepare(
    repo: Path = typer.Argument(..., exists=True, file_okay=False, resolve_path=True),
    task_id: str = typer.Option(..., "--task-id"),
    handoff_id: str = typer.Option(..., "--handoff-id"),
    fencing_token: int = typer.Option(..., "--fencing-token", min=1),
    session: str = typer.Option(..., "--session"),
    evidence: str = typer.Option(..., "--evidence", help="JSON object or @path."),
    checks_passed: bool = typer.Option(False, "--checks-passed"),
    head: str = typer.Option("HEAD", "--head"),
    base: Optional[str] = typer.Option(None, "--base"),
    path: Optional[list[str]] = typer.Option(None, "--path"),
    code_actor: Optional[list[str]] = typer.Option(None, "--code-actor"),
    revision_of_submission_id: Optional[str] = typer.Option(
        None, "--revision-of-submission-id"
    ),
    task_proposal: bool = typer.Option(
        False,
        "--task-proposal",
        help="Establish exactly one new pending GoalContract task on protected base.",
    ),
    target_branch: Optional[str] = typer.Option(None, "--target-branch"),
    request_id: Optional[str] = typer.Option(None, "--request-id"),
) -> None:
    """Prepare the exact one-time writer challenge for a goal submission."""

    _call(
        "submit_change",
        repo=repo,
        target_branch=target_branch,
        session=session,
        mutation=True,
        request_id=request_id,
        request=lambda active: _submission_request(
            active,
            repo=repo,
            task_id=task_id,
            handoff_id=handoff_id,
            fencing_token=fencing_token,
            head=head,
            base=base,
            paths=path,
            checks_passed=checks_passed,
            evidence=evidence,
            code_actors=code_actor,
            revision_of_submission_id=revision_of_submission_id,
            task_proposal=task_proposal,
            action="prepare",
        ),
    )


def submit(
    repo: Path = typer.Argument(..., exists=True, file_okay=False, resolve_path=True),
    task_id: str = typer.Option(..., "--task-id"),
    handoff_id: str = typer.Option(..., "--handoff-id"),
    fencing_token: int = typer.Option(..., "--fencing-token", min=1),
    session: str = typer.Option(..., "--session"),
    evidence: str = typer.Option(..., "--evidence", help="JSON object or @path."),
    checks_passed: bool = typer.Option(False, "--checks-passed"),
    head: str = typer.Option("HEAD", "--head"),
    base: Optional[str] = typer.Option(None, "--base"),
    path: Optional[list[str]] = typer.Option(None, "--path"),
    code_actor: Optional[list[str]] = typer.Option(None, "--code-actor"),
    revision_of_submission_id: Optional[str] = typer.Option(
        None,
        "--revision-of-submission-id",
        help="Prior submission in this task lineage; required for a revised head.",
    ),
    task_proposal: bool = typer.Option(
        False,
        "--task-proposal",
        help="Submit the prepared task-only GoalContract proposal.",
    ),
    target_branch: Optional[str] = typer.Option(None, "--target-branch"),
    request_id: Optional[str] = typer.Option(None, "--request-id"),
    goal_challenge_id: Optional[str] = typer.Option(None, "--goal-challenge-id"),
    goal_sha256: Optional[str] = typer.Option(None, "--goal-sha256"),
    acknowledge_goal: bool = typer.Option(False, "--acknowledge-goal"),
) -> None:
    """Submit the immutable current change for autonomous review."""

    _call(
        "submit_change",
        repo=repo,
        target_branch=target_branch,
        session=session,
        mutation=True,
        request_id=request_id,
        request=lambda active: _submission_request(
            active,
            repo=repo,
            task_id=task_id,
            handoff_id=handoff_id,
            fencing_token=fencing_token,
            head=head,
            base=base,
            paths=path,
            checks_passed=checks_passed,
            evidence=evidence,
            code_actors=code_actor,
            revision_of_submission_id=revision_of_submission_id,
            task_proposal=task_proposal,
            goal_challenge_id=goal_challenge_id,
            goal_sha256=goal_sha256,
            acknowledge_goal=acknowledge_goal,
        ),
    )


@assignment_app.command("next")
def assignment_next(
    repo: Path = typer.Argument(..., exists=True, file_okay=False, resolve_path=True),
    session: str = typer.Option(..., "--session"),
    submission_id: Optional[str] = typer.Option(None, "--submission-id"),
    role: Optional[str] = typer.Option(None, "--role"),
    include_accepted: bool = typer.Option(False, "--include-accepted"),
    target_branch: Optional[str] = typer.Option(None, "--target-branch"),
) -> None:
    request = {"include_accepted": include_accepted}
    if submission_id is not None:
        request["submission_id"] = submission_id
    if role is not None:
        request["role"] = role
    _call(
        "assignment_next",
        repo=repo,
        target_branch=target_branch,
        session=session,
        request=request,
        mutation=False,
    )


@assignment_app.command("accept")
def assignment_accept(
    repo: Path = typer.Argument(..., exists=True, file_okay=False, resolve_path=True),
    submission_id: str = typer.Option(..., "--submission-id"),
    assignment_id: str = typer.Option(..., "--assignment-id"),
    credential_file: Path = typer.Option(
        ...,
        "--credential-file",
        file_okay=True,
        dir_okay=False,
        resolve_path=True,
        help="New owner-only file for the single-assignment bearer credential.",
    ),
    session: str = typer.Option(..., "--session"),
    target_branch: Optional[str] = typer.Option(None, "--target-branch"),
    request_id: Optional[str] = typer.Option(None, "--request-id"),
) -> None:
    prepared_output: PreparedSecretOutput | None = None

    def preflight_credential_output() -> None:
        nonlocal prepared_output
        if prepared_output is None:
            prepared_output = prepare_new_secret_path(
                credential_file, label="assignment credential"
            )
        else:
            prepared_output.recheck_absent()

    def store_credential(result: Mapping[str, Any]) -> Mapping[str, Any]:
        credential = result.get("credential")
        if not isinstance(credential, str) or not credential:
            raise GovernanceClientError(
                "invalid_remote_response",
                "assignment acceptance did not return a scoped credential",
            )
        if prepared_output is None:
            raise GovernanceClientError(
                "credential_unavailable",
                "assignment credential output was not retained before mutation",
            )
        write_new_secret_text_file(
            credential_file,
            credential,
            label="assignment credential",
            prepared=prepared_output,
        )
        public = dict(result)
        del public["credential"]
        public["credential_file"] = str(credential_file)
        return public

    try:
        _call(
            "assignment_accept",
            repo=repo,
            target_branch=target_branch,
            session=session,
            request={"submission_id": submission_id, "assignment_id": assignment_id},
            mutation=True,
            request_id=request_id,
            response_handler=store_credential,
            preflight=preflight_credential_output,
        )
    finally:
        if prepared_output is not None:
            prepared_output.close()


@review_app.command("record")
def review_record(
    repo: Path = typer.Argument(..., exists=True, file_okay=False, resolve_path=True),
    submission_id: str = typer.Option(..., "--submission-id"),
    assignment_id: str = typer.Option(..., "--assignment-id"),
    verdict: str = typer.Option(..., "--verdict"),
    session: str = typer.Option(..., "--session"),
    findings: str = typer.Option("[]", "--findings", help="JSON array or @path."),
    checks: str = typer.Option("[]", "--checks", help="JSON array or @path."),
    evidence: str = typer.Option("[]", "--evidence", help="JSON array or @path."),
    limitations: str = typer.Option("[]", "--limitations", help="JSON array or @path."),
    escalations: str = typer.Option(
        "[]", "--escalations", help="Human-escalation reason JSON array or @path."
    ),
    head: str = typer.Option("HEAD", "--head"),
    target_branch: Optional[str] = typer.Option(None, "--target-branch"),
    request_id: Optional[str] = typer.Option(None, "--request-id"),
    goal_sha256: Optional[str] = typer.Option(None, "--goal-sha256"),
    required_ci_sha256: Optional[str] = typer.Option(None, "--required-ci-sha256"),
) -> None:
    _call(
        "record_review",
        repo=repo,
        target_branch=target_branch,
        session=session,
        mutation=True,
        request_id=request_id,
        request=lambda active: _review_request(
            active,
            repo=repo,
            submission_id=submission_id,
            assignment_id=assignment_id,
            head=head,
            verdict=verdict,
            findings=findings,
            checks=checks,
            evidence=evidence,
            limitations=limitations,
            escalations=escalations,
            goal_sha256=goal_sha256,
            required_ci_sha256=required_ci_sha256,
        ),
    )


def _review_request(
    active: ActivatedRemote,
    *,
    repo: Path,
    submission_id: str,
    assignment_id: str,
    head: str,
    verdict: str,
    findings: str,
    checks: str,
    evidence: str,
    limitations: str,
    escalations: str,
    goal_sha256: Optional[str],
    required_ci_sha256: Optional[str],
) -> dict[str, Any]:
    head_sha = full_sha(repo, head)
    request: dict[str, Any] = {
        "submission_id": submission_id,
        "assignment_id": assignment_id,
        "head_sha": head_sha,
        "verdict": verdict,
        "findings": _json_list(findings, "review findings"),
        "checks": _json_list(checks, "review checks"),
        "review_evidence": _json_list(evidence, "review evidence"),
        "limitations": _json_list(limitations, "review limitations"),
        "escalation_reasons": _json_list(escalations, "review escalation reasons"),
    }
    goal_values = (goal_sha256, required_ci_sha256)
    if any(value is not None for value in goal_values):
        if not all(isinstance(value, str) and value.strip() for value in goal_values):
            raise GovernanceClientError(
                "invalid_goal_acknowledgement",
                "goal review requires --goal-sha256 and --required-ci-sha256",
            )
        request["goal_acknowledgement"] = {
            "goal_sha256": goal_sha256,
            "reviewed_sha": head_sha,
            "policy_version": str(active.policy["policy_version"]),
            "policy_commit": str(active.policy["policy_commit"]),
            "policy_hash": str(active.policy["policy_hash"]),
            "required_ci_sha256": required_ci_sha256,
            "verdict": "PASS" if verdict == "approve" else "NEEDS_CHANGES",
        }
    return request


def adjudicate(
    repo: Path = typer.Argument(..., exists=True, file_okay=False, resolve_path=True),
    submission_id: str = typer.Option(..., "--submission-id"),
    session: str = typer.Option(..., "--session"),
    action: str = typer.Option("request", "--action"),
    disputed_findings: str = typer.Option("[]", "--disputed-findings"),
    counterevidence: str = typer.Option("[]", "--counterevidence"),
    assignment_id: Optional[str] = typer.Option(None, "--assignment-id"),
    decisions: str = typer.Option("{}", "--decisions"),
    head: str = typer.Option("HEAD", "--head"),
    target_branch: Optional[str] = typer.Option(None, "--target-branch"),
    request_id: Optional[str] = typer.Option(None, "--request-id"),
) -> None:
    def build(_: ActivatedRemote) -> Mapping[str, Any]:
        if action == "request":
            return {
                "submission_id": submission_id,
                "action": "request",
                "disputed_finding_ids": _json_list(disputed_findings, "disputed finding IDs"),
                "counterevidence": _json_list(counterevidence, "counterevidence"),
            }
        if action == "record" and assignment_id is not None:
            return {
                "submission_id": submission_id,
                "action": "record",
                "assignment_id": assignment_id,
                "head_sha": full_sha(repo, head),
                "decisions": _json_object(decisions, "adjudication decisions"),
            }
        raise GovernanceClientError(
            "invalid_adjudication", "--action must be request, or record with --assignment-id"
        )

    _call(
        "adjudicate",
        repo=repo,
        target_branch=target_branch,
        session=session,
        request=build,
        mutation=True,
        request_id=request_id,
    )


@approval_app.command("status")
def approval_status(
    repo: Path = typer.Argument(..., exists=True, file_okay=False, resolve_path=True),
    submission_id: str = typer.Option(..., "--submission-id"),
    session: str = typer.Option(..., "--session"),
    target_branch: Optional[str] = typer.Option(None, "--target-branch"),
) -> None:
    _call(
        "approval_status",
        repo=repo,
        target_branch=target_branch,
        session=session,
        request={"submission_id": submission_id},
        mutation=False,
    )


@merge_app.command("authorize")
def merge_authorize(
    repo: Path = typer.Argument(..., exists=True, file_okay=False, resolve_path=True),
    submission_id: str = typer.Option(..., "--submission-id"),
    assignment_id: str = typer.Option(..., "--assignment-id"),
    worker_verification: Optional[str] = typer.Option(
        None,
        "--worker-verification",
        help="Minimized isolated verification JSON object or @path.",
    ),
    approved: bool = typer.Option(True, "--approve/--reject"),
    session: str = typer.Option(..., "--session"),
    head: str = typer.Option("HEAD", "--head"),
    target_branch: Optional[str] = typer.Option(None, "--target-branch"),
    request_id: Optional[str] = typer.Option(None, "--request-id"),
) -> None:
    def build(active: ActivatedRemote) -> Mapping[str, Any]:
        request: dict[str, Any] = {
            "submission_id": submission_id,
            "assignment_id": assignment_id,
            "head_sha": full_sha(repo, head),
            "target_sha": full_sha(repo, active.target_branch),
            "approved": approved,
        }
        if worker_verification is not None:
            request["worker_verification"] = _json_object(
                worker_verification, "worker verification"
            )
        return request

    _call(
        "authorize_merge",
        repo=repo,
        target_branch=target_branch,
        session=session,
        mutation=True,
        request_id=request_id,
        request=build,
    )


@merge_app.command("record")
def merge_record(
    repo: Path = typer.Argument(..., exists=True, file_okay=False, resolve_path=True),
    submission_id: str = typer.Option(..., "--submission-id"),
    assignment_id: str = typer.Option(..., "--assignment-id"),
    authorization_id: str = typer.Option(..., "--authorization-id"),
    session: str = typer.Option(..., "--session"),
    target_branch: Optional[str] = typer.Option(None, "--target-branch"),
    request_id: Optional[str] = typer.Option(None, "--request-id"),
) -> None:
    _call(
        "record_merge",
        repo=repo,
        target_branch=target_branch,
        session=session,
        mutation=True,
        request_id=request_id,
        request={
            "submission_id": submission_id,
            "assignment_id": assignment_id,
            "authorization_id": authorization_id,
        },
    )


@revert_app.command("signal")
def revert_signal(
    repo: Path = typer.Argument(..., exists=True, file_okay=False, resolve_path=True),
    submission_id: str = typer.Option(..., "--submission-id"),
    assignment_id: str = typer.Option(..., "--assignment-id"),
    signal: str = typer.Option(..., "--signal"),
    session: str = typer.Option(..., "--session"),
    target_branch: Optional[str] = typer.Option(None, "--target-branch"),
    request_id: Optional[str] = typer.Option(None, "--request-id"),
) -> None:
    _call(
        "authorize_revert",
        repo=repo,
        target_branch=target_branch,
        session=session,
        mutation=True,
        request_id=request_id,
        request=lambda _: {
            "submission_id": submission_id,
            "assignment_id": assignment_id,
            "signal": signal,
        },
    )


@revert_app.command("propose")
def revert_propose(
    repo: Path = typer.Argument(..., exists=True, file_okay=False, resolve_path=True),
    revert_of_submission_id: str = typer.Option(..., "--revert-of"),
    merge_id: str = typer.Option(..., "--merge-id"),
    assignment_id: str = typer.Option(..., "--assignment-id"),
    task_id: str = typer.Option(..., "--task-id"),
    handoff_id: str = typer.Option(..., "--handoff-id"),
    fencing_token: int = typer.Option(..., "--fencing-token", min=1),
    reason: str = typer.Option(..., "--reason"),
    evidence: str = typer.Option(..., "--evidence", help="JSON object or @path."),
    session: str = typer.Option(..., "--session"),
    checks_passed: bool = typer.Option(False, "--checks-passed"),
    head: str = typer.Option("HEAD", "--head"),
    base: Optional[str] = typer.Option(None, "--base"),
    path: Optional[list[str]] = typer.Option(None, "--path"),
    target_branch: Optional[str] = typer.Option(None, "--target-branch"),
    request_id: Optional[str] = typer.Option(None, "--request-id"),
) -> None:
    def build(active: ActivatedRemote) -> Mapping[str, Any]:
        request = _submission_request(
            active,
            repo=repo,
            task_id=task_id,
            handoff_id=handoff_id,
            fencing_token=fencing_token,
            head=head,
            base=base,
            paths=path,
            checks_passed=checks_passed,
            evidence=evidence,
            code_actors=None,
            revision_of_submission_id=None,
        )
        request.update(
            {
                "revert_of_submission_id": revert_of_submission_id,
                "merge_id": merge_id,
                "assignment_id": assignment_id,
                "reason": reason,
            }
        )
        request.pop("code_actor_principal_ids", None)
        return request

    _call(
        "submit_change",
        repo=repo,
        target_branch=target_branch,
        session=session,
        mutation=True,
        request_id=request_id,
        request=build,
    )


# -- Remote coordination primitives ----------------------------------------


@governance_app.command("session-start")
def remote_session_start(
    repo: Path = typer.Argument(..., exists=True, file_okay=False, resolve_path=True),
    session: str = typer.Option(..., "--session"),
    clone_id: str = typer.Option(..., "--clone-id"),
    worktree_id: str = typer.Option(..., "--worktree-id"),
    role: list[str] = typer.Option(..., "--role"),
    runtime: Optional[str] = typer.Option(None, "--runtime"),
    model: Optional[str] = typer.Option(None, "--model"),
    target_branch: Optional[str] = typer.Option(None, "--target-branch"),
    request_id: Optional[str] = typer.Option(None, "--request-id"),
) -> None:
    request: dict[str, Any] = {
        "clone_id": clone_id,
        "worktree_id": worktree_id,
        "roles": role,
    }
    if runtime is not None:
        request["runtime"] = runtime
    if model is not None:
        request["model"] = model
    _call(
        "start_session",
        repo=repo,
        target_branch=target_branch,
        session=session,
        request=request,
        mutation=True,
        request_id=request_id,
    )


def _simple_session_command(operation: str, **values: Any) -> None:
    _call(operation, **values)


@governance_app.command("heartbeat")
def remote_heartbeat(
    repo: Path = typer.Argument(..., exists=True, file_okay=False, resolve_path=True),
    session: str = typer.Option(..., "--session"),
    target_branch: Optional[str] = typer.Option(None, "--target-branch"),
    request_id: Optional[str] = typer.Option(None, "--request-id"),
) -> None:
    _simple_session_command(
        "heartbeat",
        repo=repo,
        target_branch=target_branch,
        session=session,
        request={},
        mutation=True,
        request_id=request_id,
    )


@governance_app.command("session-stop")
def remote_session_stop(
    repo: Path = typer.Argument(..., exists=True, file_okay=False, resolve_path=True),
    session: str = typer.Option(..., "--session"),
    target_branch: Optional[str] = typer.Option(None, "--target-branch"),
    request_id: Optional[str] = typer.Option(None, "--request-id"),
) -> None:
    _simple_session_command(
        "stop_session",
        repo=repo,
        target_branch=target_branch,
        session=session,
        request={},
        mutation=True,
        request_id=request_id,
    )


@governance_app.command("claim")
def remote_claim(
    repo: Path = typer.Argument(..., exists=True, file_okay=False, resolve_path=True),
    task_id: str = typer.Option(..., "--task-id"),
    path: list[str] = typer.Option(..., "--path"),
    lease_seconds: int = typer.Option(..., "--lease-seconds", min=1),
    session: str = typer.Option(..., "--session"),
    target_branch: Optional[str] = typer.Option(None, "--target-branch"),
    request_id: Optional[str] = typer.Option(None, "--request-id"),
) -> None:
    _call(
        "claim",
        repo=repo,
        target_branch=target_branch,
        session=session,
        request={"task_id": task_id, "paths": path, "lease_seconds": lease_seconds},
        mutation=True,
        request_id=request_id,
    )


@governance_app.command("write")
def remote_write(
    repo: Path = typer.Argument(..., exists=True, file_okay=False, resolve_path=True),
    task_id: str = typer.Option(..., "--task-id"),
    fencing_token: int = typer.Option(..., "--fencing-token", min=1),
    path: list[str] = typer.Option(..., "--path"),
    session: str = typer.Option(..., "--session"),
    target_branch: Optional[str] = typer.Option(None, "--target-branch"),
    request_id: Optional[str] = typer.Option(None, "--request-id"),
) -> None:
    _call(
        "authorize_write",
        repo=repo,
        target_branch=target_branch,
        session=session,
        request={"task_id": task_id, "fencing_token": fencing_token, "paths": path},
        mutation=True,
        request_id=request_id,
    )


@governance_app.command("renew")
def remote_renew(
    repo: Path = typer.Argument(..., exists=True, file_okay=False, resolve_path=True),
    task_id: str = typer.Option(..., "--task-id"),
    fencing_token: int = typer.Option(..., "--fencing-token", min=1),
    lease_seconds: int = typer.Option(..., "--lease-seconds", min=1),
    session: str = typer.Option(..., "--session"),
    target_branch: Optional[str] = typer.Option(None, "--target-branch"),
    request_id: Optional[str] = typer.Option(None, "--request-id"),
) -> None:
    _call(
        "renew",
        repo=repo,
        target_branch=target_branch,
        session=session,
        request={
            "task_id": task_id,
            "fencing_token": fencing_token,
            "lease_seconds": lease_seconds,
        },
        mutation=True,
        request_id=request_id,
    )


@governance_app.command("release")
def remote_release(
    repo: Path = typer.Argument(..., exists=True, file_okay=False, resolve_path=True),
    task_id: str = typer.Option(..., "--task-id"),
    fencing_token: int = typer.Option(..., "--fencing-token", min=1),
    session: str = typer.Option(..., "--session"),
    target_branch: Optional[str] = typer.Option(None, "--target-branch"),
    request_id: Optional[str] = typer.Option(None, "--request-id"),
) -> None:
    _call(
        "release",
        repo=repo,
        target_branch=target_branch,
        session=session,
        request={"task_id": task_id, "fencing_token": fencing_token},
        mutation=True,
        request_id=request_id,
    )


@governance_app.command("takeover")
def remote_takeover(
    repo: Path = typer.Argument(..., exists=True, file_okay=False, resolve_path=True),
    task_id: str = typer.Option(..., "--task-id"),
    fencing_token: int = typer.Option(..., "--fencing-token", min=1),
    reason: str = typer.Option(..., "--reason"),
    lease_seconds: int = typer.Option(..., "--lease-seconds", min=1),
    session: str = typer.Option(..., "--session"),
    path: Optional[list[str]] = typer.Option(None, "--path"),
    target_branch: Optional[str] = typer.Option(None, "--target-branch"),
    request_id: Optional[str] = typer.Option(None, "--request-id"),
) -> None:
    request: dict[str, Any] = {
        "task_id": task_id,
        "fencing_token": fencing_token,
        "reason": reason,
        "lease_seconds": lease_seconds,
    }
    if path is not None:
        request["paths"] = path
    _call(
        "takeover",
        repo=repo,
        target_branch=target_branch,
        session=session,
        request=request,
        mutation=True,
        request_id=request_id,
    )


@governance_app.command("message-send")
def remote_message_send(
    repo: Path = typer.Argument(..., exists=True, file_okay=False, resolve_path=True),
    kind: str = typer.Option(..., "--kind"),
    payload: str = typer.Option("{}", "--payload", help="JSON object or @path."),
    session: str = typer.Option(..., "--session"),
    recipient_session: Optional[str] = typer.Option(None, "--recipient-session"),
    recipient_agent: Optional[str] = typer.Option(None, "--recipient-agent"),
    target_branch: Optional[str] = typer.Option(None, "--target-branch"),
    request_id: Optional[str] = typer.Option(None, "--request-id"),
) -> None:
    request: dict[str, Any] = {"kind": kind}
    if recipient_session is not None:
        request["recipient_session_id"] = recipient_session
    if recipient_agent is not None:
        request["recipient_agent_principal_id"] = recipient_agent
    _call(
        "send_message",
        repo=repo,
        target_branch=target_branch,
        session=session,
        request=lambda _: {**request, "payload": _json_object(payload, "message payload")},
        mutation=True,
        request_id=request_id,
    )


@governance_app.command("message-read")
def remote_message_read(
    repo: Path = typer.Argument(..., exists=True, file_okay=False, resolve_path=True),
    session: str = typer.Option(..., "--session"),
    acknowledge: bool = typer.Option(False, "--acknowledge"),
    ack_message_id: Optional[list[str]] = typer.Option(None, "--ack-message-id"),
    target_branch: Optional[str] = typer.Option(None, "--target-branch"),
    request_id: Optional[str] = typer.Option(None, "--request-id"),
) -> None:
    request: dict[str, Any] = {"acknowledge": acknowledge}
    if ack_message_id is not None:
        request["ack_message_ids"] = ack_message_id
    _call(
        "read_messages",
        repo=repo,
        target_branch=target_branch,
        session=session,
        request=request,
        mutation=False,
        request_id=request_id,
    )


@governance_app.command("handoff")
def remote_handoff(
    repo: Path = typer.Argument(..., exists=True, file_okay=False, resolve_path=True),
    task_id: str = typer.Option(..., "--task-id"),
    fencing_token: int = typer.Option(..., "--fencing-token", min=1),
    summary: str = typer.Option(..., "--summary"),
    verification: str = typer.Option(..., "--verification", help="JSON object or @path."),
    session: str = typer.Option(..., "--session"),
    commit: str = typer.Option("HEAD", "--commit"),
    path: Optional[list[str]] = typer.Option(None, "--path"),
    target_branch: Optional[str] = typer.Option(None, "--target-branch"),
    request_id: Optional[str] = typer.Option(None, "--request-id"),
) -> None:
    def build(active: ActivatedRemote) -> Mapping[str, Any]:
        commit_sha = full_sha(repo, commit)
        target_sha = full_sha(repo, active.target_branch)
        return {
            "task_id": task_id,
            "fencing_token": fencing_token,
            "commit_sha": commit_sha,
            "summary": summary,
            "changed_paths": sorted(set(path or changed_paths(repo, target_sha, commit_sha))),
            "verification": _json_object(verification, "handoff verification"),
        }

    _call(
        "create_handoff",
        repo=repo,
        target_branch=target_branch,
        session=session,
        request=build,
        mutation=True,
        request_id=request_id,
    )


@governance_app.command("audit")
def remote_audit(
    repo: Path = typer.Argument(..., exists=True, file_okay=False, resolve_path=True),
    session: str = typer.Option(..., "--session"),
    after_audit_id: Optional[str] = typer.Option(None, "--after-audit-id"),
    event_type: Optional[list[str]] = typer.Option(None, "--event-type"),
    limit: int = typer.Option(100, "--limit", min=1, max=1000),
    target_branch: Optional[str] = typer.Option(None, "--target-branch"),
) -> None:
    request: dict[str, Any] = {"limit": limit}
    if after_audit_id is not None:
        request["after_governance_audit_id"] = after_audit_id
    if event_type is not None:
        request["event_types"] = event_type
    _call(
        "audit_query",
        repo=repo,
        target_branch=target_branch,
        session=session,
        request=request,
        mutation=False,
    )


def register_governance_cli(root: typer.Typer) -> None:
    """Attach versioned remote commands without changing legacy command names."""

    root.command("submit")(submit)
    root.command("submit-prepare")(submit_prepare)
    root.command("adjudicate")(adjudicate)
    root.add_typer(assignment_app, name="assignment")
    root.add_typer(review_app, name="review")
    root.add_typer(approval_app, name="approval")
    root.add_typer(merge_app, name="merge")
    root.add_typer(revert_app, name="revert")
    root.add_typer(governance_app, name="governance")


__all__ = ["register_governance_cli"]
