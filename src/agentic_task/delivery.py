"""Durable, observation-gated cross-runtime delivery.

The delivery boundary deliberately carries references, never decisions or
message bodies.  A sender asks the governance service to deliver an immutable
artifact reference.  External side effects are not acknowledged until the
service has independently read the resulting artifact back from the target.

Runtime wakeups use the same state machine.  A receiver-authenticated watcher
poll is the independent observation, and a durable handled journal prevents a
lost acknowledgement response from invoking the wakeup handler twice.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import tempfile
import time
from bisect import bisect_right
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import urlsplit

from jsonschema import Draft202012Validator

from agentic_task.record_policy import AUTHORITY_DECISION_KEYS


DELIVERY_SCHEMA_VERSION = "1.0"
DELIVERY_SIGNATURE_ALGORITHM = "hmac-sha256"

DELIVERY_KINDS = frozenset(
    {
        "github_review",
        "github_comment",
        "github_merge",
        "runtime_wakeup",
    }
)
GITHUB_DELIVERY_KINDS = frozenset({"github_review", "github_comment", "github_merge"})
DELIVERY_STATES = frozenset(
    {
        "requested",
        "submitted",
        "externally_observed",
        "acknowledged",
        "dead_letter",
    }
)
DELIVERY_PAYLOAD_FIELDS = frozenset({"pointer", "artifact_id", "artifact_sha", "goal_digest"})
_SENDER_FIELDS = frozenset(
    {
        "agent_principal_id",
        "runtime",
        "human_principal_id",
        "delegation_root_id",
        "session_id",
        "credential_id",
    }
)
_RUNTIME_RECEIVER_FIELDS = frozenset({"type", "runtime", "runtime_principal", "runtime_session"})
_GITHUB_RECEIVER_FIELDS = frozenset({"type", "repository_id"})
_HEX_SHA = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?\Z")
_HEX_DIGEST = re.compile(r"[0-9a-f]{64}\Z")
_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,255}\Z")
FORBIDDEN_DELIVERY_KEYS = AUTHORITY_DECISION_KEYS

DELIVERY_REQUEST_SCHEMA: Mapping[str, Any] = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "type": "object",
    "additionalProperties": False,
    "required": ["delivery_kind", "receiver", "payload"],
    "properties": {
        "delivery_kind": {"enum": sorted(DELIVERY_KINDS)},
        "payload": {
            "type": "object",
            "additionalProperties": False,
            "required": sorted(DELIVERY_PAYLOAD_FIELDS),
            "properties": {
                "pointer": {"type": "string", "minLength": 1, "maxLength": 2048},
                "artifact_id": {
                    "type": "string",
                    "pattern": r"^[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,255}$",
                },
                "artifact_sha": {
                    "type": "string",
                    "pattern": r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$",
                },
                "goal_digest": {"type": "string", "pattern": r"^[0-9a-f]{64}$"},
            },
        },
        "receiver": {
            "oneOf": [
                {
                    "type": "object",
                    "additionalProperties": False,
                    "required": sorted(_RUNTIME_RECEIVER_FIELDS),
                    "properties": {
                        "type": {"const": "runtime"},
                        "runtime": {"enum": ["claude", "codex"]},
                        "runtime_principal": {
                            "type": "string",
                            "pattern": r"^[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,255}$",
                        },
                        "runtime_session": {
                            "type": "string",
                            "pattern": r"^[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,255}$",
                        },
                    },
                },
                {
                    "type": "object",
                    "additionalProperties": False,
                    "required": sorted(_GITHUB_RECEIVER_FIELDS),
                    "properties": {
                        "type": {"const": "github"},
                        "repository_id": {
                            "type": "string",
                            "pattern": r"^[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,255}$",
                        },
                    },
                },
            ]
        },
    },
    "allOf": [
        {
            "if": {"properties": {"delivery_kind": {"const": "runtime_wakeup"}}},
            "then": {"properties": {"receiver": {"properties": {"type": {"const": "runtime"}}}}},
            "else": {"properties": {"receiver": {"properties": {"type": {"const": "github"}}}}},
        }
    ],
}
_DELIVERY_REQUEST_VALIDATOR = Draft202012Validator(DELIVERY_REQUEST_SCHEMA)


JsonObject = dict[str, Any]


class DeliveryError(RuntimeError):
    """A stable fail-closed delivery error."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class DeliveryGatewayError(RuntimeError):
    """An external target failed before its effect could be confirmed."""

    def __init__(self, code: str = "delivery_target_unavailable") -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True, slots=True)
class DeliverySubmissionRequest:
    """Pointer-only request presented to an external delivery adapter."""

    delivery_id: str
    delivery_kind: str
    project_id: str
    receiver: Mapping[str, str]
    payload: Mapping[str, str]
    sender: Mapping[str, str]
    expires_at: datetime
    idempotency_key: str
    signature_algorithm: str
    signing_key_id: str
    delivery_signature: str


@dataclass(frozen=True, slots=True)
class SubmittedDeliveryArtifact:
    """Identity returned by the external target after a submission attempt."""

    artifact_id: str
    artifact_sha: str


@dataclass(frozen=True, slots=True)
class DeliveryObservationRequest:
    """Exact artifact identity that must be independently refetched."""

    delivery_id: str
    delivery_kind: str
    project_id: str
    receiver: Mapping[str, str]
    expected_artifact_id: str
    expected_artifact_sha: str


@dataclass(frozen=True, slots=True)
class ObservedDeliveryArtifact:
    """Artifact identity obtained by a fresh target read."""

    artifact_id: str
    artifact_sha: str


class DeliveryGateway(Protocol):
    """Target adapter with deliberately separate mutate and read methods."""

    supported_kinds: frozenset[str]

    def submit(self, request: DeliverySubmissionRequest) -> SubmittedDeliveryArtifact: ...

    def observe(self, request: DeliveryObservationRequest) -> ObservedDeliveryArtifact | None: ...


class DeliveryClient(Protocol):
    """Narrow client used by :class:`DurableRuntimeWatcher`."""

    def read_deliveries(self, request: Mapping[str, Any]) -> Mapping[str, Any]: ...

    def acknowledge_delivery(self, request: Mapping[str, Any]) -> Mapping[str, Any]: ...


