"""Executable state for the comms protocol — US-COMMS-07/08 and rule 3c.

The normative source is ``docs/governance/comms-protocol-rules.md``. This
module is the state machine that document promises: expectations that are
registered and re-armed rather than narrated (US-COMMS-07), intents and
claims declared before action on shared state (US-COMMS-08), and authority
evaluation that never accepts chat relay (rule 3c). Everything here is
fail-closed: an invalid record is an error at write time and a counted
violation at read time, never a silent skip.

Storage is an append-only JSONL ledger per repository key under the shared
continuity root, next to the session inbox. State is derived by replay;
nothing is ever rewritten in place.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

SCHEMA_VERSION = "1"

# US-COMMS-07 criterion 2: an actionability flip must be re-signalled to the
# addressee within this deadline. The rules doc pins N = 10 minutes.
REARM_DEADLINE_SECONDS = 600

# US-COMMS-08 criterion 1: default objection window for a declared intent.
DEFAULT_OBJECTION_WINDOW_SECONDS = 900

# Rule 0: work objects are repository-qualified, always.
WORK_OBJECT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9._-]+#[1-9][0-9]*$")

EXPECTATION_EVENTS = ("registered", "addressed", "rearmed", "resolved", "expired")
AUTHORITY_ORIGINS = ("repo-policy", "principal-direct", "relay")
ESCALATION_REQUIRED_KEYS = (
    "work_object",
    "fråga",
    "alternativ",
    "förval",
    "förfaller_om",
    "förvalets_konsekvens",
)


class ProtocolError(ValueError):
    """A record or transition that violates the protocol. Always raised —
    the fail-open alternative is exactly what rule 5 forbids."""


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ProtocolError(message)


def parse_ts(value: object) -> datetime:
    _require(
        isinstance(value, str) and bool(value), f"timestamp missing or not a string: {value!r}"
    )
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError as error:
        raise ProtocolError(f"invalid timestamp {value!r}") from error
    _require(parsed.tzinfo is not None, f"timestamp {value!r} is not timezone-aware")
    return parsed


def validate_work_object(value: object) -> str:
    """Rule 0: only ``owner/repo#number`` identifies a work object."""
    _require(isinstance(value, str), f"work_object must be a string, got {type(value).__name__}")
    _require(
        bool(WORK_OBJECT_RE.match(str(value))),
        f"work_object {value!r} is not repository-qualified (owner/repo#number)",
    )
    return str(value)


def _validate_common(record: dict) -> None:
    _require(isinstance(record, dict), "record must be an object")
    _require(
        record.get("schema_version") == SCHEMA_VERSION,
        f"schema_version must be {SCHEMA_VERSION!r}",
    )
    parse_ts(record.get("ts"))
    _require(bool(record.get("from_runtime")), "from_runtime is required")


def _validate_expectation(record: dict) -> None:
    _require(
        record.get("event") in EXPECTATION_EVENTS,
        f"unknown expectation event {record.get('event')!r}",
    )
    _require(bool(record.get("expectation_id")), "expectation_id is required")
    if record["event"] == "registered":
        # US-COMMS-07 criterion 1: registered means addressee + object +
        # since-when. A narrative wait has none of these and cannot be
        # represented in the ledger at all.
        validate_work_object(record.get("work_object"))
        _require(bool(record.get("addressee_runtime")), "registered expectation needs an addressee")
        _require(
            bool(record.get("what")),
            "registered expectation needs a description of the awaited act",
        )
    if record["event"] == "rearmed":
        _require(
            bool(record.get("flip_id")), "rearm must reference the actionability flip it answers"
        )


def _validate_intent(record: dict) -> None:
    validate_work_object(record.get("work_object"))
    _require(bool(record.get("intent_id")), "intent_id is required")
    _require(bool(record.get("scope")), "intent needs an explicit scope")
    _require(bool(record.get("expected_effect")), "intent needs an expected effect")
    _require(
        isinstance(record.get("reversible"), bool),
        "intent must state reversible: true|false explicitly",
    )
    window = record.get("objection_window_seconds", DEFAULT_OBJECTION_WINDOW_SECONDS)
    _require(
        isinstance(window, int) and window > 0,
        "objection_window_seconds must be a positive integer",
    )


def _validate_claim(record: dict) -> None:
    validate_work_object(record.get("work_object"))
    _require(
        isinstance(record.get("negative"), bool),
        "claim must state negative: true|false (claiming vs declining)",
    )


