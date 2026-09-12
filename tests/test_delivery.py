from __future__ import annotations

import copy
import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import urlsplit

import pytest

from agentic_task.approval import AgentIdentity, ApprovalEngine
from agentic_task.auth import CredentialIssuer, CredentialVerifier
from agentic_task.coordination import InMemoryCoordinationBackend
from agentic_task.delivery import (
    DELIVERY_REQUEST_SCHEMA,
    DeliveryError,
    DeliveryGatewayError,
    DeliveryObservationRequest,
    DeliverySubmissionRequest,
    DurableDeliveryOutbox,
    DurableRuntimeWatcher,
    ObservedDeliveryArtifact,
    SubmittedDeliveryArtifact,
    validate_delivery_request,
)
from agentic_task.governance_backend import GovernanceCoordinationBackend
from agentic_task.remote import (
    BearerCredential,
    HTTPRequest,
    HTTPResponse,
    OPERATION_PATHS,
    READ_ONLY_OPERATIONS,
    RemoteCoordinationBackend,
)
from agentic_task.service import CoordinationASGIApp, ROLE_SCOPES


PROJECT = "example-consumer-pilot"
REMOTE = "https://github.com/TobiasEdman/example-consumer"
SHA = "b" * 40
GOAL_DIGEST = "c" * 64
SIGNING_KEY = b"delivery-test-signing-key-0000000000000000"


class Clock:
    def __init__(self) -> None:
        self.value = datetime(2026, 8, 29, 12, tzinfo=timezone.utc)

    def __call__(self) -> datetime:
        return self.value

    def advance(self, seconds: int) -> None:
        self.value += timedelta(seconds=seconds)


def sender(
    name: str = "sender", *, runtime: str = "codex", session: str | None = None
) -> dict[str, str]:
    return {
        "runtime": runtime,
        "agent_principal_id": f"agent-{name}",
        "human_principal_id": f"human-{name}",
        "delegation_root_id": f"root-{name}",
        "session_id": session or f"session-{name}",
        "credential_id": f"credential-{name}",
    }


def payload() -> dict[str, str]:
    return {
        "pointer": "agentic-artifact://example-consumer/reviews/review-17",
        "artifact_id": "review-17",
        "artifact_sha": SHA,
        "goal_digest": GOAL_DIGEST,
    }


def github_receiver() -> dict[str, str]:
    return {"type": "github", "repository_id": "1000000001"}


def runtime_receiver() -> dict[str, str]:
    return {
        "type": "runtime",
        "runtime": "claude",
        "runtime_principal": "agent-receiver",
        "runtime_session": "session-receiver",
    }


class FakeGateway:
    supported_kinds = frozenset({"github_comment", "github_review", "github_merge"})

    def __init__(self) -> None:
        self.submissions: list[DeliverySubmissionRequest] = []
        self.observations: list[DeliveryObservationRequest] = []
        self.remote: dict[str, SubmittedDeliveryArtifact] = {}
        self.visible = False
        self.lose_first_response = False
        self.always_fail = False
        self.forge_observation = False

    def submit(self, request: DeliverySubmissionRequest) -> SubmittedDeliveryArtifact:
        self.submissions.append(request)
        if self.always_fail:
            raise DeliveryGatewayError("github_offline")
        artifact = self.remote.setdefault(
            request.delivery_id,
            SubmittedDeliveryArtifact(
                artifact_id=f"github-review:{len(self.remote) + 100}",
                artifact_sha=request.payload["artifact_sha"],
            ),
        )
        if self.lose_first_response and len(self.submissions) == 1:
            raise DeliveryGatewayError("github_response_lost")
        return artifact

    def observe(self, request: DeliveryObservationRequest) -> ObservedDeliveryArtifact | None:
        self.observations.append(request)
        if not self.visible:
            return None
        artifact = self.remote[request.delivery_id]
        if self.forge_observation:
            return ObservedDeliveryArtifact(
                artifact_id=artifact.artifact_id,
                artifact_sha="d" * 40,
            )
        return ObservedDeliveryArtifact(
            artifact_id=artifact.artifact_id,
            artifact_sha=artifact.artifact_sha,
        )


