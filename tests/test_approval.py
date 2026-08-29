from __future__ import annotations

from dataclasses import FrozenInstanceError, replace
from datetime import datetime, timedelta, timezone
import json

import pytest

from agentic_task.approval import (
    AdjudicationDecision,
    AgentIdentity,
    ApprovalEngine,
    ApprovalError,
    Assignment,
    AssignmentPurpose,
    ConstitutionalIdentity,
    EvidenceStatus,
    MonitorSignal,
    ReviewFinding,
    RiskTier,
    Role,
    SubmissionRequest,
    SubmissionState,
    Verdict,
    WorkerRegistration,
    WorkerVerification,
    _independent,
    classify_risk,
)
from agentic_task.reviewer_policy import (
    REVIEWER_SYSTEM_POLICY_SHA256,
    REVIEWER_SYSTEM_POLICY_VERSION,
)


SHA = {
    "base": "a" * 40,
    "head": "b" * 40,
    "head2": "c" * 40,
    "target": "d" * 40,
    "target2": "e" * 40,
    "merge": "f" * 40,
    "revert": "1" * 40,
    "revert_merge": "2" * 40,
}


class Clock:
    def __init__(self) -> None:
        self.value = datetime(2026, 8, 21, 12, tzinfo=timezone.utc)

    def __call__(self) -> datetime:
        return self.value

    def advance(self, delta: timedelta) -> None:
        self.value += delta


class Nonces:
    def __init__(self) -> None:
        self.calls = 0

    def __call__(self) -> bytes:
        self.calls += 1
        return self.calls.to_bytes(32, "big")


def identity(
    name: str,
    *,
    root: str | None = None,
    lineage: tuple[str, ...] = (),
    family: str = "family-a",
    session: str | None = None,
    credential: str | None = None,
    vendor: str = "",
) -> AgentIdentity:
    return AgentIdentity(
        principal_id=name,
        delegation_root_id=root or f"root-{name}",
        delegation_lineage=lineage,
        device_id=f"device-{name}",
        runtime="codex",
        model=f"model-{family}",
        model_family=family,
        session_id=session or f"session-{name}",
        credential_id=credential or f"credential-{name}",
        vendor=vendor,
    )


def worker(name: str, role: Role, **identity_overrides: object) -> WorkerRegistration:
    return WorkerRegistration(
        worker_id=f"worker-{name}-{role.value}",
        identity=identity(name, **identity_overrides),
        roles=frozenset((role,)),
        repository_ids=frozenset(("example-consumer",)),
    )


def request(
    proposer: AgentIdentity,
    *,
    paths: tuple[str, ...] = ("src/planner/core.py",),
    head: str = SHA["head"],
) -> SubmissionRequest:
    return SubmissionRequest(
        organization_id="pilot-org",
        repository_id="example-consumer",
        task_id="task-1",
        proposer=proposer,
        head_sha=head,
        base_sha=SHA["base"],
        target_branch="main",
        target_sha=SHA["target"],
        policy_version="1",
        paths=paths,
        code_actors=(proposer,),
    )


def assignment(
    engine: ApprovalEngine,
    submission_id: str,
    purpose: AssignmentPurpose,
    role: Role | None = None,
) -> Assignment:
    matches = [
        item
        for item in engine.assignments(submission_id, current_only=True)
        if item.purpose is purpose and (role is None or item.role is role)
    ]
    assert len(matches) == 1
    return matches[0]


def approve_primary(
    engine: ApprovalEngine, submission_id: str, role: Role = Role.CORRECTNESS
) -> None:
    item = assignment(engine, submission_id, AssignmentPurpose.PRIMARY_REVIEW, role)
    engine.record_review(
        submission_id,
        item.assignment_id,
        acting=item.identity,
        head_sha=item.head_sha,
        verdict=Verdict.APPROVE,
        checks=("pytest",),
        evidence=("tests passed",),
        request_id=f"approve-{item.assignment_id}",
    )


def worker_verification(commit_sha: str = SHA["merge"]) -> WorkerVerification:
    return WorkerVerification(
        commit_sha=commit_sha,
        image_digest=f"sha256:{'7' * 64}",
        command_sha256="8" * 64,
        output_sha256="9" * 64,
        exit_code=0,
        timed_out=False,
        producer_id="pilot-isolated-runner-v1",
        signature="a" * 64,
    )


def reach_merge_authorization(
    engine: ApprovalEngine,
    submission_id: str,
    *,
    merge_sha: str = SHA["merge"],
):
    approve_primary(engine, submission_id)
    integration = assignment(engine, submission_id, AssignmentPurpose.INTEGRATION)
    engine.record_integration(
        submission_id,
        integration.assignment_id,
        acting=integration.identity,
        head_sha=SHA["head"],
        target_sha=SHA["target"],
        prospective_merge_sha=merge_sha,
        approved=True,
        checks=("merge tests",),
        evidence=("isolated result",),
        worker_verification=worker_verification(merge_sha),
        request_id="integrate-1",
    )
    authorization = engine.authorize_merge(
        submission_id,
        integration.assignment_id,
        acting=integration.identity,
        head_sha=SHA["head"],
        target_sha=SHA["target"],
        prospective_merge_sha=merge_sha,
    )
    return integration, authorization


def test_risk_classification_is_conservative() -> None:
    assert classify_risk(("src/planner.py",))[0] is RiskTier.ORDINARY
    assert classify_risk((".agents/agent-governance.json",))[0] is RiskTier.SECURITY_GOVERNANCE
    assert classify_risk(("auth.py",))[0] is RiskTier.SECURITY_GOVERNANCE
    assert classify_risk(())[0] is RiskTier.SECURITY_GOVERNANCE
    assert classify_risk(("../untrusted",))[0] is RiskTier.SECURITY_GOVERNANCE


