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

What this module's hook can and cannot do (stated plainly, because
overclaiming is worse than a narrow guarantee): the PreToolUse consumer is
a CONVENIENCE GUARD against an accidental direct CLI merge. It is NOT a
security boundary, for two reasons that no amount of parsing removes.
First, command-string interpretation cannot be made complete — an
arbitrary interpreter (``python -c``, ``perl -e``, ssh, a wrapper script)
reaches the same API without the phrase ever appearing. Second, and
decisively, gate evaluation and the merge have no shared linearization
point: the hook reads state, exits, and only then does the shell run the
merge, so a gate arriving in that window is missed. Enforcing last-moment
gates would require evaluation and merge to occur inside one
repository-locked executor. The deployed outer authority for these
repositories is the principal plus GitHub's own checks and reviews.

Trust model (round 4, explicit): every record and every gate input is a
CLAIM by the party that wrote it. A local library cannot stop a party from
lying to itself — validation here guarantees well-formedness, reference
integrity, and transition legality, not truth. Enforcement of truth is
structural: the counterparty independently re-runs the same gate against
its own primary-source readings before acting (two independent computations
must agree), and the append-only ledger makes any fabricated claim
permanently auditable after the fact. A PASS from your own gate run
authorizes nothing by itself; it qualifies you to ask the counterparty to
confirm theirs.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import sys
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
# evaluate_gate_readings reports failures by these names.
# Interpreters that execute a command string handed to them as an argument.
# The merge phrase inside one of their arguments is an invocation in
# disguise; inside any other command's argument it is data — prose, a grep
# pattern, or a coordination message.
# Operators that end one command and begin another. Flags after one of
# these belong to a different command.
SEGMENT_SEPARATORS = frozenset({";", "&&", "||", "|", "&", "\n"})

SHELL_INDIRECTION = frozenset(
    {"bash", "sh", "zsh", "dash", "ksh", "fish", "env", "eval", "nohup", "xargs", "script"}
)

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

# Round 8: the canonical continuity root is resolved INSIDE the boundary —
# never a parameter, so a caller cannot point the gate at an empty root to
# hide the canonical ledger.
CONTINUITY_ROOT = Path.home() / ".agents" / "continuity"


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
    "gate": lambda record: (
        _require(
            record.get("event") in ("declared", "cleared"), "gate event must be declared|cleared"
        ),
        _require(bool(record.get("gate_id")), "gate_id is required"),
        validate_work_object(record.get("work_object")),
        _require(
            record.get("event") != "declared" or bool(record.get("description")),
            "a declared gate needs a description",
        ),
        # Round-9 finding 1: every transition names the GitHub comment that
        # proves who made it.
        _require(bool(record.get("evidence_ref")), "gate transition requires an evidence_ref"),
    ),
}


def _replay_gate_transitions(
    transitions: list[tuple[int, str, str, str]], work_object: str
) -> list[str]:
    """Replay ordered (key, event, gate_id, runtime) transitions.

    Ordering is by an immutable key — the numeric comment id for the
    primary source — never by a timestamp, which has second resolution
    and is writer-controlled.
    """
    state: dict[str, bool] = {}
    declarer: dict[str, str] = {}
    for key, event, gate_id, runtime in sorted(transitions, key=lambda item: item[0]):
        if event == "declared":
            # Gate generations are single-use: a second declaration cannot
            # re-own a live or already-cleared id and then clear it.
            _require(
                gate_id not in declarer,
                f"gate {gate_id!r} redeclared at {key} — gate generations are "
                "single-use and immutably owned by their first declarer",
            )
            state[gate_id] = True
            declarer[gate_id] = runtime
        else:
            _require(gate_id in declarer, f"clearing undeclared gate {gate_id!r} at {key}")
            _require(
                runtime == declarer[gate_id],
                f"gate {gate_id!r} cleared by {runtime!r} at {key}, but only its "
                f"declarer {declarer[gate_id]!r} may clear it",
            )
            state[gate_id] = False
    return [gate_id for gate_id, is_open in state.items() if is_open]


def authenticated_gates(work_object: str) -> list[str]:
    """Open gates for one work object, derived from the PRIMARY SOURCE.

    Gate declarations are published as canonical GATE lines on the work
    object's own issue by the declaring runtime's authenticated GitHub
    identity. Deriving from those comments rather than from a local file
    removes the deletion hole entirely: a local ledger can be erased by
    whoever runs the gate, and since both runtimes share one continuity
    root that erasure would hide gates from both at once. GitHub cannot be
    edited away by a local actor, and an edited comment is detectable.

    Zero authenticated matching transitions is a primary-source zero: the
    work object genuinely has no declared gates. The local ledger is a
    cache and is never consulted here.
    """
    repo, number = _split_work_object(work_object)
    transitions: list[tuple[int, str, str, str]] = []
    for comment in _gh_json_all(f"repos/{repo}/issues/{number}/comments"):
        body = str(comment.get("body", ""))
        lines = GATE_LINE_RE.findall(body)
        if not lines:
            continue
        author = comment.get("user", {}).get("login")
        # This carrier DOES contain canonical GATE lines, so a malformed
        # identity or ordering field is corruption of a matching carrier,
        # not an unrelated comment to skip past.
        try:
            comment_id = int(comment["id"])
        except (KeyError, TypeError, ValueError) as error:
            raise ProtocolError(
                f"gate carrier has no usable comment id ({error}); refusing to order gates"
            ) from error
        _require(
            isinstance(author, str) and bool(author),
            "gate carrier has no usable author identity; refusing to authenticate gates",
        )
        if comment.get("updated_at") is not None and comment.get("created_at") is not None:
            if parse_ts(comment["updated_at"]) != parse_ts(comment["created_at"]):
                # An edited carrier cannot be trusted to still say what it
                # said when it was authenticated. Round 8: skipping it
                # silently produced a primary-source ZERO — "no gates
                # declared" — which is byte-identical to the answer for a
                # clean object, so editing a carrier opened the gate. A
                # carrier that matches THIS work object now fails closed;
                # unrelated edited comments are still skipped.
                if any(line_object == work_object for _, _, line_object, _ in lines):
                    raise ProtocolError(
                        "an authenticated GATE carrier for this work object has been "
                        "edited; gate state is unprovable — refusing"
                    )
                continue
        for event, gate_id, line_object, runtime in lines:
            if line_object != work_object:
                continue
            expected = (
                TRUSTED_PRINCIPALS if runtime == "human" else (RUNTIME_ACK_AUTHORS.get(runtime),)
            )
            if author not in expected:
                # "by <runtime>" means nothing unless that runtime's own
                # authenticated identity published it.
                continue
            transitions.append((comment_id, event, gate_id, runtime))
    return _replay_gate_transitions(transitions, work_object)


def open_gates(records: list[dict], work_object: str) -> list[str]:
    """Open gates according to the local CACHE.

    Retained for inspection and for replaying a ledger's own consistency.
    It is NOT the enforcement path: ``authenticated_gates`` derives the
    same state from the primary source, because a local file can be
    deleted by whoever runs the gate.
    """
    validate_work_object(work_object)
    state: dict[str, bool] = {}
    declarer: dict[str, str] = {}
    for index, record in enumerate(records, start=1):
        if record.get("kind") != "gate" or record.get("work_object") != work_object:
            continue
        # Round-9 finding 1: authenticate the transition before it can move
        # any state. An unauthenticated row is a corrupt ledger, not a no-op.
        _verify_durable_gate(record)
        gate_id = record["gate_id"]
        if record["event"] == "declared":
            # Gate generations are single-use: a second declaration of a live
            # or already-cleared id cannot re-own it (the ownership-theft
            # repro). A new hold needs a new gate_id.
            _require(
                gate_id not in declarer,
                f"record {index}: gate {gate_id!r} redeclared — gate generations "
                "are single-use and immutably owned by their first declarer",
            )
            state[gate_id] = True
            declarer[gate_id] = record["from_runtime"]
        else:
            # Round-8 finding 2: only the declaring runtime clears its own
            # gate — a counterparty cannot wave away someone else's hold.
            _require(
                gate_id in declarer,
                f"record {index}: clearing undeclared gate {gate_id!r}",
            )
            _require(
                record["from_runtime"] == declarer[gate_id]
                or record["from_runtime"] in SYNTHETIC_RUNTIMES,
                f"record {index}: gate {gate_id!r} cleared by "
                f"{record['from_runtime']!r}, but only its declarer "
                f"{declarer[gate_id]!r} may clear it",
            )
            state[gate_id] = False
    return [gate_id for gate_id, is_open in state.items() if is_open]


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
    seen_flip_ids: set[str] = set()
    registered_object: dict[str, str] = {}
    for index, record in enumerate(records, start=1):
        kind = record.get("kind")
        if kind == "intent":
            intent_objects[record["intent_id"]] = record["work_object"]
        elif kind == "actionability_flip":
            # Round 4: flip generations are single-use. A reused flip_id
            # would let one old rearm answer every later flip.
            _require(
                record["flip_id"] not in seen_flip_ids,
                f"record {index}: flip_id {record['flip_id']!r} reused — "
                "each actionability flip is its own generation",
            )
            seen_flip_ids.add(record["flip_id"])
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
            # round-4 repro 5: a rearm answers exactly one flip generation,
            # inside [flip_ts, flip_ts + deadline] — never before the flip
            if flip_ts <= parse_ts(r["ts"]) <= flip_ts + deadline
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


