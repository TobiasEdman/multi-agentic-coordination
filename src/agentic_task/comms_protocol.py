"""Executable state for the comms protocol — US-COMMS-07/08 and rules 2/3.

The normative source is ``docs/governance/comms-protocol-rules.md``. This
module is the state machine that document promises: expectations that are
registered and re-armed rather than narrated (US-COMMS-07), intents and
claims declared before action on shared state (US-COMMS-08), authority
evaluation that never accepts chat relay (rule 3c), and the executable
merge gate of rules 2/3a. Everything here is fail-closed: an invalid record
is an error at write time and a counted violation at read time, never a
silent skip; an illegal transition halts replay; a missing field in a gate
snapshot is a named failure, not a default.

Round 3 after the cross-review BLOCK on the first module version:
authority grants are source- and actor-bound (a record cannot merely
assert "repo-policy"); references between records (rearm→flip,
objection/ack→intent) are checked at load; expectation replay enforces
transition legality so an appended record can never erase an obligation;
acks are counterparty-only and time-ordered; irreversible intents require
a live authority grant on top of the ack; a claim cannot silently erase
the same party's earlier decline.

Storage is an append-only JSONL ledger per repository key under the shared
continuity root, next to the session inbox. State is derived by replay;
nothing is ever rewritten in place.
"""

from __future__ import annotations

import hashlib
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

# Actor/addressee references are bound to the known runtime set; a free
# string is not an addressee. "comms-protocol" is the synthetic author of
# machine-generated violation records only.
KNOWN_RUNTIMES = ("claude", "codex", "mistral", "human")
SYNTHETIC_RUNTIMES = ("comms-protocol",)

COMMIT_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")

EXPECTATION_EVENTS = ("registered", "addressed", "rearmed", "resolved", "expired")
TERMINAL_EXPECTATION_EVENTS = ("resolved", "expired")
AUTHORITY_ORIGINS = ("repo-policy", "principal-direct", "relay")
ESCALATION_REQUIRED_KEYS = (
    "work_object",
    "fråga",
    "alternativ",
    "förval",
    "förfaller_om",
    "förvalets_konsekvens",
)

# Rule 3a: the named pre-merge checks — the doc's six points plus the
# round-3 additions (durable-verdict provenance, JIT freshness).
# evaluate_merge_gate reports failures by these names.
MERGE_GATE_CHECKS = (
    "tuple-unchanged",
    "mergeable",
    "review-decision",
    "declared-gates",
    "ci-terminal-green",
    "independence",
    "verdict-provenance",
    "jit-freshness",
)

# A JIT snapshot older than this is not "just in time"; the merging agent
# re-reads the primary source instead of trusting a stale reading.
MAX_JIT_AGE_SECONDS = 300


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


def _validate_runtime(value: object, field: str, synthetic_ok: bool = False) -> str:
    allowed = KNOWN_RUNTIMES + (SYNTHETIC_RUNTIMES if synthetic_ok else ())
    _require(value in allowed, f"{field} must be one of {allowed}, got {value!r}")
    return str(value)