def test_submission_snapshots_are_immutable_and_sha_bound() -> None:
    proposer = identity("proposer")
    engine = ApprovalEngine(
        (worker("correct", Role.CORRECTNESS), worker("integrate", Role.INTEGRATION))
    )
    submitted = engine.submit(request(proposer))
    with pytest.raises(FrozenInstanceError):
        submitted.head_sha = SHA["head2"]  # type: ignore[misc]
    review = assignment(engine, submitted.submission_id, AssignmentPurpose.PRIMARY_REVIEW)
    with pytest.raises(ApprovalError, match="head SHA") as error:
        engine.record_review(
            submitted.submission_id,
            review.assignment_id,
            acting=review.identity,
            head_sha=SHA["head2"],
            verdict=Verdict.APPROVE,
            request_id="wrong-sha",
        )
    assert error.value.code == "stale_approval"


def test_goal_control_plane_submission_terminally_escalates_before_review() -> None:
    selection_secret = b"goal-control-plane-selection-secret"
    proposer = identity("proposer", vendor="openai")
    engine = ApprovalEngine(
        (
            worker("correct", Role.CORRECTNESS, vendor="anthropic"),
            worker("integrate", Role.INTEGRATION, vendor="anthropic"),
        ),
        selection_secret=selection_secret,
    )
    submitted = engine.submit(
        replace(
            request(proposer, paths=("src/agentic_task/approval.py",)),
            trusted_context=(
                ("coordination_metadata_paths_json", "[]"),
                ("goal_contract_sha256", "sha256:" + "1" * 64),
            ),
        )
    )

    assert submitted.risk_tier is RiskTier.SECURITY_GOVERNANCE
    assert engine.state(submitted.submission_id) is SubmissionState.HUMAN_ESCALATION_REQUIRED
    assert engine.human_escalation_reasons(submitted.submission_id) == (
        "security_or_legal",
    )
    assert engine.assignments(submitted.submission_id, current_only=True) == ()

    restored = ApprovalEngine.from_state(
        engine.export_state(), selection_secret=selection_secret
    )
    assert restored.state(submitted.submission_id) is SubmissionState.HUMAN_ESCALATION_REQUIRED
    with pytest.raises(ApprovalError) as blocked:
        restored.revise(
            submitted.submission_id,
            acting=proposer,
            head_sha=SHA["head2"],
        )
    assert blocked.value.code == "human_escalation_required"


def test_goal_review_limitation_terminally_escalates_and_cannot_be_retried() -> None:
    selection_secret = b"goal-limitation-selection-secret"
    proposer = identity("proposer", vendor="openai")
    engine = ApprovalEngine(
        (
            worker("correct", Role.CORRECTNESS, vendor="anthropic"),
            worker("integrate", Role.INTEGRATION, vendor="anthropic"),
        ),
        selection_secret=selection_secret,
    )
    submitted = engine.submit(
        replace(
            request(proposer),
            trusted_context=(
                ("coordination_metadata_paths_json", "[]"),
                ("goal_contract_sha256", "sha256:" + "1" * 64),
                ("policy_commit", "2" * 40),
                ("policy_hash", "3" * 64),
                ("required_ci_sha256", "4" * 64),
                ("reviewer_system_policy_sha256", REVIEWER_SYSTEM_POLICY_SHA256),
                ("reviewer_system_policy_version", REVIEWER_SYSTEM_POLICY_VERSION),
            ),
        )
    )
    review = assignment(engine, submitted.submission_id, AssignmentPurpose.PRIMARY_REVIEW)

    with pytest.raises(ApprovalError) as limited:
        engine.record_review(
            submitted.submission_id,
            review.assignment_id,
            acting=review.identity,
            head_sha=review.head_sha,
            verdict=Verdict.APPROVE,
            limitations=("Unable to establish one acceptance criterion.",),
            request_id="limited-review",
        )
    assert limited.value.code == "human_escalation_required"
    assert engine.state(submitted.submission_id) is SubmissionState.HUMAN_ESCALATION_REQUIRED
    assert engine.human_escalation_reasons(submitted.submission_id) == (
        "ambiguous_goal",
    )
    assert engine.assignments(submitted.submission_id, current_only=True) == ()

    restored = ApprovalEngine.from_state(
        engine.export_state(), selection_secret=selection_secret
    )
    with pytest.raises(ApprovalError):
        restored.record_review(
            submitted.submission_id,
            review.assignment_id,
            acting=review.identity,
            head_sha=review.head_sha,
            verdict=Verdict.APPROVE,
            request_id="retry-without-limitation",
        )
    assert restored.state(submitted.submission_id) is SubmissionState.HUMAN_ESCALATION_REQUIRED


def test_attestation_integrity_is_service_keyed() -> None:
    proposer = identity("proposer")
    registrations = (
        worker("correct", Role.CORRECTNESS),
        worker("integrate", Role.INTEGRATION),
    )
    tags: list[str] = []
    for secret in (b"a" * 32, b"b" * 32):
        engine = ApprovalEngine(registrations, selection_secret=secret)
        submitted = engine.submit(request(proposer))
        review = assignment(engine, submitted.submission_id, AssignmentPurpose.PRIMARY_REVIEW)
        attestation = engine.record_review(
            submitted.submission_id,
            review.assignment_id,
            acting=review.identity,
            head_sha=SHA["head"],
            verdict=Verdict.APPROVE,
            checks=("pytest",),
            evidence=("passed",),
            request_id="review-1",
        )
        tags.append(attestation.integrity_hash)
    assert len(tags[0]) == 64
    assert tags[0] != tags[1]


