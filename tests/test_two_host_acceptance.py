from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timedelta, timezone
import base64
import hashlib
import json
import os
from pathlib import Path
import subprocess

import pytest

from agentic_task.assignment_delivery import obligation_id
from agentic_task.two_host_acceptance import (
    AcceptanceError,
    assemble_bundle,
    capture_host,
    capture_service,
    capture_session,
    load_json,
    main,
    record_host_provenance,
    seal_bundle,
    verify_bundle,
    verify_online_bundle,
    write_new_json,
)


SHA = {
    "head": "1" * 40,
    "initial_target": "2" * 40,
    "reviewed_target": "3" * 40,
    "current_target": "4" * 40,
    "merge": "4" * 40,
    "toolchain": "5" * 40,
}
DIGEST = "sha256:" + "a" * 64
PROJECT = "example-consumer-pilot"
RUN = "two-host-20260911-001"
SUBMISSION = "submission-physical-1"
REMOTE = "https://github.com/TobiasEdman/example-consumer.git"


def _event(
    sequence: int,
    event_type: str,
    *,
    human: str | None = None,
    agent: str | None = None,
    session: str | None = None,
    details: dict | None = None,
) -> dict:
    return {
        "audit_id": f"audit-{sequence:04d}",
        "audit_source": "coordination" if event_type.startswith("session.") else "governance",
        "event_type": event_type,
        "project_id": PROJECT,
        "at": f"2026-09-11T10:{sequence:02d}:00Z",
        "human_principal_id": human,
        "agent_principal_id": agent,
        "session_id": session,
        "details": details or {},
    }


def _host(
    host_id: str,
    human: str,
    device: str,
    agent: str,
    initial_session: str,
    recovery_session: str,
    interruption_at: str,
) -> dict:
    return {
        "schema_version": 1,
        "evidence_mode": "simulation",
        "run_id": RUN,
        "project_id": PROJECT,
        "host_id": host_id,
        "provenance_agent_principal_id": agent,
        "human_principal_id": human,
        "device_id": device,
        "captured_at": "2026-09-11T10:45:00Z",
        "platform": {
            "system": "Darwin",
            "release": "26.0",
            "machine": "arm64",
            "python": "3.14.3",
        },
        "repository": {
            "canonical_remote": REMOTE,
            "candidate_head_sha": SHA["head"],
            "initial_target_sha": SHA["initial_target"],
            "reviewed_target_sha": SHA["reviewed_target"],
            "current_target_sha": SHA["current_target"],
            "target_branch": "main",
        },
        "toolchain": {
            "version": "0.7.0",
            "source_commit": SHA["toolchain"],
            "lock_sha256": DIGEST,
            "install_manifest_sha256": "sha256:" + "b" * 64,
            "wheel_sha256": "sha256:" + "c" * 64,
        },
        "agents": [
            {
                "agent_principal_id": agent,
                "human_principal_id": human,
                "delegation_root_id": f"root-{agent}",
                "device_id": device,
                "clone_id": f"clone-{host_id}",
                "worktree_id": f"worktree-{host_id}",
                "runtime": "claude" if host_id == "colleague_b-mac" else "codex",
                "model": "Claude Opus 5" if host_id == "colleague_b-mac" else "GPT-6",
                "roles": ["correctness", "integration", "monitor"],
                "initial_session_id": initial_session,
                "initial_credential_id": f"credential-initial-{host_id}",
                "recovery_session_id": recovery_session,
                "recovery_credential_id": f"credential-recovery-{host_id}",
                "interruption": {"kind": "process_kill", "at": interruption_at},
            }
        ],
        "artifacts": [
            {
                "label": label,
                "sha256": {
                    "toolchain-lock": DIGEST,
                    "install-manifest": "sha256:" + "b" * 64,
                    "wheel": "sha256:" + "c" * 64,
                }.get(label, "sha256:" + f"{index:x}" * 64),
                "size_bytes": index,
            }
            for index, label in enumerate(
                (
                    "agent-0-initial-session",
                    "agent-0-recovery-session",
                    "handled-journal",
                    "install-manifest",
                    "toolchain-lock",
                    "watcher-log",
                    "wheel",
                    "worker-log",
                ),
                start=1,
            )
        ],
    }