def _canonical_json(value: Mapping[str, Any]) -> bytes:
    try:
        return json.dumps(
            value,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise DeliveryError("invalid_delivery", "delivery value is not canonical JSON") from exc


def _sha256(value: Mapping[str, Any]) -> str:
    return hashlib.sha256(_canonical_json(value)).hexdigest()


def _timestamp(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_timestamp(value: object) -> datetime:
    if not isinstance(value, str) or not value.endswith("Z"):
        raise DeliveryError("invalid_delivery_state", "delivery timestamp is malformed")
    try:
        parsed = datetime.fromisoformat(value[:-1] + "+00:00")
    except ValueError as exc:
        raise DeliveryError("invalid_delivery_state", "delivery timestamp is malformed") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise DeliveryError("invalid_delivery_state", "delivery timestamp is not UTC")
    return parsed.astimezone(timezone.utc)


def _identifier(value: object, field: str) -> str:
    if not isinstance(value, str) or _IDENTIFIER.fullmatch(value) is None:
        raise DeliveryError("invalid_delivery", f"{field} is malformed")
    return value


def forbidden_delivery_key(value: object) -> str | None:
    """Find a prohibited authority/identity key in an untrusted envelope."""

    if isinstance(value, Mapping):
        for raw_key, nested in value.items():
            key = str(raw_key).strip().lower()
            if key in FORBIDDEN_DELIVERY_KEYS:
                return key
            found = forbidden_delivery_key(nested)
            if found is not None:
                return found
    elif isinstance(value, list):
        for nested in value:
            found = forbidden_delivery_key(nested)
            if found is not None:
                return found
    return None


def validate_delivery_request(value: object) -> tuple[str, dict[str, str], dict[str, str]]:
    """Validate the canonical JSON Schema and semantic pointer constraints."""

    forbidden = forbidden_delivery_key(value)
    if forbidden is not None:
        raise DeliveryError(
            "forbidden_delivery_key",
            f"delivery envelope cannot carry {forbidden}",
        )
    errors = sorted(
        _DELIVERY_REQUEST_VALIDATOR.iter_errors(value),
        key=lambda error: tuple(str(part) for part in error.absolute_path),
    )
    if errors:
        raise DeliveryError(
            "invalid_delivery_schema",
            f"delivery envelope violates the canonical schema: {errors[0].message}",
        )
    assert isinstance(value, Mapping)
    kind = str(value["delivery_kind"])
    return (
        kind,
        validate_delivery_receiver(kind, value["receiver"]),
        validate_delivery_payload(value["payload"]),
    )


def _validate_pointer(value: object) -> str:
    if not isinstance(value, str) or not value or len(value) > 2048 or value != value.strip():
        raise DeliveryError("invalid_delivery", "delivery pointer is malformed")
    parsed = urlsplit(value)
    if (
        parsed.scheme not in {"agentic-artifact", "https"}
        or not parsed.netloc
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        raise DeliveryError(
            "invalid_delivery",
            "delivery pointer must be a credential-free artifact URI without query or fragment",
        )
    return value


def validate_delivery_payload(value: object) -> dict[str, str]:
    """Return the exact pointer-only payload or reject it."""

    if not isinstance(value, Mapping) or set(value) != DELIVERY_PAYLOAD_FIELDS:
        raise DeliveryError(
            "invalid_delivery_payload",
            "delivery payload must contain only pointer, artifact_id, artifact_sha, and goal_digest",
        )
    forbidden = forbidden_delivery_key(value)
    if forbidden is not None:
        raise DeliveryError("forbidden_delivery_key", f"delivery payload cannot carry {forbidden}")
    pointer = _validate_pointer(value.get("pointer"))
    artifact_id = _identifier(value.get("artifact_id"), "artifact_id")
    artifact_sha = value.get("artifact_sha")
    goal_digest = value.get("goal_digest")
    if not isinstance(artifact_sha, str) or _HEX_SHA.fullmatch(artifact_sha) is None:
        raise DeliveryError("invalid_delivery_payload", "artifact_sha must be an exact SHA")
    if not isinstance(goal_digest, str) or _HEX_DIGEST.fullmatch(goal_digest) is None:
        raise DeliveryError("invalid_delivery_payload", "goal_digest must be a SHA-256 digest")
    return {
        "pointer": pointer,
        "artifact_id": artifact_id,
        "artifact_sha": artifact_sha,
        "goal_digest": goal_digest,
    }


def validate_delivery_receiver(kind: str, value: object) -> dict[str, str]:
    if not isinstance(value, Mapping):
        raise DeliveryError("invalid_delivery_receiver", "delivery receiver must be an object")
    if kind == "runtime_wakeup":
        if set(value) != _RUNTIME_RECEIVER_FIELDS or value.get("type") != "runtime":
            raise DeliveryError(
                "invalid_delivery_receiver", "runtime receiver has an unexpected schema"
            )
        runtime = value.get("runtime")
        if runtime not in {"claude", "codex"}:
            raise DeliveryError(
                "invalid_delivery_receiver", "runtime receiver must be claude or codex"
            )
        return {
            "type": "runtime",
            "runtime": str(runtime),
            "runtime_principal": _identifier(value.get("runtime_principal"), "runtime_principal"),
            "runtime_session": _identifier(value.get("runtime_session"), "runtime_session"),
        }
    if kind in GITHUB_DELIVERY_KINDS:
        if set(value) != _GITHUB_RECEIVER_FIELDS or value.get("type") != "github":
            raise DeliveryError(
                "invalid_delivery_receiver", "GitHub receiver has an unexpected schema"
            )
        return {
            "type": "github",
            "repository_id": _identifier(value.get("repository_id"), "repository_id"),
        }
    raise DeliveryError("invalid_delivery_kind", "delivery kind is unsupported")


def _sender(value: Mapping[str, Any]) -> dict[str, str]:
    if set(value) != _SENDER_FIELDS:
        raise DeliveryError("invalid_sender_identity", "sender identity has an unexpected schema")
    return {field: _identifier(value.get(field), field) for field in sorted(_SENDER_FIELDS)}


class DurableDeliveryOutbox:
    """In-memory durable state machine with JSON snapshot persistence."""

    STATE_VERSION = "2"

    def __init__(
        self,
        *,
        signing_key: bytes | None,
        signing_key_id: str | None = None,
        gateway: DeliveryGateway | None = None,
        ttl_seconds: int = 24 * 60 * 60,
        max_failures: int = 5,
        retry_base_seconds: int = 5,
        max_log_events: int = 10_000,
    ) -> None:
        if signing_key is not None and len(signing_key) < 32:
            raise ValueError("delivery signing key must contain at least 32 bytes")
        if signing_key_id is not None:
            _identifier(signing_key_id, "delivery signing key ID")
        if isinstance(ttl_seconds, bool) or not 60 <= ttl_seconds <= 24 * 60 * 60:
            raise ValueError("delivery TTL must be between 60 seconds and 24 hours")
        if isinstance(max_failures, bool) or not 1 <= max_failures <= 20:
            raise ValueError("delivery max_failures must be between 1 and 20")
        if isinstance(retry_base_seconds, bool) or not 1 <= retry_base_seconds <= 3600:
            raise ValueError("delivery retry base must be between 1 and 3600 seconds")
        if isinstance(max_log_events, bool) or not 100 <= max_log_events <= 1_000_000:
            raise ValueError("delivery max_log_events must be between 100 and 1000000")
        self._signing_key = signing_key
        self._signing_key_id = signing_key_id or (
            "delivery-hmac-sha256:" + hashlib.sha256(signing_key).hexdigest()[:16]
            if signing_key is not None
            else None
        )
        self._gateway = gateway
        self._ttl_seconds = ttl_seconds
        self._max_failures = max_failures
        self._retry_base_seconds = retry_base_seconds
        self._max_log_events = max_log_events
        self._records: dict[str, JsonObject] = {}
        self._fingerprints: dict[str, str] = {}
        self._receiver_index: dict[str, list[str]] = {}
        self._events: list[JsonObject] = []
        self._project_events: dict[str, list[JsonObject]] = {}
        self._project_event_sequences: dict[str, list[int]] = {}
        self._event_counter = 0
        self._counter = 0

    @property
    def available(self) -> bool:
        return self._signing_key is not None and self._signing_key_id is not None

    @property
    def supported_kinds(self) -> frozenset[str]:
        kinds = getattr(self._gateway, "supported_kinds", frozenset())
        if not isinstance(kinds, frozenset) or not kinds <= GITHUB_DELIVERY_KINDS:
            return frozenset()
        return kinds

    @property
    def gatewayed(self) -> bool:
        """Whether a gateway explicitly supports every required GitHub kind."""

        return GITHUB_DELIVERY_KINDS <= self.supported_kinds

    @staticmethod
    def _immutable_envelope(record: Mapping[str, Any]) -> JsonObject:
        return {
            "schema_version": record.get("schema_version"),
            "delivery_id": record.get("delivery_id"),
            "project_id": record.get("project_id"),
            "delivery_kind": record.get("delivery_kind"),
            "receiver": record.get("receiver"),
            "payload": record.get("payload"),
            "payload_sha256": record.get("payload_sha256"),
            "payload_trust": record.get("payload_trust"),
            "delivery_semantics": record.get("delivery_semantics"),
            "sender": record.get("sender"),
            "requested_at": record.get("requested_at"),
            "expires_at": record.get("expires_at"),
            "signature_algorithm": record.get("signature_algorithm"),
            "signing_key_id": record.get("signing_key_id"),
        }

    def _sign(self, record: Mapping[str, Any]) -> str:
        if self._signing_key is None:
            raise DeliveryError("delivery_unavailable", "delivery signing authority is unavailable")
        return (
            "hmac-sha256:"
            + hmac.new(
                self._signing_key,
                _canonical_json(self._immutable_envelope(record)),
                hashlib.sha256,
            ).hexdigest()
        )

    def _signature_valid(self, record: Mapping[str, Any]) -> bool:
        if (
            not self.available
            or record.get("signature_algorithm") != DELIVERY_SIGNATURE_ALGORITHM
            or record.get("signing_key_id") != self._signing_key_id
        ):
            return False
        supplied = record.get("signature")
        try:
            expected = self._sign(record)
        except DeliveryError:
            return False
        return isinstance(supplied, str) and hmac.compare_digest(expected, supplied)

    def _binding_signature(self, binding: Mapping[str, Any]) -> str:
        if self._signing_key is None:
            raise DeliveryError("delivery_unavailable", "delivery signing authority is unavailable")
        body = {key: value for key, value in binding.items() if key != "signature"}
        return "hmac-sha256:" + hmac.new(
            self._signing_key, b"delivery-receiver-binding-v1\0" + _canonical_json(body),
            hashlib.sha256,
        ).hexdigest()

    def _effective_receiver(self, record: Mapping[str, Any]) -> Mapping[str, Any]:
        original = record["receiver"]
        binding = record.get("receiver_binding")
        if binding is None:
            return original
        fields = {
            "delivery_id", "delivery_signature", "receiver", "previous_runtime_session",
            "generation", "rebound_at", "signature",
        }
        if not isinstance(binding, Mapping) or set(binding) != fields:
            raise DeliveryError("invalid_delivery_state", "receiver binding is malformed")
        receiver = validate_delivery_receiver("runtime_wakeup", binding.get("receiver"))
        generation = binding.get("generation")
        supplied = binding.get("signature")
        if (
            record["delivery_kind"] != "runtime_wakeup"
            or binding["delivery_id"] != record["delivery_id"]
            or binding["delivery_signature"] != record["signature"]
            or receiver["runtime_principal"] != original["runtime_principal"]
            or receiver["runtime"] != original["runtime"]
            or receiver["runtime_session"] == binding["previous_runtime_session"]
            or not isinstance(generation, int) or isinstance(generation, bool) or generation < 1
            or not isinstance(supplied, str)
            or not hmac.compare_digest(supplied, self._binding_signature(binding))
            or not (
                _parse_timestamp(record["requested_at"])
                <= _parse_timestamp(binding["rebound_at"])
                < _parse_timestamp(record["expires_at"])
            )
        ):
            raise DeliveryError("invalid_delivery_state", "receiver binding integrity is invalid")
        _identifier(binding["previous_runtime_session"], "previous_runtime_session")
        return receiver

    def recover_for_receiver(
        self, *, project_id: str, actor: Mapping[str, Any],
        previous_session_ids: frozenset[str], now: datetime, limit: int = 100,
    ) -> list[JsonObject]:
        """Move live notifications from sessions already validated by governance.

        This internal method does not authorize session succession. The caller
        must authenticate the polling actor and prove that every source session
        has ended and shares its complete device/clone/worktree/role binding.
        Preserve the original envelope and signature for durable wake receipts.
        """
        project = _identifier(project_id, "project_id")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
            raise DeliveryError("invalid_delivery_limit", "recovery limit must be 1 through 100")
        exact_actor = _sender(actor)
        target = {
            "type": "runtime", "runtime": exact_actor["runtime"],
            "runtime_principal": exact_actor["agent_principal_id"],
            "runtime_session": exact_actor["session_id"],
        }
        source_ids = previous_session_ids - {exact_actor["session_id"]}
        candidates = []
        for source_id in sorted(source_ids):
            key = self._receiver_key(project, {**target, "runtime_session": source_id})
            for delivery_id in self._receiver_index.get(key, ()):
                record = self._records[delivery_id]
                if not self._signature_valid(record):
                    raise DeliveryError("invalid_delivery_state", "stored delivery signature is invalid")
                receiver = self._effective_receiver(record)
                if (
                    record["project_id"] != project
                    or self._receiver_key(project, receiver) != key
                ):
                    raise DeliveryError("invalid_delivery_state", "receiver index is inconsistent")
                if record["state"] not in {"acknowledged", "dead_letter"} and (
                    _parse_timestamp(record["requested_at"]) <= now
                    < _parse_timestamp(record["expires_at"])
                ):
                    candidates.append((record, source_id, key))
                    if len(candidates) >= limit:
                        break
            if len(candidates) >= limit:
                break
        recovered = []
        for record, source_id, key in candidates:
            if self._effective_receiver(record)["runtime"] != target["runtime"]:
                # Legacy admission accepted a wrong runtime label for a valid
                # principal/session. Isolate that bad notification so it cannot
                # prevent recovery of other deliveries indexed to this session.
                self._dead_letter(record, now, "receiver", "delivery_receiver_binding_mismatch")
                continue
            prior = record.get("receiver_binding")
            binding = {
                "delivery_id": record["delivery_id"], "delivery_signature": record["signature"],
                "receiver": target, "previous_runtime_session": source_id,
                "generation": prior["generation"] + 1 if prior else 1,
                "rebound_at": _timestamp(now),
            }
            binding["signature"] = self._binding_signature(binding)
            record["receiver_binding"] = binding
            self._receiver_index[key].remove(record["delivery_id"])
            if not self._receiver_index[key]:
                del self._receiver_index[key]
            self._receiver_index.setdefault(self._receiver_key(project, target), []).append(
                record["delivery_id"]
            )
            # Observation belongs to the receiver that fetched the notification.
            # Its successor must perform its own authenticated fetch before ACK.
            if record["state"] == "externally_observed":
                record["state"] = "submitted"
                record["externally_observed_at"] = None
                record["history"].append({
                    "from": "externally_observed", "to": "submitted",
                    "at": _timestamp(now), "reason": "receiver_session_rebound",
                })
            self._append_event(record, now, "delivery.receiver_rebound")
            recovered.append({
                "delivery_id": record["delivery_id"], "previous_session_id": source_id,
                "session_id": exact_actor["session_id"], "generation": binding["generation"],
            })
        return recovered

    @staticmethod
    def _receiver_key(project_id: str, receiver: Mapping[str, Any]) -> str:
        if receiver.get("type") != "runtime":
            return ""
        return "\0".join(
            (
                project_id,
                str(receiver.get("runtime_principal", "")),
                str(receiver.get("runtime_session", "")),
            )
        )

    def _append_event(self, record: Mapping[str, Any], now: datetime, event_type: str) -> None:
        self._event_counter += 1
        event = {
            "event_id": f"delivery-event-{self._event_counter:012d}",
            "event_type": event_type,
            "delivery_id": record["delivery_id"],
            "project_id": record["project_id"],
            "delivery_kind": record["delivery_kind"],
            "state": record["state"],
            "at": _timestamp(now),
            "expires_at": record["expires_at"],
        }
        self._events.append(event)
        project_id = str(record["project_id"])
        self._project_events.setdefault(project_id, []).append(event)
        self._project_event_sequences.setdefault(project_id, []).append(self._event_counter)

    def _transition(self, record: JsonObject, state: str, now: datetime, reason: str) -> None:
        previous = str(record["state"])
        allowed = {
            "requested": {"submitted", "dead_letter"},
            "submitted": {"externally_observed", "dead_letter"},
            "externally_observed": {"acknowledged", "dead_letter"},
            "acknowledged": set(),
            "dead_letter": set(),
        }
        if state not in allowed[previous]:
            raise DeliveryError(
                "invalid_delivery_transition", f"cannot transition {previous} to {state}"
            )
        record["state"] = state
        record["history"].append(
            {"from": previous, "to": state, "at": _timestamp(now), "reason": reason}
        )
        self._append_event(record, now, f"delivery.{state}")

    def request(
        self,
        *,
        project_id: str,
        delivery_kind: str,
        receiver: object,
        payload: object,
        sender: Mapping[str, Any],
        now: datetime,
        fresh_record: bool = False,
    ) -> JsonObject:
        if not self.available:
            raise DeliveryError("delivery_unavailable", "delivery signing authority is unavailable")
        project = _identifier(project_id, "project_id")
        delivery_kind, exact_receiver, exact_payload = validate_delivery_request(
            {
                "delivery_kind": delivery_kind,
                "receiver": receiver,
                "payload": payload,
            }
        )
        exact_sender = _sender(sender)
        fingerprint_body = {
            "project_id": project,
            "delivery_kind": delivery_kind,
            "receiver": exact_receiver,
            "payload": exact_payload,
            "sender": exact_sender,
        }
        fingerprint = _sha256(fingerprint_body)
        duplicate_id = self._fingerprints.get(fingerprint)
        if duplicate_id is not None and not fresh_record:
            duplicate = self._records.get(duplicate_id)
            if (
                isinstance(duplicate, Mapping)
                and duplicate.get("state") != "dead_letter"
                and now < _parse_timestamp(duplicate.get("expires_at"))
            ):
                return self._public(duplicate)
        self._counter += 1
        delivery_id = f"delivery-{fingerprint[:16]}-{self._counter:08d}"
        record: JsonObject = {
            "schema_version": DELIVERY_SCHEMA_VERSION,
            "delivery_id": delivery_id,
            "project_id": project,
            "delivery_kind": delivery_kind,
            "receiver": exact_receiver,
            "payload": exact_payload,
            "payload_sha256": _sha256(exact_payload),
            "payload_trust": "untrusted_artifact_reference",
            "delivery_semantics": "at_least_once_until_durable_handled_receipt",
            "sender": exact_sender,
            "requested_at": _timestamp(now),
            "expires_at": _timestamp(now + timedelta(seconds=self._ttl_seconds)),
            "signature_algorithm": DELIVERY_SIGNATURE_ALGORITHM,
            "signing_key_id": self._signing_key_id,
            "signature": "",
            "state": "requested",
            "history": [],
            "attempt_count": 0,
            "failure_count": 0,
            "next_attempt_at": None,
            "last_error": None,
            "submitted_at": None,
            "external_artifact_id": None,
            "external_artifact_sha": None,
            "externally_observed_at": None,
            "acknowledged_at": None,
            "dead_lettered_at": None,
            "dead_letter_stage": None,
        }
        record["signature"] = self._sign(record)
        self._records[delivery_id] = record
        self._fingerprints[fingerprint] = delivery_id
        receiver_key = self._receiver_key(project, exact_receiver)
        if receiver_key:
            self._receiver_index.setdefault(receiver_key, []).append(delivery_id)
        self._append_event(record, now, "delivery.requested")
        if len(self._events) > self._max_log_events:
            self.compact(now=now)
        return self._public(record)

    def _record(
        self,
        delivery_id: object,
        signature: object,
        actor: Mapping[str, Any],
        now: datetime,
        *,
        receiver_allowed: bool = False,
    ) -> JsonObject:
        identifier = _identifier(delivery_id, "delivery_id")
        record = self._records.get(identifier)
        if record is None:
            raise DeliveryError("unknown_delivery", "delivery does not exist")
        if (
            not isinstance(signature, str)
            or not hmac.compare_digest(str(record.get("signature", "")), signature)
            or not self._signature_valid(record)
        ):
            raise DeliveryError("invalid_delivery_receipt", "delivery receipt is forged")
        exact_actor = _sender(actor)
        sender_matches = record.get("sender") == exact_actor
        receiver = self._effective_receiver(record)
        receiver_matches = (
            receiver_allowed
            and isinstance(receiver, Mapping)
            and receiver.get("type") == "runtime"
            and receiver.get("runtime_principal") == exact_actor["agent_principal_id"]
            and receiver.get("runtime_session") == exact_actor["session_id"]
        )
        if not sender_matches and not receiver_matches:
            raise DeliveryError(
                "delivery_principal_mismatch", "delivery belongs to another principal"
            )
        if now >= _parse_timestamp(record.get("expires_at")) and record["state"] not in {
            "acknowledged",
            "dead_letter",
        }:
            self._dead_letter(record, now, "expired", "delivery_expired")
            raise DeliveryError("delivery_expired", "delivery receipt has expired")
        return record

    def _dead_letter(self, record: JsonObject, now: datetime, stage: str, code: str) -> None:
        if record["state"] in {"acknowledged", "dead_letter"}:
            return
        self._transition(record, "dead_letter", now, code)
        record["dead_lettered_at"] = _timestamp(now)
        record["dead_letter_stage"] = stage
        record["last_error"] = code
        record["next_attempt_at"] = None

    def inspect(self, delivery_id: str) -> JsonObject | None:
        """Internal snapshot lookup; this does not authorize a client operation."""

        if not isinstance(delivery_id, str):
            return None
        record = self._records.get(delivery_id)
        return self._public(record) if record is not None else None

    def quarantine(self, delivery_id: str, *, now: datetime, reason: str) -> None:
        """Record a service-side migration rejection without granting a receipt."""
        record = self._records[delivery_id]
        if record["state"] not in {"acknowledged", "dead_letter"}:
            self._dead_letter(record, now, "migration", reason)

    def resolve_for_receiver(
        self, *, delivery_id: object, signature: object,
        actor: Mapping[str, Any], now: datetime,
    ) -> JsonObject:
        """Authenticate an observed reference before an internal resolver uses it."""

        record = self._record(delivery_id, signature, actor, now, receiver_allowed=True)
        receiver = self._effective_receiver(record)
        if (
            record["delivery_kind"] != "runtime_wakeup"
            or receiver.get("runtime_principal") != actor.get("agent_principal_id")
            or receiver.get("runtime_session") != actor.get("session_id")
            or receiver.get("runtime") != actor.get("runtime")
        ):
            raise DeliveryError("delivery_principal_mismatch", "reference belongs to another receiver")
        if record["state"] not in {"externally_observed", "acknowledged"}:
            raise DeliveryError("delivery_not_observed", "reference has not been observed")
        return self._public(record)

    def _failure(self, record: JsonObject, now: datetime, stage: str, code: str) -> None:
        record["failure_count"] = int(record["failure_count"]) + 1
        record["last_error"] = code
        if int(record["failure_count"]) >= self._max_failures:
            self._dead_letter(record, now, stage, code)
            return
        exponent = min(int(record["failure_count"]) - 1, 10)
        delay = self._retry_base_seconds * (2**exponent)
        record["next_attempt_at"] = _timestamp(now + timedelta(seconds=delay))

    @staticmethod
    def _require_retry_due(record: Mapping[str, Any], now: datetime) -> None:
        value = record.get("next_attempt_at")
        if value is not None and now < _parse_timestamp(value):
            raise DeliveryError("delivery_retry_not_due", "delivery retry is not due")

    def submit(
        self,
        *,
        delivery_id: object,
        signature: object,
        actor: Mapping[str, Any],
        now: datetime,
    ) -> JsonObject:
        record = self._record(delivery_id, signature, actor, now)
        if record["state"] != "requested":
            return self._public(record)
        self._require_retry_due(record, now)
        record["attempt_count"] = int(record["attempt_count"]) + 1
        kind = str(record["delivery_kind"])
        if kind == "runtime_wakeup":
            artifact = SubmittedDeliveryArtifact(
                artifact_id=f"wakeup:{record['delivery_id']}",
                artifact_sha=str(record["payload"]["artifact_sha"]),
            )
        else:
            if self._gateway is None or kind not in self.supported_kinds:
                self._failure(record, now, "submit", "delivery_gateway_unavailable")
                return self._public(record)
            try:
                artifact = self._gateway.submit(
                    DeliverySubmissionRequest(
                        delivery_id=str(record["delivery_id"]),
                        delivery_kind=kind,
                        project_id=str(record["project_id"]),
                        receiver=dict(record["receiver"]),
                        payload=dict(record["payload"]),
                        sender=dict(record["sender"]),
                        expires_at=_parse_timestamp(record["expires_at"]),
                        idempotency_key=str(record["delivery_id"]),
                        signature_algorithm=str(record["signature_algorithm"]),
                        signing_key_id=str(record["signing_key_id"]),
                        delivery_signature=str(record["signature"]),
                    )
                )
            except Exception as exc:
                code = (
                    exc.code
                    if isinstance(exc, DeliveryGatewayError)
                    else "delivery_target_unavailable"
                )
                self._failure(record, now, "submit", code)
                return self._public(record)
        if (
            not isinstance(artifact, SubmittedDeliveryArtifact)
            or _IDENTIFIER.fullmatch(artifact.artifact_id) is None
            or _HEX_SHA.fullmatch(artifact.artifact_sha) is None
            or artifact.artifact_sha != record["payload"]["artifact_sha"]
        ):
            self._failure(record, now, "submit", "delivery_submission_mismatch")
            return self._public(record)
        record["external_artifact_id"] = artifact.artifact_id
        record["external_artifact_sha"] = artifact.artifact_sha
        record["submitted_at"] = _timestamp(now)
        record["last_error"] = None
        record["next_attempt_at"] = None
        self._transition(record, "submitted", now, "target_returned_exact_artifact")
        return self._public(record)

    def observe(
        self,
        *,
        delivery_id: object,
        signature: object,
        actor: Mapping[str, Any],
        now: datetime,
    ) -> JsonObject:
        record = self._record(delivery_id, signature, actor, now)
        if record["state"] != "submitted":
            return self._public(record)
        if record["delivery_kind"] == "runtime_wakeup":
            raise DeliveryError(
                "receiver_observation_required",
                "runtime wakeup is observed only by the authenticated receiver watcher",
            )
        self._require_retry_due(record, now)
        record["attempt_count"] = int(record["attempt_count"]) + 1
        if self._gateway is None or record["delivery_kind"] not in self.supported_kinds:
            self._failure(record, now, "observe", "delivery_gateway_unavailable")
            return self._public(record)
        try:
            observation = self._gateway.observe(
                DeliveryObservationRequest(
                    delivery_id=str(record["delivery_id"]),
                    delivery_kind=str(record["delivery_kind"]),
                    project_id=str(record["project_id"]),
                    receiver=dict(record["receiver"]),
                    expected_artifact_id=str(record["external_artifact_id"]),
                    expected_artifact_sha=str(record["external_artifact_sha"]),
                )
            )
        except Exception as exc:
            code = (
                exc.code
                if isinstance(exc, DeliveryGatewayError)
                else "delivery_observation_unavailable"
            )
            self._failure(record, now, "observe", code)
            return self._public(record)
        if observation is None:
            self._failure(record, now, "observe", "delivery_not_externally_observed")
            return self._public(record)
        if (
            not isinstance(observation, ObservedDeliveryArtifact)
            or observation.artifact_id != record["external_artifact_id"]
            or observation.artifact_sha != record["external_artifact_sha"]
        ):
            self._failure(record, now, "observe", "delivery_observation_mismatch")
            return self._public(record)
        record["externally_observed_at"] = _timestamp(now)
        record["last_error"] = None
        record["next_attempt_at"] = None
        self._transition(record, "externally_observed", now, "independent_target_refetch")
        return self._public(record)

    def retry(
        self,
        *,
        delivery_id: object,
        signature: object,
        actor: Mapping[str, Any],
        now: datetime,
    ) -> JsonObject:
        record = self._record(delivery_id, signature, actor, now)
        if record["state"] == "requested":
            return self.submit(delivery_id=delivery_id, signature=signature, actor=actor, now=now)
        if record["state"] == "submitted":
            return self.observe(delivery_id=delivery_id, signature=signature, actor=actor, now=now)
        return self._public(record)

    def read_for_receiver(
        self,
        *,
        project_id: str,
        actor: Mapping[str, Any],
        now: datetime,
        limit: int = 100,
        eligible_ids: frozenset[str] | None = None,
    ) -> tuple[list[JsonObject], list[str]]:
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
            raise DeliveryError("invalid_delivery_limit", "delivery limit must be 1 through 100")
        project = _identifier(project_id, "project_id")
        exact_actor = _sender(actor)
        results: list[JsonObject] = []
        newly_observed: list[str] = []
        receiver_key = "\0".join(
            (project, exact_actor["agent_principal_id"], exact_actor["session_id"])
        )
        for delivery_id in self._receiver_index.get(receiver_key, ()):
            if eligible_ids is not None and delivery_id not in eligible_ids:
                continue
            record = self._records.get(delivery_id)
            if record is None:
                continue
            receiver = self._effective_receiver(record)
            if (
                record.get("project_id") != project
                or not isinstance(receiver, Mapping)
                or receiver.get("type") != "runtime"
                or receiver.get("runtime_principal") != exact_actor["agent_principal_id"]
                or receiver.get("runtime_session") != exact_actor["session_id"]
                or record.get("state") not in {"submitted", "externally_observed"}
            ):
                continue
            if now >= _parse_timestamp(record.get("expires_at")):
                self._dead_letter(record, now, "receiver", "delivery_expired")
                continue
            if not self._signature_valid(record):
                raise DeliveryError(
                    "invalid_delivery_state", "stored delivery signature is invalid"
                )
            if record["state"] == "submitted":
                record["externally_observed_at"] = _timestamp(now)
                self._transition(
                    record,
                    "externally_observed",
                    now,
                    "authenticated_receiver_watcher_fetch",
                )
                newly_observed.append(str(record["delivery_id"]))
            results.append(self._public(record))
            if len(results) >= limit:
                break
        return results, newly_observed

    def tail_events(
        self,
        *,
        project_id: str,
        after_event_id: str | None = None,
        limit: int = 100,
    ) -> list[JsonObject]:
        """Tail the append log in O(events returned), using its monotonic ID."""

        project = _identifier(project_id, "project_id")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 1000:
            raise DeliveryError("invalid_delivery_limit", "event limit must be 1 through 1000")
        after_sequence = 0
        if after_event_id is not None:
            if not isinstance(after_event_id, str) or not re.fullmatch(
                r"delivery-event-[0-9]{12}", after_event_id
            ):
                raise DeliveryError("invalid_delivery_cursor", "delivery event cursor is malformed")
            after_sequence = int(after_event_id.rpartition("-")[2])
        project_events = self._project_events.get(project, ())
        sequences = self._project_event_sequences.get(project, ())
        start = bisect_right(sequences, after_sequence)
        return [
            json.loads(json.dumps(event, sort_keys=True))
            for event in project_events[start : start + limit]
        ][:limit]

    def compact(self, *, now: datetime, terminal_retention_seconds: int = 3600) -> JsonObject:
        """Rotate expired/old terminal records and rebuild indices in one pass."""

        if (
            isinstance(terminal_retention_seconds, bool)
            or not isinstance(terminal_retention_seconds, int)
            or terminal_retention_seconds < 0
        ):
            raise DeliveryError(
                "invalid_delivery_compaction", "terminal retention must be non-negative"
            )
        cutoff = now - timedelta(seconds=terminal_retention_seconds)
        removed: set[str] = set()
        for delivery_id, record in self._records.items():
            terminal_at = record.get("acknowledged_at") or record.get("dead_lettered_at")
            if record.get("state") in {"acknowledged", "dead_letter"} and terminal_at is not None:
                if _parse_timestamp(terminal_at) <= cutoff:
                    removed.add(delivery_id)
                    continue
            if (
                record.get("state") not in {"acknowledged", "dead_letter"}
                and _parse_timestamp(record.get("expires_at")) <= now
            ):
                self._dead_letter(record, now, "compaction", "delivery_expired")
        if removed:
            self._records = {
                delivery_id: record
                for delivery_id, record in self._records.items()
                if delivery_id not in removed
            }
            self._fingerprints = {
                fingerprint: delivery_id
                for fingerprint, delivery_id in self._fingerprints.items()
                if delivery_id not in removed
            }
        self._receiver_index = {}
        for delivery_id, record in self._records.items():
            receiver = self._effective_receiver(record)
            if isinstance(receiver, Mapping):
                key = self._receiver_key(str(record["project_id"]), receiver)
                if key:
                    self._receiver_index.setdefault(key, []).append(delivery_id)
        retained_events = [
            event
            for event in self._events
            if event["delivery_id"] in self._records
            and _parse_timestamp(event["expires_at"])
            > now - timedelta(seconds=terminal_retention_seconds)
        ]
        if len(retained_events) > self._max_log_events:
            retained_events = retained_events[-self._max_log_events :]
        self._events = retained_events
        self._project_events = {}
        self._project_event_sequences = {}
        for event in retained_events:
            project_id = str(event["project_id"])
            self._project_events.setdefault(project_id, []).append(event)
            self._project_event_sequences.setdefault(project_id, []).append(
                int(str(event["event_id"]).rpartition("-")[2])
            )
        return {
            "removed_deliveries": len(removed),
            "retained_deliveries": len(self._records),
            "retained_events": len(self._events),
        }

    def acknowledge(
        self,
        *,
        delivery_id: object,
        signature: object,
        actor: Mapping[str, Any],
        now: datetime,
    ) -> JsonObject:
        record = self._record(
            delivery_id,
            signature,
            actor,
            now,
            receiver_allowed=True,
        )
        if record["state"] == "acknowledged":
            return self._public(record)
        if record["state"] != "externally_observed":
            raise DeliveryError(
                "delivery_not_observed",
                "delivery cannot be acknowledged before independent external observation",
            )
        exact_actor = _sender(actor)
        receiver = self._effective_receiver(record)
        if record["delivery_kind"] == "runtime_wakeup":
            authorized = (
                receiver["runtime_principal"] == exact_actor["agent_principal_id"]
                and receiver["runtime_session"] == exact_actor["session_id"]
            )
        else:
            authorized = record["sender"] == exact_actor
        if not authorized:
            raise DeliveryError(
                "delivery_principal_mismatch", "actor cannot acknowledge this delivery"
            )
        record["acknowledged_at"] = _timestamp(now)
        self._transition(record, "acknowledged", now, "observation_bound_acknowledgement")
        return self._public(record)

    @staticmethod
    def _public(record: Mapping[str, Any]) -> JsonObject:
        result = json.loads(json.dumps(record, sort_keys=True))
        state = result["state"]
        result["intent_recorded"] = True
        result["payload_trust"] = "untrusted_artifact_reference"
        result["delivery_semantics"] = "at_least_once_until_durable_handled_receipt"
        result["github_posted"] = result["delivery_kind"] in GITHUB_DELIVERY_KINDS and state in {
            "submitted",
            "externally_observed",
            "acknowledged",
        }
        result["github_post_verified"] = result[
            "delivery_kind"
        ] in GITHUB_DELIVERY_KINDS and state in {"externally_observed", "acknowledged"}
        return result

    def export_state(self) -> JsonObject:
        return json.loads(
            json.dumps(
                {
                    "state_version": self.STATE_VERSION,
                    "records": self._records,
                    "fingerprints": self._fingerprints,
                    "receiver_index": self._receiver_index,
                    "events": self._events,
                    "event_counter": self._event_counter,
                    "counter": self._counter,
                },
                sort_keys=True,
            )
        )

    def restore_state(self, state: Mapping[str, Any]) -> None:
        if state.get("state_version") not in {"1", self.STATE_VERSION}:
            raise DeliveryError("invalid_delivery_state", "unsupported delivery state version")
        records = state.get("records")
        fingerprints = state.get("fingerprints")
        receiver_index = state.get("receiver_index")
        events = state.get("events")
        event_counter = state.get("event_counter")
        counter = state.get("counter")
        if (
            not isinstance(records, Mapping)
            or not isinstance(fingerprints, Mapping)
            or not isinstance(receiver_index, Mapping)
            or not isinstance(events, list)
            or isinstance(event_counter, bool)
            or not isinstance(event_counter, int)
            or event_counter < 0
            or isinstance(counter, bool)
            or not isinstance(counter, int)
            or counter < 0
        ):
            raise DeliveryError("invalid_delivery_state", "delivery state is malformed")
        restored: dict[str, JsonObject] = {}
        for raw_id, raw_record in records.items():
            if not isinstance(raw_id, str) or not isinstance(raw_record, Mapping):
                raise DeliveryError("invalid_delivery_state", "delivery record is malformed")
            record = json.loads(json.dumps(raw_record, sort_keys=True))
            if record.get("delivery_id") != raw_id or record.get("state") not in DELIVERY_STATES:
                raise DeliveryError("invalid_delivery_state", "delivery record identity is invalid")
            if record.get("schema_version") != DELIVERY_SCHEMA_VERSION:
                raise DeliveryError("invalid_delivery_state", "delivery schema is unsupported")
            if validate_delivery_payload(record.get("payload")) != record.get("payload"):
                raise DeliveryError("invalid_delivery_state", "delivery payload is not canonical")
            kind = record.get("delivery_kind")
            if not isinstance(kind, str) or (
                validate_delivery_receiver(kind, record.get("receiver")) != record.get("receiver")
            ):
                raise DeliveryError("invalid_delivery_state", "delivery receiver is not canonical")
            if _sender(record.get("sender", {})) != record.get("sender"):
                raise DeliveryError("invalid_delivery_state", "delivery sender is not canonical")
            if record.get("payload_sha256") != _sha256(record["payload"]):
                raise DeliveryError("invalid_delivery_state", "delivery payload digest is invalid")
            if (
                record.get("payload_trust") != "untrusted_artifact_reference"
                or record.get("delivery_semantics") != "at_least_once_until_durable_handled_receipt"
            ):
                raise DeliveryError(
                    "invalid_delivery_state", "delivery trust semantics are invalid"
                )
            requested = _parse_timestamp(record.get("requested_at"))
            expires = _parse_timestamp(record.get("expires_at"))
            if expires <= requested or not self._signature_valid(record):
                raise DeliveryError(
                    "invalid_delivery_state", "delivery receipt integrity is invalid"
                )
            if state.get("state_version") == "1" and "receiver_binding" in record:
                raise DeliveryError("invalid_delivery_state", "legacy state has a receiver binding")
            self._effective_receiver(record)
            external_id = record.get("external_artifact_id")
            external_sha = record.get("external_artifact_sha")
            if record["state"] in {"submitted", "externally_observed", "acknowledged"} and (
                not isinstance(external_id, str)
                or _IDENTIFIER.fullmatch(external_id) is None
                or external_sha != record["payload"]["artifact_sha"]
            ):
                raise DeliveryError(
                    "invalid_delivery_state", "submitted artifact identity is invalid"
                )
            restored[raw_id] = record
        restored_fingerprints = {str(key): str(value) for key, value in fingerprints.items()}
        if any(
            _HEX_DIGEST.fullmatch(key) is None or delivery_id not in restored
            for key, delivery_id in restored_fingerprints.items()
        ):
            raise DeliveryError("invalid_delivery_state", "delivery fingerprint index is invalid")
        rebuilt_receiver_index: dict[str, list[str]] = {}
        for delivery_id, record in restored.items():
            receiver = self._effective_receiver(record)
            key = self._receiver_key(str(record["project_id"]), receiver)
            if key:
                rebuilt_receiver_index.setdefault(key, []).append(delivery_id)
        normalized_receiver_index: dict[str, list[str]] = {}
        for key, identifiers in receiver_index.items():
            if (
                not isinstance(key, str)
                or not isinstance(identifiers, list)
                or any(not isinstance(identifier, str) for identifier in identifiers)
            ):
                raise DeliveryError(
                    "invalid_delivery_state", "delivery receiver index is malformed"
                )
            normalized_receiver_index[key] = list(identifiers)
        if {key: sorted(ids) for key, ids in normalized_receiver_index.items()} != {
            key: sorted(ids) for key, ids in rebuilt_receiver_index.items()
        }:
            raise DeliveryError("invalid_delivery_state", "delivery receiver index is inconsistent")
        normalized_events: list[JsonObject] = []
        previous_sequence = 0
        for event in events:
            if not isinstance(event, Mapping):
                raise DeliveryError("invalid_delivery_state", "delivery event is malformed")
            event_id = event.get("event_id")
            if not isinstance(event_id, str) or not re.fullmatch(
                r"delivery-event-[0-9]{12}", event_id
            ):
                raise DeliveryError("invalid_delivery_state", "delivery event ID is malformed")
            sequence = int(event_id.rpartition("-")[2])
            if sequence <= previous_sequence or sequence > event_counter:
                raise DeliveryError("invalid_delivery_state", "delivery event ordering is invalid")
            previous_sequence = sequence
            delivery_id = event.get("delivery_id")
            if delivery_id not in restored:
                raise DeliveryError(
                    "invalid_delivery_state", "delivery event references an unknown delivery"
                )
            if event.get("project_id") != restored[str(delivery_id)]["project_id"]:
                raise DeliveryError(
                    "invalid_delivery_state", "delivery event project is inconsistent"
                )
            _parse_timestamp(event.get("at"))
            _parse_timestamp(event.get("expires_at"))
            normalized_events.append(json.loads(json.dumps(event, sort_keys=True)))
        self._records = restored
        self._fingerprints = restored_fingerprints
        self._receiver_index = normalized_receiver_index
        self._events = normalized_events
        self._project_events = {}
        self._project_event_sequences = {}
        for event in normalized_events:
            project_id = str(event["project_id"])
            self._project_events.setdefault(project_id, []).append(event)
            self._project_event_sequences.setdefault(project_id, []).append(
                int(str(event["event_id"]).rpartition("-")[2])
            )
        self._event_counter = event_counter
        self._counter = counter


class DurableRuntimeWatcher:
    """Receiver-side at-least-once watcher with a durable handled journal.

    ``poll_once`` is suitable for a service loop, launchd/systemd timer, or a
    Codex/Claude runtime bridge.  Starting the watcher after an offline period
    drains the service outbox.  The handler receives only the signed
    pointer-only delivery record.
    """

    def __init__(
        self,
        client: DeliveryClient,
        *,
        project_id: str,
        journal_root: Path,
        wake: Callable[[Mapping[str, Any]], None],
        safety_critical: bool = True,
        recover_previous_sessions: bool = True,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._client = client
        self._project_id = _identifier(project_id, "project_id")
        self._journal_root = journal_root
        self._wake = wake
        self._safety_critical = safety_critical
        self._recover_previous_sessions = recover_previous_sessions
        self._clock = clock
        journal_root.mkdir(mode=0o700, parents=True, exist_ok=True)
        if journal_root.is_symlink() or not journal_root.is_dir():
            raise DeliveryError("invalid_watcher_journal", "watcher journal is not a directory")
        mode = journal_root.stat().st_mode & 0o777
        if mode & 0o077:
            raise DeliveryError(
                "invalid_watcher_journal", "watcher journal must not be group/world accessible"
            )

    def _handled_path(self, delivery_id: str) -> Path:
        safe = _identifier(delivery_id, "delivery_id")
        return self._journal_root / f"{safe}.handled.json"

    def _write_handled(self, delivery: Mapping[str, Any], *, wake_status: str) -> None:
        path = self._handled_path(str(delivery["delivery_id"]))
        value = {
            "delivery_id": delivery["delivery_id"],
            "signature": delivery["signature"],
            "artifact_sha": delivery["payload"]["artifact_sha"],
            "handled_at": int(self._clock()),
            "wake_status": wake_status,
        }
        encoded = _canonical_json(value) + b"\n"
        # Publish only a complete, fsynced inode. A process interruption must
        # never leave a partial receipt at the final path and wedge polling.
        descriptor, temporary = tempfile.mkstemp(
            prefix=".handled-", suffix=".tmp", dir=self._journal_root,
        )
        try:
            try:
                view = memoryview(encoded)
                while view:
                    written = os.write(descriptor, view)
                    if written <= 0:
                        raise DeliveryError(
                            "watcher_journal_write_failed", "handled receipt write made no progress"
                        )
                    view = view[written:]
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
            try:
                # Unlike replace(), link() cannot overwrite a competing
                # receipt. A prior winner must match before we acknowledge.
                os.link(temporary, path)
            except FileExistsError:
                if not self._handled(delivery):
                    raise DeliveryError("invalid_watcher_journal", "competing receipt disappeared")
        finally:
            os.unlink(temporary)
        self._sync_journal_directory()

    def _sync_journal_directory(self) -> None:
        directory = os.open(self._journal_root, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)

    def _handled(self, delivery: Mapping[str, Any]) -> bool:
        path = self._handled_path(str(delivery["delivery_id"]))
        try:
            with path.open("rb") as receipt:
                decoded = json.load(receipt)
                # Also covers a complete pre-upgrade receipt or publication
                # interrupted before directory fsync in the previous poll.
                os.fsync(receipt.fileno())
        except FileNotFoundError:
            return False
        except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise DeliveryError(
                "invalid_watcher_journal", "watcher handled receipt is malformed"
            ) from exc
        expected = {
            "delivery_id": delivery["delivery_id"],
            "signature": delivery["signature"],
            "artifact_sha": delivery["payload"]["artifact_sha"],
        }
        if not isinstance(decoded, Mapping) or any(
            decoded.get(field) != value for field, value in expected.items()
        ):
            raise DeliveryError(
                "invalid_watcher_journal", "watcher handled receipt does not match delivery"
            )
        if decoded.get("wake_status") not in {"delivered", "advisory_degraded"}:
            raise DeliveryError("invalid_watcher_journal", "watcher handled status is malformed")
        self._sync_journal_directory()
        return True

    def poll_once(self) -> int:
        request = {"project_id": self._project_id, "limit": 100}
        if self._recover_previous_sessions:
            request["recover_previous_sessions"] = True
        response = self._client.read_deliveries(request)
        if response.get("ok") is not True:
            raise DeliveryError("delivery_poll_failed", "receiver delivery poll failed")
        deliveries = response.get("deliveries")
        if not isinstance(deliveries, list):
            raise DeliveryError("delivery_poll_failed", "receiver delivery response is malformed")
        acknowledged = 0
        for delivery in deliveries:
            if not isinstance(delivery, Mapping):
                raise DeliveryError("delivery_poll_failed", "receiver delivery is malformed")
            if not self._handled(delivery):
                try:
                    self._wake(delivery)
                except Exception:
                    if self._safety_critical:
                        # Safety-critical wakeups remain unacknowledged and are
                        # redelivered.  The caller owns alerting/restart policy.
                        raise
                    self._write_handled(delivery, wake_status="advisory_degraded")
                else:
                    self._write_handled(delivery, wake_status="delivered")
            result = self._client.acknowledge_delivery(
                {
                    "project_id": self._project_id,
                    "delivery_id": delivery["delivery_id"],
                    "delivery_signature": delivery["signature"],
                }
            )
            if result.get("ok") is not True or result.get("state") != "acknowledged":
                raise DeliveryError(
                    "delivery_acknowledgement_failed", "receiver acknowledgement failed"
                )
            acknowledged += 1
        return acknowledged


__all__ = [
    "DELIVERY_KINDS",
    "DELIVERY_PAYLOAD_FIELDS",
    "DELIVERY_REQUEST_SCHEMA",
    "DELIVERY_SCHEMA_VERSION",
    "DELIVERY_SIGNATURE_ALGORITHM",
    "DELIVERY_STATES",
    "DeliveryClient",
    "DeliveryError",
    "DeliveryGateway",
    "DeliveryGatewayError",
    "DeliveryObservationRequest",
    "DeliverySubmissionRequest",
    "DurableDeliveryOutbox",
    "DurableRuntimeWatcher",
    "FORBIDDEN_DELIVERY_KEYS",
    "GITHUB_DELIVERY_KINDS",
    "ObservedDeliveryArtifact",
    "SubmittedDeliveryArtifact",
    "forbidden_delivery_key",
    "validate_delivery_payload",
    "validate_delivery_receiver",
    "validate_delivery_request",
]