def test_service_selection_is_sticky_across_commit_grinding_and_session_rotation() -> None:
    proposer = identity("proposer")
    nonces = Nonces()
    engine = ApprovalEngine(
        (
            worker("correct-a", Role.CORRECTNESS),
            worker("correct-b", Role.CORRECTNESS),
            worker("integrate", Role.INTEGRATION),
        ),
        nonce_source=nonces,
    )
    submitted = engine.submit(request(proposer))
    first = assignment(engine, submitted.submission_id, AssignmentPurpose.PRIMARY_REVIEW)
    rotated = identity(
        "proposer",
        root=proposer.delegation_root_id,
        session="new-session",
        credential="new-credential",
    )
    engine.revise(submitted.submission_id, acting=rotated, head_sha=SHA["head2"])
    second = assignment(engine, submitted.submission_id, AssignmentPurpose.PRIMARY_REVIEW)
    assert first.identity.principal_id == second.identity.principal_id
    assert first.cohort_id == second.cohort_id
    assert nonces.calls == 1
    assert (
        len({event.nonce_commitment for event in engine.selection_audit(submitted.submission_id)})
        == 1
    )


def test_accepted_assignment_rebinds_live_session_without_changing_stable_authority() -> None:
    engine = ApprovalEngine(
        (
            worker("correct", Role.CORRECTNESS),
            worker("integrate", Role.INTEGRATION),
        ),
        selection_secret=b"assignment-rebind-secret" * 2,
    )
    submitted = engine.submit(request(identity("proposer")))
    selected = assignment(engine, submitted.submission_id, AssignmentPurpose.PRIMARY_REVIEW)
    scoped = engine.bind_assignment_credential(
        submitted.submission_id,
        selected.assignment_id,
        acting=selected.identity,
        credential_id="scoped-before-restart",
    )
    restarted_polling = replace(
        selected.identity,
        session_id="session-correct-restarted",
        credential_id="polling-correct-restarted",
    )
    rebound = engine.rebind_assignment_credential(
        submitted.submission_id,
        selected.assignment_id,
        acting=restarted_polling,
        previous_credential_id=scoped.identity.credential_id,
        credential_id="scoped-after-restart",
    )

    assert (
        rebound.assignment_id,
        rebound.worker_id,
        rebound.cohort_id,
        rebound.input_bundle_hash,
    ) == (
        selected.assignment_id,
        selected.worker_id,
        selected.cohort_id,
        selected.input_bundle_hash,
    )
    assert rebound.identity.session_id == "session-correct-restarted"
    assert rebound.identity.credential_id == "scoped-after-restart"
    with pytest.raises(ApprovalError, match="assignment-bound") as stale:
        engine.record_review(
            submitted.submission_id,
            rebound.assignment_id,
            acting=scoped.identity,
            head_sha=SHA["head"],
            verdict=Verdict.APPROVE,
            request_id="stale-old-session",
        )
    assert stale.value.code == "assignment_identity_mismatch"

    restored = ApprovalEngine.from_state(
        engine.export_state(),
        selection_secret=b"assignment-rebind-secret" * 2,
    )
    restored_assignment = assignment(
        restored,
        submitted.submission_id,
        AssignmentPurpose.PRIMARY_REVIEW,
    )
    assert restored_assignment == rebound
    reviewed = restored.record_review(
        submitted.submission_id,
        rebound.assignment_id,
        acting=rebound.identity,
        head_sha=SHA["head"],
        verdict=Verdict.APPROVE,
        request_id="review-after-restart",
    )
    assert reviewed.reviewer.session_id == "session-correct-restarted"


def test_assignment_rebind_rejects_constitutional_identity_swaps() -> None:
    engine = ApprovalEngine(
        (worker("correct", Role.CORRECTNESS), worker("integrate", Role.INTEGRATION))
    )
    submitted = engine.submit(request(identity("proposer")))
    selected = assignment(engine, submitted.submission_id, AssignmentPurpose.PRIMARY_REVIEW)
    scoped = engine.bind_assignment_credential(
        submitted.submission_id,
        selected.assignment_id,
        acting=selected.identity,
        credential_id="scoped-before-restart",
    )
    restarted = replace(
        selected.identity,
        session_id="session-correct-restarted",
        credential_id="polling-correct-restarted",
    )
    stable = ConstitutionalIdentity.from_agent(
        selected.identity,
        roles=(Role.CORRECTNESS.value,),
    )
    assert stable.matches(restarted)
    assert stable.matches(replace(restarted, model="new-model-in-configured-family"))

    for field, value in (
        ("principal_id", "other-principal"),
        ("delegation_root_id", "other-root"),
        ("delegation_lineage", ("other-parent",)),
        ("device_id", "other-device"),
        ("runtime", "other-runtime"),
        ("model_family", "other-family"),
    ):
        with pytest.raises(ApprovalError) as rejected:
            engine.rebind_assignment_credential(
                submitted.submission_id,
                selected.assignment_id,
                acting=replace(restarted, **{field: value}),
                previous_credential_id=scoped.identity.credential_id,
                credential_id=f"scoped-after-{field}",
            )
        assert rejected.value.code == "assignment_identity_mismatch"