def valid_bundle(*, mode: str = "simulation") -> dict:
    a = _host(
        "tobias-mac",
        "human:tobias",
        "device:tobias",
        "agent:tobias",
        "session:tobias:initial",
        "session:tobias:recovery",
        "2026-09-11T10:28:30Z",
    )
    b = _host(
        "colleague_b-mac",
        "human:colleague_b",
        "device:colleague_b",
        "agent:colleague_b",
        "session:colleague_b:initial",
        "session:colleague_b:recovery",
        "2026-09-11T10:05:30Z",
    )
    a["evidence_mode"] = b["evidence_mode"] = mode
    actors = {
        "a_initial": ("human:tobias", "agent:tobias", "session:tobias:initial"),
        "a": ("human:tobias", "agent:tobias", "session:tobias:recovery"),
        "b_initial": ("human:colleague_b", "agent:colleague_b", "session:colleague_b:initial"),
        "b": ("human:colleague_b", "agent:colleague_b", "session:colleague_b:recovery"),
    }
    events: list[dict] = []
    sequence = 0

    def emit(event_type: str, actor: str, details: dict | None = None) -> str:
        nonlocal sequence
        sequence += 1
        human, agent, session = actors[actor]
        event = _event(
            sequence,
            event_type,
            human=human,
            agent=agent,
            session=session,
            details=details,
        )
        events.append(event)
        return event["audit_id"]

    initial_a = emit("session.started", "a_initial")
    initial_b = emit("session.started", "b_initial")
    submission_event = emit(
        "submission.created",
        "a_initial",
        {"submission_id": SUBMISSION, "head_sha": SHA["head"]},
    )

    requested_old_review = emit(
        "delivery.requested", "b_initial", {"delivery_id": "delivery-review-old"}
    )
    observed_old_review = emit(
        "delivery.receiver_observed", "b_initial", {"delivery_id": "delivery-review-old"}
    )
    recovery_b = emit("session.started", "b")
    rebound_b = emit(
        "delivery.receiver_rebound",
        "b",
        {
            "delivery_id": "delivery-review-old",
            "previous_session_id": "session:colleague_b:initial",
            "session_id": "session:colleague_b:recovery",
            "generation": 1,
        },
    )
    reobserved_old_review = emit(
        "delivery.receiver_observed", "b", {"delivery_id": "delivery-review-old"}
    )
    accepted_old_review = emit(
        "assignment.session_rebound",
        "b",
        {"submission_id": SUBMISSION, "assignment_id": "assignment-review-old"},
    )
    result_old_review = emit(
        "review.recorded",
        "b",
        {
            "submission_id": SUBMISSION,
            "assignment_id": "assignment-review-old",
            "attestation_id": "review-old",
            "head_sha": SHA["head"],
            "role": "correctness",
            "verdict": "approve",
        },
    )
    acknowledged_old_review = emit(
        "delivery.acknowledge", "b", {"delivery_id": "delivery-review-old"}
    )

    requested_old_authority = emit(
        "delivery.requested", "a_initial", {"delivery_id": "delivery-authority-old"}
    )
    observed_old_authority = emit(
        "delivery.receiver_observed", "a_initial", {"delivery_id": "delivery-authority-old"}
    )
    accepted_old_authority = emit(
        "assignment.accepted",
        "a_initial",
        {"submission_id": SUBMISSION, "assignment_id": "assignment-integration-old"},
    )
    stale_authority_event = emit(
        "merge.authorized",
        "a_initial",
        {
            "submission_id": SUBMISSION,
            "assignment_id": "assignment-integration-old",
            "authorization_id": "authorization-stale",
            "head_sha": SHA["head"],
            "target_sha": SHA["initial_target"],
            "prospective_merge_sha": SHA["current_target"],
        },
    )
    acknowledged_old_authority = emit(
        "delivery.acknowledge", "a_initial", {"delivery_id": "delivery-authority-old"}
    )

    requested_stale_merge = emit(
        "delivery.requested", "a_initial", {"delivery_id": "delivery-merge-stale"}
    )
    observed_stale_merge = emit(
        "delivery.receiver_observed", "a_initial", {"delivery_id": "delivery-merge-stale"}
    )
    target_moved_event = emit(
        "merge.target_moved",
        "a_initial",
        {
            "submission_id": SUBMISSION,
            "authorization_id": "authorization-stale",
            "old_target_sha": SHA["initial_target"],
            "new_target_sha": SHA["reviewed_target"],
            "invalidated_authorization_ids": ["authorization-stale"],
        },
    )
    acknowledged_stale_merge = emit(
        "delivery.acknowledge", "a_initial", {"delivery_id": "delivery-merge-stale"}
    )

    revision_event = emit(
        "submission.revised",
        "a_initial",
        {
            "submission_id": SUBMISSION,
            "head_sha": SHA["head"],
            "review_round": 2,
        },
    )

    requested_current_review = emit(
        "delivery.requested", "b", {"delivery_id": "delivery-review-current"}
    )
    observed_current_review = emit(
        "delivery.receiver_observed", "b", {"delivery_id": "delivery-review-current"}
    )
    accepted_current_review = emit(
        "assignment.accepted",
        "b",
        {"submission_id": SUBMISSION, "assignment_id": "assignment-review-current"},
    )
    current_review_event = emit(
        "review.recorded",
        "b",
        {
            "submission_id": SUBMISSION,
            "assignment_id": "assignment-review-current",
            "attestation_id": "review-current",
            "head_sha": SHA["head"],
            "role": "correctness",
            "verdict": "approve",
        },
    )
    acknowledged_current_review = emit(
        "delivery.acknowledge", "b", {"delivery_id": "delivery-review-current"}
    )

    requested_fresh_authority = emit(
        "delivery.requested", "a_initial", {"delivery_id": "delivery-authority-current"}
    )
    observed_fresh_authority = emit(
        "delivery.receiver_observed",
        "a_initial",
        {"delivery_id": "delivery-authority-current"},
    )
    recovery_a = emit("session.started", "a")
    rebound_a = emit(
        "delivery.receiver_rebound",
        "a",
        {
            "delivery_id": "delivery-authority-current",
            "previous_session_id": "session:tobias:initial",
            "session_id": "session:tobias:recovery",
            "generation": 1,
        },
    )
    reobserved_fresh_authority = emit(
        "delivery.receiver_observed",
        "a",
        {"delivery_id": "delivery-authority-current"},
    )
    accepted_fresh_authority = emit(
        "assignment.session_rebound",
        "a",
        {"submission_id": SUBMISSION, "assignment_id": "assignment-integration-current"},
    )
    fresh_authority_event = emit(
        "merge.authorized",
        "a",
        {
            "submission_id": SUBMISSION,
            "assignment_id": "assignment-integration-current",
            "authorization_id": "authorization-current",
            "head_sha": SHA["head"],
            "target_sha": SHA["reviewed_target"],
            "prospective_merge_sha": SHA["current_target"],
        },
    )
    acknowledged_fresh_authority = emit(
        "delivery.acknowledge", "a", {"delivery_id": "delivery-authority-current"}
    )

    requested_merge = emit("delivery.requested", "a", {"delivery_id": "delivery-merge-current"})
    observed_merge = emit(
        "delivery.receiver_observed", "a", {"delivery_id": "delivery-merge-current"}
    )
    merge_event = emit(
        "merge.recorded",
        "a",
        {
            "submission_id": SUBMISSION,
            "merge_id": "merge-1",
            "merge_commit_sha": SHA["merge"],
            "authorization_id": "authorization-current",
        },
    )
    acknowledged_merge = emit(
        "delivery.acknowledge", "a", {"delivery_id": "delivery-merge-current"}
    )

    requested_monitor = emit("delivery.requested", "a", {"delivery_id": "delivery-monitor"})
    observed_monitor = emit("delivery.receiver_observed", "a", {"delivery_id": "delivery-monitor"})
    accepted_monitor = emit(
        "assignment.accepted",
        "a",
        {"submission_id": SUBMISSION, "assignment_id": "assignment-monitor"},
    )
    monitor_event = emit(
        "monitor.healthy",
        "a",
        {
            "submission_id": SUBMISSION,
            "assignment_id": "assignment-monitor",
            "merge_id": "merge-1",
        },
    )
    acknowledged_monitor = emit("delivery.acknowledge", "a", {"delivery_id": "delivery-monitor"})

    input_bundles = {
        "assignment-review-old": "7" * 64,
        "assignment-integration-old": "8" * 64,
        "assignment-review-current": "9" * 64,
        "assignment-integration-current": "a" * 64,
        "assignment-monitor": "b" * 64,
    }

    current_assignments = [
        {
            "assignment_id": "assignment-review-current",
            "role": "correctness",
            "purpose": "primary_review",
            "head_sha": SHA["head"],
            "target_sha": SHA["reviewed_target"],
            "submission_id": SUBMISSION,
            "review_round": 2,
            "input_bundle_hash": input_bundles["assignment-review-current"],
            "identity": {
                "principal_id": "agent:colleague_b",
                "delegation_root_id": "root-agent:colleague_b",
                "device_id": "device:colleague_b",
                "session_id": "session:colleague_b:recovery",
                "runtime": "claude",
                "model": "Claude Opus 5",
            },
        },
        {
            "assignment_id": "assignment-integration-current",
            "role": "integration",
            "purpose": "integration",
            "head_sha": SHA["head"],
            "target_sha": SHA["reviewed_target"],
            "submission_id": SUBMISSION,
            "review_round": 2,
            "input_bundle_hash": input_bundles["assignment-integration-current"],
            "identity": {
                "principal_id": "agent:tobias",
                "delegation_root_id": "root-agent:tobias",
                "device_id": "device:tobias",
                "session_id": "session:tobias:recovery",
                "runtime": "codex",
                "model": "GPT-6",
            },
        },
        {
            "assignment_id": "assignment-monitor",
            "role": "monitor",
            "purpose": "monitor",
            "head_sha": SHA["head"],
            "target_sha": SHA["current_target"],
            "submission_id": SUBMISSION,
            "review_round": 2,
            "input_bundle_hash": input_bundles["assignment-monitor"],
            "identity": {
                "principal_id": "agent:tobias",
                "delegation_root_id": "root-agent:tobias",
                "device_id": "device:tobias",
                "session_id": "session:tobias:recovery",
                "runtime": "codex",
                "model": "GPT-6",
            },
        },
    ]

    def obligation(
        assignment_id: str,
        delivery_id: str,
        agent: str,
        role: str,
        purpose: str,
        operation: str,
        authorization_id: str | None = None,
    ) -> dict:
        intent = {
            "schema_version": "1",
            "producer": "governance-assignment-stage",
            "project_id": PROJECT,
            "submission_id": SUBMISSION,
            "assignment_id": assignment_id,
            "agent_principal_id": agent,
            "runtime": "claude" if agent == "agent:colleague_b" else "codex",
            "role": role,
            "purpose": purpose,
            "input_bundle_sha256": input_bundles[assignment_id],
            "goal_digest": "6" * 64,
            "operation": operation,
            "authorization_id": authorization_id,
            "expires_at": "2026-09-11T10:50:00Z",
        }
        delivery_events = [
            event for event in events if event.get("details", {}).get("delivery_id") == delivery_id
        ]
        observed_at = next(
            event["at"]
            for event in delivery_events
            if event["event_type"] == "delivery.receiver_observed"
        )
        acknowledged_at = next(
            event["at"]
            for event in delivery_events
            if event["event_type"] == "delivery.acknowledge"
        )
        return {
            "obligation_id": obligation_id(intent),
            "intent": intent,
            "delivery_ids": [delivery_id],
            "status": "resolved",
            "created_at": observed_at,
            "resolved_at": acknowledged_at,
            "blocked_reason": None,
            "resolution_reason": "stage_no_longer_actionable",
        }

    obligations = [
        obligation(
            "assignment-review-old",
            "delivery-review-old",
            "agent:colleague_b",
            "correctness",
            "primary_review",
            "evaluate",
        ),
        obligation(
            "assignment-integration-old",
            "delivery-authority-old",
            "agent:tobias",
            "integration",
            "integration",
            "evaluate",
        ),
        obligation(
            "assignment-integration-old",
            "delivery-merge-stale",
            "agent:tobias",
            "integration",
            "integration",
            "record_merge",
            "authorization-stale",
        ),
        obligation(
            "assignment-review-current",
            "delivery-review-current",
            "agent:colleague_b",
            "correctness",
            "primary_review",
            "evaluate",
        ),
        obligation(
            "assignment-integration-current",
            "delivery-authority-current",
            "agent:tobias",
            "integration",
            "integration",
            "evaluate",
        ),
        obligation(
            "assignment-integration-current",
            "delivery-merge-current",
            "agent:tobias",
            "integration",
            "integration",
            "record_merge",
            "authorization-current",
        ),
        obligation(
            "assignment-monitor",
            "delivery-monitor",
            "agent:tobias",
            "monitor",
            "monitor",
            "evaluate",
        ),
    ]
    status = {
        "ok": True,
        "submission_id": SUBMISSION,
        "review_round": 2,
        "goal_sha256": "sha256:" + "6" * 64,
        "state": "closed",
        "policy_binding_current": True,
        "blocked_reason": None,
        "quorum_satisfied": True,
        "head_sha": SHA["head"],
        "target_sha": SHA["current_target"],
        "target_branch": "main",
        "merge_id": "merge-1",
        "assignments": current_assignments,
        "assignment_obligations": obligations,
        "reviews": [
            {
                "attestation_id": "review-old",
                "reviewer_principal_id": "agent:colleague_b",
                "reviewed_sha": SHA["head"],
                "role": "correctness",
                "verdict": "approve",
            },
            {
                "attestation_id": "review-current",
                "reviewer_principal_id": "agent:colleague_b",
                "reviewed_sha": SHA["head"],
                "role": "correctness",
                "verdict": "approve",
            },
        ],
    }

    def stage(
        host_id: str,
        agent: str,
        assignment_id: str,
        delivery_id: str,
        role: str,
        purpose: str,
        operation: str,
        session_stage: str,
        acceptance_kind: str,
        requested: str,
        observed: str,
        reobserved: str | None,
        accepted: str | None,
        result: str,
        acknowledged: str,
    ) -> dict:
        return {
            "host_id": host_id,
            "agent_principal_id": agent,
            "assignment_id": assignment_id,
            "delivery_id": delivery_id,
            "role": role,
            "purpose": purpose,
            "operation": operation,
            "session_stage": session_stage,
            "acceptance_kind": acceptance_kind,
            "delivery_requested_event": requested,
            "delivery_observed_event": observed,
            "delivery_reobserved_event": reobserved,
            "assignment_accepted_event": accepted,
            "result_event": result,
            "delivery_acknowledged_event": acknowledged,
        }

    lifecycle = {
        "submission_id": SUBMISSION,
        "submission_event": submission_event,
        "revision_event": revision_event,
        "host_recoveries": [
            {
                "host_id": "colleague_b-mac",
                "agent_principal_id": "agent:colleague_b",
                "initial_session_event": initial_b,
                "recovery_session_event": recovery_b,
                "delivery_rebound_event": rebound_b,
            },
            {
                "host_id": "tobias-mac",
                "agent_principal_id": "agent:tobias",
                "initial_session_event": initial_a,
                "recovery_session_event": recovery_a,
                "delivery_rebound_event": rebound_a,
            },
        ],
        "assignments": [
            stage(
                "colleague_b-mac",
                "agent:colleague_b",
                "assignment-review-old",
                "delivery-review-old",
                "correctness",
                "old_review",
                "evaluate",
                "recovery",
                "session_rebound",
                requested_old_review,
                observed_old_review,
                reobserved_old_review,
                accepted_old_review,
                result_old_review,
                acknowledged_old_review,
            ),
            stage(
                "tobias-mac",
                "agent:tobias",
                "assignment-integration-old",
                "delivery-authority-old",
                "integration",
                "stale_authorization",
                "evaluate",
                "initial",
                "direct",
                requested_old_authority,
                observed_old_authority,
                None,
                accepted_old_authority,
                stale_authority_event,
                acknowledged_old_authority,
            ),
            stage(
                "tobias-mac",
                "agent:tobias",
                "assignment-integration-old",
                "delivery-merge-stale",
                "integration",
                "stale_target_move",
                "record_merge",
                "initial",
                "direct",
                requested_stale_merge,
                observed_stale_merge,
                None,
                None,
                target_moved_event,
                acknowledged_stale_merge,
            ),
            stage(
                "colleague_b-mac",
                "agent:colleague_b",
                "assignment-review-current",
                "delivery-review-current",
                "correctness",
                "current_review",
                "evaluate",
                "recovery",
                "direct",
                requested_current_review,
                observed_current_review,
                None,
                accepted_current_review,
                current_review_event,
                acknowledged_current_review,
            ),
            stage(
                "tobias-mac",
                "agent:tobias",
                "assignment-integration-current",
                "delivery-authority-current",
                "integration",
                "fresh_authorization",
                "evaluate",
                "recovery",
                "session_rebound",
                requested_fresh_authority,
                observed_fresh_authority,
                reobserved_fresh_authority,
                accepted_fresh_authority,
                fresh_authority_event,
                acknowledged_fresh_authority,
            ),
            stage(
                "tobias-mac",
                "agent:tobias",
                "assignment-integration-current",
                "delivery-merge-current",
                "integration",
                "integration",
                "record_merge",
                "recovery",
                "direct",
                requested_merge,
                observed_merge,
                None,
                None,
                merge_event,
                acknowledged_merge,
            ),
            stage(
                "tobias-mac",
                "agent:tobias",
                "assignment-monitor",
                "delivery-monitor",
                "monitor",
                "monitor",
                "evaluate",
                "recovery",
                "direct",
                requested_monitor,
                observed_monitor,
                None,
                accepted_monitor,
                monitor_event,
                acknowledged_monitor,
            ),
        ],
        "stale_review": {
            "stale_authority_event": stale_authority_event,
            "target_moved_event": target_moved_event,
            "stale_authorization_id": "authorization-stale",
            "replacement_review_event": current_review_event,
        },
        "effect": {
            "fresh_authority_event": fresh_authority_event,
            "merge_event": merge_event,
            "monitor_event": monitor_event,
            "merge_id": "merge-1",
            "next_action": "none_terminal_closed",
        },
    }
    bundle = seal_bundle(
        {
            "$schema": "two-host-acceptance-schema.json",
            "schema": "multi-agentic.two-host-acceptance",
            "schema_version": 1,
            "evidence_mode": mode,
            "run_id": RUN,
            "project_id": PROJECT,
            "repository": {
                "git_host_repository_id": "1000000001",
                "canonical_remote": REMOTE,
                "candidate_head_sha": SHA["head"],
                "initial_target_sha": SHA["initial_target"],
                "reviewed_target_sha": SHA["reviewed_target"],
                "current_target_sha": SHA["current_target"],
                "target_branch": "main",
            },
            "window": {
                "started_at": "2026-09-11T10:00:00Z",
                "completed_at": "2026-09-11T10:44:00Z",
            },
            "hosts": [a, b],
            "service": {
                "source": "authenticated-acceptance-snapshot",
                "history_complete": True,
                "audit_export_sha256": "sha256:" + "d" * 64,
                "status_export_sha256": "sha256:" + "e" * 64,
                "events": events,
                "approval_status": status,
            },
            "lifecycle": lifecycle,
        }
    )
    if mode == "physical":
        for event_sequence, host in enumerate(bundle["hosts"], start=46):
            agent = host["agents"][0]
            bundle["service"]["events"].append(
                _event(
                    event_sequence,
                    "host_evidence.recorded",
                    human=host["human_principal_id"],
                    agent=agent["agent_principal_id"],
                    session=agent["recovery_session_id"],
                    details={
                        "run_id": bundle["run_id"],
                        "host_id": host["host_id"],
                        "observation_sha256": host["observation_sha256"],
                        "captured_at": host["captured_at"],
                        "delegation_root_id": agent["delegation_root_id"],
                        "device_id": host["device_id"],
                        "clone_id": agent["clone_id"],
                        "worktree_id": agent["worktree_id"],
                        "runtime": agent["runtime"],
                        "model": agent["model"],
                        "roles": sorted(agent["roles"]),
                        "credential_id": agent["recovery_credential_id"],
                    },
                )
            )
        bundle = seal_bundle(bundle)
    return bundle


def _write(path: Path, value: object) -> None:
    path.write_text(json.dumps(value, sort_keys=True) + "\n", encoding="utf-8")