def may_act(
    intent: dict,
    records: list[dict],
    now: datetime,
    repo_root: Path | None = None,
) -> tuple[bool, str]:
    """US-COMMS-08 criterion 3, fail-closed.

    Every considered record is schema-validated (round-4 repro 4: an
    unvalidated record set let a cross-object ack through). Objections
    block unconditionally — even future-dated or object-mismatched ones,
    because a corrupt clock or a corrupt reference must never unblock an
    action. Acks count only when they come from the intent's addressee
    (never the declarer), bind the intent's own work_object, and are
    timestamped inside [intent.ts, now]. Silence consents only to a
    reversible action whose window has elapsed. An irreversible action
    needs the counterparty ack AND a live, verifier-confirmed,
    object-scoped authority grant for its action class — see
    ``evaluate_authority`` for the verifier contract."""
    validate_record(intent)
    for record in records:
        validate_record(record)
    intent_id = intent["intent_id"]
    intent_ts = parse_ts(intent["ts"])
    if any(r.get("kind") == "objection" and r.get("intent_id") == intent_id for r in records):
        return False, "objection raised"
    acks = [
        r
        for r in records
        if r.get("kind") == "ack"
        and r.get("intent_id") == intent_id
        and r.get("work_object") == intent["work_object"]
        and r.get("from_runtime") == intent["addressee_runtime"]
        and intent_ts <= parse_ts(r["ts"]) <= now
    ]
    if not intent["reversible"]:
        # Round-5 finding 3: for irreversible work a runtime label is not
        # an identity. The ack must carry a GitHub evidence_ref the module
        # itself fetches and authenticates (exact html_url, trusted author,
        # exactly one canonical ``ACK <intent_id>`` line).
        proven = []
        for ack in acks:
            try:
                _verify_durable_ack(ack, intent)
            except ProtocolError:
                continue
            proven.append(ack)
        if not proven:
            return False, "irreversible action requires the addressee's authenticated ack"
        allowed, reason = evaluate_authority(
            records,
            intent["action_class"],
            intent["from_runtime"],
            now,
            work_object=intent["work_object"],
            require_object_scope=True,
            repo_root=repo_root,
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


# Round 5: comment-carried evidence (verdicts, principal grants, acks on
# irreversible intents) is authenticated by GitHub author identity and a
# single canonical machine-readable line — never by substring prose.
TRUSTED_COMMENT_AUTHORS = ("multi-agentic-coordinator[bot]",)
TRUSTED_PRINCIPALS = ("TobiasEdman",)
# Round 7: each runtime has its own authenticated GitHub identity — the
# task-0007 reviewer Apps. Possession of the App's private key IS the
# runtime identity; the bot login IS the only author whose "by <runtime>"
# means anything.
RUNTIME_APP_SLUGS = {
    "claude": "multi-agentic-reviewer-claude",
    "codex": "multi-agentic-reviewer-codex",
}
RUNTIME_ACK_AUTHORS = {
    "claude": "multi-agentic-reviewer-claude[bot]",
    "codex": "multi-agentic-reviewer-codex[bot]",
}
# Round 6: the carrier binds the roles too — a role-swapped verdict is a
# different line and fails exact-match.
VERDICT_LINE_RE = re.compile(
    r"^VERDICT (PASS|BLOCK) (\S+) head=([0-9a-f]{40}) baseRefName=(\S+) base=([0-9a-f]{40})"
    r" reviewer=(\S+) author=(\S+)$",
    re.MULTILINE,
)
# Round 6: the ACK line binds counterparty, work object, and an immutable
# digest of the exact intent it consents to — actor-free replay is dead.
ACK_LINE_RE = re.compile(r"^ACK (\S+) (\S+) by (\S+) intent_sha256=([0-9a-f]{64})$", re.MULTILINE)
# Round 6: a grant line may pin its work object; the same line format is
# required INSIDE the committed policy bytes (semantic binding).
GRANT_LINE_RE = re.compile(
    r"^GRANT (allow|deny) (\S+) to (\S+?)(?: object=(\S+?))?(?: expires=(\S+))?$", re.MULTILINE
)
REVOKE_LINE_RE = re.compile(r"^REVOKE (\S+) to (\S+?)(?: object=(\S+))?$", re.MULTILINE)
# Round 9: gate transitions are authenticated like acks — a ledger row
# claiming "from_runtime" proves nothing on its own.
GATE_LINE_RE = re.compile(r"^GATE (declared|cleared) (\S+) (\S+) by (\S+)$", re.MULTILINE)


def intent_digest(intent: dict) -> str:
    """Immutable identity of an intent: sha256 over its canonical JSON.
    An ack citing this digest consents to exactly this intent — any
    mutation of scope, object, class, or window changes the digest."""
    return hashlib.sha256(
        json.dumps(intent, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()


_REMOTE_RES = (
    re.compile(
        r"^(?:https?://|ssh://)?(?:git@)?github\.com[:/](?P<repo>[\w.-]+/[\w.-]+?)(?:\.git)?/?$"
    ),
)


def normalize_remote(url: str) -> str:
    """Round-5 finding 2: parse the git remote to an exact owner/repo
    identity. ``TobiasEdman/multi-agentic-evil`` must never satisfy a claim
    of ``TobiasEdman/multi-agentic`` — substring matching is banned."""
    candidate = str(url).strip()
    for pattern in _REMOTE_RES:
        match = pattern.match(candidate)
        if match:
            return match.group("repo")
    raise ProtocolError(f"unrecognized git remote URL {candidate!r}")


def _run(command: list[str]) -> str:
    """Run a subprocess against a primary source, fail-closed."""
    import subprocess

    result = subprocess.run(command, capture_output=True, timeout=60)
    _require(
        result.returncode == 0,
        f"primary-source command failed ({' '.join(command[:3])}…): "
        f"{result.stderr.decode(errors='replace')[:200]}",
    )
    return result.stdout.decode()


def _protected_tip(repo_root: Path) -> str:
    """Round-7 finding 2: the protected tip is derived and refreshed from
    the remote itself — never chosen by the caller. The remote's symref
    HEAD names the protected branch; its SHA is fetched so ancestry and
    content checks run against today's truth, not a convenient commit."""
    out = _run(["git", "-C", str(repo_root), "ls-remote", "--symref", "origin", "HEAD"])
    branch = None
    tip = None
    for line in out.splitlines():
        if line.startswith("ref:"):
            branch = line.split()[1].removeprefix("refs/heads/")
        elif line.strip().endswith("HEAD"):
            tip = line.split()[0]
    _require(bool(branch) and bool(tip), "remote did not reveal its protected branch tip")
    _run(["git", "-C", str(repo_root), "fetch", "--quiet", "origin", branch])
    return tip


def verify_policy_binding(record: dict, repo_root: Path) -> None:
    """Round 4 repro 2: the binding is verified against git itself, not
    against caller-supplied bytes. Fail-closed checks: the repository named
    in the grant is the one at ``repo_root``; the policy bytes at
    ``commit_sha:path`` hash to ``content_sha256``; ``commit_sha`` is an
    ancestor of ``merged_proof``; and ``merged_proof`` is an ancestor of
    the protected branch, whose tip is derived from the remote inside this
    boundary (round-7 finding 2). A grant naming a repository, commit,
    path, or merge that git cannot confirm is dead."""
    import subprocess

    validate_record(record)
    _require(record.get("origin") == "repo-policy", "only repo-policy grants carry a policy_ref")
    ref = record["policy_ref"]
    origin_url = _run(["git", "-C", str(repo_root), "config", "--get", "remote.origin.url"])
    tracked = normalize_remote(origin_url)
    _require(
        tracked == ref["repository"],
        f"grant names repository {ref['repository']!r} but {repo_root} tracks {tracked!r} "
        "— identity is exact-equal, never substring (round-5 finding 2)",
    )
    show = subprocess.run(
        ["git", "-C", str(repo_root), "show", f"{ref['commit_sha']}:{ref['path']}"],
        capture_output=True,
        timeout=60,
    )
    _require(
        show.returncode == 0,
        f"policy {ref['commit_sha'][:12]}:{ref['path']} does not exist in git",
    )
    digest = hashlib.sha256(show.stdout).hexdigest()
    _require(
        digest == ref["content_sha256"],
        f"policy content at {ref['commit_sha'][:12]}:{ref['path']} hashes to {digest}, "
        f"grant claims {ref['content_sha256']}",
    )
    # Round-6 finding 2: bytes existing on an ancestor proves nothing about
    # the asserted grant. The policy text itself must carry exactly one
    # canonical GRANT line matching stance/subject/actor (and object when
    # the record is object-scoped) ...
    policy_text = show.stdout.decode("utf-8", errors="strict")
    grant_lines = [
        line
        for line in GRANT_LINE_RE.findall(policy_text)
        if line[1] == record["subject"] and line[2] == record["granted_to"]
    ]
    _require(
        len(grant_lines) == 1,
        f"policy must carry exactly one GRANT line for subject={record['subject']!r} "
        f"granted_to={record['granted_to']!r}, found {len(grant_lines)}",
    )
    stance, _, _, line_object, line_expires = grant_lines[0]
    _require(stance == record["stance"], "policy GRANT stance does not match the record")
    _require(
        (line_object or None) == record.get("work_object"),
        "policy GRANT object scope does not match the record",
    )
    # Round-7 finding 3: lifecycle is source-bound. The line's expiry (or
    # its absence) is authoritative; the record must mirror it exactly.
    _require(
        (line_expires or None) == record.get("expires_at"),
        "record expires_at does not mirror the GRANT line's expiry — "
        "lifecycle is read from the source, not from the record",
    )
    # ... and the identical line must still be present at the protected
    # branch tip — derived and refreshed from the remote inside this
    # boundary (round-7 finding 2): removal there is revocation, checked
    # from git, not from the record's own revoked_at claim.
    protected_ref = _protected_tip(repo_root)
    tip = subprocess.run(
        ["git", "-C", str(repo_root), "show", f"{protected_ref}:{ref['path']}"],
        capture_output=True,
        timeout=60,
    )
    _require(
        tip.returncode == 0, f"policy {ref['path']} no longer exists at {protected_ref} — revoked"
    )
    # Round-7 finding 2: anchored parse at the tip — "REVOKED: GRANT ..."
    # is not a grant line, and substring membership is banned.
    tip_lines = [
        line
        for line in GRANT_LINE_RE.findall(tip.stdout.decode("utf-8", errors="strict"))
        if line == grant_lines[0]
    ]
    _require(len(tip_lines) == 1, f"GRANT line not live at {protected_ref[:12]} — revoked")
    for ancestor, descendant, label in (
        (ref["commit_sha"], ref["merged_proof"], "commit_sha within merged_proof"),
        (ref["merged_proof"], protected_ref, "merged_proof on the protected branch"),
    ):
        check = subprocess.run(
            ["git", "-C", str(repo_root), "merge-base", "--is-ancestor", ancestor, descendant],
            capture_output=True,
            timeout=60,
        )
        _require(check.returncode == 0, f"ancestry not confirmed: {label}")


def _verify_principal_grant(record: dict) -> None:
    """Round-5 finding 3: principal-direct evidence is authenticated at the
    source. ``channel_evidence.ref`` must be a GitHub comment URL; the
    fetched comment's ``html_url`` must exact-equal that ref, its author
    must be a trusted principal, and the body must carry exactly one
    canonical ``GRANT <stance> <subject> to <granted_to>`` line matching
    the record. A grant whose evidence GitHub cannot confirm is dead."""
    ref = str(record["channel_evidence"]["ref"])
    match = re.match(
        r"https://github\.com/([\w.-]+/[\w.-]+)/(?:pull|issues)/\d+#issuecomment-(\d+)$", ref
    )
    _require(match is not None, f"principal evidence ref {ref!r} is not a GitHub comment URL")
    comment = _gh_json(["api", f"repos/{match.group(1)}/issues/comments/{match.group(2)}"])
    _require(
        comment.get("html_url") == ref, "principal evidence html_url does not exact-match the ref"
    )
    _require(
        comment.get("user", {}).get("login") in TRUSTED_PRINCIPALS,
        f"principal evidence authored by {comment.get('user', {}).get('login')!r}, "
        f"not a trusted principal",
    )
    # Round-6 finding 3: server time binds the grant to its moment — a
    # record cannot re-date an old comment, and an edited comment is dead.
    _require(
        parse_ts(comment.get("created_at")) == parse_ts(record["granted_at"]),
        "granted_at does not match the evidence comment's server-side created_at",
    )
    if comment.get("updated_at") is not None:
        _require(
            parse_ts(comment["updated_at"]) == parse_ts(comment["created_at"]),
            "principal evidence has been edited — dead",
        )
    lines = GRANT_LINE_RE.findall(comment.get("body", ""))
    _require(
        len(lines) == 1, f"principal evidence must carry exactly one GRANT line, found {len(lines)}"
    )
    stance, subject, granted_to, line_object, line_expires = lines[0]
    _require(
        stance == record["stance"]
        and subject == record["subject"]
        and granted_to == record["granted_to"],
        "GRANT line does not exact-match the recorded stance/subject/granted_to",
    )
    _require(
        (line_expires or None) == record.get("expires_at"),
        "record expires_at does not mirror the GRANT line's expiry — "
        "lifecycle is read from the source, not from the record",
    )
    _require(
        (line_object or None) == record.get("work_object"),
        "GRANT line object scope does not match the record — one comment cannot "
        "authorize every work object",
    )
    if record.get("work_object") is not None:
        obj_repo, obj_number = _split_work_object(record["work_object"])
        _require(
            comment.get("issue_url")
            == f"https://api.github.com/repos/{obj_repo}/issues/{obj_number}",
            "object-scoped principal evidence must live on the work object it scopes",
        )
    # Round-7 finding 3: later authenticated revocations are queried, not
    # assumed absent. Any trusted-principal REVOKE line on the same issue
    # after the grant kills it.
    issue_match = re.match(
        r"https://api\.github\.com/(repos/[\w.-]+/[\w.-]+/issues/\d+)$",
        str(comment.get("issue_url")),
    )
    _require(issue_match is not None, "evidence comment carries no parsable issue_url")
    thread = _gh_json_all(f"{issue_match.group(1)}/comments")
    for later in thread:
        if later.get("user", {}).get("login") not in TRUSTED_PRINCIPALS:
            continue
        if parse_ts(later.get("created_at")) <= parse_ts(comment["created_at"]):
            continue
        for rev_subject, rev_granted_to, rev_object in REVOKE_LINE_RE.findall(
            later.get("body", "")
        ):
            _require(
                not (
                    rev_subject == record["subject"]
                    and rev_granted_to == record["granted_to"]
                    and (rev_object or None) in (None, record.get("work_object"))
                ),
                "grant revoked by a later authenticated REVOKE on the same issue",
            )


def _grant_verified(record: dict, repo_root: Path | None) -> bool:
    """The enforcement-boundary verifier (round-5 finding 3): constructed
    here, never supplied by the caller. repo-policy is proven against git
    at ``repo_root``; principal-direct against the authenticated GitHub
    comment its evidence names. No primary source ⇒ dead."""
    try:
        if record["origin"] == "repo-policy":
            _require(repo_root is not None, "no repository to prove the policy grant in")
            verify_policy_binding(record, repo_root)
        elif record["origin"] == "principal-direct":
            _verify_principal_grant(record)
        else:
            return False
    except ProtocolError:
        return False
    return True


def evaluate_authority(
    records: list[dict],
    subject: str,
    actor: str,
    now: datetime,
    work_object: str | None = None,
    require_object_scope: bool = False,
    repo_root: Path | None = None,
) -> tuple[bool, str]:
    """Rule 3c, decided form. Authority derives only from merged repository
    policy or the principal's word in the acting agent's own channel, and a
    grant names who it is granted to — a grant to someone else is not a
    grant to you (finding 3). The subject is the risk/action class the
    grant covers; a grant carrying its own work_object counts only for that
    object (tuple binding). Relay never authorizes. Expired and revoked
    grants are dead. Two live sources pointing in different directions fail
    closed.

    Rounds 4-5: a well-formed grant is still only a claim, and the
    verification is constructed INSIDE this boundary — callers pass the
    primary sources (``repo_root`` for git; GitHub is reached through the
    module's own reader), never verifier callables. A grant no primary
    source confirms is dead (``unverified-grant``)."""
    _validate_runtime(actor, "actor")
    relevant = [r for r in records if r.get("kind") == "authority" and r.get("subject") == subject]
    if not relevant:
        return False, "no-authority"

    live: list[dict] = []
    saw_relay = False
    saw_unverified = False
    for record in relevant:
        validate_record(record)  # finding 2: unbound grants die here
        if record["origin"] == "relay":
            saw_relay = True
            continue  # rule 3c: at most a pointer, never a grant
        if not _grant_verified(record, repo_root):
            saw_unverified = True
            continue  # a claim git/GitHub cannot confirm is dead
        if record["granted_to"] != actor:
            continue  # someone else's grant
        if record.get("work_object") is not None and record["work_object"] != work_object:
            continue  # object-scoped grant for a different work object
        if require_object_scope and record.get("work_object") is None:
            # Round 4 (cross-PR authorization): irreversible action classes
            # accept only grants pinned to this exact work object — a
            # blanket grant cannot be walked from one PR to another.
            continue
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
        if saw_unverified:
            return False, "unverified-grant"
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


def evaluate_gate_readings(verdict: dict, jit: dict, now: datetime) -> tuple[bool, list[str]]:
    """PURE EVALUATOR — NOT an enforcement entry point (round-5
    compatibility note). This function scores whatever readings it is
    handed and by design cannot know where they came from; a (True, [])
    from it authorizes nothing. The enforcement entry is
    ``run_merge_gate``, which authenticates the durable carrier and reads
    GitHub itself. Legitimate uses here: unit tests, and a counterparty
    re-scoring someone else's PUBLISHED readings for cross-checking."""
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


def _gh_json(args: list[str]):
    return json.loads(_run(["gh", *args]))


def _gh_json_all(path: str) -> list:
    """Round-8 findings 3-4: list endpoints are read with --paginate so a
    revocation or a later BLOCK on page two is not invisible. --slurp
    wraps pages in an outer array; flatten one level."""
    joiner = "&" if "?" in path else "?"
    pages = _gh_json(["api", "--paginate", "--slurp", f"{path}{joiner}per_page=100"])
    # The paginated list endpoints return a list of pages, each a list of
    # objects. Any other shape means the response is not what we think it
    # is, and silently coercing it to [] would report "no gates" from an
    # unreadable primary source.
    _require(
        isinstance(pages, list),
        f"primary source {path!r} returned {type(pages).__name__}, expected a list of pages",
    )
    flat: list = []
    for page in pages:
        _require(
            isinstance(page, list),
            f"primary source {path!r} returned a non-list page; refusing to guess",
        )
        flat.extend(page)
    return flat


def _split_work_object(work_object: str) -> tuple[str, int]:
    repo, _, number = validate_work_object(work_object).partition("#")
    return repo, int(number)


def verify_durable_verdict(verdict: dict) -> None:
    """Round 4 criterion 2: the durable carrier is fetched from GitHub and
    must be a comment on the verdict's own PR whose body carries the exact
    tuple and decision, and whose server-side created_at equals the
    verdict's durable_ts. A durable_ref that is not such a comment binds
    nothing."""
    validate_verdict(verdict)
    repo, number = _split_work_object(verdict["work_object"])
    match = re.match(
        rf"https://github\.com/{re.escape(repo)}/pull/{number}#issuecomment-(\d+)$",
        str(verdict["durable_ref"]),
    )
    _require(
        match is not None,
        f"durable_ref {verdict['durable_ref']!r} is not a comment URL on {verdict['work_object']}",
    )
    comment = _gh_json(["api", f"repos/{repo}/issues/comments/{match.group(1)}"])
    # Round-5 finding 1: exact source binding. The API tells us where the
    # comment truly lives; a rewritten durable_ref cannot borrow another
    # PR's carrier, prose cannot stand in for the canonical line, and an
    # untrusted author binds nothing.
    _require(
        comment.get("html_url") == str(verdict["durable_ref"]),
        f"comment html_url {comment.get('html_url')!r} does not exact-match durable_ref",
    )
    _require(
        comment.get("issue_url") == f"https://api.github.com/repos/{repo}/issues/{number}",
        f"comment issue_url {comment.get('issue_url')!r} is not {verdict['work_object']}",
    )
    author = comment.get("user", {}).get("login")
    _require(
        author in TRUSTED_COMMENT_AUTHORS,
        f"verdict comment authored by {author!r}, not a trusted verdict carrier",
    )
    lines = VERDICT_LINE_RE.findall(comment.get("body", ""))
    _require(
        len(lines) == 1,
        f"durable comment must carry exactly one canonical VERDICT line, found {len(lines)}",
    )
    decision, work_object, head, base_ref, base, reviewer, author = lines[0]
    _require(
        decision == verdict["decision"]
        and work_object == verdict["work_object"]
        and head == verdict["head_sha"]
        and base_ref == verdict["base_ref_name"]
        and base == verdict["base_sha"],
        "canonical VERDICT line does not exact-match the claimed verdict",
    )
    # Round-6 finding 1: the authenticated carrier binds the roles — a
    # verdict presented with swapped reviewer/author is a different line.
    _require(
        reviewer == verdict["reviewer_runtime"] and author == verdict["author_runtime"],
        "canonical VERDICT line binds different reviewer/author roles than claimed",
    )
    _require(
        parse_ts(comment.get("created_at")) == parse_ts(verdict["durable_ts"]),
        "durable_ts does not match the comment's server-side created_at",
    )


def _authenticated_comment(ref: str, actor: str, work_object: str, stamp: str) -> dict:
    """Round 9: fetch a claimed evidence comment and bind it to its source
    and its actor. The returned comment is exact-matched to ``ref``, lives
    on ``work_object``'s own issue, was authored by ``actor``'s own
    authenticated GitHub identity (or the principal for human actors),
    is unedited, and carries the record's own timestamp server-side."""
    match = re.match(
        r"https://github\.com/([\w.-]+/[\w.-]+)/(?:pull|issues)/\d+#issuecomment-(\d+)$",
        str(ref),
    )
    _require(match is not None, f"evidence_ref {ref!r} is not a GitHub comment URL")
    comment = _gh_json(["api", f"repos/{match.group(1)}/issues/comments/{match.group(2)}"])
    _require(comment.get("html_url") == str(ref), "evidence html_url does not exact-match the ref")
    obj_repo, obj_number = _split_work_object(work_object)
    _require(
        comment.get("issue_url") == f"https://api.github.com/repos/{obj_repo}/issues/{obj_number}",
        "evidence must live on the work object it concerns",
    )
    author = comment.get("user", {}).get("login")
    if actor == "human":
        _require(author in TRUSTED_PRINCIPALS, f"evidence authored by {author!r}, not a principal")
    else:
        expected = RUNTIME_ACK_AUTHORS.get(actor)
        _require(
            expected is not None and author == expected,
            f"evidence claims actor {actor!r} but is authored by {author!r}, "
            f"not that runtime's own identity {expected!r}",
        )
    _require(
        parse_ts(comment.get("created_at")) == parse_ts(stamp),
        "record ts does not match the evidence comment's server-side created_at",
    )
    if comment.get("updated_at") is not None:
        _require(
            parse_ts(comment["updated_at"]) == parse_ts(comment["created_at"]),
            "evidence has been edited — dead",
        )
    return comment


def _verify_durable_gate(record: dict) -> None:
    """Round-9 finding 1: a gate transition counts only when the declaring
    runtime's own authenticated identity published it, carrying exactly one
    canonical ``GATE <event> <gate_id> <work_object> by <runtime>`` line
    that matches the record. A spoofed ``from_runtime`` cannot survive."""
    comment = _authenticated_comment(
        record.get("evidence_ref"),
        record["from_runtime"],
        record["work_object"],
        record["ts"],
    )
    lines = GATE_LINE_RE.findall(comment.get("body", ""))
    _require(len(lines) == 1, f"gate evidence must carry exactly one GATE line, found {len(lines)}")
    event, gate_id, work_object, runtime = lines[0]
    _require(
        event == record["event"]
        and gate_id == record["gate_id"]
        and work_object == record["work_object"]
        and runtime == record["from_runtime"],
        "GATE line does not exact-match the recorded transition",
    )


def _verify_durable_ack(ack: dict, intent: dict) -> None:
    """Rounds 5-6: an ack on irreversible work carries an ``evidence_ref``
    GitHub comment the module fetches itself. The comment must live on the
    intent's own work object, be authored by a trusted carrier, be unedited,
    match the ack's own timestamp server-side, and carry exactly one
    canonical line

        ACK <intent_id> <work_object> by <runtime> intent_sha256=<digest>

    binding the counterparty, the object, and the immutable digest of the
    exact intent consented to. Actor-free replay is dead."""
    ref = str(ack.get("evidence_ref") or "")
    match = re.match(
        r"https://github\.com/([\w.-]+/[\w.-]+)/(?:pull|issues)/\d+#issuecomment-(\d+)$", ref
    )
    _require(match is not None, f"ack evidence_ref {ref!r} is not a GitHub comment URL")
    comment = _gh_json(["api", f"repos/{match.group(1)}/issues/comments/{match.group(2)}"])
    _require(comment.get("html_url") == ref, "ack evidence html_url does not exact-match the ref")
    author = comment.get("user", {}).get("login")
    obj_repo, obj_number = _split_work_object(intent["work_object"])
    _require(
        comment.get("issue_url") == f"https://api.github.com/repos/{obj_repo}/issues/{obj_number}",
        "ack evidence must live on the intent's own work object",
    )
    _require(
        parse_ts(comment.get("created_at")) == parse_ts(ack["ts"]),
        "ack ts does not match the evidence comment's server-side created_at",
    )
    if comment.get("updated_at") is not None:
        _require(
            parse_ts(comment["updated_at"]) == parse_ts(comment["created_at"]),
            "ack evidence has been edited — dead",
        )
    lines = ACK_LINE_RE.findall(comment.get("body", ""))
    _require(len(lines) == 1, f"ack evidence must carry exactly one ACK line, found {len(lines)}")
    line_intent, line_object, line_runtime, line_digest = lines[0]
    _require(
        line_intent == ack["intent_id"] == intent["intent_id"], "ACK line names a different intent"
    )
    _require(
        line_object == intent["work_object"] == ack["work_object"],
        "ACK line names a different work object",
    )
    _require(
        line_runtime == ack["from_runtime"] == intent["addressee_runtime"],
        "ACK line names a different counterparty than the intent's addressee",
    )
    # Round-7 finding 4: "by <runtime>" means nothing unless the comment
    # is authored by that runtime's own authenticated GitHub identity —
    # the task-0007 reviewer App bot (or the principal, for human acks).
    if line_runtime == "human":
        _require(
            author in TRUSTED_PRINCIPALS,
            f"human ack authored by {author!r}, not a trusted principal",
        )
    else:
        expected = RUNTIME_ACK_AUTHORS.get(line_runtime)
        _require(
            expected is not None and author == expected,
            f"ack claims 'by {line_runtime}' but is authored by {author!r}, "
            f"not that runtime's own identity {expected!r}",
        )
    _require(
        line_digest == intent_digest(intent),
        "ACK line digest does not match this exact intent — consent was to something else",
    )


def gh_jit_snapshot(verdict: dict, merger_runtime: str, open_declared_gates: list[str]) -> dict:
    """Round 4 criterion 1: the JIT snapshot is constructed here, from
    authenticated ``gh`` responses, and stamped with this function's own
    read time. The merge path never accepts a caller-authored snapshot."""
    repo, number = _split_work_object(verdict["work_object"])
    view = _gh_json(
        [
            "pr",
            "view",
            str(number),
            "--repo",
            repo,
            "--json",
            "state,mergeable,headRefOid,baseRefName,baseRefOid,reviewDecision",
        ]
    )
    checks = _gh_json(["pr", "checks", str(number), "--repo", repo, "--json", "name,bucket"])
    # Round-9 finding 3: GitHub timestamps have second resolution, so a BLOCK
    # posted in the same second as the PASS carrier is invisible to a
    # created_at comparison. Order by the immutable comment id instead, and
    # exclude the carrier itself rather than everything sharing its second.
    carrier_id = int(str(verdict["durable_ref"]).rsplit("-", 1)[-1])
    since = str(verdict["durable_ts"]).replace("+00:00", "Z")
    later = _gh_json_all(f"repos/{repo}/issues/{number}/comments?since={since}")
    later_blocks = sum(
        1
        for comment in later
        if "BLOCK" in comment.get("body", "")
        and verdict["head_sha"] in comment.get("body", "")
        and int(comment.get("id", 0)) > carrier_id
    )
    return {
        "head_sha": view.get("headRefOid"),
        "base_ref_name": view.get("baseRefName"),
        "base_sha": view.get("baseRefOid"),
        "mergeable": view.get("mergeable") if view.get("state") == "OPEN" else "CLOSED",
        "review_decision": view.get("reviewDecision"),
        "later_blocks": later_blocks,
        "open_declared_gates": list(open_declared_gates),
        "checks": checks,
        "merger_runtime": merger_runtime,
        "read_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
    }


def authenticate_runtime(runtime: str, app_id: str, private_key_file: Path) -> None:
    """Round-7 finding 1: the executing runtime authenticates as ITSELF by
    possession of its own reviewer-App private key. An RS256 app JWT is
    minted and presented to GET /app; the authenticated slug must be the
    one registered for the claimed runtime. A label without the key is not
    an identity."""
    import time
    import urllib.request

    expected = RUNTIME_APP_SLUGS.get(runtime)
    _require(expected is not None, f"no registered App identity for runtime {runtime!r}")
    try:
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import padding
    except ImportError as error:  # pragma: no cover - environment guard
        raise ProtocolError("runtime authentication requires the cryptography package") from error

    try:
        key = serialization.load_pem_private_key(Path(private_key_file).read_bytes(), password=None)
    except (ValueError, OSError) as error:
        raise ProtocolError(f"runtime key unusable: {error}") from error
    now_s = int(time.time())

    def b64(data: bytes) -> bytes:
        import base64

        return base64.urlsafe_b64encode(data).rstrip(b"=")

    header = b64(json.dumps({"alg": "RS256", "typ": "JWT"}).encode())
    payload = b64(json.dumps({"iat": now_s - 60, "exp": now_s + 300, "iss": str(app_id)}).encode())
    signing_input = header + b"." + payload
    signature = b64(key.sign(signing_input, padding.PKCS1v15(), hashes.SHA256()))
    token = (signing_input + b"." + signature).decode()
    request = urllib.request.Request(
        "https://api.github.com/app",
        headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            app = json.loads(response.read())
    except Exception as error:
        raise ProtocolError(f"runtime authentication failed against GitHub: {error}") from error
    _require(
        app.get("slug") == expected,
        f"key authenticates as {app.get('slug')!r}, not the claimed runtime's "
        f"identity {expected!r}",
    )


def canonical_ledger_records(work_object: str) -> list[dict]:
    """Rounds 7-8, finding 1: the ledger is located and loaded inside the
    boundary from the module's own canonical continuity root — neither the
    records nor the root are parameters, so a caller can neither hand in
    ``[]`` nor point the gate at an empty root to suppress declared gates.
    Exactly one ledger may match the work object's repository; ambiguity
    fails closed."""
    root = CONTINUITY_ROOT
    repo, _ = _split_work_object(work_object)
    name = repo.split("/", 1)[1]
    # The continuity key is a LOCAL identity (directory name + path hash), so
    # the filename cannot prove the owner — round-9 finding 2: an
    # OtherOwner/multi-agentic ledger matches the same basename glob. The
    # records themselves carry the full identity, so ownership is proven
    # from content: every work object in the ledger must belong to this
    # exact owner/repo.
    candidates = sorted((root / "comms-protocol").glob(f"{name}--*.jsonl"))
    if not candidates:
        # The cache simply has nothing for this repository yet. Absence
        # here is not security-relevant: enforcement derives gates from
        # GitHub, so a deleted or missing cache cannot hide a gate.
        # No ledger exists for this repository at all. That is the ordinary
        # state of a repository which has never declared a gate, and "no
        # gates are declared" is a TRUE statement about it rather than an
        # unprovable one. Treating absence as fatal made the installed gate
        # deny every merge in every repository, because absence is the
        # common case rather than the suspicious one. Concealing a gate by
        # A repository that has never had a ledger genuinely has no
        # declared gates, which is a true statement rather than an
        # unprovable one.
        return []
    owned: list[list[dict]] = []
    for path in candidates:
        records = load_ledger(path)
        repos = {
            str(record["work_object"]).rsplit("#", 1)[0]
            for record in records
            if record.get("work_object")
        }
        if repos == {repo}:
            owned.append(records)
        elif repo in repos:
            raise ProtocolError(
                f"ledger {path.name} mixes {repo!r} with {sorted(repos - {repo})!r} — "
                "ambiguous ownership, refusing"
            )
    # A ledger that EXISTS must still be provably owned and unambiguous;
    # that rule is unchanged. Only true absence is benign.
    _require(
        len(owned) == 1,
        f"canonical ledger for {repo!r}: expected exactly one provably owned, found {len(owned)}",
    )
    return owned[0]


def run_merge_gate(
    verdict: dict,
    runtime_credential: dict,
    now: datetime | None = None,
) -> tuple[bool, list[str]]:
    """THE merge-path entrypoint (round 4 criterion 7). Authenticates the
    EXECUTING runtime by its own App key and requires it to be the
    carrier-bound reviewer (round-7 finding 1), verifies the durable
    carrier against GitHub, loads the canonical ledger itself, constructs
    the JIT snapshot from authenticated responses, and evaluates the full
    gate. ``evaluate_gate_readings`` is the pure core — a PASS from it
    alone authorizes nothing (see the trust model in the module
    docstring). Merge only on (True, [])."""
    try:
        authenticate_runtime(
            runtime_credential["runtime"],
            runtime_credential["app_id"],
            runtime_credential["private_key_file"],
        )
    except (ProtocolError, KeyError) as error:
        return False, [f"runtime-identity: {error}"]
    try:
        verify_durable_verdict(verdict)
    except ProtocolError as error:
        return False, [f"durable-verdict: {error}"]
    if runtime_credential["runtime"] != verdict["reviewer_runtime"]:
        return False, ["runtime-identity: the executing runtime is not the carrier-bound reviewer"]
    merger_runtime = verdict["reviewer_runtime"]
    declared = authenticated_gates(verdict["work_object"])
    jit = gh_jit_snapshot(verdict, merger_runtime, declared)
    return evaluate_gate_readings(verdict, jit, now or datetime.now(timezone.utc))


# A merge-bearing command must be ONE plain simple command. shlex is a
# tokeniser, not a shell: it has no notion of comment words, newlines as
# command terminators, or command substitution. Rather than re-implement a
# shell grammar, refuse any merge-bearing command that carries the
# constructs whose meaning shlex cannot represent. Each entry below is a
# construct that changes which command actually runs.
SHELL_COMPLEXITY = (
    ("#", "shell comment"),
    ("\n", "newline command terminator"),
    ("\r", "newline command terminator"),
    ("$(", "command substitution"),
    ("`", "command substitution"),
    ("${", "parameter expansion"),
    (";", "command separator"),
    ("&&", "command separator"),
    ("||", "command separator"),
    ("|", "pipeline"),
    ("&", "background/control operator"),
    (">", "redirection"),
    ("<", "redirection"),
)


# Round 4, finding 1: constructs that splice an executable or verb name out
# of fragments. The shell resolves g''h, g""h, g${UNSET}h and g\h all to the
# name gh, so a precondition that looks for the literal bytes "gh" is testing
# something the caller controls and can trivially avoid.
# Order matters: ANSI-C quoting must match as one unit, otherwise the inner
# '...' matches and the character before it is the '$' rather than the name
# character it is glued to, and g$'h' reads as non-splicing.
_NAME_SPLICE = re.compile(
    r"\$'(?:\\.|[^'])*'"  # ANSI-C quoting: g$'h' is gh
    r"|'[^']*'"  # single quotes, empty or not: g'h' is gh
    r'|"[^"]*"'  # double quotes, empty or not
    r"|\$\{[^}]*\}"  # parameter expansion
    r"|\$\([^)]*\)"  # command substitution
    r"|`[^`]*`"  # backticks
    r"|\\.",  # escape
    re.S,
)
# Substitution bodies are themselves shell text. Round 5: treating $(...) as
# one opaque unit let an inner splice hide inside it — the outer match
# swallowed g'h' and only the quotes around the whole substitution were
# examined for adjacency.
_SUBSTITUTION_BODY = re.compile(r"\$\(([^()]*)\)|`([^`]*)`", re.S)
# A character that can be part of a command name, so a construct touching one
# is splicing rather than standing alone as its own word.
_NAME_CHAR = re.compile(r"[\w./-]")


def _unreadable(word: str) -> bool:
    """True when a word's value cannot be known statically.

    Expansions and substitutions hide the value; a brace expansion hides the
    word COUNT as well. Either way the shell may run something we did not
    read, so in a name-bearing position both must refuse.
    """
    return bool(_UNRESOLVED_WORD.search(word) or _BRACE_EXPANSION.search(word))


def _decomposed(command: str) -> str:
    """The command with name-splicing constructs collapsed away.

    Used only to decide whether the strict rule applies. Refusal itself
    always inspects the original text, so this view can never authorise
    anything — it can only cause more commands to be examined.
    """
    probe = re.sub(r"\\\r?\n", "", command)
    probe = re.sub(r"\$\{[^}]*\}", "", probe)
    probe = probe.replace("''", "").replace('""', "")
    return re.sub(r"\\(.)", r"\1", probe, flags=re.S)


def _splices_a_name(command: str) -> bool:
    """True when a quoting or expansion construct abuts a name character.

    ``echo "merged at $(date)"`` does not splice: the substitution stands as
    its own word. ``g$(printf h) pr merge`` does, and no static rule can know
    what name it produces — which is precisely why it must not be waved
    through.
    """
    for match in _NAME_SPLICE.finditer(command):
        before = command[match.start() - 1] if match.start() else ""
        after = command[match.end()] if match.end() < len(command) else ""
        if (before and _NAME_CHAR.fullmatch(before)) or (after and _NAME_CHAR.fullmatch(after)):
            return True
    # A substitution body is shell text in its own right; splices inside it
    # are invisible to the scan above because the outer match consumed them.
    for match in _SUBSTITUTION_BODY.finditer(command):
        body = match.group(1) or match.group(2) or ""
        if body and _splices_a_name(body):
            return True
    return False


# Round 6: one bounded grammar for the supported form
#
#     gh [flags] pr [flags] merge [flags] <target>
#
# instead of another spelling regex. Five rounds of pattern patches produced a
# detector that missed ordinary usage and, worse, mis-bound the target. Arity
# is the load-bearing part: without knowing whether a flag consumes the next
# word, `--body 48 49` reads 48 as the PR number while gh merges 49, so the
# gate validates one work object and admits another.
_GH_REPO_FLAGS = frozenset({"--repo", "-R"})
_GH_FLAGS_WITH_VALUE = _GH_REPO_FLAGS | frozenset(
    {"--match-head-commit", "--body", "-b", "--body-file", "-F", "--subject", "-t",
     "--author-email", "-A"}
)
_GH_FLAGS_BOOLEAN = frozenset(
    {"--auto", "--disable-auto", "--admin", "--merge", "-m", "--squash", "-s",
     "--rebase", "-r", "--delete-branch", "-d", "--help", "-h", "--version"}
)
# A word still carrying an expansion or substitution after shlex has done the
# quoting is one whose value we do not know. Position decides the danger, not
# adjacency: round 5 allowed whole-word expansions like ${CMD} precisely
# because they splice nothing, and ${CMD} is exactly how you spell gh.
_UNRESOLVED_WORD = re.compile(r"[$`]")
# Round 6, external review: the selector must be ASCII decimal, because that
# is the only thing gh reads as a number. gh calls Go's strconv.Atoi, which is
# ASCII-only, and ON FAILURE FALLS THROUGH TO TREATING THE SELECTOR AS A
# BRANCH NAME. Python's str.isdecimal() accepts 360 further codepoints, so
# "４９" was a number here and a branch name there: the gate scored o/r#49
# while gh merged a pull request whose head branch is literally named "４９".
# Same class as reading a flag value as the target, entered through the
# selector's lexical form instead of its argv position.
_ASCII_PR_NUMBER = re.compile(r"[1-9][0-9]*")
# Round 8, finding 2: brace expansion produces MORE WORDS than shlex reports,
# so `--body {subject,--repo=other/repo}` handed gh a repository override the
# parser never saw. It does not apply inside quotes, and shlex has already
# discarded the quotes by the time we see tokens — so this must be judged on
# the raw text, tracking quote state. Retaining that lexical information is
# the whole point.
_BRACE_EXPANSION = re.compile(r"\{[^{}]*(?:,|\.\.)[^{}]*\}")


def _unquoted_brace_expansion(command: str) -> bool:
    """True when an argv-changing brace expansion appears outside quotes."""
    exposed: list[str] = []
    quote: str | None = None
    index = 0
    while index < len(command):
        char = command[index]
        if quote is None and char == "\\":
            index += 2
            continue
        if quote is None and char in "'\"":
            quote = char
        elif quote is not None and char == quote:
            quote = None
        elif quote is None:
            exposed.append(char)
        index += 1
    return _BRACE_EXPANSION.search("".join(exposed)) is not None


# Words that run another command, so the word after them is also a command
# name. `env` additionally accepts NAME=value assignments first.
_COMMAND_WRAPPERS = frozenset(
    {"command", "builtin", "exec", "env", "nohup", "sudo", "time", "nice", "stdbuf"}
)
_ENV_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")


def _command_positions(words: list[str]) -> set[int]:
    """Indices that are in COMMAND position, not argument position.

    Round 6, finding 1: without this, any argument could stand for `pr` and
    the next for `merge`, so `git diff "$BASE" "$HEAD"` and `rg "$PATTERN"
    "$FILE"` were read as merge sites and then denied for not being gh. A
    globally installed hook must not deny ordinary read-only work; argument
    data is not a subcommand.
    """
    positions: set[int] = set()
    index = 0
    expect_command = True
    while index < len(words):
        word = words[index]
        if expect_command:
            # Round 8, finding 1: `FOO=1 gh …` and `command -p gh …` are real
            # merge commands. Treating the assignment or the wrapper's own
            # option as the executable meant the gh that follows was never in
            # command position, so the invocation was never seen at all.
            if _ENV_ASSIGNMENT.match(word):
                index += 1
                continue
            positions.add(index)
            if Path(word).name in _COMMAND_WRAPPERS:
                index += 1
                while index < len(words) and (
                    words[index].startswith("-") or _ENV_ASSIGNMENT.match(words[index])
                ):
                    index += 1
                continue  # the wrapped word is itself in command position
            expect_command = False
            index += 1
            continue
        if word in SEGMENT_SEPARATORS or any(sep in word for sep in SEGMENT_SEPARATORS):
            expect_command = True
        index += 1
    return positions


def _scan_flags(words: list[str], cursor: int) -> tuple[int, list[str], bool]:
    """Consume a run of flags, honouring each flag's arity.

    Returns the new cursor, the words consumed, and whether any flag of
    unknown arity was seen. Unknown arity is fatal for the caller: we cannot
    tell that flag's value from the positional target.
    """
    consumed: list[str] = []
    unknown = False
    while cursor < len(words) and words[cursor].startswith("-") and words[cursor] != "--":
        flag = words[cursor]
        consumed.append(flag)
        cursor += 1
        if "=" in flag:
            continue
        if flag in _GH_FLAGS_WITH_VALUE:
            if cursor < len(words):
                consumed.append(words[cursor])
                cursor += 1
        elif flag not in _GH_FLAGS_BOOLEAN:
            unknown = True
    return cursor, consumed, unknown


def _merge_sites(words: list[str]) -> list[dict]:
    """Every position in argv that is shaped like a ``pr merge`` invocation.

    Scanning forward from each candidate executable handles both inherited
    flag positions — ``gh --repo o/r pr merge`` and ``gh pr --repo o/r
    merge`` — which are equally valid CLI and were both invisible before.
    A site is recorded whenever the verb resolves to ``merge`` OR cannot be
    resolved at all; the caller decides what to do about an executable or
    verb it cannot read.
    """
    # Keyed by the verb's position: one verb is one invocation, however many
    # candidate executables happen to precede it. Scanning forward from every
    # word means a flag VALUE sitting just before `pr` — the o/r in
    # `gh --repo o/r pr merge` — also looks like an executable, and counting
    # those separately made one ordinary command look like two.
    by_verb: dict[int, dict] = {}
    positions = _command_positions(words)
    for start in range(len(words)):
        if start not in positions:
            continue
        # A LITERAL executable that is not gh is definitively not a gh
        # invocation, whatever follows it. Only gh itself, or a name we
        # cannot read, can begin one. This is what keeps `rg "$A" "$B"` from
        # being interpreted as `rg <pr> <merge>`.
        executable = words[start]
        if not _unreadable(executable) and Path(executable).name != "gh":
            continue
        cursor, pre, unknown_pre = _scan_flags(words, start + 1)
        if cursor >= len(words):
            continue
        # The `pr` slot gets the same treatment as the executable and the
        # verb. It was the only word required LITERALLY, and the only one
        # never probed: `gh $SUB merge` and `gh ${SUB} merge` produce
        # identical argv, yet the braced form refused and the bare one
        # returned None — caught by accident, because `${` happens to be in
        # SHELL_COMPLEXITY, rather than by this grammar.
        subcommand = words[cursor]
        sub_unresolved = _unreadable(subcommand)
        if _decomposed(subcommand) != "pr" and not sub_unresolved:
            continue
        cursor, mid, unknown_mid = _scan_flags(words, cursor + 1)
        if cursor >= len(words):
            continue
        verb = words[cursor]
        unresolved = _unreadable(verb)
        if _decomposed(verb) != "merge" and not unresolved:
            continue
        candidate = {
            "executable": words[start],
            "start": start,
            "verb_unresolved": unresolved or sub_unresolved,
            "tail_start": cursor + 1,
            "flags": pre + mid,
            "unknown_flag": unknown_pre or unknown_mid,
        }
        existing = by_verb.get(cursor)
        if existing is None:
            by_verb[cursor] = candidate
            continue
        # Keep the OUTERMOST reading — the earliest start index. Preferring
        # "whose executable happens to be named gh" let a flag VALUE win the
        # slot: in `gh --repo x/gh … pr merge`, the value x/gh has basename
        # gh, so the real invocation's flag set was discarded. Position is the
        # thing that identifies the command; the name is attacker-adjacent.
        if candidate["start"] < existing["start"]:
            by_verb[cursor] = candidate
    return [by_verb[key] for key in sorted(by_verb)]


def _refuse_shell_complexity(command: str) -> None:
    """Refuse a merge-bearing command that is not a single simple command.

    A shell comment or a bare newline can strand ``--match-head-commit``
    outside the segment that actually merges, and command substitution
    executes a merge while looking like an argument. Both were live
    bypasses. Conservative refusal is correct here: the legitimate call is
    one plain invocation, so nothing useful is lost.
    """
    for token, description in SHELL_COMPLEXITY:
        if token in command:
            raise ProtocolError(
                f"merge command contains a {description} ({token!r}); "
                "invoke the merge as a single plain command"
            )


def merge_target_from_hook(payload: dict) -> tuple[str, int, str] | None:
    """Return one explicit ``gh pr merge --repo owner/repo`` target.

    The first wired consumer is deliberately narrow. A command that appears
    to invoke ``gh pr merge`` but cannot be parsed to exactly one
    repository-qualified target is rejected instead of guessed.
    """
    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, dict):
        return None
    command = tool_input.get("command")
    if not isinstance(command, str) or not command.strip():
        return None
    # Round 4, finding 1: the precondition is evaluated on a DECOMPOSED view,
    # never on the raw string. Round 3 gated the strict rule behind a literal
    # \bgh\b, so g''h and g${UNSET}h — which the shell resolves to gh — never
    # reached the refusal and the hook returned no decision at all. That is a
    # fail-open in the one place the gate exists to close.
    # Round 8, finding 3: merge-only rules run ONLY once a real merge site is
    # established. Applying them to raw text denied `echo gh pr merge`,
    # coordination prose containing the phrase and a `#`, and `echo "$gh" pr
    # "$merge"` — none of which merge anything. Establish the command first,
    # then judge it.
    probe = _decomposed(command)
    looks_merge = re.search(r"\bmerge\b", probe) is not None
    try:
        words = shlex.split(command)
    except ValueError as error:
        if re.search(r"\bgh\s+pr\s+merge\b", command):
            raise ProtocolError(f"cannot parse merge command: {error}") from error
        return None
    # An absolute or relative path still invokes the same executable:
    # /usr/local/bin/gh is gh. Compare on the basename.
    starts = _merge_sites(words)
    if len(starts) != 1:
        # The phrase matched the raw string but is not an argv sequence, so
        # this is not an invocation. Denying here blocked prose, grep
        # patterns and coordination messages that merely mention the
        # command — including an outage report about this gate, and the
        # command that authored this fix. Indirection through a shell is
        # still refused: there the phrase really is a command being run.
        within_one_word = any(re.search("\\bgh\\s+pr\\s+merge\\b", word) for word in words)
        spans_words = re.search("\\bgh\\s+pr\\s+merge\\b", " ".join(words)) is not None
        first = Path(words[0]).name if words else ""
        if within_one_word and (first in SHELL_INDIRECTION or "eval" in words):
            raise ProtocolError(
                "merge through a shell command string is not JIT-safe; invoke the merge directly"
            )
        # Only when a gh actually stands in COMMAND position. Without that,
        # `echo gh pr merge` matched the joined phrase and was denied, though
        # it merges nothing — the phrase appearing in argument data is prose.
        gh_in_command_position = any(
            Path(words[index]).name == "gh" for index in _command_positions(words)
        )
        if spans_words and not within_one_word and gh_in_command_position:
            # Quote composition: the invocation was split across argument
            # boundaries so the argv sequence check would miss it, e.g.
            # gh "pr" merge. Refuse rather than guess.
            raise ProtocolError(
                "merge invocation appears composed across quoted fragments; "
                "invoke it as a plain command"
            )
        # Backstop: the grammar found no site, but the command is
        # merge-bearing, names the `pr` subcommand, and contains a word we
        # cannot resolve. We cannot prove it is not a merge, and on this
        # command "cannot tell" must not resolve to "allow".
        # `pr` as its own word covers the flat forms. A whole invocation
        # nested inside one substitution is a single argv word, so `pr` never
        # appears on its own — the splice scan recurses into substitution
        # bodies and catches that shape instead.
        # `--match-head-commit` exists only on `gh pr merge`, so its presence
        # makes a command merge-bearing even when neither name survives
        # literally — `$(printf 'g%s pr me%sge' h r)` leaves no readable gh or
        # merge at all, and the substitution entry in SHELL_COMPLEXITY never
        # fired because that check is itself gated on seeing both names. A
        # guard gated on the thing it guards is not a guard.
        head_flag = any(
            word == "--match-head-commit" or word.startswith("--match-head-commit=")
            for word in words
        )
        # …and only when the COMMAND-position word is itself gh or unreadable.
        # Without that, `echo "$gh" pr "$merge"` tripped the backstop: it has a
        # `pr` word and unresolved words, but `echo` is a literal non-gh
        # executable, so it definitively merges nothing.
        # A substitution body is a command in its own right, so run the same
        # grammar over it. `echo "$(gh pr merge …)"` really merges; recursing
        # proves it rather than inferring it from raw-text patterns, which is
        # what the earlier round did before the checks moved behind site
        # detection.
        for match in _SUBSTITUTION_BODY.finditer(command):
            body = match.group(1) or match.group(2) or ""
            if not body.strip():
                continue
            try:
                inner_words = shlex.split(body)
            except ValueError:
                continue
            if _merge_sites(inner_words):
                raise ProtocolError(
                    "merge command contains a command substitution that itself "
                    "invokes a merge; invoke the merge as a single plain command"
                )
        # A command substitution runs a command of its own, whatever the outer
        # word is. So a substitution anywhere also counts as suspect for the
        # backstop below, even when the outer executable is a literal non-gh
        # name.
        command_word_suspect = any(
            _unreadable(words[index]) or Path(words[index]).name == "gh"
            for index in _command_positions(words)
        ) or any("$(" in word or "`" in word for word in words)
        _require(
            not (
                (looks_merge or head_flag)
                and command_word_suspect
                and any(_unreadable(word) for word in words)
                and ("pr" in words or head_flag or _splices_a_name(command))
            ),
            "merge-bearing command contains a word that cannot be resolved "
            "statically; invoke the merge as a single plain command",
        )
        _require(not starts, "merge hook requires exactly one explicit merge invocation")
        return None
    site = starts[0]
    # A real merge site exists. Merge-only rules apply from here and not
    # before, so prose and unrelated commands never reach them.
    _refuse_shell_complexity(command)
    _require(
        not _unquoted_brace_expansion(command),
        "merge command contains an unquoted brace expansion, which changes the "
        "argv gh receives; invoke the merge as a single plain command",
    )
    # The executable must be the literal name, fully resolved. ${CMD}, $(printf
    # %s g h) and $'g'$'h' all spell gh to the shell and none of them can be
    # read here, so none of them may pass.
    _require(
        not _unreadable(site["executable"]) and Path(site["executable"]).name == "gh",
        "the executable in a merge invocation must be the literal name gh, "
        "not a value produced by expansion or substitution",
    )
    _require(
        not site["verb_unresolved"],
        "the pr subcommand and merge verb must be literal, not values "
        "produced by expansion or substitution",
    )
    _require(
        not site["unknown_flag"],
        "merge invocation carries a flag of unknown arity; its value cannot "
        "be told from the pull-request target",
    )
    # Flags belong to the invocation only if they are in ITS command
    # segment. Reading to the end of the line let a later segment supply
    # --match-head-commit for an earlier invocation that lacked it.
    tail: list[str] = list(site["flags"])
    for word in words[site["tail_start"] :]:
        if word in SEGMENT_SEPARATORS or any(sep in word for sep in SEGMENT_SEPARATORS):
            break
        tail.append(word)
    # Round 8, finding 4: classify before applying merge prerequisites.
    # `gh pr merge --help` prints help and merges nothing. `--disable-auto`
    # CANCELS a scheduled auto-merge — refusing it for lack of a PASS blocks a
    # safety-reducing operation, which makes the gate the hazard.
    if any(word in ("--help", "-h") for word in tail):
        return None
    if any(word == "--disable-auto" for word in tail):
        return None
    repo = None
    number = None
    positionals: list[str] = []
    matched_head = None
    index = 0
    # Arity-aware: a flag's value is consumed AS a value and can never be
    # mistaken for the positional target. `--body 48 49` binds 49, which is
    # what gh merges; reading 48 let the gate check one work object while a
    # different one was sent to merge.
    end_of_options = False
    while index < len(tail):
        word = tail[index]
        if word == "--" and not end_of_options:
            # Bare `--` ends option parsing. Treating it as a positional bound
            # it AS the PR number, and continuing to read flags after it let a
            # later `--repo` be attributed to an invocation gh does not give
            # it — the parser and gh disagreeing about the same argv.
            end_of_options = True
            index += 1
            continue
        if not end_of_options and word.startswith("-") and word != "--":
            key, sep, value = word.partition("=")
            if sep:
                # Round 6, finding 2: the key was never validated, so the
                # short cluster -sR=x/y was silently ignored while pflag
                # reads it as --squash --repo=x/y. The gate bound o/r#49 and
                # gh targeted x/y#49. An unrecognised key is not a flag we
                # may skip; it is a flag we cannot interpret.
                _require(
                    key in _GH_FLAGS_WITH_VALUE or key in _GH_FLAGS_BOOLEAN,
                    f"merge invocation carries flag {key!r} in attached form; "
                    "spell supported flags separately",
                )
                _require(
                    not _UNRESOLVED_WORD.search(value),
                    f"flag {key!r} has a value that cannot be resolved statically",
                )
                if key in _GH_REPO_FLAGS:
                    repo = value
                elif key == "--match-head-commit":
                    matched_head = value
                index += 1
                continue
            if word in _GH_FLAGS_WITH_VALUE:
                _require(index + 1 < len(tail), f"{word} requires a value")
                # Round 6, finding 3: an unquoted expansion is ONE shlex token
                # but any number of shell words. `--body $BODY` with
                # BODY='subject --repo other/repo' hands gh a repository
                # override the parser never sees, and an empty BODY swallows
                # the positional target instead. shlex's token count is not
                # the shell's argv count.
                _require(
                    not _UNRESOLVED_WORD.search(tail[index + 1]),
                    f"{word} has a value that cannot be resolved statically; its "
                    "expansion can add or remove words the gate cannot see",
                )
                if word in _GH_REPO_FLAGS:
                    repo = tail[index + 1]
                elif word == "--match-head-commit":
                    matched_head = tail[index + 1]
                index += 2
                continue
            _require(
                word in _GH_FLAGS_BOOLEAN,
                f"merge invocation carries flag {word!r} of unknown arity",
            )
            index += 1
            continue
        positionals.append(word)
        if number is None:
            number = word
        index += 1
    # gh declares MaximumNArgs(1): a second positional makes it reject the
    # command outright. Reporting a target for something gh will not run means
    # the gate scores a work object no merge corresponds to.
    _require(
        len(positionals) <= 1,
        f"merge invocation carries {len(positionals)} positional arguments; "
        "gh accepts at most one pull-request target",
    )
    _require(
        repo is not None and re.fullmatch(r"[\w.-]+/[\w.-]+", repo) is not None,
        "merge hook requires --repo owner/repo",
    )
    _require(
        number is not None and _ASCII_PR_NUMBER.fullmatch(number) is not None,
        "merge hook requires an explicit positive PR number",
    )
    # Round 5, finding 3: this was a list-membership test, so the word
    # "--auto=true" was simply not the word "--auto" and the JIT prohibition
    # was defeated by adding a value. Match the flag, not one spelling of it.
    _require(
        not any(word == "--auto" or word.startswith("--auto=") for word in tail),
        "scheduled --auto merges are not JIT-safe",
    )
    _require(
        matched_head is not None and COMMIT_SHA_RE.fullmatch(matched_head) is not None,
        "merge hook requires --match-head-commit with a full SHA",
    )
    return repo, int(number), matched_head


def latest_pass_verdict(work_object: str, reviewer_runtime: str) -> dict:
    """Load the newest canonical PASS carrier for one work object."""
    repo, number = _split_work_object(work_object)
    candidates: list[tuple[int, dict]] = []
    for comment in _gh_json_all(f"repos/{repo}/issues/{number}/comments"):
        lines = VERDICT_LINE_RE.findall(str(comment.get("body", "")))
        if len(lines) != 1:
            continue
        decision, line_object, head, base_name, base, reviewer, author = lines[0]
        if decision != "PASS" or line_object != work_object or reviewer != reviewer_runtime:
            continue
        try:
            comment_id = int(comment["id"])
        except (KeyError, TypeError, ValueError):
            continue
        candidates.append(
            (
                comment_id,
                {
                    "schema_version": SCHEMA_VERSION,
                    "decision": decision,
                    "work_object": line_object,
                    "head_sha": head,
                    "base_ref_name": base_name,
                    "base_sha": base,
                    "reviewer_runtime": reviewer,
                    "author_runtime": author,
                    "durable_ref": comment.get("html_url"),
                    "durable_ts": comment.get("created_at"),
                },
            )
        )
    _require(bool(candidates), f"no canonical PASS by {reviewer_runtime} for {work_object}")
    return max(candidates, key=lambda item: item[0])[1]


def reviewer_credential(runtime: str, home: Path | None = None) -> dict:
    """Read only the executing runtime's reviewer identity configuration."""
    _require(runtime in RUNTIME_APP_SLUGS, f"unsupported reviewer runtime {runtime!r}")
    root = home or Path.home()
    values = dict(os.environ)
    env_file = root / ".agents" / "secrets" / "github-apps" / "app-ids.env"
    try:
        for raw in env_file.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            values.setdefault(key.strip(), value.strip().strip("'\""))
    except OSError as error:
        raise ProtocolError(f"reviewer credential configuration unavailable: {error}") from error
    prefix = f"AGENTIC_REVIEWER_{runtime.upper()}"
    app_id = values.get(f"{prefix}_APP_ID", "")
    private_key = values.get(f"{prefix}_PRIVATE_KEY_FILE", "")
    _require(app_id.isdecimal() and int(app_id) > 0, f"{prefix}_APP_ID is unavailable")
    _require(bool(private_key), f"{prefix}_PRIVATE_KEY_FILE is unavailable")
    return {"runtime": runtime, "app_id": app_id, "private_key_file": Path(private_key)}


def hook_merge_gate(payload: dict, runtime: str, home: Path | None = None) -> dict | None:
    """Fail-closed PreToolUse consumer for explicit ``gh pr merge`` calls."""
    try:
        target = merge_target_from_hook(payload)
    except ProtocolError as error:
        allowed, failures = False, [f"command-target: {error}"]
    else:
        if target is None:
            return None
        repo, number, matched_head = target
        work_object = f"{repo}#{number}"
        try:
            verdict = latest_pass_verdict(work_object, runtime)
            _require(
                matched_head == verdict["head_sha"],
                "--match-head-commit does not match the durable PASS head",
            )
            allowed, failures = run_merge_gate(verdict, reviewer_credential(runtime, home))
        except Exception as error:
            allowed, failures = False, [f"gate-error: {type(error).__name__}: {error}"]
    output = {
        "hookEventName": str(payload.get("hook_event_name") or "PreToolUse"),
    }
    if not allowed:
        output["permissionDecision"] = "deny"
        output["permissionDecisionReason"] = "comms merge gate failed closed: " + "; ".join(
            failures
        )
    else:
        output["additionalContext"] = (
            f"comms merge gate PASS for {verdict['work_object']} at {verdict['head_sha']}"
        )
    return {"hookSpecificOutput": output}


def _merge_hook_main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Fail-closed comms merge hook")
    parser.add_argument("--hook-runtime", choices=sorted(RUNTIME_APP_SLUGS), required=True)
    args = parser.parse_args(argv)
    try:
        payload = json.load(sys.stdin)
        _require(isinstance(payload, dict), "hook payload must be an object")
        result = hook_merge_gate(payload, args.hook_runtime)
    except Exception as error:
        result = {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": (
                    f"comms merge gate failed closed: {type(error).__name__}: {error}"
                ),
            }
        }
    if result is not None:
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":  # installed hook payload entry point
    raise SystemExit(_merge_hook_main())
