"""Service-owned assignment obligations, independent of transport sessions.

A signed delivery is only a reference. This registry is the trusted association
between that reference and immutable assignment work. Accepting a credential is
not completion: the registry follows the authoritative approval work stage.
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
from collections.abc import Iterable, Mapping
from datetime import datetime
from typing import Any


class AssignmentDeliveryError(ValueError):
    pass


_INTENT_FIELDS = frozenset(
    {
        "schema_version",
        "producer",
        "project_id",
        "submission_id",
        "assignment_id",
        "agent_principal_id",
        "runtime",
        "role",
        "purpose",
        "input_bundle_sha256",
        "goal_digest",
        "operation",
        "authorization_id",
        "expires_at",
    }
)
_RECORD_FIELDS = frozenset(
    {
        "intent",
        "status",
        "created_at",
        "resolved_at",
        "delivery_ids",
        "blocked_reason",
        "resolution_reason",
    }
)
_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,255}\Z")
_DIGEST = re.compile(r"[0-9a-f]{64}\Z")


def _timestamp(value: object) -> datetime:
    if not isinstance(value, str):
        raise AssignmentDeliveryError("obligation timestamp is missing")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise AssignmentDeliveryError("obligation timestamp is malformed") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise AssignmentDeliveryError("obligation timestamp requires timezone")
    return parsed


def canonical_intent(value: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(value, Mapping) or set(value) != _INTENT_FIELDS:
        raise AssignmentDeliveryError("assignment obligation fields differ")
    result = dict(value)
    if result["schema_version"] != "1" or result["producer"] != "governance-assignment-stage":
        raise AssignmentDeliveryError("assignment obligation producer is invalid")
    for name in (
        "project_id",
        "submission_id",
        "assignment_id",
        "agent_principal_id",
        "role",
        "purpose",
    ):
        if not isinstance(result[name], str) or not _IDENTIFIER.fullmatch(result[name]):
            raise AssignmentDeliveryError("assignment obligation identity is malformed")
    for name in ("input_bundle_sha256", "goal_digest"):
        if not isinstance(result[name], str) or not _DIGEST.fullmatch(result[name]):
            raise AssignmentDeliveryError("assignment obligation digest is malformed")
    if result["runtime"] not in ("claude", "codex"):
        raise AssignmentDeliveryError("assignment obligation runtime is unsupported")
    operation, authorization = result["operation"], result["authorization_id"]
    if operation == "evaluate":
        if authorization is not None:
            raise AssignmentDeliveryError("evaluation cannot carry a merge authorization")
    elif operation == "record_merge":
        if (
            result["purpose"] != "integration"
            or not isinstance(authorization, str)
            or not _IDENTIFIER.fullmatch(authorization)
        ):
            raise AssignmentDeliveryError("merge obligation authorization is malformed")
    else:
        raise AssignmentDeliveryError("assignment obligation operation is unsupported")
    _timestamp(result["expires_at"])
    return result


def intent_digest(intent: Mapping[str, Any]) -> str:
    return hashlib.sha256(
        json.dumps(
            canonical_intent(intent),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode()
    ).hexdigest()


def obligation_id(intent: Mapping[str, Any]) -> str:
    return "assignment-obligation-" + intent_digest(intent)


def delivery_payload(intent: Mapping[str, Any]) -> dict[str, str]:
    identifier = obligation_id(intent)
    return {
        "pointer": "agentic-artifact://assignment-obligations/" + identifier,
        "artifact_id": identifier,
        "artifact_sha": intent_digest(intent),
        "goal_digest": str(intent["goal_digest"]),
    }


class AssignmentObligations:
    """Snapshot-persisted obligations; transport attempts never own the work."""

    def __init__(self) -> None:
        self._records: dict[str, dict[str, Any]] = {}
        self._deliveries: dict[str, str] = {}
        self._blocked_submissions: dict[str, str] = {}

    def synchronize(
        self,
        intents: Iterable[Mapping[str, Any]],
        now: str,
        resolutions: Mapping[str, str] | None = None,
    ) -> list[dict[str, str]]:
        _timestamp(now)
        current = {obligation_id(value): canonical_intent(value) for value in intents}
        events = []
        for identifier, intent in current.items():
            if identifier not in self._records:
                self._records[identifier] = {
                    "intent": intent,
                    "status": "pending",
                    "created_at": now,
                    "resolved_at": None,
                    "delivery_ids": [],
                    "blocked_reason": None,
                    "resolution_reason": None,
                }
                events.append({"obligation_id": identifier, "status": "pending"})
            elif self._records[identifier]["status"] != "pending":
                raise AssignmentDeliveryError("resolved assignment work cannot regain authority")
        for identifier, record in self._records.items():
            if identifier not in current and record["status"] == "pending":
                record["status"] = "resolved"
                record["resolved_at"] = now
                record["resolution_reason"] = (resolutions or {}).get(
                    identifier, "stage_no_longer_actionable"
                )
                events.append({"obligation_id": identifier, "status": "resolved"})
        return events

    def records(self, *, project_id: str, principal_id: str | None = None) -> list[dict[str, Any]]:
        return [
            {"obligation_id": identifier, **copy.deepcopy(record)}
            for identifier, record in self._records.items()
            if record["intent"]["project_id"] == project_id
            and (principal_id is None or record["intent"]["agent_principal_id"] == principal_id)
        ]

    def get(self, identifier: str) -> dict[str, Any]:
        try:
            return {"obligation_id": identifier, **copy.deepcopy(self._records[identifier])}
        except (KeyError, TypeError) as exc:
            raise AssignmentDeliveryError("unknown service assignment obligation") from exc

    def for_delivery(self, delivery_id: str) -> dict[str, Any]:
        try:
            return self.get(self._deliveries[delivery_id])
        except (KeyError, TypeError) as exc:
            raise AssignmentDeliveryError(
                "delivery is not a service assignment obligation"
            ) from exc

    def attach(self, identifier: str, delivery_id: str) -> None:
        if not isinstance(delivery_id, str) or not _IDENTIFIER.fullmatch(delivery_id):
            raise AssignmentDeliveryError("delivery identifier is malformed")
        record = self.get(identifier)
        if record["status"] != "pending":
            raise AssignmentDeliveryError("resolved assignment cannot create a new delivery")
        previous = self._deliveries.get(delivery_id)
        if previous is not None and previous != identifier:
            raise AssignmentDeliveryError("delivery already belongs to another obligation")
        self._deliveries[delivery_id] = identifier
        if delivery_id not in self._records[identifier]["delivery_ids"]:
            self._records[identifier]["delivery_ids"].append(delivery_id)

    def export_state(self) -> dict[str, Any]:
        return {
            "schema_version": "1",
            "records": copy.deepcopy(self._records),
            "blocked_submissions": dict(self._blocked_submissions),
        }

    def block_submission(self, submission_id: str) -> None:
        if not isinstance(submission_id, str) or not _IDENTIFIER.fullmatch(submission_id):
            raise AssignmentDeliveryError("blocked submission identifier is malformed")
        self._blocked_submissions[submission_id] = "policy_moved"

    def submission_blocked(self, submission_id: str) -> bool:
        return submission_id in self._blocked_submissions

    def mark_blocked(self, identifier: str, reason: str) -> None:
        self.get(identifier)
        if reason != "policy_moved":
            raise AssignmentDeliveryError("unsupported obligation blocking reason")
        self._records[identifier]["blocked_reason"] = reason
        self.block_submission(self._records[identifier]["intent"]["submission_id"])

    @classmethod
    def from_state(cls, state: Mapping[str, Any]) -> AssignmentObligations:
        if (
            not isinstance(state, Mapping)
            or set(state) != {"schema_version", "records", "blocked_submissions"}
            or state["schema_version"] != "1"
            or not isinstance(state["records"], Mapping)
            or not isinstance(state["blocked_submissions"], Mapping)
        ):
            raise AssignmentDeliveryError("assignment obligation registry is malformed")
        result = cls()
        for submission_id, reason in state["blocked_submissions"].items():
            if reason != "policy_moved":
                raise AssignmentDeliveryError("invalid submission blocking reason")
            result.block_submission(submission_id)
        for identifier, record in state["records"].items():
            if not isinstance(record, Mapping) or set(record) != _RECORD_FIELDS:
                raise AssignmentDeliveryError("assignment obligation state fields differ")
            intent = canonical_intent(record["intent"])
            if identifier != obligation_id(intent):
                raise AssignmentDeliveryError("assignment obligation digest differs")
            created = _timestamp(record["created_at"])
            if record["blocked_reason"] not in (None, "policy_moved"):
                raise AssignmentDeliveryError("invalid obligation blocking reason")
            if record["blocked_reason"] is not None and not result.submission_blocked(
                intent["submission_id"]
            ):
                raise AssignmentDeliveryError("obligation lacks its permanent submission block")
            if record["status"] == "pending":
                if record["resolved_at"] is not None or record["resolution_reason"] is not None:
                    raise AssignmentDeliveryError("pending obligation has a resolution")
            elif record["status"] == "resolved":
                if record["resolution_reason"] not in {
                    "stage_no_longer_actionable",
                    "policy_moved",
                    "blocked_assignment_expired",
                    "blocked_authorization_unavailable",
                }:
                    raise AssignmentDeliveryError("invalid obligation resolution reason")
                if _timestamp(record["resolved_at"]) < created:
                    raise AssignmentDeliveryError("obligation resolution predates creation")
            else:
                raise AssignmentDeliveryError("assignment obligation status is invalid")
            ids = record["delivery_ids"]
            if (
                not isinstance(ids, list)
                or any(
                    not isinstance(value, str)
                    or not _IDENTIFIER.fullmatch(value)
                    or value in result._deliveries
                    for value in ids
                )
                or len(set(ids)) != len(ids)
            ):
                raise AssignmentDeliveryError("assignment obligation delivery index is invalid")
            result._records[identifier] = copy.deepcopy(dict(record))
            result._deliveries.update({value: identifier for value in ids})
        return result