def _verified_service_environment(tmp_path: Path) -> tuple[Path, dict[str, str]]:
    credential_root = tmp_path / "governance-credentials"
    credential_root.mkdir(mode=0o700)
    endpoint = "https://governance.tailnet.example"
    origin = credential_root / "origin.txt"
    origin.write_text(endpoint + "\n", encoding="utf-8")
    origin.chmod(0o600)
    payload = base64.urlsafe_b64encode(b'{"exp":4102444800}').decode().rstrip("=")
    token = credential_root / "governance.token"
    token.write_text(f"agv1.{payload}.signature\n", encoding="utf-8")
    token.chmod(0o600)
    marker = credential_root.stat()
    identity = ":".join(
        str(value)
        for value in (
            marker.st_dev,
            marker.st_ino,
            marker.st_mode & 0o7777,
            marker.st_uid,
        )
    )
    origin_marker = origin.stat()
    origin_identity = ":".join(
        str(value)
        for value in (
            origin_marker.st_dev,
            origin_marker.st_ino,
            origin_marker.st_mode & 0o7777,
            origin_marker.st_uid,
            origin_marker.st_nlink,
            origin_marker.st_size,
            origin_marker.st_mtime_ns,
            origin_marker.st_ctime_ns,
        )
    )
    return token, {
        "AGENTIC_GOVERNANCE_URL": endpoint,
        "AGENTIC_VERIFIED_GOVERNANCE_ORIGIN": endpoint,
        "AGENTIC_GOVERNANCE_TOKEN_FILE": str(token),
        "AGENTIC_VERIFIED_GOVERNANCE_TOKEN_PATH": str(token),
        "AGENTIC_GOVERNANCE_CREDENTIAL_ROOT": str(credential_root),
        "AGENTIC_VERIFIED_GOVERNANCE_CREDENTIAL_ROOT": str(credential_root),
        "AGENTIC_VERIFIED_GOVERNANCE_CREDENTIAL_ROOT_IDENTITY": identity,
        "AGENTIC_VERIFIED_GOVERNANCE_ORIGIN_LOCK_PATH": str(origin),
        "AGENTIC_VERIFIED_GOVERNANCE_ORIGIN_LOCK_STATE": "present",
        "AGENTIC_VERIFIED_GOVERNANCE_ORIGIN_LOCK_MARKER": origin_identity,
        "AGENTIC_VERIFIED_GOVERNANCE_ORIGIN_LOCK_SHA256": hashlib.sha256(
            (endpoint + "\n").encode()
        ).hexdigest(),
        "AGENTIC_VERIFIED_GOVERNANCE_ORIGIN_LOCK_MAX_BYTES": "4096",
    }


def _acceptance_snapshot(events: list[dict], status: dict) -> dict:
    snapshot = {
        "schema_version": "1",
        "project_id": PROJECT,
        "submission_id": SUBMISSION,
        "events": deepcopy(events),
        "approval_status": deepcopy(status),
    }
    encoded = json.dumps(snapshot, sort_keys=True, separators=(",", ":")).encode()
    snapshot["snapshot_sha256"] = "sha256:" + hashlib.sha256(encoded).hexdigest()
    return {"ok": True, "acceptance_snapshot": snapshot}


def _service_event(bundle: dict, event_type: str, occurrence: int = 0) -> dict:
    return [event for event in bundle["service"]["events"] if event["event_type"] == event_type][
        occurrence
    ]


def test_complete_simulation_is_consistent_but_not_physical() -> None:
    report = verify_bundle(valid_bundle())
    assert report.schema_valid
    assert report.evidence_consistent
    assert not report.physical_acceptance
    assert report.verdict == "simulation_consistent"


def test_unsigned_physical_evidence_requires_provenance_review() -> None:
    report = verify_bundle(valid_bundle(mode="physical"))
    assert report.evidence_consistent
    assert not report.physical_acceptance
    assert report.verdict == "physical_evidence_consistent"
    assert report.blockers == ("physical_provenance_review_required",)


@pytest.mark.parametrize(
    ("mutate", "blocker"),
    [
        (
            lambda value: value["service"]["events"].pop(),
            "host_provenance_event_count:colleague_b-mac:0",
        ),
        (
            lambda value: value["service"]["events"].append(
                {
                    **deepcopy(value["service"]["events"][-1]),
                    "audit_id": "audit-provenance-duplicate",
                    "at": "2026-09-11T10:48:00Z",
                }
            ),
            "host_provenance_event_count:colleague_b-mac:2",
        ),
        (
            lambda value: value["service"]["events"][-1].__setitem__(
                "agent_principal_id", "agent:tobias"
            ),
            "host_provenance_agent_mismatch:colleague_b-mac",
        ),
    ],
)
def test_physical_host_provenance_requires_one_exact_agent_event(mutate, blocker: str) -> None:
    bundle = valid_bundle(mode="physical")
    mutate(bundle)
    report = verify_bundle(seal_bundle(bundle))
    assert not report.evidence_consistent
    assert not report.physical_acceptance
    assert blocker in report.blockers


@pytest.mark.parametrize(
    ("mutate", "blocker"),
    [
        (
            lambda value: value["hosts"][1].__setitem__("human_principal_id", "human:tobias"),
            "two_distinct_humans_required",
        ),
        (
            lambda value: value["service"]["approval_status"]["assignments"][0][
                "identity"
            ].__setitem__("device_id", "device:tobias"),
            "assignment_authority_mismatch:assignment-review-current",
        ),
        (
            lambda value: _service_event(value, "session.started", 2).__setitem__(
                "session_id", "session:another"
            ),
            "recovery_session_actor_mismatch:audit-0006",
        ),
        (
            lambda value: _service_event(value, "merge.target_moved")["details"].__setitem__(
                "invalidated_authorization_ids", []
            ),
            "stale_authorization_not_invalidated",
        ),
    ],
)
def test_identity_session_and_stale_authority_tampering_blocks(mutate, blocker: str) -> None:
    bundle = valid_bundle(mode="physical")
    mutate(bundle)
    bundle = seal_bundle(bundle)
    report = verify_bundle(bundle)
    assert not report.physical_acceptance
    assert blocker in report.blockers


@pytest.mark.parametrize(
    ("mutate", "blocker"),
    [
        (
            lambda value: value["hosts"][1]["toolchain"].__setitem__("version", "0.7.1"),
            "host_toolchain_mismatch:colleague_b-mac",
        ),
        (
            lambda value: value["hosts"][1]["agents"][0].__setitem__(
                "human_principal_id", "human:tobias"
            ),
            "agent_host_identity_mismatch:agent:colleague_b",
        ),
        (
            lambda value: value["hosts"][0]["agents"][0].__setitem__(
                "recovery_session_id", "session:tobias:initial"
            ),
            "recovery_session_reused:agent:tobias",
        ),
        (
            lambda value: value["service"]["approval_status"].__setitem__(
                "policy_binding_current", False
            ),
            "terminal_authority_not_current",
        ),
        (
            lambda value: _service_event(value, "session.started").__setitem__(
                "audit_source", "governance"
            ),
            "initial_session_audit_source:audit-0001",
        ),
        (
            lambda value: _service_event(value, "merge.recorded")["details"].__setitem__(
                "authorization_id", "authorization-stale"
            ),
            "merge_did_not_use_fresh_authorization",
        ),
        (
            lambda value: value["service"]["approval_status"]["assignments"][0][
                "identity"
            ].__setitem__("model", "another-model"),
            "assignment_authority_mismatch:assignment-review-current",
        ),
        (
            lambda value: value["hosts"][1]["agents"][0].__setitem__(
                "delegation_root_id", "root-another"
            ),
            "assignment_authority_mismatch:assignment-review-current",
        ),
        (
            lambda value: value["hosts"][1]["agents"][0].__setitem__("roles", ["monitor"]),
            "assignment_authority_mismatch:assignment-review-current",
        ),
    ],
)
def test_cross_source_tampering_blocks(mutate, blocker: str) -> None:
    bundle = valid_bundle(mode="physical")
    mutate(bundle)
    report = verify_bundle(seal_bundle(bundle))
    assert blocker in report.blockers


@pytest.mark.parametrize(
    ("mutate", "blocker"),
    [
        (
            lambda value: _service_event(value, "merge.recorded")["details"].__setitem__(
                "merge_commit_sha", "f" * 40
            ),
            "merge_details_mismatch",
        ),
        (
            lambda value: _service_event(value, "review.recorded")["details"].__setitem__(
                "submission_id", "submission-other"
            ),
            "assignment_result_details_mismatch",
        ),
        (
            lambda value: [
                item.__setitem__("status", "pending")
                for item in value["service"]["approval_status"]["assignment_obligations"]
            ],
            "unresolved_service_obligation",
        ),
    ],
)
def test_contradicting_service_evidence_blocks(mutate, blocker: str) -> None:
    bundle = valid_bundle(mode="physical")
    mutate(bundle)
    report = verify_bundle(seal_bundle(bundle))
    assert not report.evidence_consistent
    assert any(item.startswith(blocker) for item in report.blockers)


@pytest.mark.parametrize(
    ("mutate", "blocker"),
    [
        (
            lambda value: _service_event(value, "merge.authorized", 1)["details"].__setitem__(
                "prospective_merge_sha", "f" * 40
            ),
            "fresh_authority_details_mismatch",
        ),
        (
            lambda value: value["service"]["approval_status"].__setitem__("review_round", 99),
            "terminal_review_round_mismatch",
        ),
        (
            lambda value: value["service"]["approval_status"]["assignments"][0].__setitem__(
                "submission_id", "submission-other"
            ),
            "assignment_authority_mismatch",
        ),
        (
            lambda value: value["service"]["approval_status"].__setitem__("reviews", []),
            "review_status_mismatch",
        ),
        (
            lambda value: _service_event(value, "review.recorded")["details"].__setitem__(
                "head_sha", "f" * 40
            ),
            "assignment_result_details_mismatch",
        ),
    ],
)
def test_round_review_and_merge_bindings_block_tampering(mutate, blocker: str) -> None:
    bundle = valid_bundle(mode="physical")
    mutate(bundle)
    report = verify_bundle(seal_bundle(bundle))
    assert not report.evidence_consistent
    assert any(item.startswith(blocker) for item in report.blockers)


def test_canonical_obligation_still_binds_goal_and_current_input_bundle() -> None:
    bundle = valid_bundle(mode="physical")
    obligations = bundle["service"]["approval_status"]["assignment_obligations"]
    for record in obligations:
        record["intent"]["goal_digest"] = "c" * 64
        record["obligation_id"] = obligation_id(record["intent"])
    current = next(
        record
        for record in obligations
        if record["intent"]["assignment_id"] == "assignment-review-current"
    )
    current["intent"]["input_bundle_sha256"] = "d" * 64
    current["obligation_id"] = obligation_id(current["intent"])
    report = verify_bundle(seal_bundle(bundle))
    assert "assignment_delivery_obligation_mismatch:assignment-review-current" in report.blockers
    assert "assignment_input_bundle_mismatch:assignment-review-current" in report.blockers


def test_canonical_obligation_and_acceptance_bind_runtime_and_submission() -> None:
    bundle = valid_bundle(mode="physical")
    obligations = bundle["service"]["approval_status"]["assignment_obligations"]
    colleague_b = next(
        record for record in obligations if record["intent"]["agent_principal_id"] == "agent:colleague_b"
    )
    colleague_b["intent"]["runtime"] = "codex"
    colleague_b["obligation_id"] = obligation_id(colleague_b["intent"])
    for event in bundle["service"]["events"]:
        if event["event_type"] in {"assignment.accepted", "assignment.session_rebound"}:
            event["details"]["submission_id"] = "submission-other"
    report = verify_bundle(seal_bundle(bundle))
    assert "assignment_delivery_obligation_mismatch:assignment-review-old" in report.blockers
    assert any(item.startswith("assignment_accepted_details_mismatch:") for item in report.blockers)


def test_obligation_and_reobservation_times_bind_to_the_run() -> None:
    bundle = valid_bundle(mode="physical")
    for record in bundle["service"]["approval_status"]["assignment_obligations"]:
        record["created_at"] = "2099-01-01T00:00:00Z"
        record["resolved_at"] = "2099-01-01T00:00:01Z"
    rebound_stage = next(
        item for item in bundle["lifecycle"]["assignments"] if item["purpose"] == "old_review"
    )
    reobserved = next(
        event
        for event in bundle["service"]["events"]
        if event["audit_id"] == rebound_stage["delivery_reobserved_event"]
    )
    reobserved["at"] = "2026-09-11T10:06:30Z"
    bundle["service"]["events"].sort(key=lambda event: event["at"])
    report = verify_bundle(seal_bundle(bundle))
    assert any(item.startswith("assignment_obligation_time_mismatch:") for item in report.blockers)
    assert "rebound_delivery_before_recovery:delivery-review-old" in report.blockers