def outbox(
    clock: Clock, gateway: FakeGateway | None = None, *, max_failures: int = 5
) -> DurableDeliveryOutbox:
    return DurableDeliveryOutbox(
        signing_key=SIGNING_KEY,
        gateway=gateway,
        ttl_seconds=600,
        max_failures=max_failures,
        retry_base_seconds=1,
        max_log_events=100,
    )


def requested(
    box: DurableDeliveryOutbox,
    clock: Clock,
    *,
    delivery_kind: str = "github_review",
    receiver: Mapping[str, str] | None = None,
    actor: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    return box.request(
        project_id=PROJECT,
        delivery_kind=delivery_kind,
        receiver=receiver or github_receiver(),
        payload=payload(),
        sender=actor or sender(),
        now=clock(),
    )


def test_canonical_schema_is_pointer_only_and_uses_one_forbidden_key_policy() -> None:
    assert DELIVERY_REQUEST_SCHEMA["additionalProperties"] is False
    kind, receiver, exact_payload = validate_delivery_request(
        {
            "delivery_kind": "github_review",
            "receiver": github_receiver(),
            "payload": payload(),
        }
    )
    assert kind == "github_review"
    assert receiver == github_receiver()
    assert exact_payload == payload()

    for mutation in (
        {"approved": True},
        {"from": "agent-forged"},
        {"verdict": "approve"},
    ):
        invalid = {
            "delivery_kind": "github_review",
            "receiver": github_receiver(),
            "payload": {**payload(), **mutation},
        }
        with pytest.raises(DeliveryError, match="cannot carry") as captured:
            validate_delivery_request(invalid)
        assert captured.value.code == "forbidden_delivery_key"

    with pytest.raises(DeliveryError, match="without query or fragment"):
        validate_delivery_request(
            {
                "delivery_kind": "github_review",
                "receiver": github_receiver(),
                "payload": {
                    **payload(),
                    "pointer": "https://artifacts.example/review#sha-forged",
                },
            }
        )


@pytest.mark.parametrize("delivery_kind", ("github_review", "github_comment", "github_merge"))
def test_github_delivery_requires_returned_identity_refetch_and_observation_before_ack(
    delivery_kind: str,
) -> None:
    clock = Clock()
    gateway = FakeGateway()
    box = outbox(clock, gateway)
    record = requested(box, clock, delivery_kind=delivery_kind)

    assert record["state"] == "requested"
    assert record["intent_recorded"] is True
    assert record["github_posted"] is False
    assert record["payload_trust"] == "untrusted_artifact_reference"
    with pytest.raises(DeliveryError) as early_ack:
        box.acknowledge(
            delivery_id=record["delivery_id"],
            signature=record["signature"],
            actor=sender(),
            now=clock(),
        )
    assert early_ack.value.code == "delivery_not_observed"

    submitted = box.submit(
        delivery_id=record["delivery_id"],
        signature=record["signature"],
        actor=sender(),
        now=clock(),
    )
    assert submitted["state"] == "submitted"
    assert submitted["github_posted"] is True
    assert submitted["github_post_verified"] is False
    assert gateway.submissions[0].payload == payload()
    assert not hasattr(gateway.submissions[0], "approval")

    not_visible = box.observe(
        delivery_id=record["delivery_id"],
        signature=record["signature"],
        actor=sender(),
        now=clock(),
    )
    assert not_visible["state"] == "submitted"
    assert not_visible["last_error"] == "delivery_not_externally_observed"
    with pytest.raises(DeliveryError) as still_early:
        box.acknowledge(
            delivery_id=record["delivery_id"],
            signature=record["signature"],
            actor=sender(),
            now=clock(),
        )
    assert still_early.value.code == "delivery_not_observed"

    clock.advance(1)
    gateway.visible = True
    observed = box.observe(
        delivery_id=record["delivery_id"],
        signature=record["signature"],
        actor=sender(),
        now=clock(),
    )
    assert observed["state"] == "externally_observed"
    assert observed["github_post_verified"] is True
    assert gateway.observations[-1].expected_artifact_id == submitted["external_artifact_id"]
    assert gateway.observations[-1].expected_artifact_sha == SHA

    acknowledged = box.acknowledge(
        delivery_id=record["delivery_id"],
        signature=record["signature"],
        actor=sender(),
        now=clock(),
    )
    assert acknowledged["state"] == "acknowledged"


def test_lost_response_retries_idempotently_and_forged_or_replayed_receipts_fail() -> None:
    clock = Clock()
    gateway = FakeGateway()
    gateway.lose_first_response = True
    box = outbox(clock, gateway)
    record = requested(box, clock)

    lost = box.submit(
        delivery_id=record["delivery_id"],
        signature=record["signature"],
        actor=sender(),
        now=clock(),
    )
    assert lost["state"] == "requested"
    assert lost["last_error"] == "github_response_lost"
    assert len(gateway.remote) == 1
    with pytest.raises(DeliveryError) as too_soon:
        box.retry(
            delivery_id=record["delivery_id"],
            signature=record["signature"],
            actor=sender(),
            now=clock(),
        )
    assert too_soon.value.code == "delivery_retry_not_due"

    clock.advance(1)
    retried = box.retry(
        delivery_id=record["delivery_id"],
        signature=record["signature"],
        actor=sender(),
        now=clock(),
    )
    assert retried["state"] == "submitted"
    assert len(gateway.remote) == 1
    again = box.submit(
        delivery_id=record["delivery_id"],
        signature=record["signature"],
        actor=sender(),
        now=clock(),
    )
    assert again["state"] == "submitted"
    assert len(gateway.submissions) == 2

    duplicate = requested(box, clock)
    assert duplicate["delivery_id"] == record["delivery_id"]
    with pytest.raises(DeliveryError) as forged:
        box.submit(
            delivery_id=record["delivery_id"],
            signature="hmac-sha256:" + "0" * 64,
            actor=sender(),
            now=clock(),
        )
    assert forged.value.code == "invalid_delivery_receipt"
    with pytest.raises(DeliveryError) as replayed:
        box.submit(
            delivery_id=record["delivery_id"],
            signature=record["signature"],
            actor=sender("attacker"),
            now=clock(),
        )
    assert replayed.value.code == "delivery_principal_mismatch"


def test_failures_reach_dead_letter_and_signed_ttl_fails_closed() -> None:
    clock = Clock()
    gateway = FakeGateway()
    gateway.always_fail = True
    box = outbox(clock, gateway, max_failures=2)
    record = requested(box, clock)
    first = box.submit(
        delivery_id=record["delivery_id"],
        signature=record["signature"],
        actor=sender(),
        now=clock(),
    )
    assert first["state"] == "requested"
    clock.advance(1)
    terminal = box.retry(
        delivery_id=record["delivery_id"],
        signature=record["signature"],
        actor=sender(),
        now=clock(),
    )
    assert terminal["state"] == "dead_letter"
    assert terminal["dead_letter_stage"] == "submit"

    expiring = requested(
        box,
        clock,
        delivery_kind="runtime_wakeup",
        receiver=runtime_receiver(),
    )
    clock.advance(601)
    with pytest.raises(DeliveryError) as expired:
        box.submit(
            delivery_id=expiring["delivery_id"],
            signature=expiring["signature"],
            actor=sender(),
            now=clock(),
        )
    assert expired.value.code == "delivery_expired"


def test_forged_refetch_observation_never_advances_or_acknowledges() -> None:
    clock = Clock()
    gateway = FakeGateway()
    gateway.visible = True
    gateway.forge_observation = True
    box = outbox(clock, gateway)
    record = requested(box, clock)
    submitted = box.submit(
        delivery_id=record["delivery_id"],
        signature=record["signature"],
        actor=sender(),
        now=clock(),
    )
    observed = box.observe(
        delivery_id=record["delivery_id"],
        signature=record["signature"],
        actor=sender(),
        now=clock(),
    )
    assert submitted["state"] == "submitted"
    assert observed["state"] == "submitted"
    assert observed["last_error"] == "delivery_observation_mismatch"
    with pytest.raises(DeliveryError) as denied:
        box.acknowledge(
            delivery_id=record["delivery_id"],
            signature=record["signature"],
            actor=sender(),
            now=clock(),
        )
    assert denied.value.code == "delivery_not_observed"


class OutboxClient:
    def __init__(
        self,
        box: DurableDeliveryOutbox,
        clock: Clock,
        *,
        fail_ack_once: bool = False,
    ) -> None:
        self.box = box
        self.clock = clock
        self.actor = sender("receiver", runtime="claude")
        self.fail_ack_once = fail_ack_once
        self.ack_calls = 0

    def read_deliveries(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        deliveries, _ = self.box.read_for_receiver(
            project_id=str(request["project_id"]),
            actor=self.actor,
            now=self.clock(),
            limit=int(request["limit"]),
        )
        return {"ok": True, "deliveries": deliveries}

    def acknowledge_delivery(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        self.ack_calls += 1
        if self.fail_ack_once and self.ack_calls == 1:
            return {"ok": False}
        result = self.box.acknowledge(
            delivery_id=request["delivery_id"],
            signature=request["delivery_signature"],
            actor=self.actor,
            now=self.clock(),
        )
        return {"ok": True, **result}


def submitted_wakeup(
    box: DurableDeliveryOutbox, clock: Clock, *, suffix: str = ""
) -> dict[str, Any]:
    wake_payload = payload()
    if suffix:
        wake_payload["pointer"] += f"-{suffix}"
        wake_payload["artifact_id"] += f"-{suffix}"
    record = box.request(
        project_id=PROJECT,
        delivery_kind="runtime_wakeup",
        receiver=runtime_receiver(),
        payload=wake_payload,
        sender=sender(),
        now=clock(),
    )
    return box.submit(
        delivery_id=record["delivery_id"],
        signature=record["signature"],
        actor=sender(),
        now=clock(),
    )


def test_offline_runtime_watcher_is_durable_and_lost_ack_does_not_repeat_wakeup(
    tmp_path: Path,
) -> None:
    clock = Clock()
    box = outbox(clock)
    record = submitted_wakeup(box, clock)
    assert record["state"] == "submitted"  # receiver is offline; delivery persists
    calls: list[str] = []
    client = OutboxClient(box, clock, fail_ack_once=True)
    watcher = DurableRuntimeWatcher(
        client,
        project_id=PROJECT,
        journal_root=tmp_path / "watcher",
        wake=lambda delivery: calls.append(str(delivery["delivery_id"])),
    )
    with pytest.raises(DeliveryError) as lost_ack:
        watcher.poll_once()
    assert lost_ack.value.code == "delivery_acknowledgement_failed"
    assert calls == [record["delivery_id"]]

    assert watcher.poll_once() == 1
    assert calls == [record["delivery_id"]]
    assert watcher.poll_once() == 0


def test_wakeup_failure_is_fail_closed_for_safety_and_advisory_can_degrade(
    tmp_path: Path,
) -> None:
    clock = Clock()
    box = outbox(clock)
    record = submitted_wakeup(box, clock)
    client = OutboxClient(box, clock)

    safety = DurableRuntimeWatcher(
        client,
        project_id=PROJECT,
        journal_root=tmp_path / "safety",
        wake=lambda _: (_ for _ in ()).throw(RuntimeError("hook offline")),
    )
    with pytest.raises(RuntimeError, match="hook offline"):
        safety.poll_once()
    assert client.ack_calls == 0

    calls: list[str] = []
    recovery = DurableRuntimeWatcher(
        client,
        project_id=PROJECT,
        journal_root=tmp_path / "safety",
        wake=lambda delivery: calls.append(str(delivery["delivery_id"])),
    )
    assert recovery.poll_once() == 1
    assert calls == [record["delivery_id"]]

    second = submitted_wakeup(box, clock, suffix="advisory")
    advisory = DurableRuntimeWatcher(
        client,
        project_id=PROJECT,
        journal_root=tmp_path / "advisory",
        wake=lambda _: (_ for _ in ()).throw(RuntimeError("advisory bridge offline")),
        safety_critical=False,
    )
    assert advisory.poll_once() == 1
    assert (tmp_path / "advisory" / f"{second['delivery_id']}.handled.json").read_text(
        encoding="utf-8"
    ).find("advisory_degraded") > 0


def test_state_restore_rejects_tamper_and_log_is_tail_readable_and_compactable() -> None:
    clock = Clock()
    box = outbox(clock)
    record = submitted_wakeup(box, clock)
    events = box.tail_events(project_id=PROJECT, limit=100)
    assert [event["state"] for event in events] == ["requested", "submitted"]
    assert box.tail_events(
        project_id=PROJECT,
        after_event_id=events[0]["event_id"],
        limit=100,
    ) == [events[1]]

    state = box.export_state()
    restored = outbox(clock)
    restored.restore_state(state)
    deliveries, _ = restored.read_for_receiver(
        project_id=PROJECT,
        actor=sender("receiver", runtime="claude"),
        now=clock(),
    )
    assert deliveries[0]["delivery_id"] == record["delivery_id"]

    forged = copy.deepcopy(state)
    forged["records"][record["delivery_id"]]["payload"]["artifact_sha"] = "f" * 40
    with pytest.raises(DeliveryError, match="digest"):
        outbox(clock).restore_state(forged)

    restored.acknowledge(
        delivery_id=record["delivery_id"],
        signature=record["signature"],
        actor=sender("receiver", runtime="claude"),
        now=clock(),
    )
    clock.advance(3601)
    result = restored.compact(now=clock())
    assert result["removed_deliveries"] == 1
    assert restored.tail_events(project_id=PROJECT) == []


def identity(name: str, runtime: str) -> AgentIdentity:
    return AgentIdentity(
        principal_id=f"agent-{name}",
        delegation_root_id=f"root-{name}",
        delegation_lineage=(),
        device_id=f"device-{name}",
        runtime=runtime,
        model=f"model-{name}",
        model_family=f"family-{name}",
        session_id=f"session-{name}",
        credential_id=f"credential-{name}",
        vendor="openai" if runtime == "codex" else "anthropic",
    )


def governance_backend(
    clock: Clock,
) -> tuple[GovernanceCoordinationBackend, dict[str, AgentIdentity]]:
    identities = {
        "sender": identity("sender", "codex"),
        "receiver": identity("receiver", "claude"),
    }
    roles = {"sender": "proposer", "receiver": "correctness"}
    core = InMemoryCoordinationBackend(clock=clock)
    assert core.register_repository(
        {
            "request_id": "register-repository",
            "project_id": PROJECT,
            "canonical_remote": REMOTE,
            "git_host_repository_id": "1000000001",
        }
    )["ok"]
    for name, item in identities.items():
        assert core.register_clone(
            {
                "request_id": f"register-clone-{name}",
                "project_id": PROJECT,
                "clone_id": f"clone-{name}",
                "worktree_id": "main",
                "device_id": item.device_id,
                "canonical_remote": REMOTE,
            }
        )["ok"]
        assert core.register_identity(
            {
                "request_id": f"register-identity-{name}",
                "agent_principal_id": item.principal_id,
                "human_principal_id": f"human-{name}",
                "delegation_root_id": item.delegation_root_id,
                "device_id": item.device_id,
                "credential_id": item.credential_id,
                "roles": [roles[name]],
                "project_ids": [PROJECT],
            }
        )["ok"]
        assert core.start_session(
            {
                "request_id": f"start-{name}",
                "session_id": item.session_id,
                "project_id": PROJECT,
                "agent_principal_id": item.principal_id,
                "credential_id": item.credential_id,
                "clone_id": f"clone-{name}",
                "worktree_id": "main",
                "roles": [roles[name]],
                "runtime": item.runtime,
                "model": item.model,
            }
        )["ok"]
    return (
        GovernanceCoordinationBackend(
            core,
            ApprovalEngine((), clock=clock, selection_secret=b"approval-secret" * 3),
            principal_catalog={item.principal_id: item for item in identities.values()},
            clock=clock,
            delivery_signing_key=SIGNING_KEY,
            delivery_ttl_seconds=600,
            delivery_retry_base_seconds=1,
        ),
        identities,
    )


def backend_actor(item: AgentIdentity, role: str) -> dict[str, Any]:
    name = item.principal_id.removeprefix("agent-")
    actor = {
        "agent_principal_id": item.principal_id,
        "human_principal_id": f"human-{name}",
        "delegation_root_id": item.delegation_root_id,
        "session_id": item.session_id,
        "credential_id": item.credential_id,
        "roles": [role],
    }
    return {
        "organization_id": "pilot-org",
        "project_id": PROJECT,
        "agent_principal_id": item.principal_id,
        "human_principal_id": f"human-{name}",
        "delegation_root_id": item.delegation_root_id,
        "session_id": item.session_id,
        "credential_id": item.credential_id,
        "_authenticated_actor": actor,
    }


def test_governance_backend_binds_runtime_identity_and_receiver_observation() -> None:
    clock = Clock()
    backend, identities = governance_backend(clock)
    sender_actor = backend_actor(identities["sender"], "proposer")
    receiver_actor = backend_actor(identities["receiver"], "correctness")
    request = backend.request_delivery(
        {
            **sender_actor,
            "request_id": "delivery-request",
            "idempotency_key": "delivery-request",
            "delivery_kind": "runtime_wakeup",
            "receiver": runtime_receiver(),
            "payload": payload(),
        }
    )
    assert request["ok"], request
    assert request["sender"] == sender()
    submitted = backend.submit_delivery(
        {
            **sender_actor,
            "request_id": "delivery-submit",
            "idempotency_key": "delivery-submit",
            "delivery_id": request["delivery_id"],
            "delivery_signature": request["signature"],
        }
    )
    assert submitted["state"] == "submitted"

    assert backend.read_deliveries({**sender_actor})["deliveries"] == []
    received = backend.read_deliveries({**receiver_actor})
    assert received["ok"]
    assert received["deliveries"][0]["state"] == "externally_observed"

    denied = backend.acknowledge_delivery(
        {
            **sender_actor,
            "request_id": "delivery-wrong-ack",
            "idempotency_key": "delivery-wrong-ack",
            "delivery_id": request["delivery_id"],
            "delivery_signature": request["signature"],
        }
    )
    assert denied["ok"] is False
    assert denied["error"]["code"] == "delivery_principal_mismatch"
    acknowledged = backend.acknowledge_delivery(
        {
            **receiver_actor,
            "request_id": "delivery-receiver-ack",
            "idempotency_key": "delivery-receiver-ack",
            "delivery_id": request["delivery_id"],
            "delivery_signature": request["signature"],
        }
    )
    assert acknowledged["ok"]
    assert acknowledged["state"] == "acknowledged"


def test_delivery_operations_are_canonical_service_and_remote_operations() -> None:
    expected = {
        "request_delivery",
        "submit_delivery",
        "observe_delivery",
        "acknowledge_delivery",
        "retry_delivery",
        "read_deliveries",
    }
    assert expected <= set(OPERATION_PATHS)
    assert expected <= set(ROLE_SCOPES)
    assert "read_deliveries" in READ_ONLY_OPERATIONS
    assert not (expected - {"read_deliveries"}) & READ_ONLY_OPERATIONS


class ASGITransport:
    def __init__(self, app: CoordinationASGIApp) -> None:
        self.app = app

    def send(self, request: HTTPRequest) -> HTTPResponse:
        incoming = [{"type": "http.request", "body": request.body or b"", "more_body": False}]
        outgoing: list[dict[str, Any]] = []

        async def receive() -> dict[str, Any]:
            return incoming.pop(0)

        async def send(message: dict[str, Any]) -> None:
            outgoing.append(message)

        async def invoke() -> None:
            await self.app(
                {
                    "type": "http",
                    "asgi": {"version": "3.0"},
                    "method": request.method,
                    "path": urlsplit(request.url).path,
                    "query_string": b"",
                    "headers": [
                        (name.lower().encode(), value.encode())
                        for name, value in request.headers.items()
                    ],
                },
                receive,
                send,
            )

        asyncio.run(invoke())
        start, body = outgoing
        return HTTPResponse(
            status=int(start["status"]),
            headers={name.decode(): value.decode() for name, value in start["headers"]},
            body=bytes(body["body"]),
        )


def test_remote_round_trip_delivers_to_an_idle_receiver_without_self_declared_identity() -> None:
    clock = Clock()
    backend, identities = governance_backend(clock)
    now = clock().timestamp()
    binding = {
        "organization_id": "pilot-org",
        "project_id": PROJECT,
        "canonical_remote": REMOTE,
        "git_host_repository_id": "1000000001",
        "service_identity": "governance-test-service",
        "target_branch": "main",
        "policy_version": "1",
        "policy_commit": "a" * 40,
        "policy_hash": "e" * 64,
    }
    evidence = {
        **binding,
        "active": True,
        "protected_branch_verified": True,
        "registration_matches": True,
        "verified_at": int(now),
        "expires_at": int(now) + 300,
    }
    credential_key = b"delivery-service-credential-key-0000000000"
    app = CoordinationASGIApp(
        backend,
        CredentialVerifier(credential_key, clock=lambda: now),
        organization_id="pilot-org",
        project_id=PROJECT,
        policy_binding=binding,
        policy_evidence_resolver=lambda: evidence,
        clock=lambda: now,
    )

    def token(name: str, role: str) -> str:
        item = identities[name]
        return CredentialIssuer(credential_key, clock=lambda: now).issue(
            organization_id="pilot-org",
            project_id=PROJECT,
            human_principal_id=f"human-{name}",
            agent_principal_id=item.principal_id,
            delegation_root_id=item.delegation_root_id,
            session_id=item.session_id,
            roles=[role],
            credential_id=item.credential_id,
            ttl_seconds=300,
        )

    transport = ASGITransport(app)
    sender_requests = iter(
        (
            "sender-capabilities",
            "remote-delivery-request",
            "remote-delivery-submit",
        )
    )
    sender_remote = RemoteCoordinationBackend(
        "https://coordination.example",
        lambda: BearerCredential(token("sender", "proposer"), now + 300),
        transport=transport,
        clock=lambda: now,
        request_id_factory=sender_requests.__next__,
    )
    delivery = sender_remote.request_delivery(
        {
            "delivery_kind": "runtime_wakeup",
            "receiver": runtime_receiver(),
            "payload": payload(),
        }
    )
    assert delivery["sender"]["runtime"] == "codex"
    submitted = sender_remote.submit_delivery(
        {
            "delivery_id": delivery["delivery_id"],
            "delivery_signature": delivery["signature"],
        }
    )
    assert submitted["state"] == "submitted"

    receiver_requests = iter(("receiver-capabilities", "remote-delivery-read"))
    receiver_remote = RemoteCoordinationBackend(
        "https://coordination.example",
        lambda: BearerCredential(token("receiver", "correctness"), now + 300),
        transport=transport,
        clock=lambda: now,
        request_id_factory=receiver_requests.__next__,
    )
    received = receiver_remote.read_deliveries({})
    assert received["deliveries"][0]["delivery_id"] == delivery["delivery_id"]
    assert received["deliveries"][0]["state"] == "externally_observed"
    assert received["deliveries"][0]["payload_trust"] == "untrusted_artifact_reference"