def _validate_flip(record: dict) -> None:
    validate_work_object(record.get("work_object"))
    _require(bool(record.get("flip_id")), "flip_id is required")
    _require(bool(record.get("description")), "flip needs a description (e.g. 'CI red→green')")


def _validate_authority(record: dict) -> None:
    _require(
        record.get("origin") in AUTHORITY_ORIGINS,
        f"unknown authority origin {record.get('origin')!r}",
    )
    _require(bool(record.get("subject")), "authority needs a subject (action or work object)")
    _require(record.get("stance") in ("allow", "deny"), "authority stance must be allow|deny")
    parse_ts(record.get("granted_at"))
    for key in ("expires_at", "revoked_at"):
        if record.get(key) is not None:
            parse_ts(record.get(key))


def _validate_violation(record: dict) -> None:
    _require(bool(record.get("rule")), "violation must name the rule it violates")
    _require(bool(record.get("description")), "violation needs a description")


def validate_escalation(record: dict) -> None:
    """Rule 4: an escalation without a safe default is a stop."""
    for key in ESCALATION_REQUIRED_KEYS:
        _require(bool(record.get(key)), f"escalation missing required field {key!r}")
    validate_work_object(record.get("work_object"))
    _require(
        isinstance(record.get("alternativ"), list) and record["alternativ"],
        "alternativ must be a non-empty list",
    )


_VALIDATORS = {
    "expectation": _validate_expectation,
    "intent": _validate_intent,
    "claim": _validate_claim,
    "objection": lambda record: _require(
        bool(record.get("intent_id")), "objection must reference an intent_id"
    ),
    "ack": lambda record: _require(
        bool(record.get("intent_id")), "ack must reference an intent_id"
    ),
    "actionability_flip": _validate_flip,
    "authority": _validate_authority,
    "violation": _validate_violation,
}


def validate_record(record: dict) -> dict:
    _validate_common(record)
    kind = record.get("kind")
    _require(kind in _VALIDATORS, f"unknown record kind {kind!r}")
    _VALIDATORS[kind](record)
    return record


def ledger_path(base: Path, repository_key: str) -> Path:
    return base / "comms-protocol" / f"{repository_key}.jsonl"


def append_record(path: Path, record: dict) -> dict:
    """Validate, then append. Invalid records never reach disk."""
    validate_record(record)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
    return record


def load_ledger(path: Path) -> list[dict]:
    """Replay the ledger. A malformed line is a ProtocolError naming the
    line — corrupt state must halt the reader, not shrink the numbers."""
    records: list[dict] = []
    if not path.exists():
        return records
    with path.open("r", encoding="utf-8") as handle:
        for line_number, line in enumerate(handle, start=1):
            if not line.strip():
                continue
            try:
                record = json.loads(line)
            except ValueError as error:
                raise ProtocolError(f"{path}:{line_number}: malformed JSON") from error
            try:
                validate_record(record)
            except ProtocolError as error:
                raise ProtocolError(f"{path}:{line_number}: {error}") from error
            records.append(record)
    return records


def expectation_state(records: list[dict], expectation_id: str) -> str | None:
    """Derived state of one expectation: latest event in replay order."""
    state: str | None = None
    for record in records:
        if record.get("kind") == "expectation" and record.get("expectation_id") == expectation_id:
            state = record["event"]
    return state


def detect_missed_rearms(records: list[dict], now: datetime) -> list[dict]:
    """US-COMMS-07 criteria 2-3: every actionability flip on a work object
    with an open expectation must be answered by a ``rearmed`` event within
    ``REARM_DEADLINE_SECONDS``. Returns the violation records the caller
    should append (they are valid ledger records)."""
    registrations: dict[str, dict] = {}
    closed_at: dict[str, datetime] = {}
    for record in records:
        if record.get("kind") != "expectation":
            continue
        eid = record["expectation_id"]
        if record["event"] == "registered":
            registrations[eid] = record
        elif record["event"] in ("resolved", "expired") and eid not in closed_at:
            closed_at[eid] = parse_ts(record["ts"])

    rearms: dict[str, list[dict]] = {}
    for record in records:
        if record.get("kind") == "expectation" and record["event"] == "rearmed":
            rearms.setdefault(record["flip_id"], []).append(record)

    deadline = timedelta(seconds=REARM_DEADLINE_SECONDS)
    violations: list[dict] = []
    for record in records:
        if record.get("kind") != "actionability_flip":
            continue
        flip_ts = parse_ts(record["ts"])
        if now - flip_ts < deadline:
            continue  # deadline still open; not yet a violation
        answered = {
            r["expectation_id"]
            for r in rearms.get(record["flip_id"], [])
            if parse_ts(r["ts"]) <= flip_ts + deadline
        }
        for eid, registration in registrations.items():
            if registration["work_object"] != record["work_object"]:
                continue
            if parse_ts(registration["ts"]) > flip_ts:
                continue  # not yet registered when the flip happened
            resolution = closed_at.get(eid)
            if resolution is not None and resolution <= flip_ts + deadline:
                continue  # resolved within the window — the flip was answered
            if eid not in answered:
                violations.append(
                    {
                        "schema_version": SCHEMA_VERSION,
                        "kind": "violation",
                        "rule": "US-COMMS-07",
                        "ts": now.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
                        "from_runtime": "comms-protocol",
                        "work_object": record["work_object"],
                        "expectation_id": eid,
                        "flip_id": record["flip_id"],
                        "description": (
                            f"actionability flip {record['flip_id']} not re-signalled to the "
                            f"addressee of {eid} within {REARM_DEADLINE_SECONDS}s"
                        ),
                    }
                )
    return violations