def test_submission_and_session_starts_precede_observed_work() -> None:
    bundle = valid_bundle(mode="physical")
    submission = _service_event(bundle, "submission.created")
    submission["at"] = "2026-09-11T10:44:00Z"
    colleague_b_initial = next(
        event
        for event in bundle["service"]["events"]
        if event["event_type"] == "session.started"
        and event["session_id"] == "session:colleague_b:initial"
    )
    colleague_b_initial["at"] = "2026-09-11T10:05:15Z"
    bundle["service"]["events"].sort(key=lambda event: event["at"])
    report = verify_bundle(seal_bundle(bundle))
    assert "submission_not_before_old_review" in report.blockers
    assert "assignment_observation_precedes_session_start:assignment-review-old" in report.blockers


def test_session_start_is_bound_to_the_exact_agent_on_a_shared_host() -> None:
    bundle = valid_bundle(mode="physical")
    host = next(item for item in bundle["hosts"] if item["host_id"] == "colleague_b-mac")
    other = deepcopy(host["agents"][0])
    other.update(
        {
            "agent_principal_id": "agent:other",
            "delegation_root_id": "root-agent:other",
            "initial_session_id": "session:other:initial",
            "initial_credential_id": "credential:other:initial",
            "recovery_session_id": "session:other:recovery",
            "recovery_credential_id": "credential:other:recovery",
        }
    )
    host["agents"].append(other)

    stage = next(
        item for item in bundle["lifecycle"]["assignments"] if item["purpose"] == "current_review"
    )
    stage["agent_principal_id"] = "agent:other"
    stage_event_ids = {
        stage[field]
        for field in (
            "delivery_requested_event",
            "delivery_observed_event",
            "assignment_accepted_event",
            "result_event",
            "delivery_acknowledged_event",
        )
    }
    for event in bundle["service"]["events"]:
        if event["audit_id"] in stage_event_ids:
            event["agent_principal_id"] = "agent:other"
            event["session_id"] = "session:other:recovery"

    status = bundle["service"]["approval_status"]
    assignment = next(
        item
        for item in status["assignments"]
        if item["assignment_id"] == "assignment-review-current"
    )
    assignment["identity"].update(
        {
            "principal_id": "agent:other",
            "delegation_root_id": "root-agent:other",
            "session_id": "session:other:recovery",
        }
    )
    obligation = next(
        item
        for item in status["assignment_obligations"]
        if item["intent"]["assignment_id"] == "assignment-review-current"
    )
    obligation["intent"]["agent_principal_id"] = "agent:other"
    obligation["obligation_id"] = obligation_id(obligation["intent"])
    review = next(item for item in status["reviews"] if item["attestation_id"] == "review-current")
    review["reviewer_principal_id"] = "agent:other"
    bundle["service"]["events"].append(
        {
            "audit_id": "audit-other-recovery-session",
            "audit_source": "coordination",
            "event_type": "session.started",
            "project_id": PROJECT,
            "at": "2026-09-11T10:26:30Z",
            "human_principal_id": "human:colleague_b",
            "agent_principal_id": "agent:other",
            "session_id": "session:other:recovery",
            "details": {},
        }
    )
    bundle["service"]["events"].sort(key=lambda event: event["at"])

    report = verify_bundle(seal_bundle(bundle))
    assert (
        "assignment_observation_precedes_session_start:assignment-review-current" in report.blockers
    )


def test_resolved_obligation_cannot_retain_a_blocker() -> None:
    bundle = valid_bundle(mode="physical")
    bundle["service"]["approval_status"]["assignment_obligations"][0]["blocked_reason"] = (
        "policy_moved"
    )
    report = verify_bundle(seal_bundle(bundle))
    assert "resolved_service_obligation_blocked:assignment-review-old" in report.blockers


def test_non_utc_interruption_timestamp_blocks() -> None:
    bundle = valid_bundle(mode="physical")
    bundle["hosts"][0]["agents"][0]["interruption"]["at"] = "2026-09-11T12:25:30+02:00"
    report = verify_bundle(seal_bundle(bundle))
    assert not report.schema_valid
    assert not report.evidence_consistent
    assert any("interruption/at" in item for item in report.blockers)


def test_revision_and_current_review_must_precede_fresh_authorization() -> None:
    bundle = valid_bundle(mode="physical")
    current = next(
        item for item in bundle["lifecycle"]["assignments"] if item["purpose"] == "current_review"
    )
    by_id = {event["audit_id"]: event for event in bundle["service"]["events"]}
    for second, field in enumerate(
        (
            "delivery_requested_event",
            "delivery_observed_event",
            "assignment_accepted_event",
            "result_event",
            "delivery_acknowledged_event",
        ),
        start=1,
    ):
        by_id[current[field]]["at"] = f"2026-09-11T10:32:{second:02d}Z"
    bundle["service"]["events"].sort(key=lambda event: event["at"])
    report = verify_bundle(seal_bundle(bundle))
    assert not report.evidence_consistent
    assert "lifecycle_stage_order:current_review_before_fresh_authorization" in report.blockers


def test_revision_event_is_required() -> None:
    bundle = valid_bundle(mode="physical")
    revision_id = bundle["lifecycle"]["revision_event"]
    bundle["service"]["events"] = [
        event for event in bundle["service"]["events"] if event["audit_id"] != revision_id
    ]
    report = verify_bundle(seal_bundle(bundle))
    assert not report.evidence_consistent
    assert f"revision_event_missing:{revision_id}" in report.blockers


def test_duplicate_merge_effect_blocks_even_when_resealed() -> None:
    bundle = valid_bundle(mode="physical")
    duplicate = deepcopy(_service_event(bundle, "merge.recorded"))
    duplicate["audit_id"] = "audit-0044"
    duplicate["at"] = "2026-09-11T10:43:30Z"
    bundle["service"]["events"].append(duplicate)
    report = verify_bundle(seal_bundle(bundle))
    assert "exactly_one_merge_effect_required" in report.blockers


def test_unsealed_drift_is_detected() -> None:
    bundle = valid_bundle(mode="physical")
    bundle["repository"]["target_branch"] = "release"
    report = verify_bundle(bundle)
    assert "bundle_digest_mismatch" in report.blockers


def test_missing_lifecycle_event_blocks() -> None:
    bundle = valid_bundle(mode="physical")
    bundle["service"]["events"] = [
        event for event in bundle["service"]["events"] if event["event_type"] != "monitor.healthy"
    ]
    report = verify_bundle(seal_bundle(bundle))
    assert any(blocker.startswith("monitor_event_missing:") for blocker in report.blockers)


def test_secret_shaped_fields_are_rejected_before_schema() -> None:
    bundle = valid_bundle(mode="physical")
    bundle["service"]["events"][0]["details"]["access_token"] = "ghp_" + "x" * 32
    report = verify_bundle(bundle)
    assert report.verdict == "invalid"
    assert "secret-bearing field" in report.blockers[0]


def test_embedded_governance_bearer_is_rejected() -> None:
    bundle = valid_bundle(mode="physical")
    bundle["service"]["events"][0]["details"]["message"] = (
        "captured agv1.payload.signature inside text"
    )
    report = verify_bundle(bundle)
    assert report.verdict == "invalid"
    assert "secret-shaped value" in report.blockers[0]


def test_every_service_event_is_project_bound() -> None:
    bundle = valid_bundle(mode="physical")
    for event in bundle["service"]["events"]:
        if event["event_type"] != "submission.created":
            event["project_id"] = "unrelated-project"
    report = verify_bundle(seal_bundle(bundle))
    assert any(blocker.startswith("event_project_mismatch:") for blocker in report.blockers)


def test_rebound_binds_interrupted_and_recovery_sessions() -> None:
    bundle = valid_bundle(mode="physical")
    rebound = _service_event(bundle, "delivery.receiver_rebound")
    rebound["details"]["previous_session_id"] = "session:third"
    report = verify_bundle(seal_bundle(bundle))
    assert "delivery_rebound_session_mismatch:colleague_b-mac" in report.blockers


def test_rebound_delivery_must_predate_interruption() -> None:
    bundle = valid_bundle(mode="physical")
    bundle["hosts"][1]["agents"][0]["interruption"]["at"] = "2026-09-11T10:03:30Z"
    report = verify_bundle(seal_bundle(bundle))
    assert "rebound_delivery_interruption_order:delivery-review-old" in report.blockers


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    )
    return result.stdout.strip()


def _commit(repo: Path, content: str) -> str:
    (repo / "tracked.txt").write_text(content, encoding="utf-8")
    _git(repo, "add", "tracked.txt")
    _git(
        repo,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.invalid",
        "commit",
        "-qm",
        content,
    )
    return _git(repo, "rev-parse", "HEAD")


def _session(
    *,
    human: str,
    device: str,
    agent: str,
    session: str,
    credential: str,
    started: str,
    server: str,
    expires: str,
) -> dict:
    return {
        "ok": True,
        "session_binding": {
            "schema_version": "1",
            "request_id": f"request-{session}",
            "project_id": PROJECT,
            "clone_id": "clone-local",
            "worktree_id": "worktree-local",
            "runtime": "codex",
            "model": "GPT-6",
            "roles": ["integration"],
            "session_id": session,
            "credential_id": credential,
            "agent_principal_id": agent,
            "human_principal_id": human,
            "delegation_root_id": "root-local",
            "device_id": device,
            "started_at": started,
            "status": "active",
            "expires_at": expires,
            "server_time": server,
        },
    }


def test_capture_hashes_files_and_extracts_service_bound_identity(tmp_path: Path) -> None:
    repo = tmp_path / "example-consumer"
    _git(tmp_path, "init", "-q", "-b", "main", str(repo))
    _git(repo, "remote", "add", "origin", REMOTE)
    initial_target = _commit(repo, "initial")
    reviewed_target = _commit(repo, "reviewed")
    current_target = _commit(repo, "current")
    candidate = _commit(repo, "candidate")

    wheel = tmp_path / "multi_agentic-0.7.0-py3-none-any.whl"
    wheel.write_bytes(b"reviewed-wheel")
    wheel_sha = hashlib.sha256(wheel.read_bytes()).hexdigest()
    lock = tmp_path / "toolchain-lock.json"
    _write(
        lock,
        {
            "package": {
                "version": "0.7.0",
                "reviewed_source": {"commit": SHA["toolchain"]},
                "wheel": {"sha256": wheel_sha},
            },
            "runtime_profiles": {"authentication": {"credential_helper": None}},
        },
    )
    manifest = tmp_path / "install-manifest.json"
    _write(manifest, {"schema_version": 1, "profile": "coordination"})
    initial = tmp_path / "initial-session.json"
    recovery = tmp_path / "recovery-session.json"
    _write(
        initial,
        _session(
            human="human:tobias",
            device="device:tobias",
            agent="agent:tobias",
            session="session:initial",
            credential="credential:initial",
            started="2026-09-11T10:00:00Z",
            server="2026-09-11T10:01:00Z",
            expires="2026-09-11T11:00:00Z",
        ),
    )
    _write(
        recovery,
        _session(
            human="human:tobias",
            device="device:tobias",
            agent="agent:tobias",
            session="session:recovery",
            credential="credential:recovery",
            started="2026-09-11T10:10:00Z",
            server="2026-09-11T10:11:00Z",
            expires="2026-09-11T11:10:00Z",
        ),
    )
    logs = {}
    for label in ("watcher-log", "worker-log", "handled-journal"):
        path = tmp_path / f"{label}.jsonl"
        path.write_text('{"event":"ok"}\n', encoding="utf-8")
        logs[label] = path
    config = {
        "schema": "multi-agentic.two-host-capture",
        "schema_version": 1,
        "evidence_mode": "simulation",
        "run_id": RUN,
        "host_id": "tobias-mac",
        "provenance_agent_principal_id": "agent:tobias",
        "repository": {
            "path": str(repo),
            "canonical_remote": REMOTE,
            "candidate_head_sha": candidate,
            "initial_target_sha": initial_target,
            "reviewed_target_sha": reviewed_target,
            "current_target_sha": current_target,
            "target_branch": "main",
        },
        "toolchain": {
            "lock_file": str(lock),
            "install_manifest_file": str(manifest),
            "wheel_file": str(wheel),
        },
        "agents": [
            {
                "initial_session_receipt": str(initial),
                "recovery_session_receipt": str(recovery),
                "interruption": {"kind": "process_kill", "at": "2026-09-11T10:05:00Z"},
            }
        ],
        "artifacts": [{"label": label, "path": str(path)} for label, path in logs.items()],
    }
    captured = capture_host(config, now=datetime(2026, 9, 11, 10, 12, tzinfo=timezone.utc))
    assert captured["project_id"] == PROJECT
    assert captured["human_principal_id"] == "human:tobias"
    assert captured["provenance_agent_principal_id"] == "agent:tobias"
    with pytest.raises(AcceptanceError, match="provenance agent must be declared"):
        capture_host(
            {**config, "provenance_agent_principal_id": "agent:undeclared"},
            now=datetime(2026, 9, 11, 10, 12, tzinfo=timezone.utc),
        )
    assert captured["agents"][0]["model"] == "GPT-6"
    assert captured["repository"]["candidate_head_sha"] == candidate
    assert captured["toolchain"]["wheel_sha256"] == "sha256:" + wheel_sha
    assert len(captured["artifacts"]) == 8
    unsigned = deepcopy(captured)
    digest = unsigned.pop("observation_sha256")
    assert (
        digest
        == "sha256:"
        + hashlib.sha256(
            json.dumps(
                unsigned, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":")
            ).encode()
        ).hexdigest()
    )