def test_duplicate_task_requires_revision_of_the_sticky_lineage() -> None:
    proposer = identity("proposer")
    nonces = Nonces()
    engine = ApprovalEngine(
        (
            worker("correct-a", Role.CORRECTNESS),
            worker("correct-b", Role.CORRECTNESS),
            worker("integrate", Role.INTEGRATION),
        ),
        nonce_source=nonces,
    )
    submitted = engine.submit(request(proposer))
    selected = assignment(engine, submitted.submission_id, AssignmentPurpose.PRIMARY_REVIEW)
    with pytest.raises(ApprovalError) as duplicate:
        engine.submit(request(proposer, head=SHA["head2"]))
    assert duplicate.value.code == "revision_required"

    revised = engine.revise(
        submitted.submission_id,
        acting=proposer,
        head_sha=SHA["head2"],
    )
    reselection = assignment(engine, revised.submission_id, AssignmentPurpose.PRIMARY_REVIEW)
    assert revised.lineage_id == submitted.lineage_id == submitted.submission_id
    assert reselection.worker_id == selected.worker_id
    assert reselection.cohort_id == selected.cohort_id
    assert nonces.calls == 1


def test_assignment_input_bundle_is_content_hashed_and_verified_on_restore() -> None:
    proposer = identity("proposer")
    engine = ApprovalEngine(
        (worker("correct", Role.CORRECTNESS), worker("integrate", Role.INTEGRATION)),
        selection_secret=b"bundle-integrity-secret" * 2,
    )
    submitted = engine.submit(
        replace(
            request(proposer),
            trusted_context=(
                ("claim_id", "claim-1"),
                ("fencing_token", "7"),
                ("handoff_id", "handoff-1"),
                ("handoff_summary_sha256", "1" * 64),
                ("policy_commit", "2" * 40),
                ("policy_hash", "3" * 64),
                ("verification_evidence_json", '{"results":{"passed":true}}'),
                ("verification_evidence_sha256", "4" * 64),
            ),
        )
    )
    review = assignment(engine, submitted.submission_id, AssignmentPurpose.PRIMARY_REVIEW)
    bundle = engine.assignment_input_bundle(submitted.submission_id, review.assignment_id)
    assert bundle["checkout"]["head_sha"] == SHA["head"]
    assert bundle["diff"]["changed_paths"] == ["src/planner/core.py"]
    assert bundle["deterministic_verification"]["evidence"] == {"results": {"passed": True}}
    assert "prompt" not in json.dumps(bundle).lower()

    record = engine._records[submitted.submission_id]
    record.assignments[review.assignment_id] = replace(review, input_bundle_hash="0" * 64)
    with pytest.raises(ApprovalError) as tampered:
        ApprovalEngine.from_state(
            engine.export_state(),
            selection_secret=b"bundle-integrity-secret" * 2,
        )
    assert tampered.value.code == "input_bundle_integrity_failure"


def test_expired_assignments_reconcile_once_then_block_capacity() -> None:
    proposer = identity("proposer")
    clock = Clock()
    engine = ApprovalEngine(
        (
            worker("correct-a", Role.CORRECTNESS),
            worker("correct-b", Role.CORRECTNESS),
            worker("integrate", Role.INTEGRATION),
        ),
        clock=clock,
        assignment_ttl=timedelta(seconds=1),
    )
    submitted = engine.submit(request(proposer))
    first = assignment(engine, submitted.submission_id, AssignmentPurpose.PRIMARY_REVIEW)
    clock.advance(timedelta(seconds=2))
    reconciled = engine.reconcile_expired_assignments(submitted.submission_id)
    assert len(reconciled) == 1
    second = reconciled[0].replacement_assignment
    assert second is not None and second.worker_id != first.worker_id
    clock.advance(timedelta(seconds=2))
    blocked = engine.reconcile_expired_assignments(submitted.submission_id)
    assert len(blocked) == 1
    assert blocked[0].replacement_assignment is None
    assert engine.state(submitted.submission_id) is SubmissionState.BLOCKED_CAPACITY


def test_restart_round_trip_preserves_authority_without_exporting_secret() -> None:
    proposer = identity("proposer")
    secret = b"service-secret" * 3
    engine = ApprovalEngine(
        (
            worker("correct", Role.CORRECTNESS),
            worker("integrate", Role.INTEGRATION),
        ),
        selection_secret=secret,
    )
    submitted = engine.submit(request(proposer))
    approve_primary(engine, submitted.submission_id)
    state = engine.export_state()
    encoded = json.dumps(state, sort_keys=True)
    assert secret.hex() not in encoded

    restored = ApprovalEngine.from_state(state, selection_secret=secret)
    assert restored.submission(submitted.submission_id) == engine.submission(
        submitted.submission_id
    )
    assert restored.state(submitted.submission_id) is SubmissionState.INTEGRATION_PENDING
    current = restored.assignments(submitted.submission_id, current_only=True)
    assert any(item.purpose is AssignmentPurpose.INTEGRATION for item in current)


def test_restarted_proposer_and_delegated_child_are_ineligible_reviewers() -> None:
    proposer = identity("proposer", root="workstream")
    restarted = WorkerRegistration(
        "restarted",
        identity(
            "proposer",
            root="workstream",
            session="rotated",
            credential="rotated",
        ),
        frozenset((Role.CORRECTNESS,)),
    )
    child = WorkerRegistration(
        "child",
        identity("child", root="workstream", lineage=("proposer",)),
        frozenset((Role.CORRECTNESS,)),
    )
    independent = worker("independent", Role.CORRECTNESS)
    engine = ApprovalEngine((restarted, child, independent, worker("integrate", Role.INTEGRATION)))
    submitted = engine.submit(request(proposer))
    chosen = assignment(engine, submitted.submission_id, AssignmentPurpose.PRIMARY_REVIEW)
    assert chosen.worker_id == independent.worker_id