def may_act(intent: dict, records: list[dict], now: datetime) -> tuple[bool, str]:
    """US-COMMS-08 criterion 3, fail-closed. Silence is consent only for a
    reversible action whose objection window has elapsed; anything else
    needs an explicit ack. Any objection blocks regardless."""
    validate_record(intent)
    intent_id = intent["intent_id"]
    objections = [
        r for r in records if r.get("kind") == "objection" and r.get("intent_id") == intent_id
    ]
    if objections:
        return False, "objection raised within window"
    acks = [r for r in records if r.get("kind") == "ack" and r.get("intent_id") == intent_id]
    if acks:
        return True, "explicit ack"
    if not intent["reversible"]:
        return False, "irreversible action requires explicit ack or rule-4 escalation"
    window = intent.get("objection_window_seconds", DEFAULT_OBJECTION_WINDOW_SECONDS)
    if now >= parse_ts(intent["ts"]) + timedelta(seconds=window):
        return True, "reversible and objection window elapsed"
    return False, "objection window still open"


def action_within_scope(intent: dict, action_scope: str) -> bool:
    """US-COMMS-08 criterion 4: an intent authorizes the declared scope,
    not the adjacent one. Exact match — a scope change is a new intent."""
    return bool(action_scope) and intent.get("scope") == action_scope


def claim_status(records: list[dict], work_object: str) -> dict:
    """US-COMMS-08 criteria 2 and 5: who claims, who has declined. A
    negative claim is a binding routing statement, not an absence."""
    validate_work_object(work_object)
    claimed_by: str | None = None
    declined_by: list[str] = []
    for record in records:
        if record.get("kind") != "claim" or record.get("work_object") != work_object:
            continue
        runtime = record["from_runtime"]
        if record["negative"]:
            if runtime not in declined_by:
                declined_by.append(runtime)
            if claimed_by == runtime:
                claimed_by = None
        else:
            claimed_by = runtime
            if runtime in declined_by:
                declined_by.remove(runtime)
    return {"work_object": work_object, "claimed_by": claimed_by, "declined_by": declined_by}


def evaluate_authority(records: list[dict], subject: str, now: datetime) -> tuple[bool, str]:
    """Rule 3c, decided form. Authority derives only from merged repository
    policy or the principal's word in the acting agent's own channel. Relay
    never authorizes. Expired and revoked grants are dead. Two live sources
    pointing in different directions fail closed."""
    relevant = [r for r in records if r.get("kind") == "authority" and r.get("subject") == subject]
    if not relevant:
        return False, "no-authority"

    live: list[dict] = []
    saw_relay = False
    for record in relevant:
        if record["origin"] == "relay":
            saw_relay = True
            continue  # rule 3c: at most a pointer, never a grant
        if parse_ts(record["granted_at"]) > now:
            continue
        revoked_at = record.get("revoked_at")
        if revoked_at is not None and parse_ts(revoked_at) <= now:
            continue
        expires_at = record.get("expires_at")
        if expires_at is not None and parse_ts(expires_at) <= now:
            continue
        live.append(record)

    if not live:
        if saw_relay:
            return False, "relay-never-authorizes"
        return False, "no-live-authority"
    stances = {record["stance"] for record in live}
    if stances == {"allow", "deny"}:
        return False, "conflicting-fail-closed"
    if stances == {"deny"}:
        return False, "denied"
    return True, "standing" if all(r.get("expires_at") is None for r in live) else "granted"