def test_capture_rejects_secret_bearing_config() -> None:
    config = {"credential": "not-allowed"}
    with pytest.raises(AcceptanceError, match="secret-bearing field"):
        capture_host(config)


def test_capture_session_renews_exact_binding_without_emitting_bearer(tmp_path: Path) -> None:
    token, environment = _verified_service_environment(tmp_path)
    seen: list[dict] = []

    class Backend:
        def __init__(self, _endpoint, _provider) -> None:
            self.closed = False

        def heartbeat(self, request):
            seen.append(dict(request))
            return {
                "ok": True,
                "session_binding": {
                    "schema_version": "1",
                    "request_id": request["request_id"],
                    **{
                        key: request[key]
                        for key in (
                            "project_id",
                            "clone_id",
                            "worktree_id",
                            "runtime",
                            "model",
                            "roles",
                            "session_id",
                        )
                    },
                    "credential_id": "credential:current",
                    "agent_principal_id": "agent:tobias",
                    "human_principal_id": "human:tobias",
                    "delegation_root_id": "root:tobias",
                    "device_id": "device:tobias",
                    "started_at": "2026-09-11T10:00:00Z",
                    "status": "active",
                    "expires_at": "2026-09-11T11:00:00Z",
                    "server_time": "2026-09-11T10:05:00Z",
                },
            }

        def close(self) -> None:
            self.closed = True

    config = {
        "schema": "multi-agentic.two-host-session-capture",
        "schema_version": 1,
        "governance_url": "https://governance.tailnet.example",
        "governance_token_file": str(token),
        "project_id": PROJECT,
        "clone_id": "clone-local",
        "worktree_id": "worktree-local",
        "runtime": "codex",
        "model": "GPT-6",
        "roles": ["integration"],
        "session_id": "session:current",
    }
    result = capture_session(config, backend_factory=Backend, environ=environment)
    assert result["session_binding"]["agent_principal_id"] == "agent:tobias"
    assert seen[0]["require_session_binding"] is True
    assert "token" not in json.dumps(result).lower()


def test_capture_service_reads_only_one_project_and_submission(tmp_path: Path) -> None:
    token, environment = _verified_service_environment(tmp_path)
    source = valid_bundle()
    requests: list[tuple[str, dict]] = []

    class Backend:
        def __init__(self, _endpoint, _provider) -> None:
            pass

        def acceptance_snapshot(self, request):
            requests.append(("snapshot", dict(request)))
            return _acceptance_snapshot(
                source["service"]["events"], source["service"]["approval_status"]
            )

        def close(self) -> None:
            pass

    config = {
        "schema": "multi-agentic.two-host-service-capture",
        "schema_version": 1,
        "governance_url": "https://governance.tailnet.example",
        "governance_token_file": str(token),
        "project_id": PROJECT,
        "submission_id": SUBMISSION,
    }
    audit, status = capture_service(
        config, backend_factory=Backend, environ=environment
    )
    assert len(audit["events"]) == 43
    assert status["state"] == "closed"
    assert requests == [
        (
            "snapshot",
            {"project_id": PROJECT, "submission_id": SUBMISSION, "limit": 999},
        )
    ]


def test_record_host_provenance_binds_redacted_digest_to_recovery_session(
    tmp_path: Path,
) -> None:
    token, environment = _verified_service_environment(tmp_path)
    observation = valid_bundle(mode="physical")["hosts"][0]
    observation_path = tmp_path / "host-observation.json"
    _write(observation_path, observation)
    agent = observation["agents"][0]
    requests: list[dict] = []

    class Backend:
        def __init__(self, _endpoint, _provider) -> None:
            pass

        def record_host_evidence(self, request):
            requests.append(dict(request))
            return {
                "ok": True,
                "host_evidence": {
                    "schema_version": "1",
                    "audit_id": "audit-provenance-tobias",
                    "recorded_at": "2026-09-11T10:46:00Z",
                    "captured_at": observation["captured_at"],
                    "project_id": observation["project_id"],
                    "run_id": observation["run_id"],
                    "host_id": observation["host_id"],
                    "observation_sha256": observation["observation_sha256"],
                    "human_principal_id": observation["human_principal_id"],
                    "agent_principal_id": agent["agent_principal_id"],
                    "delegation_root_id": agent["delegation_root_id"],
                    "device_id": observation["device_id"],
                    "clone_id": agent["clone_id"],
                    "worktree_id": agent["worktree_id"],
                    "runtime": agent["runtime"],
                    "model": agent["model"],
                    "session_id": agent["recovery_session_id"],
                    "credential_id": agent["recovery_credential_id"],
                    "roles": sorted(agent["roles"]),
                },
            }

        def close(self) -> None:
            pass

    config = {
        "schema": "multi-agentic.two-host-provenance-capture",
        "schema_version": 1,
        "governance_url": "https://governance.tailnet.example",
        "governance_token_file": str(token),
        "host_observation_file": str(observation_path),
        "agent_principal_id": agent["agent_principal_id"],
    }
    result = record_host_provenance(
        config, backend_factory=Backend, environ=environment
    )
    assert result["host_evidence"]["audit_id"] == "audit-provenance-tobias"
    assert requests[0]["observation_sha256"] == observation["observation_sha256"]
    assert requests[0]["host_id"] == "tobias-mac"
    assert requests[0]["human_principal_id"] == observation["human_principal_id"]
    assert requests[0]["agent_principal_id"] == agent["agent_principal_id"]
    assert requests[0]["session_id"] == agent["recovery_session_id"]
    assert requests[0]["credential_id"] == agent["recovery_credential_id"]
    assert requests[0]["request_id"] == requests[0]["idempotency_key"]
    assert "signature" not in json.dumps(result)

    class WrongSessionBackend(Backend):
        def record_host_evidence(self, request):
            response = super().record_host_evidence(request)
            response["host_evidence"]["session_id"] = "session:another"
            return response

    with pytest.raises(AcceptanceError, match="captured host binding"):
        record_host_provenance(
            config, backend_factory=WrongSessionBackend, environ=environment
        )
    changed_origin = {**config, "governance_url": "https://attacker.example.invalid"}
    with pytest.raises(AcceptanceError, match="reviewed release binding"):
        record_host_provenance(
            changed_origin, backend_factory=Backend, environ=environment
        )
    credential_root = Path(environment["AGENTIC_GOVERNANCE_CREDENTIAL_ROOT"])
    attacker_origin = credential_root / "attacker-origin.txt"
    attacker_origin.write_text("https://attacker.example.invalid\n", encoding="utf-8")
    attacker_origin.chmod(0o600)
    attacker_marker = attacker_origin.stat()
    attacker_identity = ":".join(
        str(value)
        for value in (
            attacker_marker.st_dev,
            attacker_marker.st_ino,
            attacker_marker.st_mode & 0o7777,
            attacker_marker.st_uid,
            attacker_marker.st_nlink,
            attacker_marker.st_size,
            attacker_marker.st_mtime_ns,
            attacker_marker.st_ctime_ns,
        )
    )
    redirected_environment = {
        **environment,
        "AGENTIC_GOVERNANCE_URL": "https://attacker.example.invalid",
        "AGENTIC_VERIFIED_GOVERNANCE_ORIGIN": "https://attacker.example.invalid",
        "AGENTIC_VERIFIED_GOVERNANCE_ORIGIN_LOCK_PATH": str(attacker_origin),
        "AGENTIC_VERIFIED_GOVERNANCE_ORIGIN_LOCK_STATE": "present",
        "AGENTIC_VERIFIED_GOVERNANCE_ORIGIN_LOCK_MARKER": attacker_identity,
        "AGENTIC_VERIFIED_GOVERNANCE_ORIGIN_LOCK_SHA256": hashlib.sha256(
            b"https://attacker.example.invalid\n"
        ).hexdigest(),
        "AGENTIC_VERIFIED_GOVERNANCE_ORIGIN_LOCK_MAX_BYTES": "4096",
    }

    def unexpected_backend(*_args, **_kwargs):  # pragma: no cover - failure sentinel
        raise AssertionError("a changed release origin must fail before token use")

    with pytest.raises(AcceptanceError, match="reviewed release binding"):
        record_host_provenance(
            changed_origin,
            backend_factory=unexpected_backend,
            environ=redirected_environment,
        )


def test_verify_online_requires_exact_fresh_service_history(tmp_path: Path) -> None:
    token, environment = _verified_service_environment(tmp_path)
    bundle = valid_bundle(mode="physical")
    live_events = deepcopy(bundle["service"]["events"])
    live_status = deepcopy(bundle["service"]["approval_status"])

    class Backend:
        def __init__(self, _endpoint, _provider) -> None:
            pass

        def acceptance_snapshot(self, _request):
            return _acceptance_snapshot(live_events, live_status)

        def close(self) -> None:
            pass

    config = {
        "schema": "multi-agentic.two-host-service-capture",
        "schema_version": 1,
        "governance_url": "https://governance.tailnet.example",
        "governance_token_file": str(token),
        "project_id": PROJECT,
        "submission_id": SUBMISSION,
    }
    report = verify_online_bundle(
        bundle, config, backend_factory=Backend, environ=environment
    )
    assert report.evidence_consistent
    assert report.physical_acceptance
    assert report.verdict == "physical_acceptance_verified"

    live_events.pop()
    mismatch = verify_online_bundle(
        bundle, config, backend_factory=Backend, environ=environment
    )
    assert not mismatch.evidence_consistent
    assert not mismatch.physical_acceptance
    assert mismatch.blockers == ("live_service_history_mismatch",)


def test_verify_online_never_upgrades_simulation_without_a_service_read() -> None:
    def unexpected_backend(*_args, **_kwargs):  # pragma: no cover - failure sentinel
        raise AssertionError("simulation verification must not read the service")

    report = verify_online_bundle(
        valid_bundle(),
        {"project_id": PROJECT, "submission_id": SUBMISSION},
        backend_factory=unexpected_backend,
    )
    assert not report.evidence_consistent
    assert not report.physical_acceptance
    assert report.blockers == ("online_physical_evidence_required",)