def test_high_risk_quorum_requires_independent_model_families() -> None:
    proposer = identity("proposer")
    correction = worker("correct", Role.CORRECTNESS, family="family-a")
    sybil_security = worker(
        "security-sybil",
        Role.SECURITY,
        root=correction.identity.delegation_root_id,
        family="family-b",
    )
    correlated_security = worker("security-correlated", Role.SECURITY, family="family-a")
    independent_security = worker("security-good", Role.SECURITY, family="family-b")
    engine = ApprovalEngine(
        (
            correction,
            sybil_security,
            correlated_security,
            independent_security,
            worker("integrate", Role.INTEGRATION),
        ),
        allowed_model_families=("family-a", "family-b"),
    )
    submitted = engine.submit(request(proposer, paths=(".agents/agent-governance.json",)))
    correctness = assignment(
        engine, submitted.submission_id, AssignmentPurpose.PRIMARY_REVIEW, Role.CORRECTNESS
    )
    security = assignment(
        engine, submitted.submission_id, AssignmentPurpose.PRIMARY_REVIEW, Role.SECURITY
    )
    assert correctness.identity.delegation_root_id != security.identity.delegation_root_id
    assert correctness.identity.model_family != security.identity.model_family
    approve_primary(engine, submitted.submission_id, Role.CORRECTNESS)
    approve_primary(engine, submitted.submission_id, Role.SECURITY)
    assert engine.state(submitted.submission_id) is SubmissionState.INTEGRATION_PENDING


def test_high_risk_blocks_when_model_diversity_is_unavailable() -> None:
    proposer = identity("proposer")
    engine = ApprovalEngine(
        (
            worker("correct", Role.CORRECTNESS, family="same"),
            worker("security", Role.SECURITY, family="same"),
        )
    )
    submitted = engine.submit(request(proposer, paths=("hooks/pre-commit",)))
    assert engine.state(submitted.submission_id) is SubmissionState.BLOCKED_CAPACITY
    assert not engine.assignments(submitted.submission_id)


def test_one_capacity_reassignment_then_blocks_without_quorum_weakening() -> None:
    proposer = identity("proposer")
    engine = ApprovalEngine(
        (
            worker("correct-a", Role.CORRECTNESS),
            worker("correct-b", Role.CORRECTNESS),
            worker("integrate", Role.INTEGRATION),
        )
    )
    submitted = engine.submit(request(proposer))
    first = assignment(engine, submitted.submission_id, AssignmentPurpose.PRIMARY_REVIEW)
    second = engine.record_capacity_failure(submitted.submission_id, first.assignment_id)
    assert second is not None and second.worker_id != first.worker_id
    assert engine.record_capacity_failure(submitted.submission_id, second.assignment_id) is None
    assert engine.state(submitted.submission_id) is SubmissionState.BLOCKED_CAPACITY


def test_dismissed_blocker_gets_one_fresh_replacement_then_quorum() -> None:
    proposer = identity("proposer")
    engine = ApprovalEngine(
        (
            worker("correct-a", Role.CORRECTNESS),
            worker("correct-b", Role.CORRECTNESS),
            worker("judge", Role.ADJUDICATOR),
            worker("integrate", Role.INTEGRATION),
        )
    )
    submitted = engine.submit(request(proposer))
    original = assignment(engine, submitted.submission_id, AssignmentPurpose.PRIMARY_REVIEW)
    engine.record_review(
        submitted.submission_id,
        original.assignment_id,
        acting=original.identity,
        head_sha=SHA["head"],
        verdict=Verdict.REJECT,
        findings=(ReviewFinding("bug-1", "The empty-input path raises instead of returning."),),
        request_id="reject-1",
    )
    judge = engine.request_adjudication(
        submitted.submission_id,
        acting=proposer,
        disputed_finding_ids=("bug-1",),
        counterevidence=("isolated regression output",),
    )
    judge_bundle = engine.assignment_input_bundle(submitted.submission_id, judge.assignment_id)
    assert judge_bundle["workflow"]["dispute"] == {
        "finding_ids": ["bug-1"],
        "counterevidence_sha256": engine._records[submitted.submission_id].counterevidence_hash,
        "counterevidence": ["isolated regression output"],
    }
    assert judge_bundle["workflow"]["reviews"][0]["findings"][0]["finding_id"] == "bug-1"
    engine.record_adjudication(
        submitted.submission_id,
        judge.assignment_id,
        acting=judge.identity,
        head_sha=SHA["head"],
        decisions={"bug-1": AdjudicationDecision.DISMISS},
        request_id="adjudicate-1",
    )
    assert (
        engine.assignment_input_bundle(submitted.submission_id, judge.assignment_id) == judge_bundle
    )
    replacement = assignment(engine, submitted.submission_id, AssignmentPurpose.REPLACEMENT_REVIEW)
    replacement_bundle = engine.assignment_input_bundle(
        submitted.submission_id, replacement.assignment_id
    )
    assert replacement_bundle["workflow"]["adjudication"]["decisions"] == [["bug-1", "dismiss"]]
    assert replacement.identity.principal_id != original.identity.principal_id
    assert replacement.identity.principal_id != judge.identity.principal_id
    engine.record_review(
        submitted.submission_id,
        replacement.assignment_id,
        acting=replacement.identity,
        head_sha=SHA["head"],
        verdict=Verdict.APPROVE,
        checks=("pytest",),
        evidence=("pass",),
        request_id="replacement-approve",
    )
    assert engine.state(submitted.submission_id) is SubmissionState.INTEGRATION_PENDING
    with pytest.raises(ApprovalError) as repeated:
        engine.request_adjudication(
            submitted.submission_id,
            acting=proposer,
            disputed_finding_ids=("bug-1",),
            counterevidence=("again",),
        )
    assert repeated.value.code == "adjudication_not_available"