def _validate_common(record: dict) -> None:
    _require(isinstance(record, dict), "record must be an object")
    _require(
        record.get("schema_version") == SCHEMA_VERSION,
        f"schema_version must be {SCHEMA_VERSION!r}",
    )
    parse_ts(record.get("ts"))
    _validate_runtime(
        record.get("from_runtime"), "from_runtime", synthetic_ok=record.get("kind") == "violation"
    )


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
        _validate_runtime(record.get("addressee_runtime"), "addressee_runtime")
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
    _validate_runtime(record.get("addressee_runtime"), "addressee_runtime")
    _require(
        record.get("addressee_runtime") != record.get("from_runtime"),
        "intent addressee must be a counterparty, not the declaring runtime",
    )
    _require(
        isinstance(record.get("reversible"), bool),
        "intent must state reversible: true|false explicitly",
    )
    if record["reversible"] is False:
        # Finding 5: irreversible actions carry an authority class so the
        # required grant can be looked up — an ack alone never suffices.
        _require(
            bool(record.get("action_class")),
            "irreversible intent must name its action_class (e.g. 'merge', 'publish')",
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
    if record.get("supersedes_decline") is not None:
        _require(
            record.get("supersedes_decline") is True and record["negative"] is False,
            "supersedes_decline is only valid as true on a positive claim",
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
    _validate_runtime(record.get("granted_to"), "granted_to")
    parse_ts(record.get("granted_at"))
    for key in ("expires_at", "revoked_at"):
        if record.get(key) is not None:
            parse_ts(record.get(key))
    if record.get("work_object") is not None:
        # optional tuple binding: a grant scoped to one work object
        validate_work_object(record.get("work_object"))
    # Finding 2: a grant is source-bound or it is not a grant. Nothing to
    # verify on a relay record — it can never authorize anyway.
    if record["origin"] == "repo-policy":
        ref = record.get("policy_ref")
        _require(isinstance(ref, dict), "repo-policy authority requires a policy_ref object")
        _require(bool(ref.get("repository")), "policy_ref.repository is required (owner/repo)")
        _require(bool(ref.get("path")), "policy_ref.path is required")
        _require(
            bool(COMMIT_SHA_RE.match(str(ref.get("commit_sha", "")))),
            "policy_ref.commit_sha must be a full 40-hex commit SHA",
        )
        _require(
            bool(SHA256_RE.match(str(ref.get("content_sha256", "")))),
            "policy_ref.content_sha256 must be a sha256 hex digest",
        )
        _require(
            bool(COMMIT_SHA_RE.match(str(ref.get("merged_proof", "")))),
            "policy_ref.merged_proof must be the full 40-hex SHA of the merge that "
            "landed the policy on the protected branch — unmerged text grants nothing",
        )
    if record["origin"] == "principal-direct":
        evidence = record.get("channel_evidence")
        _require(
            isinstance(evidence, dict) and bool(evidence.get("channel")),
            "principal-direct authority requires channel_evidence with the granting channel",
        )
        _require(
            bool(evidence.get("ref")),
            "principal-direct authority requires channel_evidence.ref (where the word was given)",
        )
        _require(
            bool(evidence.get("principal")),
            "principal-direct authority requires channel_evidence.principal (whose word it is)",
        )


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
    "objection": lambda record: (
        _require(bool(record.get("intent_id")), "objection must reference an intent_id"),
        validate_work_object(record.get("work_object")),
    ),
    "ack": lambda record: (
        _require(bool(record.get("intent_id")), "ack must reference an intent_id"),
        validate_work_object(record.get("work_object")),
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


def check_references(records: list[dict]) -> None:
    """Finding 3 (reference binding): a record that points at another
    record must point at one that exists earlier in the ledger. An
    objection/ack for an unknown intent, or a rearm for an unknown flip,
    is a corrupt ledger, not a no-op."""
    intent_objects: dict[str, str] = {}
    flips_by_object: dict[str, set[str]] = {}
    registered_object: dict[str, str] = {}
    for index, record in enumerate(records, start=1):
        kind = record.get("kind")
        if kind == "intent":
            intent_objects[record["intent_id"]] = record["work_object"]
        elif kind == "actionability_flip":
            flips_by_object.setdefault(record["work_object"], set()).add(record["flip_id"])
        elif kind in ("objection", "ack"):
            _require(
                record["intent_id"] in intent_objects,
                f"record {index}: {kind} references unknown intent {record['intent_id']!r}",
            )
            _require(
                record["work_object"] == intent_objects[record["intent_id"]],
                f"record {index}: {kind} work_object {record['work_object']!r} does not "
                f"match intent {record['intent_id']!r} "
                f"({intent_objects[record['intent_id']]!r})",
            )
        elif kind == "expectation":
            if record["event"] == "registered":
                registered_object[record["expectation_id"]] = record["work_object"]
            elif record["event"] == "rearmed":
                work_object = registered_object.get(record["expectation_id"])
                known = flips_by_object.get(work_object or "", set())
                _require(
                    record["flip_id"] in known,
                    f"record {index}: rearm references unknown flip {record['flip_id']!r} "
                    f"for {work_object!r}",
                )


def replay_expectations(records: list[dict]) -> dict[str, str]:
    """Finding 4 (transition legality): derive expectation states while
    enforcing the state machine. An obligation cannot be erased by an
    appended record — re-registration of a live or terminal id, an event
    for an unregistered id, and any event after a terminal state all halt
    replay as ProtocolError."""
    states: dict[str, str] = {}
    roles: dict[str, tuple[str, str]] = {}  # eid -> (registrant, addressee)
    last_ts: dict[str, datetime] = {}
    for index, record in enumerate(records, start=1):
        if record.get("kind") != "expectation":
            continue
        eid = record["expectation_id"]
        event = record["event"]
        actor = record["from_runtime"]
        current = states.get(eid)
        moment = parse_ts(record["ts"])
        previous = last_ts.get(eid)
        _require(
            previous is None or moment >= previous,
            f"record {index}: expectation {eid!r} event {event!r} is backdated — "
            "the chain's timestamps must be non-decreasing",
        )
        if event == "registered":
            _require(
                current is None,
                f"record {index}: expectation {eid!r} re-registered while {current!r} — "
                "registration is once per id",
            )
            roles[eid] = (actor, record["addressee_runtime"])
        else:
            _require(
                current is not None,
                f"record {index}: event {event!r} for unregistered expectation {eid!r}",
            )
            _require(
                current not in TERMINAL_EXPECTATION_EVENTS,
                f"record {index}: event {event!r} after terminal state {current!r} "
                f"for expectation {eid!r}",
            )
            registrant, addressee = roles[eid]
            # Finding 3/4 (role binding): only the addressee can mark a wait
            # addressed; only the registrant (whose wait it is) or the
            # protocol itself can re-arm, resolve, or expire it. A wrong
            # party can never erase a notification obligation.
            if event == "addressed":
                _require(
                    actor == addressee,
                    f"record {index}: 'addressed' by {actor!r}, but only the addressee "
                    f"{addressee!r} can address expectation {eid!r}",
                )
            else:
                _require(
                    actor == registrant or actor in SYNTHETIC_RUNTIMES,
                    f"record {index}: {event!r} by {actor!r}, but only the registrant "
                    f"{registrant!r} owns expectation {eid!r}",
                )
        states[eid] = event
        last_ts[eid] = moment
    return states


def ledger_path(base: Path, repository_key: str) -> Path:
    return base / "comms-protocol" / f"{repository_key}.jsonl"


def append_record(path: Path, record: dict) -> dict:
    """Validate record, then validate the resulting ledger (references and
    transition legality against existing content), then append. Invalid
    records never reach disk."""
    validate_record(record)
    existing = load_ledger(path)
    if existing:
        # Finding 4: an append-only ledger is also forward-only. A record
        # backdated behind the ledger head could re-shape derived history
        # (e.g. a resolution slid under a flip window), so it is refused.
        _require(
            parse_ts(record["ts"]) >= parse_ts(existing[-1]["ts"]),
            f"record ts {record['ts']} is behind the ledger head "
            f"{existing[-1]['ts']} — backdated appends are refused",
        )
    candidate = existing + [record]
    check_references(candidate)
    replay_expectations(candidate)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
    return record


def load_ledger(path: Path) -> list[dict]:
    """Replay the ledger fail-closed: malformed lines, invalid records,
    dangling references, and illegal transitions all raise with position
    information. Corrupt state must halt the reader, not shrink numbers."""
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
    # second pass: cross-record properties over the validated sequence
    check_references(records)
    replay_expectations(records)
    return records


def expectation_state(records: list[dict], expectation_id: str) -> str | None:
    """Derived state of one expectation, via legality-enforcing replay."""
    return replay_expectations(records).get(expectation_id)


def detect_missed_rearms(records: list[dict], now: datetime) -> list[dict]:
    """US-COMMS-07 criteria 2-3: every actionability flip on a work object
    with an open expectation must be answered by a ``rearmed`` event within
    ``REARM_DEADLINE_SECONDS``. Returns the violation records the caller
    should append (they are valid ledger records)."""
    replay_expectations(records)  # a violating ledger never yields metrics
    registrations: dict[str, dict] = {}
    closed_at: dict[str, datetime] = {}
    for record in records:
        if record.get("kind") != "expectation":
            continue
        eid = record["expectation_id"]
        if record["event"] == "registered":
            registrations[eid] = record
        elif record["event"] in TERMINAL_EXPECTATION_EVENTS and eid not in closed_at:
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
    """US-COMMS-08 criterion 3, fail-closed.

    Objections block unconditionally — even future-dated ones, because a
    corrupt clock must never unblock an action. Acks count only when they
    come from the intent's addressee (never the declarer), and only if
    timestamped inside [intent.ts, now] — a future or pre-dated ack does
    not exist yet. Silence consents only to a reversible action whose
    window has elapsed. An irreversible action needs the counterparty ack
    AND a live authority grant for its action class (finding 5: an ack
    alone is not an authority)."""
    validate_record(intent)
    intent_id = intent["intent_id"]
    intent_ts = parse_ts(intent["ts"])
    if any(r.get("kind") == "objection" and r.get("intent_id") == intent_id for r in records):
        return False, "objection raised"
    acks = [
        r
        for r in records
        if r.get("kind") == "ack"
        and r.get("intent_id") == intent_id
        and r.get("from_runtime") == intent["addressee_runtime"]
        and intent_ts <= parse_ts(r["ts"]) <= now
    ]
    if not intent["reversible"]:
        if not acks:
            return False, "irreversible action requires the addressee's ack"
        allowed, reason = evaluate_authority(
            records,
            intent["action_class"],
            intent["from_runtime"],
            now,
            work_object=intent["work_object"],
        )
        if not allowed:
            return False, f"irreversible action lacks live authority: {reason}"
        return True, "addressee ack + live authority"
    if acks:
        return True, "explicit ack"
    window = intent.get("objection_window_seconds", DEFAULT_OBJECTION_WINDOW_SECONDS)
    if now >= intent_ts + timedelta(seconds=window):
        return True, "reversible and objection window elapsed"
    return False, "objection window still open"


def action_within_scope(intent: dict, action_scope: str) -> bool:
    """US-COMMS-08 criterion 4: an intent authorizes the declared scope,
    not the adjacent one. Exact match — a scope change is a new intent."""
    return bool(action_scope) and intent.get("scope") == action_scope


def claim_status(records: list[dict], work_object: str) -> dict:
    """US-COMMS-08 criteria 2 and 5: who claims, who has declined. A
    negative claim is a binding routing statement — the same party cannot
    silently claim over its own earlier decline (finding 5); reversing a
    decline requires an explicit ``supersedes_decline: true``."""
    validate_work_object(work_object)
    claimed_by: str | None = None
    declined_by: list[str] = []
    superseded_declines: list[str] = []
    for index, record in enumerate(records, start=1):
        if record.get("kind") != "claim" or record.get("work_object") != work_object:
            continue
        runtime = record["from_runtime"]
        if record["negative"]:
            if runtime not in declined_by:
                declined_by.append(runtime)
            if claimed_by == runtime:
                claimed_by = None
        else:
            if runtime in declined_by:
                _require(
                    record.get("supersedes_decline") is True,
                    f"record {index}: {runtime} claims {work_object} over its own "
                    "standing decline without supersedes_decline: true",
                )
                declined_by.remove(runtime)
                superseded_declines.append(runtime)
            claimed_by = runtime
    return {
        "work_object": work_object,
        "claimed_by": claimed_by,
        "declined_by": declined_by,
        "superseded_declines": superseded_declines,
    }


def verify_policy_binding(record: dict, content: bytes) -> None:
    """Finding 2, content binding: given the bytes of the policy file the
    grant claims to rest on, the recorded digest must match. The caller
    reads the bytes at policy_ref.commit_sha:path from git — this function
    is the fail-closed comparison."""
    validate_record(record)
    _require(record.get("origin") == "repo-policy", "only repo-policy grants carry a policy_ref")
    digest = hashlib.sha256(content).hexdigest()
    _require(
        digest == record["policy_ref"]["content_sha256"],
        "policy content does not match the recorded content_sha256 — "
        f"got {digest}, grant claims {record['policy_ref']['content_sha256']}",
    )


def evaluate_authority(
    records: list[dict],
    subject: str,
    actor: str,
    now: datetime,
    work_object: str | None = None,
) -> tuple[bool, str]:
    """Rule 3c, decided form. Authority derives only from merged repository
    policy or the principal's word in the acting agent's own channel, and a
    grant names who it is granted to — a grant to someone else is not a
    grant to you (finding 3). The subject is the risk/action class the
    grant covers; a grant carrying its own work_object counts only for that
    object (tuple binding). Relay never authorizes. Expired and revoked
    grants are dead. Two live sources pointing in different directions fail
    closed."""
    _validate_runtime(actor, "actor")
    relevant = [r for r in records if r.get("kind") == "authority" and r.get("subject") == subject]
    if not relevant:
        return False, "no-authority"

    live: list[dict] = []
    saw_relay = False
    for record in relevant:
        validate_record(record)  # finding 2: unbound grants die here
        if record["origin"] == "relay":
            saw_relay = True
            continue  # rule 3c: at most a pointer, never a grant
        if record["granted_to"] != actor:
            continue  # someone else's grant
        if record.get("work_object") is not None and record["work_object"] != work_object:
            continue  # object-scoped grant for a different work object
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


def validate_verdict(verdict: dict) -> dict:
    """Rule 3a: a verdict binds the full canonical tuple and names both
    sides. Anything less binds nothing."""
    _require(isinstance(verdict, dict), "verdict must be an object")
    validate_work_object(verdict.get("work_object"))
    _require(
        bool(COMMIT_SHA_RE.match(str(verdict.get("head_sha", "")))),
        "verdict head_sha must be a full 40-hex SHA",
    )
    _require(bool(verdict.get("base_ref_name")), "verdict base_ref_name is required")
    _require(
        bool(COMMIT_SHA_RE.match(str(verdict.get("base_sha", "")))),
        "verdict base_sha must be a full 40-hex SHA",
    )
    _require(verdict.get("decision") in ("PASS", "BLOCK"), "verdict decision must be PASS|BLOCK")
    _validate_runtime(verdict.get("reviewer_runtime"), "reviewer_runtime")
    _validate_runtime(verdict.get("author_runtime"), "author_runtime")
    _require(
        verdict["reviewer_runtime"] != verdict["author_runtime"],
        "reviewer and author must be different runtimes (cross-runtime independence)",
    )
    # Round 3 (durable provenance): a verdict without its durable carrier
    # reference binds nothing — rule 2 says the PR comment IS the verdict.
    _require(
        bool(verdict.get("durable_ref")),
        "verdict durable_ref is required (URL or id of the PR comment carrying it)",
    )
    parse_ts(verdict.get("durable_ts"))
    if verdict.get("inbox_ts") is not None:
        _require(
            verdict_durability_ok(verdict["durable_ts"], verdict["inbox_ts"]),
            "durable verdict must exist before or simultaneously with its inbox mention",
        )
    return verdict


def verdict_durability_ok(durable_ts: object, inbox_ts: object) -> bool:
    """Rule 2, executable: the durable PR verdict exists before or
    simultaneously with the inbox mention. Missing timestamps fail."""
    try:
        return parse_ts(durable_ts) <= parse_ts(inbox_ts)
    except ProtocolError:
        return False


def evaluate_merge_gate(verdict: dict, jit: dict, now: datetime) -> tuple[bool, list[str]]:
    """Rule 3a's pre-merge revalidation, executable and fail-closed: the
    merging agent feeds its own just-in-time reading of the primary source
    (GitHub) as ``jit``; every check that cannot be positively confirmed —
    including by absence of a field — is a named failure. Merge only on
    (True, [])."""
    failures: list[str] = []
    try:
        validate_verdict(verdict)
    except ProtocolError as error:
        return False, [f"verdict-invalid: {error}"]
    if verdict["decision"] != "PASS":
        return False, ["verdict-is-not-pass"]
    _require(isinstance(jit, dict), "jit snapshot must be an object")

    # verdict-provenance and jit-freshness (round 3): the verdict's durable
    # carrier must predate the JIT reading, and the reading must be fresh.
    try:
        if parse_ts(verdict["durable_ts"]) > parse_ts(jit["read_at"]):
            failures.append("verdict-provenance")
    except (ProtocolError, KeyError):
        failures.append("verdict-provenance")
    try:
        read_at = parse_ts(jit["read_at"])
        if not (timedelta(0) <= now - read_at <= timedelta(seconds=MAX_JIT_AGE_SECONDS)):
            failures.append("jit-freshness")
    except (ProtocolError, KeyError):
        failures.append("jit-freshness")

    if not (
        jit.get("head_sha") == verdict["head_sha"]
        and jit.get("base_ref_name") == verdict["base_ref_name"]
        and jit.get("base_sha") == verdict["base_sha"]
    ):
        failures.append("tuple-unchanged")
    if jit.get("mergeable") != "MERGEABLE":
        failures.append("mergeable")
    if jit.get("review_decision") not in ("", "APPROVED") or jit.get("later_blocks", 1) != 0:
        # later_blocks: count of BLOCK verdicts on this tuple newer than
        # ours. Absent means unchecked, and unchecked is a failure.
        failures.append("review-decision")
    if jit.get("open_declared_gates") != []:
        failures.append("declared-gates")
    checks = jit.get("checks")
    if not (isinstance(checks, list) and checks and all(c.get("bucket") == "pass" for c in checks)):
        failures.append("ci-terminal-green")
    if not (
        jit.get("merger_runtime") == verdict["reviewer_runtime"]
        and jit.get("merger_runtime") != verdict["author_runtime"]
    ):
        failures.append("independence")
    return (not failures, failures)