def test_real_backend_two_host_provenance_passes_physical_chain() -> None:
    from agentic_task.approval import AgentIdentity, ApprovalEngine
    from agentic_task.coordination import InMemoryCoordinationBackend
    from agentic_task.governance_backend import GovernanceCoordinationBackend
    from tests.test_governance_backend import Clock, Nonces

    bundle = valid_bundle(mode="physical")
    bundle["service"]["events"] = [
        event
        for event in bundle["service"]["events"]
        if event["event_type"] != "host_evidence.recorded"
    ]
    clock = Clock()
    clock.value = datetime(2026, 9, 11, 10, 40, tzinfo=timezone.utc)
    nonces = Nonces()
    coordination = InMemoryCoordinationBackend(clock=clock, session_ttl_seconds=3600)
    assert coordination.register_repository(
        {
            "request_id": "register-provenance-repository",
            "project_id": PROJECT,
            "canonical_remote": REMOTE,
            "git_host_repository_id": "1000000001",
        }
    )["ok"]
    identities: dict[str, AgentIdentity] = {}
    actors: dict[str, dict] = {}
    for host in bundle["hosts"]:
        agent = host["agents"][0]
        identity = AgentIdentity(
            principal_id=agent["agent_principal_id"],
            delegation_root_id=agent["delegation_root_id"],
            delegation_lineage=(),
            device_id=host["device_id"],
            runtime=agent["runtime"],
            model=agent["model"],
            model_family=f"family-{host['host_id']}",
            session_id=agent["recovery_session_id"],
            credential_id=agent["recovery_credential_id"],
            vendor="anthropic" if agent["runtime"] == "claude" else "openai",
        )
        identities[identity.principal_id] = identity
        assert coordination.register_clone(
            {
                "request_id": f"register-clone-{host['host_id']}",
                "project_id": PROJECT,
                "clone_id": agent["clone_id"],
                "worktree_id": agent["worktree_id"],
                "device_id": host["device_id"],
                "canonical_remote": REMOTE,
            }
        )["ok"]
        assert coordination.register_identity(
            {
                "request_id": f"register-identity-{host['host_id']}",
                "agent_principal_id": identity.principal_id,
                "human_principal_id": host["human_principal_id"],
                "delegation_root_id": identity.delegation_root_id,
                "device_id": identity.device_id,
                "credential_id": identity.credential_id,
                "roles": agent["roles"],
                "project_ids": [PROJECT],
            }
        )["ok"]
        assert coordination.start_session(
            {
                "request_id": f"start-session-{host['host_id']}",
                "session_id": identity.session_id,
                "project_id": PROJECT,
                "agent_principal_id": identity.principal_id,
                "credential_id": identity.credential_id,
                "clone_id": agent["clone_id"],
                "worktree_id": agent["worktree_id"],
                "roles": agent["roles"],
                "runtime": identity.runtime,
                "model": identity.model,
            }
        )["ok"]
        authenticated_actor = {
            "agent_principal_id": identity.principal_id,
            "human_principal_id": host["human_principal_id"],
            "delegation_root_id": identity.delegation_root_id,
            "session_id": identity.session_id,
            "credential_id": identity.credential_id,
            "roles": agent["roles"],
        }
        actors[host["host_id"]] = {
            "project_id": PROJECT,
            "agent_principal_id": identity.principal_id,
            "human_principal_id": host["human_principal_id"],
            "delegation_root_id": identity.delegation_root_id,
            "session_id": identity.session_id,
            "credential_id": identity.credential_id,
            "_authenticated_actor": authenticated_actor,
        }

    backend = GovernanceCoordinationBackend(
        coordination,
        ApprovalEngine((), clock=clock, nonce_source=nonces),
        principal_catalog=identities,
        clock=clock,
    )
    clock.advance(6 * 60)
    for index, host in enumerate(bundle["hosts"]):
        if index:
            clock.advance(60)
        response = backend.record_host_evidence(
            {
                **actors[host["host_id"]],
                "request_id": f"record-provenance-{host['host_id']}",
                "run_id": RUN,
                "host_id": host["host_id"],
                "observation_sha256": host["observation_sha256"],
                "captured_at": host["captured_at"],
            }
        )
        assert response["ok"], response

    live_audit = backend.audit_query(
        {**actors["tobias-mac"], "project_id": PROJECT, "limit": 999}
    )
    provenance = [
        event
        for event in live_audit["events"]
        if event["event_type"] == "host_evidence.recorded"
    ]
    assert len(provenance) == 2
    bundle["service"]["events"].extend(provenance)
    bundle["service"]["events"].sort(key=lambda event: event["at"])
    report = verify_bundle(seal_bundle(bundle))
    assert report.evidence_consistent, report.blockers
    assert not report.physical_acceptance
    assert report.verdict == "physical_evidence_consistent"


@pytest.mark.parametrize("indexed_sessions", [False, True])
def test_host_provenance_crosses_asgi_postgres_and_restart(
    monkeypatch: pytest.MonkeyPatch, indexed_sessions: bool
) -> None:
    admin_dsn = os.environ.get("AGENTIC_TEST_POSTGRES_DSN")
    if not admin_dsn:
        pytest.skip("AGENTIC_TEST_POSTGRES_DSN not configured")

    from urllib.parse import urlsplit
    from uuid import uuid4

    import psycopg
    from psycopg import sql

    from agentic_task import coordination, governance_backend, pilot_service as pilot
    from agentic_task.auth import CredentialIssuer, CredentialVerifier
    from agentic_task.backend import PROTOCOL_VERSION
    from agentic_task.postgres import PostgresStore
    from agentic_task.service import CoordinationASGIApp, POLICY_BINDING_FIELDS
    from tests.test_governance_backend import Fixture, PROJECT as BACKEND_PROJECT
    from tests.test_service import asgi_request

    fixture = Fixture()
    _, submitted = fixture.submit(request_id="asgi-provenance-submission")
    submission_id = submitted["submission"]["submission_id"]
    monkeypatch.setattr(governance_backend, "_utc_now", fixture.clock)
    monkeypatch.setattr(coordination, "_utc_now", fixture.clock)
    catalog = pilot.PilotCatalog(
        raw_hash="host-provenance-asgi-postgres-test",
        clones=(),
        coordination_identities=(),
        human_principals={
            identity.principal_id: "human-" + name
            for name, identity in fixture.identities.items()
        },
        principals=fixture.backend._principal_catalog,
        workers=(),
        allowed_model_families=frozenset(),
    )

    def factory() -> pilot.GovernanceBackendFactory:
        return pilot.GovernanceBackendFactory(
            catalog,
            b"approval-selection-secret-0000000",
            assignment_credential_issuer=pilot.assignment_credential_issuer(
                b"host-provenance-postgres-signing-key", catalog
            ),
            git_host_gateway=fixture.gateway,
            worker_attestation_verifier=fixture.worker_attestor,
            active_binding_signing_key=fixture.active_binding_key,
            autonomous_watcher_principals=("agent-proposer", "agent-correct"),
            canonical_remote=pilot.BOOTSTRAP_CANONICAL_REMOTE,
        )

    database = "agentic_host_provenance_" + uuid4().hex
    with psycopg.connect(admin_dsn, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(database)))
    dsn = urlsplit(admin_dsn)._replace(path="/" + database).geturl()
    try:
        store = PostgresStore(dsn)
        store.apply_migrations(Path(__file__).parents[1] / "migrations")
        with store.transaction() as cursor:
            cursor.execute(
                "INSERT INTO organizations(id,name) VALUES ('pilot-org','Pilot org')"
            )
            cursor.execute(
                "INSERT INTO repositories(project_id,organization_id,canonical_remote,"
                "service_identity,target_branch,enabled) "
                "VALUES (%s,'pilot-org',%s,'fixture','main',true)",
                (BACKEND_PROJECT, pilot.BOOTSTRAP_CANONICAL_REMOTE),
            )
        initial_factory = factory()
        state = {
            "state_version": "2",
            "worker_catalog_hash": catalog.raw_hash,
            "repository_binding_hash": initial_factory.repository_binding_hash,
            "backend": fixture.backend.export_state(),
        }
        store.mutate_snapshot(BACKEND_PROJECT, lambda _: (state, None))

        signing_key = b"host-provenance-asgi-bearer-key-32-bytes"
        identity = fixture.identities["correct"]
        now_epoch = fixture.clock().timestamp()
        token = CredentialIssuer(signing_key, clock=lambda: now_epoch).issue(
            organization_id="pilot-org",
            project_id=BACKEND_PROJECT,
            human_principal_id="human-correct",
            agent_principal_id=identity.principal_id,
            delegation_root_id=identity.delegation_root_id,
            session_id=identity.session_id,
            roles=["correctness"],
            credential_id=identity.credential_id,
            ttl_seconds=3600,
        )
        wrong_identity = fixture.identities["security"]
        wrong_token = CredentialIssuer(signing_key, clock=lambda: now_epoch).issue(
            organization_id="pilot-org",
            project_id=BACKEND_PROJECT,
            human_principal_id="human-security",
            agent_principal_id=wrong_identity.principal_id,
            delegation_root_id=wrong_identity.delegation_root_id,
            session_id=wrong_identity.session_id,
            roles=["security"],
            credential_id=wrong_identity.credential_id,
            ttl_seconds=3600,
        )
        policy = fixture.policy()
        binding = {key: policy[key] for key in POLICY_BINDING_FIELDS}

        def make_app() -> CoordinationASGIApp:
            backend = pilot.PostgresSnapshotBackend(
                PostgresStore(dsn),
                BACKEND_PROJECT,
                factory(),
                indexed_sessions=indexed_sessions,
            )
            return CoordinationASGIApp(
                backend,
                CredentialVerifier(signing_key, clock=lambda: now_epoch),
                organization_id="pilot-org",
                project_id=BACKEND_PROJECT,
                policy_binding=binding,
                policy_evidence_resolver=lambda: {
                    **policy,
                    "verified_at": int(now_epoch),
                    "expires_at": int(now_epoch) + 300,
                },
                clock=lambda: now_epoch,
            )

        captured_at = fixture.clock().isoformat().replace("+00:00", "Z")
        request_id = "asgi-record-host-provenance"
        body = {
            "protocol_version": PROTOCOL_VERSION,
            "request_id": request_id,
            "idempotency_key": request_id,
            "human_principal_id": "human-correct",
            "agent_principal_id": identity.principal_id,
            "delegation_root_id": identity.delegation_root_id,
            "session_id": identity.session_id,
            "credential_id": identity.credential_id,
            "run_id": "two-host-asgi-postgres",
            "host_id": "colleague_b-mac",
            "observation_sha256": "sha256:" + "a" * 64,
            "captured_at": captured_at,
        }
        wrong = asgi_request(
            make_app(),
            "POST",
            "/v1/evidence/host",
            token=wrong_token,
            request_id=request_id,
            idempotency_key=request_id,
            body=body,
        )
        assert wrong.status == 403
        assert wrong.body["error"]["code"] == "identity_binding_mismatch"
        foreign_body = {
            **body,
            "request_id": "asgi-foreign-host-label",
            "idempotency_key": "asgi-foreign-host-label",
            "human_principal_id": "human-security",
            "agent_principal_id": wrong_identity.principal_id,
            "delegation_root_id": wrong_identity.delegation_root_id,
            "session_id": wrong_identity.session_id,
            "credential_id": wrong_identity.credential_id,
        }
        foreign = asgi_request(
            make_app(), "POST", "/v1/evidence/host", token=wrong_token,
            request_id=foreign_body["request_id"],
            idempotency_key=foreign_body["idempotency_key"], body=foreign_body,
        )
        assert foreign.status == 200, foreign.body
        recorded = asgi_request(
            make_app(),
            "POST",
            "/v1/evidence/host",
            token=token,
            request_id=request_id,
            idempotency_key=request_id,
            body=body,
        )
        assert recorded.status == 200, recorded.body
        receipt = recorded.body["data"]["host_evidence"]
        assert receipt["human_principal_id"] == "human-correct"
        assert receipt["agent_principal_id"] == identity.principal_id
        assert receipt["device_id"] == identity.device_id
        assert receipt["session_id"] == identity.session_id
        assert receipt["credential_id"] == identity.credential_id

        def snapshot(app: CoordinationASGIApp, request_id: str) -> dict:
            response = asgi_request(
                app,
                "POST",
                "/v1/acceptance/snapshot",
                token=token,
                request_id=request_id,
                body={
                    "protocol_version": PROTOCOL_VERSION,
                    "request_id": request_id,
                    "submission_id": submission_id,
                    "limit": 999,
                },
            )
            assert response.status == 200, response.body
            return response.body["data"]["acceptance_snapshot"]

        first_snapshot = snapshot(make_app(), "asgi-acceptance-snapshot-first")
        fixture.clock.advance(1)
        after_restart = snapshot(make_app(), "asgi-acceptance-snapshot-after-restart")
        assert after_restart["snapshot_sha256"] == first_snapshot["snapshot_sha256"]
        provenance = [
            event
            for event in after_restart["events"]
            if event["event_type"] == "host_evidence.recorded"
        ]
        assert len(provenance) == 2
        assert {event["agent_principal_id"] for event in provenance} == {
            identity.principal_id, wrong_identity.principal_id,
        }

        # Independent service instances share admission through PostgreSQL's
        # project transaction. A new factory on every call also exercises
        # restoration rather than an in-process counter.
        from concurrent.futures import ThreadPoolExecutor

        def append_capture(index: int):
            capture_id = f"asgi-capture-{index}"
            return asgi_request(
                make_app(), "POST", "/v1/evidence/host", token=token,
                request_id=capture_id, idempotency_key=capture_id,
                body={
                    **body, "request_id": capture_id, "idempotency_key": capture_id,
                    "run_id": f"capture-{index}",
                },
            )

        with ThreadPoolExecutor(max_workers=4) as executor:
            outcomes = list(executor.map(append_capture, range(35)))
        assert sum(response.status == 200 for response in outcomes) == 31
        for response in outcomes:
            if response.status != 200:
                assert response.body["error"]["code"] == "host_evidence_limit_exceeded", response.body
        replay_id = "asgi-replay-at-capacity"
        replay = asgi_request(
            make_app(), "POST", "/v1/evidence/host", token=token,
            request_id=replay_id, idempotency_key=replay_id,
            body={**body, "request_id": replay_id, "idempotency_key": replay_id},
        )
        assert replay.status == 200, replay.body
        assert replay.body["data"]["host_evidence"] == receipt
        final_snapshot = snapshot(make_app(), "asgi-acceptance-after-capacity")
        assert sum(
            event["event_type"] == "host_evidence.recorded"
            for event in final_snapshot["events"]
        ) == 33
    finally:
        with psycopg.connect(admin_dsn, autocommit=True) as admin:
            admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(database)))