def test_sustained_blocker_is_terminal_and_cannot_be_resampled() -> None:
    proposer = identity("proposer")
    engine = ApprovalEngine(
        (
            worker("correct", Role.CORRECTNESS),
            worker("judge", Role.ADJUDICATOR),
            worker("integrate", Role.INTEGRATION),
        )
    )
    submitted = engine.submit(request(proposer))
    review = assignment(engine, submitted.submission_id, AssignmentPurpose.PRIMARY_REVIEW)
    engine.record_review(
        submitted.submission_id,
        review.assignment_id,
        acting=review.identity,
        head_sha=SHA["head"],
        verdict=Verdict.REJECT,
        findings=(ReviewFinding("bug", "The verified result contradicts the contract."),),
        request_id="reject",
    )
    judge = engine.request_adjudication(
        submitted.submission_id,
        acting=proposer,
        disputed_finding_ids=("bug",),
        counterevidence=("counter",),
    )
    engine.record_adjudication(
        submitted.submission_id,
        judge.assignment_id,
        acting=judge.identity,
        head_sha=SHA["head"],
        decisions={"bug": AdjudicationDecision.SUSTAIN},
        request_id="sustain",
    )
    assert engine.state(submitted.submission_id) is SubmissionState.BLOCKED_QUORUM
    with pytest.raises(ApprovalError):
        engine.request_adjudication(
            submitted.submission_id,
            acting=proposer,
            disputed_finding_ids=("bug",),
            counterevidence=("retry",),
        )


def test_head_revision_invalidates_attestations_but_keeps_replacement_slot() -> None:
    proposer = identity("proposer")
    nonces = Nonces()
    engine = ApprovalEngine(
        (
            worker("correct-a", Role.CORRECTNESS),
            worker("correct-b", Role.CORRECTNESS),
            worker("judge", Role.ADJUDICATOR),
            worker("integrate", Role.INTEGRATION),
        ),
        nonce_source=nonces,
    )
    submitted = engine.submit(request(proposer))
    initial = assignment(engine, submitted.submission_id, AssignmentPurpose.PRIMARY_REVIEW)
    other = next(
        item
        for item in engine._workers.values()  # test the selected pool outcome, not a proposer choice
        if Role.CORRECTNESS in item.roles and item.worker_id != initial.worker_id
    )
    replacement = engine.record_capacity_failure(submitted.submission_id, initial.assignment_id)
    assert replacement is not None and replacement.worker_id == other.worker_id
    engine.revise(submitted.submission_id, acting=proposer, head_sha=SHA["head2"])
    revised = assignment(engine, submitted.submission_id, AssignmentPurpose.PRIMARY_REVIEW)
    assert revised.worker_id == replacement.worker_id
    with pytest.raises(ApprovalError) as stale:
        engine.record_review(
            submitted.submission_id,
            replacement.assignment_id,
            acting=replacement.identity,
            head_sha=SHA["head"],
            verdict=Verdict.APPROVE,
            request_id="stale",
        )
    assert stale.value.code == "stale_assignment"
    assert nonces.calls == 1


def test_target_movement_invalidates_merge_authorization_and_repeats_integration() -> None:
    proposer = identity("proposer")
    engine = ApprovalEngine(
        (
            worker("correct", Role.CORRECTNESS),
            worker("integrate", Role.INTEGRATION),
            worker("monitor", Role.MONITOR),
        ),
        nonce_source=Nonces(),
    )
    submitted = engine.submit(request(proposer))
    old_integration, old_authorization = reach_merge_authorization(engine, submitted.submission_id)
    new_integration = engine.target_moved(submitted.submission_id, SHA["target2"])
    assert new_integration.identity.principal_id == old_integration.identity.principal_id
    assert engine.state(submitted.submission_id) is SubmissionState.INTEGRATION_PENDING
    with pytest.raises(ApprovalError) as stale:
        engine.record_merge(
            submitted.submission_id,
            old_authorization.authorization_id,
            old_integration.assignment_id,
            acting=old_integration.identity,
            observed_head_sha=SHA["head"],
            observed_target_sha=SHA["target"],
            merge_commit_sha=SHA["merge"],
        )
    assert stale.value.code == "authorization_invalid"


def test_divergent_merge_commit_reissues_integration_after_merge_race() -> None:
    proposer = identity("proposer")
    engine = ApprovalEngine(
        (
            worker("correct", Role.CORRECTNESS),
            worker("integrate", Role.INTEGRATION),
            worker("monitor", Role.MONITOR),
        ),
        nonce_source=Nonces(),
    )
    submitted = engine.submit(request(proposer))
    integration, authorization = reach_merge_authorization(engine, submitted.submission_id)
    divergent = "3" * 40
    with pytest.raises(ApprovalError) as race:
        engine.record_merge(
            submitted.submission_id,
            authorization.authorization_id,
            integration.assignment_id,
            acting=integration.identity,
            observed_head_sha=SHA["head"],
            observed_target_sha=SHA["target"],
            merge_commit_sha=divergent,
        )
    assert race.value.code == "merge_race"
    assert engine.state(submitted.submission_id) is SubmissionState.INTEGRATION_PENDING
    reissued = assignment(engine, submitted.submission_id, AssignmentPurpose.INTEGRATION)
    assert reissued.assignment_id != integration.assignment_id
    assert reissued.identity.principal_id == integration.identity.principal_id
    engine.record_integration(
        submitted.submission_id,
        reissued.assignment_id,
        acting=reissued.identity,
        head_sha=SHA["head"],
        target_sha=SHA["target"],
        prospective_merge_sha=divergent,
        approved=True,
        checks=("merge tests",),
        evidence=("isolated result",),
        worker_verification=worker_verification(divergent),
        request_id="integrate-2",
    )
    renewed = engine.authorize_merge(
        submitted.submission_id,
        reissued.assignment_id,
        acting=reissued.identity,
        head_sha=SHA["head"],
        target_sha=SHA["target"],
        prospective_merge_sha=divergent,
    )
    merge = engine.record_merge(
        submitted.submission_id,
        renewed.authorization_id,
        reissued.assignment_id,
        acting=reissued.identity,
        observed_head_sha=SHA["head"],
        observed_target_sha=SHA["target"],
        merge_commit_sha=divergent,
    )
    assert merge.merge_commit_sha == divergent
    assert engine.state(submitted.submission_id) is SubmissionState.MONITORING