def test_real_target_move_audit_and_closed_status_round_trip(tmp_path: Path) -> None:
    from tests.test_governance_backend import (
        Fixture,
        SHA as BACKEND_SHA,
        authorize_merge,
        reach_integration,
        record_merge,
        worker_verification_evidence,
    )

    fixture = Fixture()
    submission_id, _, old_integration = reach_integration(fixture)
    old_authority = authorize_merge(fixture, submission_id, old_integration)
    fixture.gateway.merge_target_move = "9" * 40
    stale = record_merge(
        fixture,
        submission_id,
        old_integration,
        old_authority,
        request_id="record-stale-merge",
    )
    assert stale["error"]["code"] == "target_moved"
    fixture.gateway.merge_target_move = None

    _, revised = fixture.submit(
        request_id="revision-after-target-move",
        extra={
            "revision_of_submission_id": submission_id,
            "target_sha": "9" * 40,
        },
    )
    current_review = revised["assignments"][0]
    scoped_review = fixture.accept(current_review, request_id="accept-current-review")
    reviewer = scoped_review["identity"]["principal_id"].removeprefix("agent-")
    reviewed = fixture.backend.record_review(
        {
            **fixture.actor(reviewer, scoped_assignment=scoped_review),
            "request_id": "record-current-review",
            "submission_id": submission_id,
            "assignment_id": scoped_review["assignment_id"],
            "head_sha": BACKEND_SHA["head"],
            "verdict": "approve",
            "checks": ["pytest"],
            "review_evidence": ["12 tests passed"],
            "goal_acknowledgement": fixture.goal_review_ack(
                submission_id, head_sha=BACKEND_SHA["head"], verdict="approve"
            ),
        }
    )
    current_integration = next(
        item for item in reviewed["assignments"] if item["purpose"] == "integration"
    )
    scoped_integration = fixture.accept(
        current_integration, request_id="accept-current-integration"
    )
    integrator = scoped_integration["identity"]["principal_id"].removeprefix("agent-")
    authority_request = {
        **fixture.actor(integrator, scoped_assignment=scoped_integration),
        "submission_id": submission_id,
        "assignment_id": scoped_integration["assignment_id"],
        "head_sha": BACKEND_SHA["head"],
        "target_sha": "9" * 40,
    }
    prepared = fixture.backend.authorize_merge(
        {**authority_request, "request_id": "prepare-current-merge"}
    )
    assert prepared["ok"]
    current_authority = fixture.backend.authorize_merge(
        {
            **authority_request,
            "request_id": "authorize-current-merge",
            "worker_verification": worker_verification_evidence(
                fixture,
                submission_id,
                scoped_integration["assignment_id"],
                actor_name=integrator,
            ),
        }
    )
    assert current_authority["ok"]
    merged = record_merge(
        fixture,
        submission_id,
        scoped_integration,
        dict(current_authority),
        request_id="record-current-merge",
    )
    monitor = next(item for item in merged["assignments"] if item["purpose"] == "monitor")
    scoped_monitor = fixture.accept(monitor, request_id="accept-current-monitor")
    closed = fixture.backend.authorize_revert(
        {
            **fixture.actor("monitor", scoped_assignment=scoped_monitor),
            "request_id": "record-healthy-monitor",
            "submission_id": submission_id,
            "assignment_id": scoped_monitor["assignment_id"],
            "signal": "healthy",
        }
    )
    assert closed["ok"] and closed["state"] == "closed"

    status = fixture.backend.approval_status(
        {**fixture.actor("proposer"), "submission_id": submission_id}
    )
    audit = fixture.backend.audit_query(
        {**fixture.actor("proposer"), "project_id": PROJECT, "limit": 999}
    )
    audit_path = tmp_path / "real-audit.json"
    status_path = tmp_path / "real-status.json"
    _write(audit_path, audit)
    _write(status_path, status)
    parsed_audit = load_json(audit_path)
    parsed_status = load_json(status_path)

    assert any(
        event["audit_source"] == "coordination" and not event["event_type"].startswith("session.")
        for event in parsed_audit["events"]
    )
    governed = [
        event
        for event in parsed_audit["events"]
        if event["event_type"]
        in {
            "review.recorded",
            "merge.authorized",
            "merge.target_moved",
            "merge.recorded",
            "monitor.healthy",
        }
    ]
    assert [event["event_type"] for event in governed] == [
        "review.recorded",
        "merge.authorized",
        "merge.target_moved",
        "review.recorded",
        "merge.authorized",
        "merge.recorded",
        "monitor.healthy",
    ]
    merge_event = next(event for event in governed if event["event_type"] == "merge.recorded")
    assert "assignment_id" not in merge_event["details"]
    assert parsed_status["target_sha"] == merged["merge"]["merge_commit_sha"]
    assert {item["assignment_id"] for item in parsed_status["assignments"]}.isdisjoint(
        {old_integration["assignment_id"]}
    )


def test_real_backend_delivery_recovery_chain_passes_full_verifier() -> None:
    from tests.test_assignment_delivery import (
        accept as accept_delivery,
        acknowledge as acknowledge_delivery,
        deliveries,
    )
    from tests.test_assignment_resume import ResumeFixture, restart_session
    from tests.test_governance_backend import (
        HOST_ID as BACKEND_HOST_ID,
        REMOTE as BACKEND_REMOTE,
        SHA as BACKEND_SHA,
        record_merge,
        worker_verification_evidence,
    )

    fixture = ResumeFixture()
    fixture.enable_goal()

    def tick() -> None:
        fixture.clock.advance(1)

    def record_review(assignment: dict, request_id: str) -> dict:
        reviewer = assignment["identity"]["principal_id"].removeprefix("agent-")
        response = fixture.backend.record_review(
            {
                **fixture.actor(reviewer, scoped_assignment=assignment),
                "request_id": request_id,
                "submission_id": submission_id,
                "assignment_id": assignment["assignment_id"],
                "head_sha": BACKEND_SHA["head"],
                "verdict": "approve",
                "checks": ["pytest"],
                "review_evidence": ["12 tests passed"],
                "goal_acknowledgement": fixture.goal_review_ack(
                    submission_id, head_sha=BACKEND_SHA["head"], verdict="approve"
                ),
            }
        )
        assert response["ok"], response
        return dict(response)

    _, submitted = fixture.submit(request_id="acceptance-submit")
    submission_id = submitted["submission"]["submission_id"]
    old_review = submitted["assignments"][0]

    tick()
    old_review_delivery = deliveries(fixture, old_review)[0]
    scoped_old_review = accept_delivery(fixture, old_review, old_review_delivery)["assignment"]
    reviewed = record_review(scoped_old_review, "acceptance-old-review")
    assert acknowledge_delivery(fixture, scoped_old_review, old_review_delivery)["ok"]

    tick()
    old_integration = next(
        item for item in reviewed["assignments"] if item["purpose"] == "integration"
    )
    old_authority_delivery = deliveries(fixture, old_integration)[0]
    scoped_old_integration = accept_delivery(fixture, old_integration, old_authority_delivery)[
        "assignment"
    ]
    old_integrator = scoped_old_integration["identity"]["principal_id"].removeprefix("agent-")
    old_authority_request = {
        **fixture.actor(old_integrator, scoped_assignment=scoped_old_integration),
        "submission_id": submission_id,
        "assignment_id": scoped_old_integration["assignment_id"],
        "head_sha": BACKEND_SHA["head"],
        "target_sha": BACKEND_SHA["target"],
    }
    assert fixture.backend.authorize_merge(
        {**old_authority_request, "request_id": "acceptance-prepare-old"}
    )["ok"]
    old_authority = fixture.backend.authorize_merge(
        {
            **old_authority_request,
            "request_id": "acceptance-authorize-old",
            "worker_verification": worker_verification_evidence(
                fixture,
                submission_id,
                scoped_old_integration["assignment_id"],
                actor_name=old_integrator,
            ),
        }
    )
    assert old_authority["ok"]
    assert acknowledge_delivery(fixture, scoped_old_integration, old_authority_delivery)["ok"]

    tick()
    stale_merge_delivery = deliveries(fixture, scoped_old_integration)[0]
    fixture.gateway.merge_target_move = "9" * 40
    stale = record_merge(
        fixture,
        submission_id,
        scoped_old_integration,
        dict(old_authority),
        request_id="acceptance-record-stale",
    )
    assert stale["error"]["code"] == "target_moved"
    assert acknowledge_delivery(fixture, scoped_old_integration, stale_merge_delivery)["ok"]
    fixture.gateway.merge_target_move = None

    tick()
    _, revised = fixture.submit(
        request_id="acceptance-revision",
        extra={"revision_of_submission_id": submission_id, "target_sha": "9" * 40},
    )

    tick()
    current_review = revised["assignments"][0]
    current_review_delivery = deliveries(fixture, current_review)[0]
    scoped_current_review = accept_delivery(fixture, current_review, current_review_delivery)[
        "assignment"
    ]
    reviewed = record_review(scoped_current_review, "acceptance-current-review")
    assert acknowledge_delivery(fixture, scoped_current_review, current_review_delivery)["ok"]

    tick()
    current_integration = next(
        item for item in reviewed["assignments"] if item["purpose"] == "integration"
    )
    current_authority_delivery = deliveries(fixture, current_integration)[0]
    assert accept_delivery(fixture, current_integration, current_authority_delivery)["ok"]
    correct_initial_session = fixture.identities["correct"].session_id
    correct_interrupted_at = fixture.clock() + timedelta(milliseconds=500)
    tick()
    restart_session(fixture, current_integration)
    correct_recovery_session = fixture.identities["correct"].session_id
    recovered_authority_delivery = deliveries(
        fixture, current_integration, recover_previous_sessions=True
    )[0]
    assert recovered_authority_delivery["delivery_id"] == current_authority_delivery["delivery_id"]
    scoped_current_integration = accept_delivery(
        fixture, current_integration, recovered_authority_delivery
    )["assignment"]
    current_integrator = scoped_current_integration["identity"]["principal_id"].removeprefix(
        "agent-"
    )
    current_authority_request = {
        **fixture.actor(current_integrator, scoped_assignment=scoped_current_integration),
        "submission_id": submission_id,
        "assignment_id": scoped_current_integration["assignment_id"],
        "head_sha": BACKEND_SHA["head"],
        "target_sha": "9" * 40,
    }
    assert fixture.backend.authorize_merge(
        {**current_authority_request, "request_id": "acceptance-prepare-current"}
    )["ok"]
    current_authority = fixture.backend.authorize_merge(
        {
            **current_authority_request,
            "request_id": "acceptance-authorize-current",
            "worker_verification": worker_verification_evidence(
                fixture,
                submission_id,
                scoped_current_integration["assignment_id"],
                actor_name=current_integrator,
            ),
        }
    )
    assert current_authority["ok"]
    assert acknowledge_delivery(fixture, scoped_current_integration, recovered_authority_delivery)[
        "ok"
    ]

    tick()
    merge_delivery = deliveries(fixture, scoped_current_integration)[0]
    merged = record_merge(
        fixture,
        submission_id,
        scoped_current_integration,
        dict(current_authority),
        request_id="acceptance-record-current",
    )
    assert merged["ok"], merged
    assert acknowledge_delivery(fixture, scoped_current_integration, merge_delivery)["ok"]

    tick()
    monitor = next(item for item in merged["assignments"] if item["purpose"] == "monitor")
    monitor_delivery = deliveries(fixture, monitor)[0]
    assert accept_delivery(fixture, monitor, monitor_delivery)["ok"]
    monitor_initial_session = fixture.identities["monitor"].session_id
    monitor_interrupted_at = fixture.clock() + timedelta(milliseconds=500)
    tick()
    restart_session(fixture, monitor)
    monitor_recovery_session = fixture.identities["monitor"].session_id
    recovered_monitor_delivery = deliveries(fixture, monitor, recover_previous_sessions=True)[0]
    assert recovered_monitor_delivery["delivery_id"] == monitor_delivery["delivery_id"]
    scoped_monitor = accept_delivery(fixture, monitor, recovered_monitor_delivery)["assignment"]
    closed = fixture.backend.authorize_revert(
        {
            **fixture.actor("monitor", scoped_assignment=scoped_monitor),
            "request_id": "acceptance-monitor-healthy",
            "submission_id": submission_id,
            "assignment_id": scoped_monitor["assignment_id"],
            "signal": "healthy",
        }
    )
    assert closed["ok"] and closed["state"] == "closed"
    assert acknowledge_delivery(fixture, scoped_monitor, recovered_monitor_delivery)["ok"]

    tick()
    status = fixture.backend.approval_status(
        {**fixture.actor("proposer"), "submission_id": submission_id}
    )
    audit = fixture.backend.audit_query(
        {**fixture.actor("proposer"), "project_id": PROJECT, "limit": 999}
    )
    events = audit["events"]

    def event_id(event_type: str, _occurrence: int = 0, **details: str) -> str:
        matches = [
            event
            for event in events
            if event["event_type"] == event_type
            and all(
                event.get(key, event.get("details", {}).get(key)) == value
                for key, value in details.items()
            )
        ]
        assert len(matches) > _occurrence, (event_type, details, matches)
        return str(matches[_occurrence]["audit_id"])

    def lifecycle_stage(
        assignment: dict,
        delivery: dict,
        *,
        purpose: str,
        operation: str,
        session_stage: str,
        acceptance_kind: str,
        result_event_type: str,
    ) -> dict:
        assignment_id = assignment["assignment_id"]
        delivery_id = delivery["delivery_id"]
        accepted_type = (
            "assignment.session_rebound"
            if acceptance_kind == "session_rebound"
            else "assignment.accepted"
        )
        return {
            "host_id": (
                "colleague_b-mac"
                if assignment["identity"]["principal_id"] == "agent-correct"
                else "tobias-mac"
            ),
            "agent_principal_id": assignment["identity"]["principal_id"],
            "assignment_id": assignment_id,
            "delivery_id": delivery_id,
            "role": assignment["role"],
            "purpose": purpose,
            "operation": operation,
            "session_stage": session_stage,
            "acceptance_kind": acceptance_kind,
            "delivery_requested_event": None,
            "delivery_observed_event": event_id(
                "delivery.receiver_observed", delivery_id=delivery_id
            ),
            "delivery_reobserved_event": (
                event_id(
                    "delivery.receiver_observed",
                    _occurrence=1,
                    delivery_id=delivery_id,
                )
                if acceptance_kind == "session_rebound"
                else None
            ),
            "assignment_accepted_event": (
                event_id(accepted_type, assignment_id=assignment_id)
                if operation == "evaluate"
                else None
            ),
            "result_event": event_id(
                result_event_type,
                submission_id=submission_id,
                **(
                    {"assignment_id": assignment_id}
                    if result_event_type not in {"merge.target_moved", "merge.recorded"}
                    else {}
                ),
            ),
            "delivery_acknowledged_event": event_id(
                "delivery.acknowledge", delivery_id=delivery_id
            ),
        }

    assignments = [
        lifecycle_stage(
            scoped_old_review,
            old_review_delivery,
            purpose="old_review",
            operation="evaluate",
            session_stage="initial",
            acceptance_kind="direct",
            result_event_type="review.recorded",
        ),
        lifecycle_stage(
            scoped_old_integration,
            old_authority_delivery,
            purpose="stale_authorization",
            operation="evaluate",
            session_stage="initial",
            acceptance_kind="direct",
            result_event_type="merge.authorized",
        ),
        lifecycle_stage(
            scoped_old_integration,
            stale_merge_delivery,
            purpose="stale_target_move",
            operation="record_merge",
            session_stage="initial",
            acceptance_kind="direct",
            result_event_type="merge.target_moved",
        ),
        lifecycle_stage(
            scoped_current_review,
            current_review_delivery,
            purpose="current_review",
            operation="evaluate",
            session_stage="initial",
            acceptance_kind="direct",
            result_event_type="review.recorded",
        ),
        lifecycle_stage(
            scoped_current_integration,
            recovered_authority_delivery,
            purpose="fresh_authorization",
            operation="evaluate",
            session_stage="recovery",
            acceptance_kind="session_rebound",
            result_event_type="merge.authorized",
        ),
        lifecycle_stage(
            scoped_current_integration,
            merge_delivery,
            purpose="integration",
            operation="record_merge",
            session_stage="recovery",
            acceptance_kind="direct",
            result_event_type="merge.recorded",
        ),
        lifecycle_stage(
            scoped_monitor,
            recovered_monitor_delivery,
            purpose="monitor",
            operation="evaluate",
            session_stage="recovery",
            acceptance_kind="session_rebound",
            result_event_type="monitor.healthy",
        ),
    ]

    def utc(value: datetime) -> str:
        return value.isoformat(timespec="microseconds").replace("+00:00", "Z")

    repository = {
        "git_host_repository_id": BACKEND_HOST_ID,
        "canonical_remote": BACKEND_REMOTE + ".git",
        "candidate_head_sha": BACKEND_SHA["head"],
        "initial_target_sha": BACKEND_SHA["target"],
        "reviewed_target_sha": "9" * 40,
        "current_target_sha": BACKEND_SHA["merge"],
        "target_branch": "main",
    }
    colleague_b = _host(
        "colleague_b-mac",
        "human-correct",
        "device-correct",
        "agent-correct",
        correct_initial_session,
        correct_recovery_session,
        utc(correct_interrupted_at),
    )
    tobias = _host(
        "tobias-mac",
        "human-monitor",
        "device-monitor",
        "agent-monitor",
        monitor_initial_session,
        monitor_recovery_session,
        utc(monitor_interrupted_at),
    )
    completed_at = fixture.clock()
    for host in (colleague_b, tobias):
        host["run_id"] = "real-backend-delivery-recovery"
        host["repository"] = {
            key: value for key, value in repository.items() if key != "git_host_repository_id"
        }
        host["captured_at"] = utc(completed_at + timedelta(seconds=1))
        host["agents"][0]["roles"] = (
            ["correctness"] if host["host_id"] == "colleague_b-mac" else ["monitor"]
        )
        authority_identity = (
            scoped_current_integration["identity"]
            if host["host_id"] == "colleague_b-mac"
            else scoped_monitor["identity"]
        )
        for field in ("delegation_root_id", "runtime", "model"):
            host["agents"][0][field] = authority_identity[field]
        host.pop("observation_sha256", None)
        host["observation_sha256"] = "sha256:" + "1" * 64

    stale_authorization_id = old_authority["authorization"]["authorization_id"]
    merge_id = merged["merge"]["merge_id"]
    lifecycle = {
        "submission_id": submission_id,
        "submission_event": event_id("submission.created", submission_id=submission_id),
        "revision_event": event_id("submission.revised", submission_id=submission_id),
        "host_recoveries": [
            {
                "host_id": "colleague_b-mac",
                "agent_principal_id": "agent-correct",
                "initial_session_event": event_id(
                    "session.started", session_id=correct_initial_session
                ),
                "recovery_session_event": event_id(
                    "session.started", session_id=correct_recovery_session
                ),
                "delivery_rebound_event": event_id(
                    "delivery.receiver_rebound",
                    delivery_id=current_authority_delivery["delivery_id"],
                ),
            },
            {
                "host_id": "tobias-mac",
                "agent_principal_id": "agent-monitor",
                "initial_session_event": event_id(
                    "session.started", session_id=monitor_initial_session
                ),
                "recovery_session_event": event_id(
                    "session.started", session_id=monitor_recovery_session
                ),
                "delivery_rebound_event": event_id(
                    "delivery.receiver_rebound", delivery_id=monitor_delivery["delivery_id"]
                ),
            },
        ],
        "assignments": assignments,
        "stale_review": {
            "stale_authority_event": event_id(
                "merge.authorized", authorization_id=stale_authorization_id
            ),
            "target_moved_event": event_id(
                "merge.target_moved", authorization_id=stale_authorization_id
            ),
            "stale_authorization_id": stale_authorization_id,
            "replacement_review_event": event_id(
                "review.recorded", assignment_id=scoped_current_review["assignment_id"]
            ),
        },
        "effect": {
            "fresh_authority_event": event_id(
                "merge.authorized",
                authorization_id=current_authority["authorization"]["authorization_id"],
            ),
            "merge_event": event_id("merge.recorded", merge_id=merge_id),
            "monitor_event": event_id("monitor.healthy", merge_id=merge_id),
            "merge_id": merge_id,
            "next_action": "none_terminal_closed",
        },
    }
    bundle = seal_bundle(
        {
            "$schema": "two-host-acceptance-schema.json",
            "schema": "multi-agentic.two-host-acceptance",
            "schema_version": 1,
            "evidence_mode": "simulation",
            "run_id": "real-backend-delivery-recovery",
            "project_id": PROJECT,
            "repository": repository,
            "window": {
                "started_at": events[0]["at"],
                "completed_at": utc(completed_at),
            },
            "hosts": [colleague_b, tobias],
            "service": {
                "source": "authenticated-acceptance-snapshot",
                "history_complete": True,
                "audit_export_sha256": "sha256:" + "d" * 64,
                "status_export_sha256": "sha256:" + "e" * 64,
                "events": events,
                "approval_status": status,
            },
            "lifecycle": lifecycle,
        }
    )
    report = verify_bundle(bundle)
    assert report.schema_valid, report.blockers
    assert report.evidence_consistent, "\n".join(report.blockers)
    assert report.verdict == "simulation_consistent"


def test_assemble_uses_source_file_hashes_and_cli_keeps_simulation_nonphysical(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    source = valid_bundle()
    host_files = []
    for index, host in enumerate(source["hosts"]):
        path = tmp_path / f"host-{index}.json"
        _write(path, host)
        host_files.append(path.name)
    audit = tmp_path / "audit.json"
    status = tmp_path / "status.json"
    lifecycle = tmp_path / "lifecycle.json"
    _write(
        audit,
        {
            "ok": True,
            "schema_version": "1",
            "project_id": PROJECT,
            "submission_id": SUBMISSION,
            "snapshot_sha256": source["service"]["snapshot_sha256"],
            "events": source["service"]["events"],
        },
    )
    _write(status, source["service"]["approval_status"])
    _write(lifecycle, source["lifecycle"])
    manifest = {
        "schema": "multi-agentic.two-host-acceptance",
        "schema_version": 1,
        "evidence_mode": "simulation",
        "run_id": RUN,
        "project_id": PROJECT,
        "repository": source["repository"],
        "window": source["window"],
        "host_observation_files": host_files,
        "service_audit_file": audit.name,
        "approval_status_file": status.name,
        "history_complete": True,
        "lifecycle_file": lifecycle.name,
    }
    assembled = assemble_bundle(manifest, base_directory=tmp_path)
    assert verify_bundle(assembled).evidence_consistent
    tampered_host = deepcopy(source["hosts"][0])
    tampered_host["platform"]["release"] = "forged"
    _write(tmp_path / host_files[0], tampered_host)
    with pytest.raises(AcceptanceError, match="incoming host observation digest differs"):
        assemble_bundle(manifest, base_directory=tmp_path)
    bundle_path = tmp_path / "bundle.json"
    write_new_json(bundle_path, assembled)
    assert main(["verify", str(bundle_path)]) == 1
    assert main(["verify", str(bundle_path), "--schema-only"]) == 0
    output = capsys.readouterr().out
    assert "simulation_consistent" in output


def test_write_new_json_never_overwrites_evidence(tmp_path: Path) -> None:
    output = tmp_path / "evidence.json"
    write_new_json(output, {"ok": True})
    assert output.stat().st_mode & 0o777 == 0o600
    with pytest.raises(AcceptanceError, match="already exists"):
        write_new_json(output, {"ok": False})


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="FIFO files are POSIX-only")
def test_load_json_rejects_fifo_without_blocking(tmp_path: Path) -> None:
    fifo = tmp_path / "evidence.fifo"
    os.mkfifo(fifo)
    with pytest.raises(AcceptanceError, match="not a regular file"):
        load_json(fifo)