def test_merge_authorization_is_exact_short_lived_and_single_use() -> None:
    proposer = identity("proposer")
    clock = Clock()
    engine = ApprovalEngine(
        (
            worker("correct", Role.CORRECTNESS),
            worker("integrate", Role.INTEGRATION),
            worker("monitor", Role.MONITOR),
        ),
        clock=clock,
        nonce_source=Nonces(),
    )
    submitted = engine.submit(request(proposer))
    integration, authorization = reach_merge_authorization(engine, submitted.submission_id)
    merge = engine.record_merge(
        submitted.submission_id,
        authorization.authorization_id,
        integration.assignment_id,
        acting=integration.identity,
        observed_head_sha=SHA["head"],
        observed_target_sha=SHA["target"],
        merge_commit_sha=SHA["merge"],
    )
    assert merge.merge_commit_sha == SHA["merge"]
    assert engine.state(submitted.submission_id) is SubmissionState.MONITORING
    monitor = assignment(engine, submitted.submission_id, AssignmentPurpose.MONITOR)
    assert monitor.target_sha == SHA["merge"]
    assert engine.assignment_input_bundle(submitted.submission_id, monitor.assignment_id)[
        "checkout"
    ]["target_sha"] == SHA["merge"]
    with pytest.raises(ApprovalError) as reused:
        engine.record_merge(
            submitted.submission_id,
            authorization.authorization_id,
            integration.assignment_id,
            acting=integration.identity,
            observed_head_sha=SHA["head"],
            observed_target_sha=SHA["target"],
            merge_commit_sha=SHA["merge"],
        )
    assert reused.value.code == "authorization_used"


def test_expired_review_cannot_authorize_merge() -> None:
    proposer = identity("proposer")
    clock = Clock()
    engine = ApprovalEngine(
        (worker("correct", Role.CORRECTNESS), worker("integrate", Role.INTEGRATION)),
        clock=clock,
        attestation_ttl=timedelta(seconds=1),
    )
    submitted = engine.submit(request(proposer))
    approve_primary(engine, submitted.submission_id)
    integration = assignment(engine, submitted.submission_id, AssignmentPurpose.INTEGRATION)
    engine.record_integration(
        submitted.submission_id,
        integration.assignment_id,
        acting=integration.identity,
        head_sha=SHA["head"],
        target_sha=SHA["target"],
        prospective_merge_sha=SHA["merge"],
        approved=True,
        checks=("tests",),
        evidence=("pass",),
        worker_verification=worker_verification(),
        request_id="integration",
    )
    clock.advance(timedelta(seconds=2))
    with pytest.raises(ApprovalError) as expired:
        engine.authorize_merge(
            submitted.submission_id,
            integration.assignment_id,
            acting=integration.identity,
            head_sha=SHA["head"],
            target_sha=SHA["target"],
            prospective_merge_sha=SHA["merge"],
        )
    assert expired.value.code == "stale_approval"


def test_qualifying_monitor_signal_routes_revert_to_terminal_human_escalation() -> None:
    proposer = identity("proposer")
    engine = ApprovalEngine(
        (
            worker("correct", Role.CORRECTNESS),
            worker("integrate", Role.INTEGRATION),
            worker("monitor", Role.MONITOR),
            worker("rollback", Role.ROLLBACK),
            worker("revert-review", Role.CORRECTNESS),
        ),
        nonce_source=Nonces(),
    )
    submitted = engine.submit(request(proposer))
    integration, authorization = reach_merge_authorization(engine, submitted.submission_id)
    engine.record_merge(
        submitted.submission_id,
        authorization.authorization_id,
        integration.assignment_id,
        acting=integration.identity,
        observed_head_sha=SHA["head"],
        observed_target_sha=SHA["target"],
        merge_commit_sha=SHA["merge"],
    )
    monitor = assignment(engine, submitted.submission_id, AssignmentPurpose.MONITOR)
    monitor_bundle = engine.assignment_input_bundle(submitted.submission_id, monitor.assignment_id)
    assert monitor_bundle["workflow"]["merge"]["merge_commit_sha"] == SHA["merge"]
    monitor_attestation = engine.record_monitor_signal(
        submitted.submission_id,
        monitor.assignment_id,
        acting=monitor.identity,
        signal=MonitorSignal.REQUIRED_CI_FAILURE,
        evidence=("required job failed",),
        request_id="monitor-failure",
    )
    assert monitor_attestation.signal is MonitorSignal.REQUIRED_CI_FAILURE
    assert (
        engine.assignment_input_bundle(submitted.submission_id, monitor.assignment_id)
        == monitor_bundle
    )
    assert engine.state(submitted.submission_id) is SubmissionState.HUMAN_ESCALATION_REQUIRED
    assert engine.human_escalation_reasons(submitted.submission_id) == (
        "destructive_action",
    )
    assert engine.assignments(submitted.submission_id, current_only=True) == ()
    with pytest.raises(ApprovalError) as monitor_cannot_revert:
        engine.propose_revert(
            submitted.submission_id,
            monitor.assignment_id,
            acting=monitor.identity,
            head_sha=SHA["revert"],
            base_sha=SHA["merge"],
            target_sha=SHA["merge"],
            paths=("src/planner/core.py",),
            evidence=EvidenceStatus(),
            reason="regression",
        )
    assert monitor_cannot_revert.value.code == "human_escalation_required"


def test_assignment_identity_rejects_copied_session_or_relabeling() -> None:
    proposer = identity("proposer")
    engine = ApprovalEngine(
        (worker("correct", Role.CORRECTNESS), worker("integrate", Role.INTEGRATION))
    )
    submitted = engine.submit(request(proposer))
    review = assignment(engine, submitted.submission_id, AssignmentPurpose.PRIMARY_REVIEW)
    impostor = identity(
        "other-principal",
        root="other-root",
        session=review.identity.session_id,
        credential=review.identity.credential_id,
    )
    with pytest.raises(ApprovalError) as rejected:
        engine.record_review(
            submitted.submission_id,
            review.assignment_id,
            acting=impostor,
            head_sha=SHA["head"],
            verdict=Verdict.APPROVE,
            request_id="impersonate",
        )
    assert rejected.value.code == "assignment_identity_mismatch"


def test_vendor_swap_alone_never_creates_independence() -> None:
    base = identity("agent", vendor="openai")
    relabeled = replace(
        base, vendor="anthropic", runtime="claude", model="model-b"
    )
    assert not _independent(base, relabeled)
    assert not _independent(base, relabeled, require_model_diversity=True)


def test_shared_delegation_root_defeats_independence_despite_vendor_swap() -> None:
    a = identity("agent-a", root="shared-root", vendor="openai")
    b = identity("agent-b", root="shared-root", vendor="anthropic", family="family-b")
    assert not _independent(a, b)


def test_shared_principal_defeats_independence_despite_vendor_swap() -> None:
    a = identity("agent-a", vendor="openai")
    b = replace(
        identity("agent-b", vendor="anthropic", family="family-b"),
        principal_id=a.principal_id,
    )
    assert not _independent(a, b)


def test_delegation_lineage_overlap_defeats_independence_despite_vendor_swap() -> None:
    a = identity("agent-a", vendor="openai")
    b = identity(
        "agent-b", vendor="anthropic", family="family-b", lineage=(a.principal_id,)
    )
    assert not _independent(a, b)


def test_shared_session_defeats_independence_despite_vendor_swap() -> None:
    a = identity("agent-a", vendor="openai")
    b = identity(
        "agent-b", vendor="anthropic", family="family-b", session=a.session_id
    )
    assert not _independent(a, b)


def test_shared_credential_defeats_independence_despite_vendor_swap() -> None:
    a = identity("agent-a", vendor="openai")
    b = identity(
        "agent-b", vendor="anthropic", family="family-b", credential=a.credential_id
    )
    assert not _independent(a, b)


def test_shared_device_and_model_family_defeat_independence_despite_vendor_swap() -> None:
    a = identity("agent-a", vendor="openai")
    b = replace(
        identity("agent-b", vendor="anthropic"),
        device_id=a.device_id,
    )
    assert a.model_family == b.model_family
    assert not _independent(a, b)
    across_families = replace(b, model_family="family-b", model="model-family-b")
    assert _independent(a, across_families)


def test_shared_model_family_defeats_high_risk_independence_despite_vendor_swap() -> None:
    a = identity("agent-a", vendor="openai")
    b = identity("agent-b", vendor="anthropic")
    assert a.model_family == b.model_family
    assert not _independent(a, b, require_model_diversity=True)


def test_same_vendor_reviewer_is_never_eligible_for_goal_mode_review() -> None:
    proposer = identity("proposer", vendor="openai")
    engine = ApprovalEngine(
        (
            worker("correct", Role.CORRECTNESS, vendor="openai"),
            worker("integrate", Role.INTEGRATION, vendor="anthropic"),
        ),
    )
    submitted = engine.submit(
        replace(
            request(proposer),
            trusted_context=(
                ("coordination_metadata_paths_json", "[]"),
                ("goal_contract_sha256", "sha256:" + "1" * 64),
                ("policy_commit", "2" * 40),
                ("policy_hash", "3" * 64),
                ("required_ci_sha256", "4" * 64),
                ("reviewer_system_policy_sha256", REVIEWER_SYSTEM_POLICY_SHA256),
                ("reviewer_system_policy_version", REVIEWER_SYSTEM_POLICY_VERSION),
            ),
        )
    )
    # The only correctness reviewer shares the proposer's vendor, so goal-mode
    # selection must refuse it instead of treating vendor labels as identity.
    assert engine.assignments(submitted.submission_id, current_only=True) == ()
    assert engine.state(submitted.submission_id) is SubmissionState.BLOCKED_CAPACITY


def test_unverified_vendor_reviewer_cannot_satisfy_cross_vendor_review() -> None:
    proposer = identity("proposer", vendor="openai")
    engine = ApprovalEngine(
        (
            worker("correct", Role.CORRECTNESS, vendor=""),
            worker("integrate", Role.INTEGRATION, vendor="anthropic"),
        ),
    )
    submitted = engine.submit(
        replace(
            request(proposer),
            trusted_context=(
                ("coordination_metadata_paths_json", "[]"),
                ("goal_contract_sha256", "sha256:" + "1" * 64),
                ("policy_commit", "2" * 40),
                ("policy_hash", "3" * 64),
                ("required_ci_sha256", "4" * 64),
                ("reviewer_system_policy_sha256", REVIEWER_SYSTEM_POLICY_SHA256),
                ("reviewer_system_policy_version", REVIEWER_SYSTEM_POLICY_VERSION),
            ),
        )
    )
    assert engine.assignments(submitted.submission_id, current_only=True) == ()
    assert engine.state(submitted.submission_id) is SubmissionState.BLOCKED_CAPACITY
