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

import fcntl
import hashlib
import html
import json
import os
import re
import shlex
import stat
import sys
import time
import unicodedata
from bisect import bisect_left, bisect_right
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote

from markdown_it import MarkdownIt

from typing import Protocol, Any


class GateReader(Protocol):
    runtime: str
    work_object: str
    cleanup_status: str

    def session(self) -> Any: ...
    def comments(self) -> list: ...
    def remember_carrier(self, verdict: dict, comments: list) -> None: ...
    def bind_verdict(self, verdict: dict) -> None: ...
    def carrier(self, identifier: int) -> dict: ...
    def branch(self) -> dict: ...
    def protection(self) -> dict: ...
    def rules(self) -> list: ...
    def check_runs(self, sha: str) -> list: ...
    def pull_view(self) -> dict: ...
    def rollup(self) -> list: ...
    def git_object(self, kind: str, sha: str) -> dict: ...
    def live_base(self) -> dict: ...
    def compare(self, reviewed: str, live: str) -> dict: ...
    def files(self) -> list: ...
    def pull_for_merge(self) -> dict: ...
    def commit(self, sha: str) -> dict: ...
    def finish(self, expected_base: str) -> tuple[dict, str]: ...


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


def _validate_identifier(record: dict, field: str) -> None:
    _require(
        isinstance(record.get(field), str) and bool(record[field]),
        f"{field} must be a non-empty string",
    )


def _validate_expectation(record: dict) -> None:
    _require(
        record.get("event") in EXPECTATION_EVENTS,
        f"unknown expectation event {record.get('event')!r}",
    )
    _validate_identifier(record, "expectation_id")
    if record["event"] == "registered":
        # US-COMMS-07 criterion 1: registered means addressee + object +
        # since-when. A narrative wait has none of these and cannot be
        # represented in the ledger at all.
        validate_work_object(record.get("work_object"))
        _validate_runtime(record.get("addressee_runtime"), "addressee_runtime")
        _require(
            isinstance(record.get("what"), str) and bool(record["what"]),
            "registered expectation needs a description of the awaited act",
        )
    if record["event"] == "rearmed":
        _validate_identifier(record, "flip_id")


def _validate_intent(record: dict) -> None:
    validate_work_object(record.get("work_object"))
    _validate_identifier(record, "intent_id")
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
    _validate_identifier(record, "flip_id")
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
        _validate_identifier(record, "intent_id"),
        validate_work_object(record.get("work_object")),
    ),
    "ack": lambda record: (
        _validate_identifier(record, "intent_id"),
        validate_work_object(record.get("work_object")),
    ),
    "actionability_flip": _validate_flip,
    "authority": _validate_authority,
    "violation": _validate_violation,
    "gate": lambda record: (
        _require(
            record.get("event") in ("declared", "cleared"), "gate event must be declared|cleared"
        ),
        _validate_identifier(record, "gate_id"),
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


def authenticated_gates(
    work_object: str, *, reader: GateReader | None = None, base_sha: str | None = None,
) -> list[str]:
    """Open gates for one work object, derived from the PRIMARY SOURCE.

    Gate declarations are published as canonical GATE lines on the work
    object's own issue by the declaring runtime's authenticated GitHub
    identity. Deriving from those comments rather than from a local file
    narrows the deletion hole a local ledger has — a local ledger can be
    erased by whoever runs the gate, and since both runtimes share one
    continuity root that erasure would hide gates from both at once, whereas
    a GitHub comment is not editable by a purely local actor.

    Limits, stated plainly because overclaiming is worse than a narrow
    guarantee (round-9 finding 7): this does NOT make every GATE edit
    detectable, and it does NOT close the erasure/text-removal/TOCTOU holes.
    Detection here relies on ``updated_at != created_at``; a comment that is
    DELETED (not edited) simply leaves the list and reads as a primary-source
    zero — no ``update`` signal exists for a removed comment, and this read
    path cannot tell "never declared" from "declared then deleted". Branch
    protection does NOT help: it governs branches and refs, not issue-comment
    deletion, which is a separate permission surface (see
    ``docs/governance/comms-protocol-rules.md``). Any stronger guarantee is a
    separately designed and verified authority — at minimum an append-only
    declaration history that captures the INITIAL declaration, plus
    missing-event/failure handling, because a deletion webhook alone is not
    sufficient (GitHub does not automatically retry failed deliveries, so a
    dropped event silently loses a deletion) and captures nothing that predates
    the subscription. That is a principal-policy and App-permission change,
    recorded as the unmet prerequisite in the governance doc (gate deletion
    resistance) and NOT implemented here — and NOT worked around with a local
    mutable marker: a marker lives under the same continuity root the erasing
    actor controls, so it would protect nothing.

    Zero authenticated matching transitions is a primary-source zero: on the
    evidence available here the work object has no declared gates. The local
    ledger is a cache and is never consulted here.
    """
    repo, number = _split_work_object(work_object)
    transitions: list[tuple[int, str, str, str]] = []
    # "by human" is authenticated against the people on the protected base
    # roster and the fixed owner, whose holds a roster never drops; read only
    # once a carrier needs it.
    principal_logins: list[tuple[str, ...]] = []

    def principals() -> tuple[str, ...]:
        if not principal_logins:
            # Without a named base, the plain path reads the base branch of
            # this pull request (not the default branch).
            found = (principals_for(repo, base_sha, reader=reader) if base_sha is not None
                     or reader is not None else principals_for(repo, pull=number))
            principal_logins.append(Logins(dict.fromkeys(found + TRUSTED_PRINCIPALS)))
        return principal_logins[0]

    for comment in (reader.comments() if reader is not None else _gh_json_all(f"repos/{repo}/issues/{number}/comments")):
        body = str(comment.get("body", ""))
        # Broad candidates only identify which authenticated history may be
        # ambiguous. They never create a transition or clear a gate.
        views = list(_refusal_views(body, _GATE_PAYLOAD_RE))
        matching = [
            line
            for view, read_field, pattern in views
            for line in pattern.findall(view)
            if line[2] in read_field(work_object)
        ]
        noisy_views = [
            (_noisy_gate_candidates(source, work_object, prepare), prepare)
            for source, prepare in _refusal_sources(body)
        ]
        matching.extend(line for lines, _ in noisy_views for line in lines)
        # Only lines naming THIS work object can move its gate state; an
        # unrelated comment is skipped whether or not it was edited.
        if not matching:
            continue
        author = comment.get("user", {}).get("login")
        # A comment that names this work object with a GATE line is a matching
        # carrier, so a malformed identity or ordering field is corruption of a
        # matching carrier — fail closed, do not skip past it.
        _require(
            isinstance(author, str) and bool(author),
            "gate carrier has no usable author identity; refusing to authenticate gates",
        )
        try:
            comment_id = int(comment["id"])
        except (KeyError, TypeError, ValueError) as error:
            raise ProtocolError(
                f"gate carrier has no usable comment id ({error}); refusing to order gates"
            ) from error
        # Round-9 finding 6: authenticate the claimed runtime BEFORE the edit
        # fail-closed. "by <runtime>" means nothing unless that runtime's own
        # authenticated identity (or the principal, for a human line) published
        # the comment. A spoof — a "by codex" line from an untrusted
        # contributor — is not codex's gate, so it never enters replay and can
        # never fail the gate closed, edited or not. Otherwise anyone could
        # edit a comment carrying a fake GATE line and DoS every merge.
        authenticated = [
            (event, gate_id, runtime)
            for event, gate_id, line_object, runtime in matching
            if author
            in (principals() if runtime == "human" else (RUNTIME_ACK_AUTHORS.get(runtime),))
        ]
        if not authenticated:
            # Every matching line claims an identity this author does not hold.
            # Ignore the spoof exactly as its unedited counterpart is ignored.
            continue
        if parse_ts(comment.get("updated_at")) != parse_ts(comment.get("created_at")):
            # An authenticated carrier for this work object cannot be
            # trusted to still say what it said when it was authenticated.
            # Round 8: skipping it silently produced a primary-source ZERO —
            # "no gates declared" — byte-identical to the answer for a clean
            # object, so editing a carrier opened the gate. A TRUSTED
            # matching carrier now fails closed; untrusted spoofs (edited or
            # not) were already dropped above. Missing timestamps also refuse.
            raise ProtocolError(
                "an authenticated GATE carrier for this work object has been "
                "edited; gate state is unprovable — refusing"
            )
        visible = _decision_lines(body, GATE_LINE_RE, "GATE")
        visible_authenticated = [
            (event, gate_id, runtime)
            for event, gate_id, line_object, runtime in visible
            if line_object == work_object
            and author
            in (principals() if runtime == "human" else (RUNTIME_ACK_AUTHORS.get(runtime),))
        ]
        for view, read_field, pattern in views:
            # A canonical declaration is accounted for under ANY reading of its
            # own fields. Comparing the scan against a single spelling made an
            # authenticated ``GATE declared _g_`` — or a backticked id — read as
            # an extra hidden declaration, which no later canonical clear can
            # repair because replay never reaches it.
            canonical = [
                ((event,), read_field(gate_id), read_field(runtime))
                for event, gate_id, runtime in visible_authenticated
                if event == "declared"
            ]
            scanned = [
                (event, gate_id, runtime)
                for event, gate_id, line_object, runtime in pattern.findall(view)
                if event == "declared"
                and line_object in read_field(work_object)
                and author
                in (
                    principals()
                    if runtime == "human"
                    else (RUNTIME_ACK_AUTHORS.get(runtime),)
                )
            ]
            _require(
                not _unaccounted_occurrences(scanned, canonical),
                "authenticated history contains a hidden GATE declaration; refusing unknown gate state",
            )
        for noisy_lines, prepare in noisy_views:
            noisy_scanned = [
                (event, gate_id, runtime)
                for event, gate_id, _, runtime in noisy_lines
                if event == "declared"
                and author
                in (
                    principals()
                    if runtime == "human"
                    else (RUNTIME_ACK_AUTHORS.get(runtime),)
                )
            ]
            noisy_canonical = [
                (
                    (event,),
                    tuple(
                        dict.fromkeys(
                            _ascii_refusal_text(reading).strip(" ")
                            for reading in _field_readings(prepare, gate_id)
                        )
                    ),
                    (runtime,),
                )
                for event, gate_id, runtime in visible_authenticated
                if event == "declared"
            ]
            _require(
                not _unaccounted_occurrences(noisy_scanned, noisy_canonical),
                "authenticated history contains a hidden GATE declaration; refusing unknown gate state",
            )
        for event, gate_id, runtime in visible_authenticated:
            # A human hold belongs to the person who set it, not to the label
            # "human": with two or more people only that person can clear it.
            # No one else stands in for them, the owner included.
            owner = f"human:{author.casefold()}" if runtime == "human" else runtime
            transitions.append((comment_id, event, gate_id, owner))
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
    _require(isinstance(kind, str) and kind in _VALIDATORS, f"unknown record kind {kind!r}")
    _VALIDATORS[kind](record)
    try:
        json.dumps(record, ensure_ascii=False, sort_keys=True, allow_nan=False).encode("utf-8")
    except (TypeError, ValueError, UnicodeError, RecursionError) as error:
        raise ProtocolError("record is not serializable as UTF-8 JSON") from error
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


@contextmanager
def ledger_write_lock(path: Path, *, timeout_seconds: float = 5.0):
    """Serialize cooperating writers over the complete read/validate/write.

    A separate lock avoids creating the ledger before initialization is
    approved. Cooperating writers must retain its inode; unlinking it breaks
    exclusion. This advisory same-host lock does not authenticate authority.
    """
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock_path = path.with_name(path.name + ".lock")
    descriptor = os.open(
        lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600
    )
    try:
        _require(stat.S_ISREG(os.fstat(descriptor).st_mode), "ledger lock is not a regular file")
        deadline = time.monotonic() + timeout_seconds
        while True:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError as error:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise ProtocolError("ledger writer lock timed out; inspect the active writer") from error
                time.sleep(min(0.05, remaining))
        yield
    finally:
        os.close(descriptor)


def ledger_watermark(records: list[dict], *, path: Path) -> str:
    """Bind ordered validated state to its local ledger, not its raw bytes.

    Equivalent JSON formatting has the same token; different repository
    ledger paths do not. This is concurrency control, not authentication.
    """
    envelope = {"version": 1, "ledger": str(path.resolve()), "records": records}
    content = json.dumps(envelope, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def local_record_fingerprint(record: dict) -> str:
    """Receipt fingerprint of compact singleton-list JSON; never an ACK digest."""
    content = json.dumps([record], ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def append_record(
    path: Path,
    record: dict,
    *,
    expected_watermark: str | None = None,
    initialize: bool = False,
) -> dict:
    """Validate record, then validate the resulting ledger (references and
    transition legality against existing content), then append. Invalid
    records never reach disk."""
    validate_record(record)
    with ledger_write_lock(path):
        existing = load_ledger(path)
        _require(initialize or bool(existing), "ledger missing or empty; recover history before appending")
        if expected_watermark is not None:
            _require(
                ledger_watermark(existing, path=path) == expected_watermark,
                "ledger changed since observation; reload before acting",
            )
        if existing:
            # A record backdated behind the ledger head could re-shape
            # derived history; check again while holding the writer lock.
            _require(
                parse_ts(record["ts"]) >= parse_ts(existing[-1]["ts"]),
                f"record ts {record['ts']} is behind the ledger head "
                f"{existing[-1]['ts']} — backdated appends are refused",
            )
        candidate = existing + [record]
        check_references(candidate)
        replay_expectations(candidate)
        payload = (json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
        if path.exists() and path.stat().st_size:
            with path.open("rb") as tail:
                tail.seek(-1, os.SEEK_END)
                _require(
                    tail.read(1) == b"\n",
                    "ledger lacks a final newline; recover and verify history before appending",
                )
        with open(path, "ab", opener=lambda name, flags: os.open(name, flags, 0o600)) as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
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


# Human collaboration, phase 1 (HC-F7): the people roster. A repository may
# list the people who work in it in ``.agents/people.json``. Only the copy on
# the protected base is ever authority; a copy on a pull-request branch is
# data. This parser is the gate's own: strict, dependency-free (this module
# is also installed as a standalone payload), and independent of the JSON
# schema shipped beside the file, which documents the same shape for doctor.
PEOPLE_PATH = ".agents/people.json"
PERSON_ROLES = ("owner", "member")
# HC-D15: how a person is bound as the one who directed a pull request.
# ``confirm``: an authenticated comment or review from the person's own login
# before review. ``claim``: an authenticated claim route (phase 2).
PERSON_BINDINGS = ("confirm", "claim")
_GITHUB_LOGIN_RE = re.compile(r"(?!.*--)[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?\Z")
_ROSTER_MAX_BYTES = 64 * 1024
_ROSTER_MAX_PEOPLE = 64


class Logins(tuple):
    """GitHub logins. Membership ignores case, as GitHub resolves logins, so
    a roster spelling that differs from GitHub's canonical case neither
    drops that person's objections nor makes them a different person."""

    def __contains__(self, login: object) -> bool:
        if not isinstance(login, str):
            return False
        key = login.casefold()
        return any(isinstance(known, str) and known.casefold() == key for known in self)


@dataclass(frozen=True)
class Person:
    login: str
    role: str
    binding: str
    fallback: str | None = None


@dataclass(frozen=True)
class Roster:
    """A parsed roster. People are distinct GitHub accounts: logins compare
    case-insensitively, as GitHub resolves them, so one account can never be
    counted as two people."""

    people: tuple[Person, ...]
    sha256: str

    @property
    def size(self) -> int:
        return len(self.people)

    @property
    def logins(self) -> Logins:
        return Logins(person.login for person in self.people)

    def person(self, login: object) -> Person | None:
        if not isinstance(login, str) or not login:
            return None
        key = login.casefold()
        for person in self.people:
            if person.login.casefold() == key:
                return person
        return None


def _reject_duplicate_keys(pairs: list) -> dict:
    keys = [key for key, _ in pairs]
    _require(len(keys) == len(set(keys)), "roster repeats a JSON key; refusing an ambiguous roster")
    return dict(pairs)


def parse_roster(data: bytes) -> Roster:
    """Parse ``.agents/people.json`` bytes strictly, or raise ProtocolError."""
    _require(isinstance(data, bytes), "roster must be bytes")
    _require(len(data) <= _ROSTER_MAX_BYTES, "roster exceeds its size limit")
    try:
        raw = json.loads(data.decode("utf-8"), object_pairs_hook=_reject_duplicate_keys)
    except (UnicodeDecodeError, ValueError) as error:
        if isinstance(error, ProtocolError):
            raise
        raise ProtocolError(f"roster is not valid JSON: {error}") from None
    _require(isinstance(raw, dict), "roster must be a JSON object")
    _require(
        set(raw) <= {"schema_version", "_note", "people"} and {"schema_version", "people"} <= set(raw),
        "roster has missing or unknown top-level keys",
    )
    _require(raw["schema_version"] == "1", "roster schema_version must be '1'")
    _require(raw.get("_note") is None or isinstance(raw["_note"], str), "roster _note must be text")
    entries = raw["people"]
    _require(
        isinstance(entries, list) and 1 <= len(entries) <= _ROSTER_MAX_PEOPLE,
        f"roster people must be a list of 1 to {_ROSTER_MAX_PEOPLE} entries",
    )
    people: list[Person] = []
    for index, entry in enumerate(entries):
        _require(isinstance(entry, dict), f"roster person {index} must be an object")
        _require(
            set(entry) <= {"login", "role", "binding", "fallback"}
            and {"login", "role", "binding"} <= set(entry),
            f"roster person {index} has missing or unknown keys",
        )
        login, role, binding = entry["login"], entry["role"], entry["binding"]
        fallback = entry.get("fallback")
        _require(
            isinstance(login, str) and _GITHUB_LOGIN_RE.match(login) is not None,
            f"roster person {index} login is not a GitHub login",
        )
        _require(role in PERSON_ROLES, f"roster person {index} role must be one of {PERSON_ROLES}")
        _require(
            binding in PERSON_BINDINGS,
            f"roster person {index} binding must be one of {PERSON_BINDINGS}",
        )
        _require(
            fallback is None
            or (isinstance(fallback, str) and _GITHUB_LOGIN_RE.match(fallback) is not None),
            f"roster person {index} fallback is not a GitHub login",
        )
        people.append(Person(login=login, role=role, binding=binding, fallback=fallback))
    folded = [person.login.casefold() for person in people]
    _require(len(folded) == len(set(folded)), "roster lists one GitHub login more than once")
    for person in people:
        if person.fallback is not None:
            _require(
                person.fallback.casefold() in folded
                and person.fallback.casefold() != person.login.casefold(),
                f"roster fallback for {person.login} must be another person on the roster",
            )
    _require(any(person.role == "owner" for person in people), "roster names no owner")
    return Roster(people=tuple(people), sha256=hashlib.sha256(data).hexdigest())


_GIT_OBJECT_KINDS = ("commits", "trees", "blobs")
_BASE_FILE_MAX_BYTES = 256 * 1024


def _git_object(repo: str, kind: str, sha: str, reader: GateReader | None) -> dict:
    """One authenticated git object read, bound to the SHA it was asked for."""
    _require(kind in _GIT_OBJECT_KINDS, f"unsupported git object kind {kind!r}")
    _require(isinstance(sha, str) and COMMIT_SHA_RE.match(sha) is not None,
             f"git object id {sha!r} is not a full SHA")
    data = (reader.git_object(kind, sha) if reader is not None
            else _gh_json(["api", f"repos/{repo}/git/{kind}/{sha}"]))
    _require(isinstance(data, dict) and data.get("sha") == sha,
             f"git {kind} read does not identify {sha}")
    return data


def _tree_entry(tree: dict, name: str) -> dict | None:
    """The named entry of a complete tree listing, or None when provably absent."""
    entries = tree.get("tree")
    _require(tree.get("truncated") is False and isinstance(entries, list),
             "base tree listing is unreadable or truncated; absence is unprovable")
    matches = [entry for entry in entries if isinstance(entry, dict) and entry.get("path") == name]
    _require(len(matches) <= 1, f"base tree lists {name!r} more than once")
    return matches[0] if matches else None


def read_base_file(repo: str, base_sha: str, path: str, *, reader: GateReader | None = None) -> bytes | None:
    """Bytes of ``path`` in commit ``base_sha``, or None when provably absent.

    Walks the commit's trees through the git database API, so absence is a
    complete listing that lacks the name, never a swallowed 404. The blob is
    checked against its own git object id, so the bytes are the committed
    bytes. Anything else unreadable raises: an unknown roster is not "no
    roster".
    """
    validate_work_object(f"{repo}#1")
    parts = path.split("/")
    _require(all(part not in ("", ".", "..") for part in parts), f"unsafe base path {path!r}")
    commit = _git_object(repo, "commits", base_sha, reader)
    tree_ref = commit.get("tree")
    _require(isinstance(tree_ref, dict), "base commit names no tree")
    tree = _git_object(repo, "trees", str(tree_ref.get("sha")), reader)
    for part in parts[:-1]:
        entry = _tree_entry(tree, part)
        if entry is None:
            return None
        _require(entry.get("type") == "tree" and entry.get("mode") == "040000",
                 f"{part!r} in the base is not a directory")
        tree = _git_object(repo, "trees", str(entry.get("sha")), reader)
    entry = _tree_entry(tree, parts[-1])
    if entry is None:
        return None
    _require(entry.get("type") == "blob" and entry.get("mode") in ("100644", "100755"),
             f"{path} in the base is not a regular file")
    size = entry.get("size")
    _require(type(size) is int and 0 <= size <= _BASE_FILE_MAX_BYTES,
             f"{path} in the base exceeds its size limit")
    blob = _git_object(repo, "blobs", str(entry.get("sha")), reader)
    _require(blob.get("encoding") == "base64" and isinstance(blob.get("content"), str),
             f"{path} blob is not base64 content")
    import base64
    import binascii

    try:
        data = base64.b64decode("".join(blob["content"].split()), validate=True)
    except (binascii.Error, ValueError):
        raise ProtocolError(f"{path} blob content is not valid base64") from None
    object_id = hashlib.sha1(b"blob %d\x00" % len(data) + data, usedforsecurity=False).hexdigest()
    _require(object_id == entry.get("sha") and len(data) == size,
             f"{path} blob bytes do not match their git object id")
    return data


def _protected_branch_tip(repo: str) -> str:
    """The protected (default) branch tip of ``repo``, read from GitHub."""
    info = _gh_json(["api", f"repos/{repo}"])
    branch = info.get("default_branch") if isinstance(info, dict) else None
    _require(isinstance(branch, str) and bool(branch), "repository default branch is unreadable")
    ref = _gh_json(["api", f"repos/{repo}/git/ref/heads/{quote(branch, safe='')}"])
    obj = ref.get("object") if isinstance(ref, dict) else None
    _require(
        isinstance(ref, dict) and ref.get("ref") == f"refs/heads/{branch}"
        and isinstance(obj, dict) and obj.get("type") == "commit"
        and isinstance(obj.get("sha"), str) and COMMIT_SHA_RE.match(obj["sha"]) is not None,
        "protected branch tip is unreadable",
    )
    return obj["sha"]


def _pull_base_tip(repo: str, pull: int) -> str:
    """The tip of the branch pull request ``pull`` targets, read from GitHub."""
    data = _gh_json(["api", f"repos/{repo}/pulls/{pull}"])
    base = data.get("base") if isinstance(data, dict) else None
    branch = base.get("ref") if isinstance(base, dict) else None
    target = base.get("repo") if isinstance(base, dict) else None
    _require(
        isinstance(branch, str) and bool(branch)
        and isinstance(target, dict) and target.get("full_name") == repo,
        "pull request base branch is unreadable",
    )
    ref = _gh_json(["api", f"repos/{repo}/git/ref/heads/{quote(branch, safe='')}"])
    obj = ref.get("object") if isinstance(ref, dict) else None
    _require(
        isinstance(ref, dict) and ref.get("ref") == f"refs/heads/{branch}"
        and isinstance(obj, dict) and obj.get("type") == "commit"
        and isinstance(obj.get("sha"), str) and COMMIT_SHA_RE.match(obj["sha"]) is not None,
        "pull request base branch tip is unreadable",
    )
    return obj["sha"]


def protected_base_roster(
    repo: str, base_sha: str | None = None, *, reader: GateReader | None = None,
    pull: int | None = None,
) -> Roster | None:
    """The roster on the protected base, or None when that base has none.

    ``base_sha`` is the base the decision is about (a verdict's reviewed base,
    the live base the gate read). Without one, the tip of the branch pull
    request ``pull`` targets is read, or the default branch's when no pull
    request is named. A pull request's head is never consulted, so a pull
    request that edits the roster is judged by the roster it started from.
    """
    if base_sha is None:
        _require(reader is None, "a reader-bound roster read needs an explicit base")
        base_sha = _protected_branch_tip(repo) if pull is None else _pull_base_tip(repo, pull)
    data = read_base_file(repo, base_sha, PEOPLE_PATH, reader=reader)
    return None if data is None else parse_roster(data)


def trusted_principals(roster: Roster | None) -> tuple[str, ...]:
    """The logins whose own comments carry a person's authority: the roster's
    people, or the single owner when the base has no roster."""
    return roster.logins if roster is not None else Logins(TRUSTED_PRINCIPALS)


def principals_for(
    repo: str, base_sha: str | None = None, *, reader: GateReader | None = None,
    pull: int | None = None,
) -> tuple[str, ...]:
    if pull is None:
        return trusted_principals(protected_base_roster(repo, base_sha, reader=reader))
    return trusted_principals(protected_base_roster(repo, base_sha, reader=reader, pull=pull))


# The review and landing rule (plan section 3, HC-D13, no cool-off):
#
#   P=1, V=1   review: a fresh session with another model   landing: the one person
#   P=1, V>=2  review: another vendor's agent                landing: the one person
#   P>=2, V=1  review: another person's agent, or a fresh    landing: a person other than
#              session with another model                    the one who directed the agent
#   P>=2, V>=2 review: another person or another vendor      landing: as above
#
# With one person (or no roster) the rule is exactly the rule this module
# enforced before the roster existed, at every tier. With two or more, T3
# needs another person's approval for every change, docs-only included; at
# T2 a change that touches documentation only (documentation_only below)
# lands on an independent review, the cross-runtime agent PASS, without
# another person's approval (the owner's answer, 2026-12-15). Otherwise an
# agent's review never counts as the landing approval, because the landing
# approval comes from a person (HC-D4). The tier is the repository's own
# declaration in AGENTS.md on the protected base, never the pull request's.
@dataclass(frozen=True)
class PeopleRule:
    """P people on the protected base roster (0 without one), V available
    vendors, and the repository's cooperation tier (3 when undeclared)."""

    people: int
    vendors: int
    tier: int = 3

    def __post_init__(self) -> None:
        _require(
            type(self.people) is int and self.people >= 0
            and type(self.vendors) is int and self.vendors >= 0,
            "people rule counts must be non-negative integers",
        )
        _require(type(self.tier) is int and 0 <= self.tier <= 3,
                 "people rule tier must be 0 to 3")

    @property
    def single_person(self) -> bool:
        return self.people <= 1


def review_counts(
    rule: PeopleRule,
    *,
    other_runtime: bool,
    other_person: bool,
    other_vendor: bool,
    other_model: bool,
) -> bool:
    """Whether a review counts as independent of the writing agent.

    ``other_runtime`` is the check that held before the roster: with one
    person it is the whole rule. ``other_person`` is true only when both
    sides are bound to distinct people on the roster; an unknown person is
    never another person.
    """
    if rule.single_person:
        return other_runtime
    if other_person:
        return True
    if rule.vendors >= 2:
        return other_vendor
    return other_model


def landing_needs_other_person(rule: PeopleRule, *, docs_only: bool) -> bool:
    """Whether landing needs a person other than the directing one.

    Never with one person (the one-person routes apply). With two or more,
    always, except a documentation-only change at tier 2, which lands on an
    independent review. Tiers 0, 1 and 3 and an undeclared tier get no
    relief."""
    if rule.single_person:
        return False
    return not (rule.tier == 2 and docs_only is True)


# Documentation for the T2 relief is an allow-list: prose file types (and
# images under docs/), never in a dot-directory or dot-file (.claude/,
# .github/, .agents/, .cursor/, .clinerules, ...), never an agent
# instruction or ownership file, never under code, test, template, skill,
# script or governance trees. Anything not allowed is not documentation.
# Directories that are never documentation, at any depth (a plugin's
# commands/ and agents/, a package's src/ or templates/), and docs/governance
# anywhere.
_NOT_DOCUMENTATION_DIRS = frozenset({
    "src", "test", "tests", "templates", "skills", "scripts", "tools", "hooks", "deploy",
    "deployment", "schemas", "migrations", "evals", "commands", "agents", "prompts", "rules",
    "instructions", "plugins",
})
# Files agent runtimes read as instructions, and ownership files, by name at
# any depth: AGENTS.md (Codex and others), AGENT.md (Amp), CLAUDE.md,
# GEMINI.md, QWEN.md (Qwen Code), WARP.md (Warp), CRUSH.md (Crush),
# CONVENTIONS.md (aider), JULES.md, OPENCODE.md, copilot-instructions.md.
_INSTRUCTION_OR_OWNERSHIP_FILES = (
    "agents.md", "agents.override.md", "agent.md", "claude.md", "claude.local.md", "codex.md",
    "gemini.md", "mistral.md", "qwen.md", "warp.md", "crush.md", "conventions.md", "jules.md",
    "opencode.md", "copilot-instructions.md", "skill.md", "codeowners",
)
# Name patterns with the same role (*.local.md; VS Code Copilot's
# *.instructions.md, *.prompt.md, *.chatmode.md and *.agent.md).
_INSTRUCTION_SUFFIXES = (".local.md", ".instructions.md", ".prompt.md", ".chatmode.md", ".agent.md")
# Prose types anywhere outside the excluded trees; images only under docs/.
# No .txt anywhere: requirements.txt and constraints.txt are configuration a
# build installs from, at the top level and under docs/ alike.
_PROSE_SUFFIXES = (".md", ".markdown", ".rst", ".adoc")
_DOCS_ONLY_SUFFIXES = (".png", ".jpg", ".jpeg", ".gif", ".webp")


def is_documentation_path(path: object) -> bool:
    """A changed path the T2 relief may treat as documentation."""
    if not isinstance(path, str) or not path or path.startswith("/") or "\\" in path:
        return False
    parts = path.split("/")
    if any(part in ("", ".", "..") for part in parts):
        return False
    if any(part.startswith(".") for part in parts):
        return False
    folded = path.casefold()
    name = parts[-1].casefold()
    if name in _INSTRUCTION_OR_OWNERSHIP_FILES or name.endswith(_INSTRUCTION_SUFFIXES):
        return False
    directories = [part.casefold() for part in parts[:-1]]
    if any(directory in _NOT_DOCUMENTATION_DIRS for directory in directories) or any(
        pair == ("docs", "governance") for pair in zip(directories, directories[1:])
    ):
        return False
    if name.endswith(_PROSE_SUFFIXES):
        return True
    return folded.startswith("docs/") and name.endswith(_DOCS_ONLY_SUFFIXES)


def documentation_only(paths: object) -> bool:
    """Every changed path is documentation; an empty or unreadable set is not."""
    return isinstance(paths, list) and bool(paths) and all(map(is_documentation_path, paths))


TIER_PATH = "AGENTS.md"
_COOPERATION_TIER_RE = re.compile(r"^- \*\*Cooperation tier:\*\* ([0-3])\b", re.MULTILINE)


def cooperation_tier(agents_md: bytes | None) -> int:
    """The tier ``AGENTS.md`` declares, or 3 when it declares none or is
    ambiguous: an undeclared tier gets no relief."""
    if agents_md is None:
        return 3
    try:
        text = agents_md.decode("utf-8")
    except UnicodeDecodeError:
        return 3
    declared = _COOPERATION_TIER_RE.findall(text)
    return int(declared[0]) if len(declared) == 1 else 3


def landing_approval_counts(
    rule: PeopleRule,
    *,
    roster_logins: object,
    approver: object,
    approver_type: object,
    director: object,
) -> bool:
    """Whether a person's approval lands a change under two or more people.

    The approver must be a GitHub user (never an App or bot: an agent's
    review is never the landing approval) on the roster, the directing
    person must be bound and on the roster, and they must be different
    people, ignoring case as GitHub does. With one person this route does
    not apply and is never satisfied; the single-person route applies.
    """
    if rule.single_person or not isinstance(roster_logins, (list, tuple)):
        return False
    folded = {login.casefold() for login in roster_logins if isinstance(login, str)}
    return (
        approver_type == "User"
        and isinstance(approver, str)
        and isinstance(director, str)
        and approver.casefold() in folded
        and director.casefold() in folded
        and approver.casefold() != director.casefold()
    )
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
_VERDICT_KEY_FIELDS = ("decision", "work_object", "head_sha", "base_ref_name", "base_sha")
_VERDICT_FIELDS = (*_VERDICT_KEY_FIELDS, "reviewer_runtime", "author_runtime")
VERDICT_LINE_RE = re.compile(
    r"^VERDICT (?P<decision>PASS|BLOCK) (?P<work_object>\S+) head=(?P<head_sha>[0-9a-f]{40})"
    r" baseRefName=(?P<base_ref_name>\S+) base=(?P<base_sha>[0-9a-f]{40})"
    r" reviewer=(?P<reviewer_runtime>\S+) author=(?P<author_runtime>\S+)$",
    re.MULTILINE,
)


def _check_verdict_schema() -> None:
    _require(
        VERDICT_LINE_RE.groups == len(_VERDICT_FIELDS)
        and VERDICT_LINE_RE.groupindex
        == {name: index + 1 for index, name in enumerate(_VERDICT_FIELDS)},
        "VERDICT grammar differs from its declared field schema; refusing",
    )


def _verdict_fields(line: tuple[str, ...]) -> dict[str, str]:
    _check_verdict_schema()
    _require(len(line) == len(_VERDICT_FIELDS), "VERDICT payload has an unexpected field count")
    return {name: line[VERDICT_LINE_RE.groupindex[name] - 1] for name in _VERDICT_FIELDS}


def _verdict_key(line: tuple[str, ...]) -> tuple[str, ...]:
    fields = _verdict_fields(line)
    return tuple(fields[name] for name in _VERDICT_KEY_FIELDS)


def _expected_verdict_key(verdict: dict, decision: str = "BLOCK") -> tuple[str, ...]:
    return tuple(decision if name == "decision" else verdict[name] for name in _VERDICT_KEY_FIELDS)


# This unanchored scan can only refuse ambiguous evidence; it never grants
# authority. Overlapping starts cannot be consumed by a preceding payload's
# final field. It sees payloads hidden by any wrapper or prefix.
_VERDICT_PAYLOAD_RE = re.compile(
    "(?=" + VERDICT_LINE_RE.pattern.removeprefix("^").removesuffix("$") + ")"
)
_VERDICT_ANNOUNCEMENT_RE = re.compile(r"^\s*VERDICT\s+(?:PASS|BLOCK)\b")


def _refusal_text(body: str) -> str:
    """A lossy view for refusing ambiguous evidence, NEVER for authority."""
    return " ".join("".join(char for char in body if unicodedata.category(char) != "Cf").split())


def _ascii_refusal_text(body: str) -> str:
    """Delete characters outside printable ASCII without erasing field separators.

    In particular, a Unicode-only field becomes empty, not a missing field:
    ``REVOKE å to claude`` must retain the two spaces around its subject.
    This is a bounded, lossy refusal check, not a rendering model.
    """
    return re.sub(r"[^\x20-\x7e]", "", body)


_LINE_MARKER_RE = re.compile(r"^[ \t]*(?:[-*+>|]|\d{1,9}[.)])[ \t]*", re.MULTILINE)


def _pipe_refusal_text(value: str) -> str:
    return value.replace("|", " ")


# Lexical presentation bytes are ambiguous only in refusal scans. A marker
# can disappear inside a token or separate two tokens. Keep original text as
# an independent view so removing a tag cannot hide a veto in its attributes.
_PRESENTATION_MARKERS = str.maketrans({char: "\x00" for char in "*_~`|"})
_CHARACTER_REFERENCE_RE = re.compile(r"&[A-Za-z][A-Za-z0-9]{0,31};?")
_NESTED_LINE_MARKERS_RE = re.compile(r"^(?:[ \t]*(?:[-*+>|]|[0-9]{1,9}[.)])[ \t]*)+", re.MULTILINE)


def _presentation_refusal_text(body: str, *, tags: bool = False, entities: bool = True) -> str:
    """One bounded lexical pass, not a Markdown/HTML rendering model.

    Consume each source character at most once. Quotes protect '>' inside
    lexical tags; '<' restarts a malformed tag, so unmatched openers cannot
    trigger repeated suffix scans. Entity decoding is one-pass: decoded '<'
    is data, never a newly opened tag or entity. Original newlines survive tag removal.
    Fields and bodies use identical transforms, but only bodies strip layout
    prefixes. Meaningful delimiter collisions conservatively refuse.
    """
    result = []
    index = 0
    while index < len(body):
        char = body[index]
        if (
            tags
            and char == "<"
            and index + 1 < len(body)
            and (
                body[index + 1].isascii()
                and (body[index + 1].isalpha() or body[index + 1] in "/!?")
            )
        ):
            end = index + 1
            quote = None
            while end < len(body):
                current = body[end]
                if current == "<" and quote is None:
                    break
                if quote:
                    if current == quote:
                        quote = None
                elif current in "\"'":
                    quote = current
                elif current == ">":
                    break
                end += 1
            if end < len(body) and body[end] == ">" and quote is None:
                result.append("\x00" + "".join(c for c in body[index : end + 1] if c in "\r\n"))
                index = end + 1
                continue
            # Copy the already-scanned malformed span once. Its contents
            # remain available to the independent non-tag projection too.
            result.append(body[index:end].translate(_PRESENTATION_MARKERS))
            index = end
            continue
        if char == "&":
            if body.startswith("&#", index):
                end = index + 2
                radix = 10
                digits = "0123456789"
                if end < len(body) and body[end] in "xX":
                    end += 1
                    radix = 16
                    digits += "abcdefABCDEF"
                start = end
                value = 0
                while end < len(body) and body[end] in digits:
                    # Consume all digits, including any number of leading
                    # zeroes, without constructing an unbounded integer.
                    value = min(0x110000, value * radix + int(body[end], radix))
                    end += 1
                if end > start:
                    if end < len(body) and body[end] == ";":
                        end += 1
                    decoded = html.unescape(f"&#{value};")
                    result.append(decoded.translate(_PRESENTATION_MARKERS))
                    index = end
                    continue
            reference = _CHARACTER_REFERENCE_RE.match(body, index)
            if reference:
                decoded = html.unescape(reference[0])
                # Append decoded data without rescanning it as source.
                # Callers must preserve that one-pass boundary.
                result.append(decoded.translate(_PRESENTATION_MARKERS))
                index = reference.end()
                continue
        result.append(char.translate(_PRESENTATION_MARKERS))
        index += 1
    return "".join(result)


def _tag_refusal_text(body: str) -> str:
    return _presentation_refusal_text(body, tags=True)


# Presentation syntax is open-ended: six review rounds each closed one
# enumerated set (whitespace, fences, wrappers, invisibles, line markers,
# inline emphasis) and the next round found another. Rendering answers the
# question the enumerations approximate — what a reader actually sees — so
# anything that renders back to the payload is caught without naming it.
# Refusal only; authority still requires a raw-byte fullmatch.
_RENDERER = MarkdownIt("commonmark")
_RENDER_TEXT_TOKENS = frozenset({"text", "code_inline", "fence", "code_block", "html_block"})


def _collapse_render_sentinels(text: str) -> str:
    # A sentinel touching real whitespace is redundant: the separator already
    # marks that boundary, and leaving it there breaks patterns that require a
    # literal space. Outer sentinels come from the enclosing block rather than
    # from hidden markup. Sentinels inside a token are kept, so a construct
    # that vanished mid-token is still bridgeable by the noisy scan.
    # Visit each sentinel run once. Searching for optional sentinels followed
    # by whitespace retries every suffix of a run without whitespace.
    def collapse(match: re.Match[str]) -> str:
        start, end = match.span()
        if (
            start == 0
            or end == len(text)
            or text[start - 1] in " \n"
            or text[end] in " \n"
        ):
            return ""
        return match[0]

    return re.sub(r"\x00+", collapse, text)


def _render_tokens(tokens) -> str:
    pieces: list[str] = []

    def walk(items) -> None:
        for token in items:
            if token.type == "inline":
                walk(token.children or [])
            elif token.type == "image":
                # A broken image shows its alt text, so the alt is visible
                # text for this purpose, not a removed construct.
                pieces.append("\x00")
                walk(token.children or [])
                pieces.append("\x00")
            elif token.type in _RENDER_TEXT_TOKENS:
                pieces.append(token.content)
            elif token.type in {"softbreak", "hardbreak"}:
                pieces.append("\n")
            else:
                pieces.append("\x00")

    walk(tokens)
    return _collapse_render_sentinels("".join(pieces))


def _rendered_refusal_text(value: str) -> str:
    """Visible text of a bound FIELD, parsed inline.

    A field is a token inside a line, never a document: parsing it as one
    would delete a value that is only block-significant in isolation, such
    as a branch named ``#`` or ``>``. Never used to grant authority.
    """
    try:
        return _render_tokens(_RENDERER.parseInline(value, {}))
    except (ValueError, RecursionError):
        return value


def _rendered_literal_text(value: str) -> str:
    """A bound FIELD read verbatim out of an ALREADY rendered source.

    A code span carries its contents through rendering unchanged, so the
    visible text can hold the exact bound value — ``_main_``, or a branch
    whose name contains literal backticks — while ``parseInline`` of the same
    field deletes those characters as emphasis or as span delimiters. The
    literal spelling is therefore a second *reading* of the same field, not a
    second source and not a replacement for the rendered reading.

    It is never a source projection of its own: yielding the rendered stream
    paired with a literal field reading would force every bound field of a
    tuple to be read literally at once, which both misses mixed tuples and
    makes a canonical declaration look hidden. See ``_field_readings``.
    Never used to grant authority.
    """
    return value


def _rendered_body_text(body: str, references: dict | None = None) -> str:
    """Visible text of a BODY as CommonMark, with erased markup marked.

    ``references`` carries the whole document's resolved link references so a
    single physical line can still resolve one. Never grants authority.
    """
    try:
        return _render_tokens(_RENDERER.parse(body, dict(references or {})))
    except (ValueError, RecursionError):
        return body


def _rendered_inline_text(line: str, references: dict | None = None) -> str:
    """Visible text of one physical line the DOCUMENT renders as inline content.

    A paragraph continuation or list-content line is not a block of its own:
    parsing it alone turns an indented line into a code block, which keeps its
    link syntax as literal brackets. Rendering exactly that line inline, in the
    document's own reference environment, restores what a reader sees without
    joining any physical lines. Never grants authority.
    """
    try:
        return _render_tokens(_RENDERER.parseInline(line, dict(references or {})))
    except (ValueError, RecursionError):
        return line


# The projections paired with a rendered source, and the full set of
# projections whose source stream was already transformed. Membership decides
# whether a tail may be lexed again, so every rendered projection belongs here.
_RENDERED_FIELD_PROJECTIONS = (_rendered_refusal_text,)
_PROJECTED_FIELD_PROJECTIONS = (
    _presentation_refusal_text,
    _tag_refusal_text,
    *_RENDERED_FIELD_PROJECTIONS,
)

# A source projection fixes how the SOURCE was transformed; it does not fix a
# single spelling for every bound field read out of it. Against rendered text
# a field may appear rendered (emphasis erased) or verbatim (carried through a
# code span), and two fields of one tuple can need different ones — a bare
# ``_repo_`` work object beside a code-spanned ``_main_`` branch. Readings are
# therefore resolved PER FIELD from a fixed table, and a tuple matches only
# when every field matches one of its OWN readings: no field's reading is ever
# accepted in another field's position, the source is never re-lexed, and the
# number of readings per field is bounded by this table rather than by input.
_EMPHASIS_DELIMITERS = re.compile(r"[_*]")


def _rendered_paired_text(value: str) -> str:
    """A bound FIELD whose emphasis delimiters the DOCUMENT paired away.

    ``parseInline`` of one field leaves an unpaired ``_`` or ``*`` in place,
    because in isolation it pairs with nothing. The whole document may pair it
    with a delimiter in another field — a valid work object
    ``TobiasEdman/_repo#1`` beside a Git-valid branch ``main_`` — and the
    renderer then deletes both, so the rendered source holds neither. Reading
    the field with those delimiters removed is a third reading of the same
    field, for the source that was rendered as a document.

    This only ever adds a way for a veto to be recognised. An extra reading can
    make a scan match; it cannot stop one matching, so it cannot hide a BLOCK
    or a REVOKE. The cost is in the fail-closed direction: a payload that
    matches only after delimiters are removed refuses as ambiguous evidence
    rather than passing silently. Never used to grant authority.
    """
    return _EMPHASIS_DELIMITERS.sub("", value)


_FIELD_READINGS = {
    _rendered_refusal_text: (
        _rendered_refusal_text,
        _rendered_literal_text,
        _rendered_paired_text,
    )
}


def _field_readings(prepare, value: str) -> tuple[str, ...]:
    """Every valid spelling of ONE bound field under this source projection."""
    readings: list[str] = []
    for read in _FIELD_READINGS.get(prepare, (prepare,)):
        text = read(value)
        if text not in readings:
            readings.append(text)
    return tuple(readings)


def _reads_as(candidate: tuple[str, ...], readings: tuple[tuple[str, ...], ...]) -> bool:
    """Whether a scanned tuple matches a canonical one field by own-field reading."""
    return len(candidate) == len(readings) and all(
        value in allowed for value, allowed in zip(candidate, readings)
    )


def _unaccounted_occurrences(
    scanned: list[tuple[str, ...]], canonical: list[tuple[tuple[str, ...], ...]]
) -> bool:
    """Whether a scan found more declarations than the canonical lines explain.

    Each canonical line accounts for at most one scanned occurrence, so a
    second hidden copy of an already declared gate still refuses — the same
    multiplicity the previous ``Counter`` difference enforced. Pairing is
    resolved by augmenting paths rather than by scan order, so two canonical
    lines with overlapping field readings cannot be consumed in the wrong
    order and turn a fully accounted history into a refusal. Both sides are
    lines of a single control-line carrier, so this stays small and bounded.
    """
    taken: dict[int, int] = {}

    def pair(index: int, tried: set[int]) -> bool:
        for other, readings in enumerate(canonical):
            if other in tried or not _reads_as(scanned[index], readings):
                continue
            tried.add(other)
            if other not in taken or pair(taken[other], tried):
                taken[other] = index
                return True
        return False

    return any(not pair(index, set()) for index in range(len(scanned)))


# A physical-line scan cannot see a reference definition that sits on a later
# line, nor that the line is a paragraph continuation rather than a block of
# its own; either loss renders a decision as literal brackets and escapes.
# Reconstructing definitions with a regex loses multiline destinations, and
# re-parsing one line loses its block context, so both come from the parser
# itself. Reusing them for one line restores resolution without joining
# content lines -- joining them could attach a following object= line and
# silently narrow an unscoped scope.
#: Block tokens whose content the renderer carries through verbatim. A line
#: inside one of these is literal text to every reader, so rendering it as a
#: document of its own invents markup the document does not have.
_LITERAL_BLOCK_TOKENS = frozenset({"code_block", "fence", "html_block"})


def _document_context(
    body: str,
) -> tuple[dict, frozenset[int], frozenset[int], tuple[str, ...]]:
    """References, inline-content lines, literal lines, and rendered visible lines.

    The fourth member is the document's own resolution of each inline block,
    rendered separately and then split into the lines a reader sees. Both
    halves are load-bearing. Rendering the whole document and splitting the
    result on newlines does NOT separate blocks: the projection marks a
    paragraph boundary with sentinels, not a newline, so two paragraphs arrive
    as one line and an unrelated following ``object=`` attaches as a foreign
    scope to an earlier unscoped revocation. Per-block rendering makes that
    boundary structural. Within a block the renderer joins physical lines, and
    it must, or a multiline link never resolves -- but a soft or hard break it
    carries through is still a line to the reader, and an ``object=`` on the
    next one is a different statement. Splitting the rendering on those breaks
    HERE, before any lossy view, is what makes that boundary structural too:
    excluding the newline from the scope gap only protected it while a newline
    still existed, and the normalized view folds breaks to spaces while the
    noisy view folds them to sentinels, both of which the gap must permit.

    The third member is what a per-line scan cannot infer on its own: a line
    inside a fence or an indented code block is displayed verbatim, so the
    rendered projections must not be applied to it. Without that, a fenced
    example of the revocation syntax renders as a real link when parsed alone
    and revokes the grant it was documenting.
    """
    env: dict = {}
    try:
        tokens = _RENDERER.parse(body.replace("\r\n", "\n").replace("\r", "\n"), env)
    except (ValueError, RecursionError):
        return {}, frozenset(), frozenset(), ()
    references = env.get("references")
    context = {"references": dict(references)} if isinstance(references, dict) else {}
    inline_lines: set[int] = set()
    literal_lines: set[int] = set()
    rendered_lines: list[str] = []
    # Open blocks carry the source span an inline token inherits when it has
    # none of its own. Code, fences and HTML blocks hold no inline token, so
    # their lines are never treated as inline content.
    open_spans: list[list[int] | None] = []
    for token in tokens:
        if token.nesting == 1:
            open_spans.append(token.map or (open_spans[-1] if open_spans else None))
        elif token.nesting == -1:
            if open_spans:
                open_spans.pop()
        elif token.type == "inline":
            span = token.map or (open_spans[-1] if open_spans else None)
            if span:
                inline_lines.update(range(span[0], span[1]))
            try:
                rendered = _render_tokens([token])
            except (ValueError, RecursionError):
                continue
            # `_render_tokens` emits exactly one "\n" per soft or hard break,
            # so this split is the renderer's own line structure, not a regex
            # over source text. An empty line carries nothing to scan.
            rendered_lines.extend(line for line in rendered.split("\n") if line)
        elif token.type in _LITERAL_BLOCK_TOKENS:
            span = token.map or (open_spans[-1] if open_spans else None)
            if span:
                literal_lines.update(range(span[0], span[1]))
    return context, frozenset(inline_lines), frozenset(literal_lines), tuple(rendered_lines)


def _refusal_sources(
    body: str,
    *,
    references: dict | None = None,
    inline_context: bool = False,
    literal_context: bool = False,
):
    """Raw source plus bounded layout and lexical presentation projections.

    ``literal_context`` means the text is already what a reader sees: either a
    line the document displays verbatim inside a fence or code block, or a line
    of the document's own rendering. Rendering it again is a second reading of
    something already read, and it invents markup: ``[REVOKE](...)`` inside a
    fence becomes a live link the moment that line is parsed as a document of
    its own. The raw and layout projections still apply, so nothing a reader
    can see is dropped -- only the re-rendering is.
    """
    yield body, str
    physical = body.replace("\r\n", "\n").replace("\r", "\n")
    yield _pipe_refusal_text(_LINE_MARKER_RE.sub("", physical)), _pipe_refusal_text
    layout = _NESTED_LINE_MARKERS_RE.sub("\x00", physical)
    # Both are necessary: a tag can enclose a payload in its attributes, or
    # interrupt tokens in surrounding text. No recursive renderer is used.
    for normalize in (_presentation_refusal_text, _tag_refusal_text):
        yield normalize(layout), normalize
    if literal_context:
        return
    rendered = [_rendered_body_text(physical, references)]
    if inline_context:
        # The caller established from the whole document that this physical
        # line is inline content, so reading it as a block of its own is the
        # wrong reading rather than an additional one.
        rendered.append(_rendered_inline_text(physical, references))
    for text in rendered:
        yield text, _rendered_refusal_text


def _refusal_views(body: str, pattern: re.Pattern):
    """Yield negative-only scans and the matching field readings.

    Raw and Cf scans remain independent so lossy views cannot erase vetoes.
    The bounded noisy scanners cover ASCII deletion, including empty fields;
    duplicating that work as more whole-text views provides no extra guard.
    """
    for source, prepare_field in _refusal_sources(body):
        yield from _source_refusal_views(source, prepare_field, pattern)


def _source_refusal_views(source: str, prepare_field, pattern: re.Pattern):
    """Each view yields the readings of one bound field, not one spelling."""
    for normalize, probe in (
        (str, pattern),
        (_refusal_text, pattern),
    ):

        def read_field(value, norm=normalize, prepare=prepare_field):
            readings = (norm(reading) for reading in _field_readings(prepare, value))
            return tuple(dict.fromkeys(readings))

        yield normalize(source), read_field, probe


# A marker can represent either inserted noise or a token separator. Keeping
# both interpretations closes mixed NBSP-in-word/NBSP-as-separator cases that
# no fixed combination of deletion and whitespace folding can represent.
_NOISY_SEPARATOR = r"[ \x00]+"


def _noisy_refusal_text(body: str) -> str:
    # Two markers retain two boundaries around an erased positional field.
    # Capping runs also bounds ambiguity; real ASCII spaces are never noise.
    marked = re.sub(r"[^\x20-\x7e]+", "\x00", body)
    # Bound ambiguous separator partitions, including alternating space/noise
    # runs. An actual ASCII space always remains mandatory, never deletable.
    return re.sub(
        r"[ \x00]+",
        lambda match: (" " if " " in match[0] else "") + ("\x00\x00" if "\x00" in match[0] else ""),
        marked,
    )


def _noisy_literal(value: str, *, optional_delimiters: bool = False) -> str:
    """The noisy spelling of one literal; optionally with its own delimiters absent.

    The renderer pairs emphasis delimiters ACROSS fields, so which of a
    field's ``_`` and ``*`` survive is decided by the whole line: a work
    object ``_repo_name`` beside a branch ``main_`` renders as ``repo_name``,
    the outer pair consumed and the inner delimiter kept. No fixed table of
    spellings converges on that (``_rendered_paired_text`` offers only the
    fully stripped one), so with ``optional_delimiters`` the reading is a
    predicate instead: every non-delimiter character must match in order, and
    the only characters that may be missing are delimiters the value itself
    carries, matched in place. Nothing is added, moved or deleted otherwise.

    This is the ONLY place partial pairing is read, and it is sufficient: a
    delimiter the renderer consumed mid-token leaves a sentinel in the exact
    view (``TobiasEdman/\\x00repo_name#1``), so the exact scans can never match
    such a field and the noisy scan -- which bridges sentinels -- is the one
    that sees it. Widening the exact readings as well was tried and was
    unreachable for every bound field.

    Possessive gaps cannot consume the next printable ASCII literal, and the
    optional atoms are possessive too (``?+``). With ordinary ``?`` a NEAR
    miss -- the whole field matches and the next token fails, as a later
    BLOCK on a foreign head does -- made the engine retry every way of
    distributing n text delimiters over n optional atoms before giving up:
    20s at n=24, unbounded beyond. Possessive is safe because a delimiter
    never appears in this pattern as a required atom, so a greedy take can
    never starve a later atom that needed the same character; the accepted
    language is unchanged (pinned exhaustively in the tests). An optional atom
    is the same literal, not an extra alternative, so the alternative count
    per field is unchanged and the cost is linear in the value on both the
    match and the miss. Refusal only: it can make a scan match and cannot
    stop one.
    """
    return r"\x00{0,2}+".join(
        "(?:" + re.escape(char) + ")?+" if optional_delimiters and char in "_*" else re.escape(char)
        for char in _ascii_refusal_text(value)
    )


def _noisy_field(readings: tuple[str, ...], prefix: str = "", *, paired: bool = False) -> str:
    """One bound field of a noisy scan, as every reading it may be spelled as.

    A noisy view must match the same per-field reading table the exact scans
    use (``_FIELD_READINGS``); forcing one spelling on the whole tuple lost a
    mixed veto — a code-spanned work object beside a bare branch, or a
    code-spanned branch beside a noisy decision — because no single projection
    reads both. Alternatives here are NOT input-driven combinatorics: the
    table fixes at most two readings per field (rendered and literal), so one
    field contributes at most 2 alternatives, a BLOCK tuple's 4 bound fields
    at most 8, inside 6 fixed grammar positions of a single pattern, scanned
    over the bounded sources of ``_refusal_sources``. The cap is therefore
    2 x (bound fields of the fixed grammar), independent of body length.

    Emitting ONE regex per view (rather than one scan per field combination)
    also keeps each scanned occurrence counted once where two readings of a
    field overlap: ``finditer`` matches are non-overlapping, and the longest
    alternative is tried first so a shorter reading cannot end early and let
    the same source occurrence match a second time.
    """
    spellings = tuple(
        dict.fromkeys(
            sorted((prefix + reading for reading in readings), key=len, reverse=True)
        )
    )
    # ``paired`` admits paired-away delimiters (see ``_noisy_literal``). The
    # prefix is a grammar literal and never carries a delimiter, so making the
    # delimiters of the whole spelling optional widens the field alone. The
    # hidden-BLOCK and REVOKE scans ask for it on RENDERED sources, where a
    # wider reading can only add a refusal; the gate declaration accounting
    # must not, because a wider CANONICAL reading there would let a scanned
    # occurrence be accounted for that today refuses -- the fail-open way.
    return (
        "(?:"
        + "|".join(_noisy_literal(value, optional_delimiters=paired) for value in spellings)
        + ")"
    )


def _noisy_block_present(body: str, expected: tuple[str, ...]) -> bool:
    return any(
        _noisy_block_in_view(
            source,
            tuple(_field_readings(prepare, value) for value in expected),
            paired=prepare in _RENDERED_FIELD_PROJECTIONS,
        )
        for source, prepare in _refusal_sources(body)
    )


def _noisy_block_in_view(
    body: str, expected: tuple[tuple[str, ...], ...], *, paired: bool = False
) -> bool:
    _, work_object, head, branch, base = expected
    parts = [
        _noisy_literal("VERDICT"),
        _noisy_literal("BLOCK"),
        # A case-only alias is still an ambiguous work object, as in the raw scan.
        "(?i:" + _noisy_field(work_object, paired=paired) + ")",
        _noisy_field(head, "head=", paired=paired),
        _noisy_field(branch, "baseRefName=", paired=paired),
        _noisy_field(base, "base=", paired=paired),
    ]
    prefix = _NOISY_SEPARATOR.join(parts)
    # The negative verb and exact current work tuple already make an
    # ambiguous veto. Do not scan unconstrained role tails repeatedly.
    pattern = prefix + r"(?![0-9a-f])"
    # Preserve compatibility-object detection without turning NBSP inside a
    # keyword into an undeletable ASCII space before the noise scan.
    compatible_chars = []
    for char in body:
        normalized = char if char.isspace() else unicodedata.normalize("NFKC", char)
        if not normalized.isascii() and normalized.casefold().isascii():
            normalized = normalized.casefold()
        compatible_chars.append(normalized)
    compatible = "".join(compatible_chars)
    return any(
        re.search(pattern, _noisy_refusal_text(view)) is not None for view in (body, compatible)
    )


def _noisy_gate_candidates(
    body: str, work_object: str, prepare=str
) -> list[tuple[str, str, str, str]]:
    """Candidates whose bound work object may be spelled as ANY of its readings.

    The same field-reading boundary as ``_noisy_block_in_view``: a canonical
    ``GATE`` line whose object survives a code span reads literally in the
    rendered view, so a single prepared spelling silently lost the candidate.
    """
    view = _noisy_refusal_text(body)
    readings = _field_readings(prepare, work_object)
    spaces = [index for index, char in enumerate(view) if char == " "]
    candidates = []
    for event in ("declared", "cleared"):
        prefix = _noisy_literal("GATE") + _NOISY_SEPARATOR + _noisy_literal(event)
        # Prefilter starts once, not once for every possible object suffix.
        ends = [
            match.end()
            for match in re.finditer(prefix, view)
            if match.end() < len(view) and view[match.end()] in " \x00"
        ]
        for runtime in KNOWN_RUNTIMES:
            suffix = (
                _NOISY_SEPARATOR.join(
                    (
                        _noisy_field(readings),
                        _noisy_literal("by"),
                        _noisy_literal(runtime),
                    )
                )
                + r"(?![\w-])"
            )
            count = 0
            for match in re.finditer(suffix, view):
                stop = match.start()
                if stop == 0 or view[stop - 1] not in " \x00":
                    continue
                right = stop
                while right and view[right - 1] in " \x00":
                    right -= 1
                index = bisect_right(ends, stop - 1) - 1
                while index >= 0:
                    start = ends[index]
                    left = start
                    while left < stop and view[left] in " \x00":
                        left += 1
                    # An ASCII space inside the free ID blocks this start
                    # and every earlier start; marker-only gaps stay ambiguous.
                    if left < right and bisect_left(spaces, left) != bisect_left(spaces, right):
                        break
                    gate_id = _ascii_refusal_text(view[left:right]) if left < right else ""
                    candidates.append((event, gate_id, readings[0], runtime))
                    count += 1
                    # One raw control line can cover at most one occurrence.
                    if count == 2:
                        break
                    index -= 1
                if count == 2:
                    break
    return candidates


def _refuse_noisy_revocation(
    physical: str,
    record: dict,
    *,
    references: dict | None = None,
    inline_context: bool = False,
    literal_context: bool = False,
) -> None:
    for source, prepare in _refusal_sources(
        physical,
        references=references,
        inline_context=inline_context,
        literal_context=literal_context,
    ):
        # Bound fields travel as their READINGS, not one spelling: the same
        # loss that hid a BLOCK would hide a code-spanned REVOKE subject or
        # scope from this view. The set stays fixed by ``_FIELD_READINGS``.
        subject = _field_readings(prepare, record["subject"])
        if prepare is _pipe_refusal_text:
            subject = tuple(dict.fromkeys(value.strip(" ") for value in subject))
        prepared = dict(record, subject=subject)
        # A rendered source admits paired-away delimiters in every bound
        # field. Unreachable for scopes today -- a delimiter inside a scope
        # refuses as unreadable in the presentation view first -- but the two
        # consumers must read a field the same way so they cannot drift.
        paired = prepare in _RENDERED_FIELD_PROJECTIONS
        if record.get("work_object") is not None:
            prepared["work_object"] = _field_readings(prepare, record["work_object"])
        _refuse_noisy_revocation_in_view(
            source,
            prepared,
            projected=prepare in _PROJECTED_FIELD_PROJECTIONS,
            paired=paired,
        )


def _refuse_noisy_revocation_in_view(
    physical: str, record: dict, *, projected: bool = False, paired: bool = False
) -> None:
    # An entirely erased subject leaves a single collapsed separator. The
    # raw view still retains it; this lossy view must not silently lose it.
    # Each reading of the subject contributes one bounded alternative, and an
    # ASCII-empty reading contributes the no-subject form of the same line, so
    # empty-field semantics survive per reading rather than per field.
    middles: list[str] = []
    for reading in record["subject"]:
        middle = (
            _noisy_literal(reading, optional_delimiters=paired) + _NOISY_SEPARATOR
            if _ascii_refusal_text(reading)
            else ""
        )
        if middle not in middles:
            middles.append(middle)
    middles.sort(key=len, reverse=True)
    pattern = (
        _noisy_literal("REVOKE")
        + _NOISY_SEPARATOR
        + "(?:"
        + "|".join(middles)
        + ")"
        + _NOISY_SEPARATOR.join((_noisy_literal("to"), _noisy_literal(record["granted_to"])))
    )
    view = _noisy_refusal_text(physical)
    for match in re.finditer(pattern + r"(?![\w-])", view):
        tail = _adjacent_revocation_scope(view, match.end(), project=not projected)
        scope = None
        scope_start = re.match(
            _NOISY_SEPARATOR + _noisy_literal("object") + r"[ \x00]*=" + r"[ \x00]*", tail
        )
        if scope_start:
            scoped_tail = tail[scope_start.end() :]
            target_scope = record.get("work_object") or ()
            if target_scope:
                # A marker can terminate the scope as well as disappear.
                # Check the live scope before deleting noise ("#47 NBSP 0"
                # must not turn into an unrelated "#470" and revive a grant).
                # An empty reading would match nothing at all, so it never
                # becomes a scope target.
                targets = tuple(
                    value for value in target_scope if _ascii_refusal_text(value)
                ) or tuple(target_scope)
                target = (
                    r"[ \x00`\"']*"
                    + _noisy_field(targets, paired=paired)
                    + r"(?=$|[ \x00`\"'>)}\]]|-->)"
                )
                _require(
                    re.match(target, scoped_tail) is None,
                    "grant revoked by a later authenticated REVOKE on the same issue",
                )
            scoped = _REVOKE_SCOPE_RE.match(_ascii_refusal_text(scoped_tail).lstrip())
            _require(scoped is not None, "unreadable explicit REVOKE scope; refusing")
            scope = scoped[1]
        _require(
            scope is not None and scope not in (record.get("work_object") or ()),
            "grant revoked by a later authenticated REVOKE on the same issue",
        )


def _decision_lines(
    body: str, pattern: re.Pattern, label: str, *, refuse_malformed: bool = True
) -> list[tuple[str, ...]]:
    """A positive carrier is one canonical physical line, plus blank lines.

    Explanations belong in a separate comment. Parsing source text as a
    Markdown document cannot establish whether a line is hidden in a title,
    code span or HTML. No lossy Unicode view ever creates positive authority.
    """
    _require(isinstance(body, str), f"unreadable {label.lower()} carrier body")
    normalized = body.replace("\r\n", "\n").replace("\r", "\n")
    lines = [line.rstrip(" \t") for line in normalized.split("\n") if line.strip(" \t")]
    announcement = (
        _VERDICT_ANNOUNCEMENT_RE if label == "VERDICT" else re.compile(r"^\s*" + label + r"\s+")
    )
    if refuse_malformed:
        for line in lines:
            if not line.startswith(("    ", "\t")) and announcement.match(_refusal_text(line)):
                _require(
                    pattern.fullmatch(line) is not None
                    or pattern.fullmatch(_refusal_text(line)) is not None,
                    f"trusted carrier announces a malformed {label}",
                )
    if len(lines) != 1:
        return []
    line = lines[0]
    matched = pattern.fullmatch(line)
    # Field-level source/role validation follows at each authenticated consumer.
    # Even a grammatically matching line may not contain HTML delimiter bytes.
    if matched and "<" in line:
        if refuse_malformed:
            raise ProtocolError(f"{label} requires a plain-text control line without '<'")
        return []
    return [matched.groups()] if matched else []


def _verdict_lines(body: str, *, refuse_malformed: bool = True) -> list[tuple[str, ...]]:
    _check_verdict_schema()
    return _decision_lines(body, VERDICT_LINE_RE, "VERDICT", refuse_malformed=refuse_malformed)


def _refuse_hidden_block(
    body: str, lines: list[tuple[str, ...]], expected: tuple[str, ...]
) -> None:
    """Refuse a possible veto lost by formatting, without granting authority.

    Unlike positive authority parsing, this scan searches for a complete
    payload anywhere, including quotes, code and Unicode prefixes. An exact
    current-tuple BLOCK in an example is ambiguous; use placeholder tuples.
    Prose without that payload is inert.
    """
    _check_verdict_schema()
    hidden = False
    for text, read_field, pattern in _refusal_views(body, _VERDICT_PAYLOAD_RE):
        # Each bound field is matched against ITS own readings. Forcing one
        # spelling on the whole tuple missed a mixed veto — an emphasised work
        # object beside a code-spanned branch — because no single projection
        # reads both. Readings stay per field, so an unrelated tuple is not
        # matched: every field must still be this field's own value.
        target = tuple(read_field(value) for value in expected)
        for line in pattern.findall(text):
            key = _verdict_key(line)
            if key[0] != "BLOCK" or not _reads_as(key[2:], target[2:]):
                continue
            _require(
                line[1] in target[1]
                or all(
                    unicodedata.normalize("NFKC", line[1]).casefold()
                    != unicodedata.normalize("NFKC", reading).casefold()
                    for reading in target[1]
                ),
                "BLOCK names a non-canonical equivalent work object; refusing ambiguous evidence",
            )
            hidden |= _reads_as(key, target)
    hidden |= _noisy_block_present(body, expected)
    _require(
        any(_verdict_key(line) == expected for line in lines) or not hidden,
        "trusted carrier contains a hidden BLOCK for this tuple — refusing ambiguous evidence",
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
# Prefix and scope are separate so an unreadable explicit scope cannot turn
# into an unscoped revocation. These probes only refuse; they grant nothing.
_REVOKE_PREFIX_RE = re.compile(r"REVOKE (\S+) to (" + "|".join(KNOWN_RUNTIMES) + r")(?![\w-])")
_REVOKE_SCOPE_RE = re.compile(
    r"^[`\"'\x00]*("
    + WORK_OBJECT_RE.pattern.removeprefix("^").removesuffix("$")
    + r")(?=$|[\s\x00`\"'>)}\]]|-->)"
)


# Scope adjacency is SAME VISIBLE LINE. Construct resolution may cross a line
# -- the renderer joins a block's physical lines, and it must, or a multiline
# link never resolves -- but an `object=` on a different line of that block is
# a different statement to every reader. A sentinel stays crossable because it
# marks an INLINE boundary, not a line one.
#
# Three earlier passes moved the boundary instead of separating the concerns:
# per-line scanning was blind to multiline constructs, splitting the whole
# document on newlines did not separate blocks because paragraph boundaries are
# sentinels, and per-block rendering reintroduced within-block narrowing. The
# boundary was never the problem; conflating the two concerns was.
#
# This gap is the second line of defence, not the first. `_document_context`
# already delivers the rendering one visible line at a time, so no scanned
# string carries a line break into any view. Excluding the break here protects
# only the raw and layout views, where the break still exists; the normalized
# view folds it to a space and the noisy view to a sentinel, and neither can be
# excluded without breaking inline matching. A scan input with a break in it
# is therefore a bug upstream, and this pattern must never be the reason a
# boundary held.
_SCOPE_GAP = r"(?:[^\S\n\r]|\x00)"
_SCOPE_START_RE = re.compile(
    _SCOPE_GAP + r"+object" + _SCOPE_GAP + r"*=" + _SCOPE_GAP + r"*"
)


def _adjacent_revocation_scope(view: str, offset: int, *, project: bool) -> str:
    """Resolve only this occurrence's adjacent scope, never a later REVOKE.

    Raw matching scopes win. Delimiters around an explicit unrelated scope
    must not make a raw prefix look unscoped. Limit each tail probe to 4096
    view characters; a cut token has a non-boundary sentinel and refuses
    rather than accepting an incomplete scope. This also bounds repeated
    REVOKE starts without repeatedly projecting the entire remaining body.
    """
    probe = view[offset : offset + 4096] + ("!" if len(view) - offset > 4096 else "")
    explicit = None
    # Never lex an already projected tail again: an entity can have formed
    # a tag name, quote or delimiter. Original source may offer one-pass
    # alternatives; transformed streams are parsed exactly as received.
    candidates = (
        (probe, _presentation_refusal_text(probe), _tag_refusal_text(probe))
        if project
        else (probe,)
    )
    for candidate in candidates:
        start = _SCOPE_START_RE.match(candidate)
        if start:
            if _REVOKE_SCOPE_RE.match(candidate[start.end() :]):
                return candidate
            if explicit is None:
                explicit = candidate
    return explicit if explicit is not None else probe


def _refuse_revocation(body: str, record: dict) -> None:
    # Never join physical lines: doing so can attach a following object= line
    # to an existing unscoped REVOKE and silently narrow its scope. Document
    # context therefore travels WITH each line instead of merging lines.
    target_scope = record.get("work_object")
    references, inline_lines, literal_lines, rendered_lines = _document_context(body)
    normalized = body.replace("\r\n", "\n").replace("\r", "\n")
    # Physical lines carry the raw and layout readings. The document's own
    # rendering is scanned as well, because an inline construct may span
    # physical lines: `[REVOKE](\nhttps://example.test/)` is a link to every
    # reader and is invisible to any per-line parse. The rendering arrives one
    # VISIBLE line at a time: multiline constructs are already resolved, and
    # neither a block boundary nor a line break inside a block survives into a
    # scanned string, so an independent following `object=` line cannot narrow
    # an earlier unscoped REVOKE in any view, lossy or not.
    physical_lines = normalized.split("\n")
    # A document-rendered line that some physical line already renders to has
    # been scanned already, and re-scanning it doubles the most expensive scan
    # for no new reading: a 43KB single line costs seconds, which is what the
    # presentation-bounding test measures. Only the lines the document resolves
    # DIFFERENTLY are new, and those are exactly the multiline constructs this
    # scan exists for. Rendering is cheap; scanning is not.
    #
    # The set records only renderings a scan ACTUALLY performs. A line the
    # document reads literally never reaches the rendered projections, so its
    # hypothetical standalone rendering is not processed evidence and must not
    # suppress anything: a fenced `[REVOKE](...)` example otherwise silenced an
    # identical real multiline revocation elsewhere in the same document.
    already_scanned: set[str] = set()
    for number, line in enumerate(physical_lines):
        if number in literal_lines:
            continue
        already_scanned.add(_rendered_body_text(line, references))
        if number in inline_lines:
            already_scanned.add(_rendered_inline_text(line, references))
    scans = [(number, line, False) for number, line in enumerate(physical_lines)]
    scans += [(None, line, True) for line in rendered_lines if line not in already_scanned]
    for number, physical, pre_rendered in scans:
        inline_context = number is not None and number in inline_lines
        literal_context = pre_rendered or (number is not None and number in literal_lines)
        for source, prepare in _refusal_sources(
            physical,
            references=references,
            inline_context=inline_context,
            literal_context=literal_context,
        ):
            projected = prepare in _PROJECTED_FIELD_PROJECTIONS
            for view, read_field, pattern in _source_refusal_views(
                source, prepare, _REVOKE_PREFIX_RE
            ):
                for match in pattern.finditer(view):
                    if not _reads_as(
                        match.groups(),
                        (read_field(record["subject"]), read_field(record["granted_to"])),
                    ):
                        continue
                    tail = _adjacent_revocation_scope(view, match.end(), project=not projected)
                    scope = None
                    scope_start = _SCOPE_START_RE.match(tail)
                    if scope_start:
                        scoped = _REVOKE_SCOPE_RE.match(tail[scope_start.end() :])
                        _require(scoped is not None, "unreadable explicit REVOKE scope; refusing")
                        scope = scoped[1]
                    _require(
                        scope is not None
                        and (target_scope is None or scope not in read_field(target_scope)),
                        "grant revoked by a later authenticated REVOKE on the same issue",
                    )
        _refuse_noisy_revocation(
            physical,
            record,
            references=references,
            inline_context=inline_context,
            literal_context=literal_context,
        )


# Round 9: gate transitions are authenticated like acks — a ledger row
# claiming "from_runtime" proves nothing on its own.
GATE_LINE_RE = re.compile(r"^GATE (declared|cleared) (\S+) (\S+) by (\S+)$", re.MULTILINE)
_GATE_PAYLOAD_RE = re.compile(
    r"(?=GATE (declared|cleared) (\S+) (\S+) by (" + "|".join(KNOWN_RUNTIMES) + r")(?![\w-]))"
)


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
    identity. ``TobiasEdman/multi-agentic-coordination-evil`` must never
    satisfy a claim of ``TobiasEdman/multi-agentic-coordination`` — substring
    matching is banned."""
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
    # A grant scoped to a work object is judged by that repository's roster
    # (its evidence must live on that object, checked below). An unscoped
    # grant could live in any repository, whose roster its author may
    # control, so it keeps the fixed owner, as before the roster.
    if record.get("work_object") is not None:
        principals = principals_for(_split_work_object(record["work_object"])[0])
    else:
        principals = Logins(TRUSTED_PRINCIPALS)
    _require(
        comment.get("user", {}).get("login") in principals,
        f"principal evidence authored by {comment.get('user', {}).get('login')!r}, "
        f"not a trusted principal",
    )
    # Round-6 finding 3: server time binds the grant to its moment — a
    # record cannot re-date an old comment, and an edited comment is dead.
    _require(
        parse_ts(comment.get("created_at")) == parse_ts(record["granted_at"]),
        "granted_at does not match the evidence comment's server-side created_at",
    )
    _require(
        parse_ts(comment.get("updated_at")) == parse_ts(comment.get("created_at")),
        "principal evidence has been edited — dead",
    )
    lines = _decision_lines(comment.get("body", ""), GRANT_LINE_RE, "GRANT")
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
    carrier_id = int(match.group(2))
    for later in thread:
        if later.get("user", {}).get("login") not in principals:
            continue
        later_id = later.get("id")
        _require(type(later_id) is int and later_id > 0, "unreadable principal history comment id")
        if later_id <= carrier_id:
            continue
        # Any edited trusted later carrier could have contained a REVOKE.
        # Checking only bodies which still contain one resurrects authority.
        _require(
            parse_ts(later.get("updated_at")) == parse_ts(later.get("created_at")),
            "principal history contains an edited trusted carrier; grant state is unprovable",
        )
        body = later.get("body")
        _require(isinstance(body, str), "unreadable principal history body")
        _refuse_revocation(body, record)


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


def _is_path_list(value: object) -> bool:
    return isinstance(value, list) and all(isinstance(p, str) and bool(p) for p in value)


def _carry_forward_allows(verdict: dict, jit: dict) -> bool:
    """Whether a base move is covered by the snapshot's carry-forward reading.

    Every field is read fail-closed: a missing, unreadable or mistyped
    reading is a refusal, never a default. The reading is only consulted
    once head and base branch have matched exactly, so this never excuses
    anything but the base SHA.
    """
    reading = jit.get("base_carry_forward")
    if not isinstance(reading, dict):
        return False
    live = jit.get("base_sha")
    if not (
        isinstance(live, str)
        and live != verdict["base_sha"]
        and reading.get("from") == verdict["base_sha"]
        and reading.get("to") == live
    ):
        return False
    # Ancestry: the live tip must be strictly ahead of the reviewed base. A
    # diverged or rewritten base is a different history, not a move.
    if reading.get("status") != "ahead":
        return False
    # The span must be fully listed and end at the live tip, because every
    # base in it was scanned for a later BLOCK; an unknown middle is a base an
    # objection could have been posted against unseen.
    bases = reading.get("bases")
    if not (
        isinstance(bases, list) and bases
        and all(isinstance(b, str) and COMMIT_SHA_RE.fullmatch(b) for b in bases)
        and bases[-1] == live
    ):
        return False
    moved, touched = reading.get("base_paths_changed"), reading.get("pr_paths")
    if not (_is_path_list(moved) and _is_path_list(touched) and touched):
        return False
    if set(moved) & set(touched):
        return False
    # The merge ref CI tested must be the merge of exactly this live base and
    # this reviewed head, verified by its parents in that order.
    merge_sha = reading.get("merge_ref_sha")
    if not (isinstance(merge_sha, str) and COMMIT_SHA_RE.fullmatch(merge_sha)):
        return False
    if reading.get("merge_ref_parents") != [live, verdict["head_sha"]]:
        return False
    runs = reading.get("merge_ref_check_runs")
    if not isinstance(runs, list) or not runs:
        return False
    # Every observation on the merge ref, by name: (completed+success?, producer).
    observed: dict[str, list[tuple[bool, object]]] = {}
    for run in runs:
        if not isinstance(run, dict):
            return False
        name = run.get("name")
        if not (isinstance(name, str) and name):
            return False
        green = run.get("status") == "completed" and run.get("conclusion") == "success"
        observed.setdefault(name, []).append((green, run.get("app_id")))
    # Scored against the same declared contract as ci-terminal-green, with the
    # same producer rules: every observation of a required context must be
    # green; a bound requirement needs every observation attributable to the
    # required app, and an unknown, extra or mistyped producer refuses; an
    # unreadable contract refuses; a contract that declares nothing requires
    # every observed run to be green.
    required = jit.get("required_contexts")
    if not isinstance(required, list):
        return False
    if not required:
        return all(green for runs_seen in observed.values() for green, _ in runs_seen)
    for requirement in required:
        if not isinstance(requirement, dict):
            return False
        seen = observed.get(requirement.get("context"))
        if not seen or any(not green for green, _ in seen):
            return False
        app_id = requirement.get("app_id")
        if app_id is None:
            continue
        if any(not _is_app_id(produced) or produced != app_id for _, produced in seen):
            return False
    return True


def evaluate_gate_readings(
    verdict: dict, jit: dict, now: datetime, *, human_approval: bool = False,
) -> tuple[bool, list[str]]:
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

    # Head and base branch are exact. The base SHA is exact too, unless the
    # snapshot carries a complete carry-forward reading (Phase 2c): the
    # verdict's base is an ancestor of the live tip, the base gained no path
    # this pull request touches, and the required checks are green on the
    # merge-ref commit whose parents are exactly [live base, reviewed head].
    # Path non-overlap alone would be fail-open for semantic drift
    # (docs/merge-queue.md), so the merge-ref condition is not optional.
    if not (
        jit.get("head_sha") == verdict["head_sha"]
        and jit.get("base_ref_name") == verdict["base_ref_name"]
        and (
            jit.get("base_sha") == verdict["base_sha"]
            or (not human_approval and _carry_forward_allows(verdict, jit))
        )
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
    # ci-terminal-green scores the repository's OWN declared CI contract when
    # there is one: the contexts branch protection marks required, each bound
    # to the producer the contract names. Checks the repository deliberately
    # does not require — an advisory reviewer lane, a cost-gated matrix that
    # reports "skipping" by design — are recorded in the snapshot but do not
    # gate, because treating every present check as mandatory makes the gate
    # stricter than the protection it is enforcing and blocks changes whose
    # whole purpose is not to run a job.
    #
    # Fail-closed properties kept: a required context missing from the
    # snapshot entirely is not a pass; a required context whose producer
    # cannot be shown to be the one the contract names is not a pass; and
    # where protection declares nothing, or could not be read, every present
    # check must still pass, so this is never weaker than the previous rule.
    checks = jit.get("checks")
    required = jit.get("required_contexts")
    producers = jit.get("check_producers")
    if not (isinstance(checks, list) and checks):
        failures.append("ci-terminal-green")
    elif required is None or not isinstance(required, list):
        # The contract could not be read whole. Refuse rather than guess: an
        # unreadable policy cannot establish that a required job even exists,
        # let alone that it passed.
        failures.append("ci-terminal-green")
    elif required:
        # Every OBSERVATION of a required context must pass. Collapsing the
        # readings to one bucket per name would let a re-run's success hide a
        # required failure or skip that shares its name.
        observations: dict[str, list] = {}
        for check in checks:
            if isinstance(check, dict):
                observations.setdefault(check.get("name"), []).append(check.get("bucket"))
        for requirement in required:
            # Requirements are {"context", "app_id"} records. A bare string
            # is the pre-producer shape and cannot carry the binding, so it
            # is refused rather than read as "any producer".
            if not isinstance(requirement, dict):
                failures.append("ci-terminal-green")
                break
            context = requirement.get("context")
            seen = observations.get(context)
            if not seen or any(bucket != "pass" for bucket in seen):
                failures.append("ci-terminal-green")
                break
            app_id = requirement.get("app_id")
            if app_id is None:
                # The contract names no producer: any app satisfies it.
                continue
            # Bound requirement. EVERY observation carrying that name must be
            # attributable to the required app; an unknown producer, an extra
            # producer, or an unreadable producer map all fail closed, because
            # a same-named check from another app is a different check.
            if not isinstance(producers, dict):
                failures.append("ci-terminal-green")
                break
            observed = producers.get(context)
            if not isinstance(observed, list) or not observed:
                failures.append("ci-terminal-green")
                break
            # Each observed producer must itself be a real app id. The map
            # is JSON in the snapshot, so a `true` reaching here would match
            # app 1 by Python's bool-is-int equality; an unknown (None) or a
            # mistyped producer is not an attribution and fails closed.
            if any(not _is_app_id(produced) or produced != app_id for produced in observed):
                failures.append("ci-terminal-green")
                break
    elif not all(c.get("bucket") == "pass" for c in checks):
        # Verifiably no required contexts: keep the previous rule whole.
        failures.append("ci-terminal-green")
    independent = (
        jit.get("merger_runtime") == verdict["reviewer_runtime"]
        and jit.get("merger_runtime") != verdict["author_runtime"]
    )
    if human_approval:
        # This pure switch grants no authority. The enforcement entrypoint
        # separately authenticates the principal's carrier and executing App.
        independent = (
            verdict["reviewer_runtime"] == "human"
            and verdict["author_runtime"] != "human"
            and jit.get("merger_runtime") == verdict["author_runtime"]
        )
    if not independent:
        failures.append("independence")
    failures.extend(_people_failures(jit, human_approval=human_approval))
    return (not failures, failures)


def _people_failures(jit: dict, *, human_approval: bool) -> list[str]:
    """The roster's part of the gate (plan section 3).

    ``people`` is absent only from snapshots shaped before the roster
    existed, which read as a base without one. When present it must be the
    reading ``gh_jit_snapshot`` makes. With one person nothing is added.
    P is the larger of the reviewed and the live roster. With two or more,
    a roster change between the reviewed and the live base refuses (whatever
    was reviewed was reviewed under another roster), an agent's PASS never
    lands, and the human route needs an approval from a roster person other
    than the bound directing person. A change between no roster and one
    person keeps the one-person rule.
    """
    if "people" not in jit:
        return []
    people = jit["people"]
    size = people.get("size") if isinstance(people, dict) else None
    if type(size) is not int or size < 0:
        return ["people"]
    rule = PeopleRule(people=size, vendors=0)
    if rule.single_person:
        return []
    failures: list[str] = []
    if people.get("unchanged") is not True:
        failures.append("roster-changed")
    elif people.get("objections") != []:
        failures.append("review-objection")
    tier = people.get("tier", 3)
    if type(tier) is not int or not 0 <= tier <= 3:
        return failures + ["people"]
    rule = PeopleRule(people=size, vendors=0, tier=tier)
    if not human_approval and not landing_needs_other_person(
        rule, docs_only=people.get("docs_only") is True,
    ):
        # T2, documentation only: the independent review (this cross-runtime
        # PASS, already held to the independence check) lands the change.
        return failures
    landing = people.get("landing")
    if not (
        human_approval
        and isinstance(landing, dict)
        and landing_approval_counts(
            rule,
            roster_logins=people.get("logins"),
            approver=landing.get("approver"),
            approver_type=landing.get("approver_type"),
            director=landing.get("director"),
        )
    ):
        failures.append("landing-approval")
    return failures


def _gh_json(args: list[str]):
    return json.loads(_run(["gh", *args]))


# Ruleset rule types that provably cannot constrain WHICH checks must pass.
# Each is about who may push, what a ref may be named, what a commit must look
# like, or which files may change — none of them adds a required job. The set
# is an allowlist on purpose: an unknown type is treated as an obligation this
# collector cannot evaluate, so a rule type introduced after this was written
# fails closed instead of silently shrinking the contract.
_CHECK_IRRELEVANT_RULE_TYPES = frozenset(
    {
        "creation",
        "update",
        "deletion",
        "non_fast_forward",
        "required_linear_history",
        "required_signatures",
        "pull_request",
        "branch_name_pattern",
        "tag_name_pattern",
        "commit_message_pattern",
        "commit_author_email_pattern",
        "committer_email_pattern",
        "file_path_restriction",
        "max_file_path_length",
        "file_extension_restriction",
        "max_file_size",
    }
)


def _is_app_id(value: object) -> bool:
    """Round-11 finding 2: ``bool`` is a subclass of ``int`` in Python, so a
    plain isinstance check admits ``app_id: true`` — and ``True == 1`` then
    matches a requirement to the app with id 1. App ids are integers only."""
    return isinstance(value, int) and not isinstance(value, bool)


def _required_contexts(repo: str, branch: str, *, reader: GateReader | None = None) -> list[dict] | None:
    """The complete set of check requirements ``branch`` declares, or ``None``.

    Each requirement is ``{"context": str, "app_id": int | None}``. ``app_id``
    is the producer the branch binds that context to; ``None`` means the
    contract names no producer, so any app satisfies it. A bound requirement
    is NOT satisfied by a same-named check from a different app — "security"
    from app 456 is a different check than "security" from app 123, and
    scoring by name alone lets any integration that can post a status mint
    its own passing gate.

    ``None`` means the policy could not be POSITIVELY established — a read
    failed, or a response was malformed — and is deliberately distinct from
    an empty list, which means the branch verifiably requires nothing. The
    evaluator refuses on ``None`` and falls back to requiring every present
    check on ``[]``; narrowing what is scored is only ever allowed on a
    contract that was read whole.

    Both mechanisms are consulted. Classic branch protection and repository
    rulesets can each require checks, and reading only one authorizes a
    contract smaller than the branch actually has.
    """
    requirements: set[tuple[str, int | None]] = set()

    # Classic protection. `protected` is a plain boolean on the branch object,
    # so "not protected" is read as a fact rather than inferred from a 404.
    try:
        branch_object = (reader.branch() if reader is not None else _gh_json(["api", f"repos/{repo}/branches/{quote(branch, safe='')}"]))
    except (ProtocolError, json.JSONDecodeError):
        return None
    if not isinstance(branch_object, dict) or not isinstance(branch_object.get("protected"), bool):
        return None
    # Round-10 finding 3 / round-11 finding 1: a protected branch does not
    # imply CLASSIC protection at all. `protected` is true for a branch
    # governed only by rulesets, and GET .../protection then answers 404 for
    # the whole object. Presence of a classic policy is therefore established
    # from the branch object's own `protection.enabled`, which this function
    # has already read, rather than by interpreting a status code: no 404 is
    # turned into an empty policy, and a rulesets-only branch reaches the
    # ruleset collection below instead of refusing before it.
    classic_protected = False
    if branch_object["protected"]:
        protection_meta = branch_object.get("protection")
        if not isinstance(protection_meta, dict) or not isinstance(
            protection_meta.get("enabled"), bool
        ):
            # Protected, but whether a classic policy exists cannot be
            # established from this response. Refuse rather than assume.
            return None
        classic_protected = protection_meta["enabled"]
    if classic_protected:
        # The protection object is read WHOLE: its `required_status_checks`
        # key is present exactly when that policy exists, so its absence is
        # an authoritative "no classic status-check contract" for a branch
        # that does have classic protection (review requirements only, say).
        path = f"repos/{repo}/branches/{quote(branch, safe='')}/protection"
        try:
            protection = reader.protection() if reader is not None else _gh_json(["api", path])
        except (ProtocolError, json.JSONDecodeError):
            return None
        if not isinstance(protection, dict):
            return None
        classic = protection.get("required_status_checks")
        if classic is not None:
            if not isinstance(classic, dict):
                return None
            # Round-10 finding 2: `checks` carries the producer binding;
            # `contexts` is its deprecated name-only view of the same policy.
            # Reading the name-only view discards the app_id the branch
            # actually requires, so the producer-bearing field is mandatory
            # and its absence is an unreadable contract, not an empty one.
            declared = classic.get("checks")
            if not isinstance(declared, list):
                return None
            for entry in declared:
                if not isinstance(entry, dict):
                    return None
                context = entry.get("context")
                if not isinstance(context, str) or not context:
                    return None
                app_id = entry.get("app_id")
                if app_id is not None and not _is_app_id(app_id):
                    return None
                requirements.add((context, app_id))

    # Rulesets. This endpoint answers 200 with an array for every branch,
    # empty when no rule applies, so a failure here is unreadable, not absent.
    # Round-10 finding 1: read EVERY page. GitHub defaults to 30 results, and
    # a required check declared on page two is still required — collecting
    # page one alone authorizes a contract smaller than the branch has.
    try:
        rules = (reader.rules() if reader is not None else _gh_json_all(f"repos/{repo}/rules/branches/{quote(branch, safe='')}"))
    except (ProtocolError, json.JSONDecodeError):
        return None
    if not isinstance(rules, list):
        return None
    for rule in rules:
        if not isinstance(rule, dict):
            return None
        # Round-10 finding 4: a rule whose discriminator is missing or is not
        # a string cannot be classified. Skipping it would silently drop
        # whatever it requires, so refuse the whole contract instead.
        rule_type = rule.get("type")
        if not isinstance(rule_type, str) or not rule_type:
            return None
        if rule_type != "required_status_checks":
            # Round-12 finding 1: skipping every OTHER rule type was a
            # default-allow, and `workflows` is a rule type that constrains
            # which jobs must pass. Collecting only `required_status_checks`
            # and then narrowing evaluation to it makes a failing required
            # workflow score as advisory — a false PASS on a supported policy.
            #
            # The dispatch is inverted: a rule type may be skipped only when
            # it provably cannot constrain the check contract. Everything
            # else — `workflows`, `code_scanning`, `required_deployments`,
            # `merge_queue`, and any type GitHub adds after this was
            # written — makes the contract one this function cannot establish
            # whole, so it refuses rather than authorizing a subset. Resolving
            # a required workflow to the job names it produces is real work
            # and is deliberately not attempted here; until it exists, an
            # unevaluable obligation must not narrow anything.
            if rule_type not in _CHECK_IRRELEVANT_RULE_TYPES:
                return None
            continue
        parameters = rule.get("parameters")
        if not isinstance(parameters, dict):
            return None
        declared = parameters.get("required_status_checks")
        if not isinstance(declared, list):
            return None
        for entry in declared:
            if not isinstance(entry, dict):
                return None
            context = entry.get("context")
            if not isinstance(context, str) or not context:
                return None
            app_id = entry.get("integration_id")
            if app_id is not None and not _is_app_id(app_id):
                return None
            requirements.add((context, app_id))

    return [
        {"context": context, "app_id": app_id}
        for context, app_id in sorted(requirements, key=lambda pair: (pair[0], pair[1] or 0))
    ]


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


def _gh_json_all_pages_field(path: str, field: str) -> list:
    """Flatten ``field`` across every page of a paginated OBJECT endpoint.

    ``_gh_json_all`` handles endpoints whose pages are bare arrays. The
    check-runs endpoint wraps its array in an object, so its pages must be
    unwrapped by name. Any other shape is refused rather than coerced: an
    unreadable producer list must not read as "no producers".
    """
    joiner = "&" if "?" in path else "?"
    pages = _gh_json(["api", "--paginate", "--slurp", f"{path}{joiner}per_page=100"])
    _require(
        isinstance(pages, list),
        f"primary source {path!r} returned {type(pages).__name__}, expected a list of pages",
    )
    flat: list = []
    for page in pages:
        _require(
            isinstance(page, dict),
            f"primary source {path!r} returned a non-object page; refusing to guess",
        )
        items = page.get(field)
        _require(
            isinstance(items, list),
            f"primary source {path!r} page has no readable {field!r} array",
        )
        flat.extend(items)
    return flat


def _check_run_producers(repo: str, head_sha: str, *, reader: GateReader | None = None) -> dict[str, list]:
    """Round-10 finding 2: map each check-run name at ``head_sha`` to the app
    ids that produced it.

    ``gh pr checks`` reports names and buckets but never the producer, so a
    requirement bound to an app cannot be verified from that read alone. A
    name ABSENT from this map has an UNKNOWN producer — a commit status
    rather than a check run, say — which is not the same as an unconstrained
    one, and the evaluator refuses a bound requirement it cannot attribute.
    """
    runs = (reader.check_runs(head_sha) if reader is not None else _gh_json_all_pages_field(
        f"repos/{repo}/commits/{quote(head_sha, safe='')}/check-runs", "check_runs"
    ))
    producers: dict[str, list] = {}
    for run in runs:
        _require(isinstance(run, dict), "check-run entry is not an object; refusing to guess")
        name = run.get("name")
        _require(isinstance(name, str) and bool(name), "check-run entry has no readable name")
        app = run.get("app")
        app_id = app.get("id") if isinstance(app, dict) else None
        if not _is_app_id(app_id):
            # Present but unattributable. Recorded as unknown so a bound
            # requirement fails closed instead of matching on name alone.
            app_id = None
        seen = producers.setdefault(name, [])
        if app_id not in seen:
            seen.append(app_id)
    return producers


def _split_work_object(work_object: str) -> tuple[str, int]:
    repo, _, number = validate_work_object(work_object).partition("#")
    return repo, int(number)


def _review_ref(repo: str, number: int, ref: object) -> int | None:
    """The review id when ``ref`` is a formal review URL on this exact PR."""
    match = re.fullmatch(
        rf"https://github\.com/{re.escape(repo)}/pull/{number}#pullrequestreview-([1-9][0-9]*)",
        str(ref),
    )
    return None if match is None else int(match.group(1))


def _verify_review_approval(verdict: dict, people: Roster) -> None:
    """HC-D10: with two or more people the landing approval is a formal
    GitHub review, APPROVED, on the exact reviewed head, submitted directly
    by a person on the base roster, whose body is the canonical VERDICT line
    naming ``reviewer=human``. Who directed the agent is checked separately
    (``_landing_reading``): this proves only what the approver said."""
    repo, number = _split_work_object(verdict["work_object"])
    review_id = _review_ref(repo, number, verdict["durable_ref"])
    _require(
        review_id is not None,
        "with two or more people on the roster the landing approval must be a formal "
        "review URL on this exact PR",
    )
    review = _gh_json(["api", f"repos/{repo}/pulls/{number}/reviews/{review_id}"])
    _require(isinstance(review, dict) and review.get("id") == review_id, "unreadable approval review")
    _require(review.get("html_url") == str(verdict["durable_ref"]),
             "approval review html_url does not exact-match durable_ref")
    _require(review.get("pull_request_url") == f"https://api.github.com/repos/{repo}/pulls/{number}",
             "approval review is not on the work object")
    user = review.get("user")
    _require(isinstance(user, dict) and isinstance(user.get("login"), str),
             "unreadable approval review author identity")
    _require(
        verdict["reviewer_runtime"] == "human"
        and verdict["author_runtime"] != "human"
        and user["login"] in people.logins
        and user.get("type") == "User",
        "the landing approval must be submitted directly by a person on the roster",
    )
    _require(review.get("state") == "APPROVED", "the approval review is not an approval")
    _require(review.get("commit_id") == verdict["head_sha"],
             "the approval review is not on the reviewed head")
    body = review.get("body") or ""
    lines = _verdict_lines(body)
    _refuse_hidden_block(body, lines, _expected_verdict_key(verdict))
    _require(len(lines) == 1, "approval review must carry exactly one canonical VERDICT line")
    decision, work_object, head, base_ref, base, reviewer, author = lines[0]
    _require(
        decision == verdict["decision"] and work_object == verdict["work_object"]
        and head == verdict["head_sha"] and base_ref == verdict["base_ref_name"]
        and base == verdict["base_sha"],
        "canonical VERDICT line does not exact-match the claimed verdict",
    )
    _require(reviewer == verdict["reviewer_runtime"] and author == verdict["author_runtime"],
             "canonical VERDICT line binds different reviewer/author roles than claimed")
    _require(parse_ts(review.get("submitted_at")) == parse_ts(verdict["durable_ts"]),
             "durable_ts does not match the review's server-side submitted_at")


# HC-D15, the ``confirm`` method: the person who directed the writing agent
# says so from their own login, on the pull request, for one exact head,
# before review of that head starts. A new push needs a new confirmation.
CONFIRM_LINE_RE = re.compile(
    r"^CONFIRM (\S+) head=([0-9a-f]{40}) directed-by=(\S+)$", re.MULTILINE
)
# Any spelling of the trailer counts (after NFKC): "Requested by",
# "Requested‐by" (U+2010), a fullwidth colon. A contradiction cannot be
# avoided by spelling it differently.
_REQUESTED_BY_RE = re.compile(r"^\W*requested[\W_]{0,3}by\s*:(.*)$", re.IGNORECASE | re.MULTILINE)
_LOGIN_TOKEN_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?")
_PULL_COMMITS_CAP = 250


def _bound_director(
    work_object: str, head_sha: str, people: Roster, comments: list, review_started: datetime,
) -> tuple[str | None, str]:
    """The one person bound as having directed the writing agent, or None.

    Bound only by an unedited issue comment from a roster person whose
    binding is ``confirm``, posted directly (not through an App) strictly
    before review of ``head_sha`` started, whose single line is
    ``CONFIRM <work_object> head=<head_sha> directed-by=<their own login>``.
    The head binds the confirmation to the content it vouches for: commits
    pushed after it need a new confirmation, so nobody can approve their
    own push under someone else's confirmation. A review cannot carry it:
    the REST API shows no edit time for a review body, so a confirmation
    added to an old review could not be told from one made in time. Two
    people confirming is ambiguous and binds no one. Names in trailers,
    branch prefixes or claim records never bind anyone.
    """
    confirmed: dict[str, str] = {}
    for comment in comments:
        _require(isinstance(comment, dict), "unreadable comment in confirmation history")
        user = comment.get("user")
        login = user.get("login") if isinstance(user, dict) else None
        person = people.person(login)
        if person is None or login not in people.logins:
            continue
        body = comment.get("body")
        _require(isinstance(body, str), "unreadable confirmation body")
        lines = _decision_lines(body, CONFIRM_LINE_RE, "CONFIRM")
        if not lines:
            continue
        line_object, line_head, directed_by = lines[0]
        _require(
            line_object == work_object and directed_by.casefold() == login.casefold(),
            "a confirmation names another pull request or another person than its author",
        )
        _require(
            parse_ts(comment.get("updated_at")) == parse_ts(comment.get("created_at")),
            "a confirmation has been edited; who directed the agent is unprovable",
        )
        if (user.get("type") != "User" or comment.get("performed_via_github_app") is not None
                or person.binding != "confirm"):
            continue
        if line_head != head_sha:
            continue  # it vouches for another head: not this one
        if parse_ts(comment.get("created_at")) >= review_started:
            continue
        confirmed[login.casefold()] = person.login
    if len(confirmed) != 1:
        return None, "no confirmation" if not confirmed else "more than one person confirmed"
    return next(iter(confirmed.values())), "confirmed"


def _review_objections(
    verdict: dict, people: Roster, reviews: list, approval_id: int | None,
) -> list[str]:
    """Objections people on the roster made with formal reviews.

    Under two or more people approvals are formal reviews, so objections
    made the same way count: each roster person's latest decisive review
    (APPROVED or CHANGES_REQUESTED, on any head; a comment-only review
    decides nothing) must not request changes, and a canonical BLOCK for
    this tuple in any roster person's review body refuses, as it does in a
    comment. A dismissed review of someone else decides nothing, so a stale
    request can be dismissed; but the approver's own latest review, of any
    state including dismissed, must be the cited approval, so dismissing the
    approver's withdrawal cannot revive the approval it withdrew. This does
    not rely on GitHub's reviewDecision, which is empty unless the branch
    requires reviews.
    """
    block = _expected_verdict_key(verdict)
    latest: dict[str, tuple[datetime, int, dict]] = {}
    approver: str | None = None
    for review in reviews:
        _require(isinstance(review, dict), "unreadable review in review history")
        user = review.get("user")
        login = user.get("login") if isinstance(user, dict) else None
        if approval_id is not None and review.get("id") == approval_id and isinstance(login, str):
            approver = login.casefold()
    for review in reviews:
        user = review.get("user")
        login = user.get("login") if isinstance(user, dict) else None
        if login not in people.logins:
            continue
        body = review.get("body") or ""
        _require(isinstance(body, str), "unreadable review body")
        # Any BLOCK for this tuple from a person on the roster refuses,
        # including one hidden by formatting.
        _refuse_hidden_block(body, [], block)
        _refuse_person_block_on_head(body, verdict)
        state = review.get("state")
        if state in ("APPROVED", "CHANGES_REQUESTED") or (
            state == "DISMISSED" and approver is not None and login.casefold() == approver
        ):
            review_id = review.get("id")
            _require(type(review_id) is int, "unreadable review id")
            key = (parse_ts(review.get("submitted_at")), review_id, review)
            if login.casefold() not in latest or key[:2] > latest[login.casefold()][:2]:
                latest[login.casefold()] = key
    objections = []
    for login, (_, review_id, review) in sorted(latest.items()):
        if review.get("state") == "CHANGES_REQUESTED":
            objections.append(f"{login} requests changes")
        elif login == approver and review_id != approval_id and review.get("state") == "DISMISSED":
            objections.append(f"{login} withdrew after the cited approval (dismissed)")
        elif login == approver and review_id != approval_id:
            objections.append(f"{login} approved again after the cited approval")
    return objections


def _refuse_person_block_on_head(body: str, verdict: dict) -> None:
    """A roster person's BLOCK naming this work object and this head refuses,
    whatever base or branch it names: the head's content is what they object
    to, and a re-review on a newer base, or a carry-forward, must not let it
    expire. A BLOCK on another head does not match, as verdict lines bind a
    head; only a request for changes survives a push. Scans the same views
    as the hidden-BLOCK check, with the base fields left open."""
    for text, read_field, pattern in _refusal_views(body, _VERDICT_PAYLOAD_RE):
        work_object, head = read_field(verdict["work_object"]), read_field(verdict["head_sha"])
        for line in pattern.findall(text):
            _require(
                not (line[0] == "BLOCK" and line[1] in work_object and line[2] in head),
                "a person's BLOCK names this head (on any base); refusing",
            )


def _review_started(
    verdict: dict, people: Roster, reviews: list, comments: list, approved_at: datetime,
) -> datetime:
    """When review of the verdict's head started: the earliest of the
    approval, every formal review of that head by a roster person or a
    reviewer identity, and every VERDICT carrier for that head from a
    trusted carrier, a reviewer runtime or a roster person. Reviews and
    comments by anyone else are ignored, so an outsider cannot move it."""
    head = verdict["head_sha"]
    reviewers = set(TRUSTED_COMMENT_AUTHORS) | set(RUNTIME_ACK_AUTHORS.values())
    started = approved_at
    for review in reviews:
        if not isinstance(review, dict) or review.get("commit_id") != head:
            continue
        if review.get("state") == "PENDING":
            # GitHub lists the reading user's own unsubmitted review, without
            # submitted_at. It is not a review anyone else can see yet.
            continue
        user = review.get("user")
        login = user.get("login") if isinstance(user, dict) else None
        if login in people.logins or login in reviewers:
            started = min(started, parse_ts(review.get("submitted_at")))
    for comment in comments:
        user = comment.get("user") if isinstance(comment, dict) else None
        login = user.get("login") if isinstance(user, dict) else None
        if not (login in people.logins or login in reviewers):
            continue
        lines = _verdict_lines(str(comment.get("body") or ""), refuse_malformed=False)
        if any(_verdict_fields(line)["head_sha"] == head for line in lines):
            started = min(started, parse_ts(comment.get("created_at")))
    return started


def _attribution_agrees(director: str, people: Roster, commits: list) -> tuple[bool, str]:
    """Every ``Requested-by:`` trailer in the pull request names the bound
    directing person, by login, and no other roster person. A trailer is
    never a binding by itself; it can only contradict one."""
    _require(isinstance(commits, list), "unreadable pull request commits")
    if len(commits) >= _PULL_COMMITS_CAP:
        return False, "commit list may be truncated"
    roster = {login.casefold() for login in people.logins}
    for item in commits:
        commit = item.get("commit") if isinstance(item, dict) else None
        message = commit.get("message") if isinstance(commit, dict) else None
        _require(isinstance(message, str), "unreadable pull request commit message")
        for value in _REQUESTED_BY_RE.findall(unicodedata.normalize("NFKC", message)):
            named = {token.casefold() for token in _LOGIN_TOKEN_RE.findall(value)} & roster
            if named != {director.casefold()}:
                return False, "a Requested-by trailer names someone other than the directing person"
    return True, "agrees"


def _landing_reading(
    verdict: dict, people: Roster, comments: list, all_reviews: list,
) -> dict | None:
    """What the gate scores for a landing under two or more people.

    Read with the plain authenticated GitHub reads only; the bounded reader
    has no review, confirmation or commit reads yet, so a reader-bound gate
    records nothing here and refuses the landing.
    """
    repo, number = _split_work_object(verdict["work_object"])
    review_id = _review_ref(repo, number, verdict.get("durable_ref"))
    if verdict.get("reviewer_runtime") != "human" or review_id is None:
        return None
    reviews = [
        review for review in all_reviews
        if isinstance(review, dict) and review.get("id") == review_id
    ]
    _require(len(reviews) == 1, "the approval review is absent or ambiguous in the review list")
    review = reviews[0]
    user = review.get("user") if isinstance(review.get("user"), dict) else {}
    current = (
        review.get("state") == "APPROVED"
        and review.get("commit_id") == verdict["head_sha"]
        and review.get("html_url") == verdict["durable_ref"]
    )
    director, director_evidence = _bound_director(
        verdict["work_object"], verdict["head_sha"], people, comments,
        _review_started(verdict, people, all_reviews, comments, parse_ts(review.get("submitted_at"))),
    )
    attribution, attribution_evidence = (False, "no directing person")
    if director is not None:
        attribution, attribution_evidence = _attribution_agrees(
            director, people, _gh_json_all(f"repos/{repo}/pulls/{number}/commits"),
        )
    return {
        "approver": user.get("login") if current else None,
        "approver_type": user.get("type"),
        "director": director if attribution else None,
        "director_evidence": director_evidence,
        "attribution": attribution_evidence,
    }


def verify_durable_verdict(verdict: dict, *, human_approval: bool = False, reader: GateReader | None = None) -> None:
    """Round 4 criterion 2: the durable carrier is fetched from GitHub and
    must be a comment on the verdict's own PR whose body carries the exact
    tuple and decision, and whose server-side created_at equals the
    verdict's durable_ts. A durable_ref that is not such a comment binds
    nothing."""
    _require(not (reader is not None and human_approval), "reader does not support human approval")
    validate_verdict(verdict)
    repo, number = _split_work_object(verdict["work_object"])
    # The people who may approve are those on the reviewed base's roster.
    # With two or more of them the approval record is a formal review (HC-D10).
    people = protected_base_roster(repo, verdict["base_sha"]) if human_approval else None
    if people is not None and people.size >= 2:
        _verify_review_approval(verdict, people)
        return
    match = re.match(
        rf"https://github\.com/{re.escape(repo)}/pull/{number}#issuecomment-(\d+)$",
        str(verdict["durable_ref"]),
    )
    _require(
        match is not None,
        f"durable_ref {verdict['durable_ref']!r} is not a comment URL on {verdict['work_object']}",
    )
    comment = (reader.carrier(int(match.group(1))) if reader is not None else
               _gh_json(["api", f"repos/{repo}/issues/comments/{match.group(1)}"]))
    _require(isinstance(comment, dict), "unreadable verdict carrier comment")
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
    user = comment.get("user")
    _require(
        isinstance(user, dict) and isinstance(user.get("login"), str),
        "unreadable verdict carrier author identity",
    )
    author = user["login"]
    if human_approval:
        _require(
            verdict["reviewer_runtime"] == "human"
            and verdict["author_runtime"] != "human"
            and author in trusted_principals(people)
            and user.get("type") == "User"
            and comment.get("performed_via_github_app") is None,
            "human approval must be authored directly by a trusted principal",
        )
    else:
        _require(
            author in TRUSTED_COMMENT_AUTHORS,
            f"verdict comment authored by {author!r}, not a trusted verdict carrier",
        )
    _require(
        parse_ts(comment.get("updated_at")) == parse_ts(comment.get("created_at")),
        "durable verdict is an edited trusted carrier — refusing unknown history",
    )
    body = comment.get("body", "")
    lines = _verdict_lines(body)
    _refuse_hidden_block(
        body,
        lines,
        _expected_verdict_key(verdict),
    )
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


def human_approval_verdict(work_object: str, durable_ref: str) -> dict:
    """Read one explicitly selected principal approval; never infer consent.

    The normal PASS lookup continues to accept only Coordinator carriers.
    This opt-in path needs an unedited principal comment on this exact PR.
    """
    repo, number = _split_work_object(work_object)
    review = _review_ref(repo, number, durable_ref)
    if review is not None:
        # Two or more people: a formal review carries the approval. With one
        # person verify_durable_verdict refuses it, as the comment URL rule did.
        data = _gh_json(["api", f"repos/{repo}/pulls/{number}/reviews/{review}"])
        _require(isinstance(data, dict), "unreadable human approval review")
        lines = _verdict_lines(data.get("body") or "")
        _require(len(lines) == 1, "human approval needs exactly one canonical VERDICT line")
        verdict = _verdict_fields(lines[0])
        _require(verdict["work_object"] == work_object and verdict["decision"] == "PASS",
                 "human approval must PASS this exact work object")
        verdict.update(durable_ref=durable_ref, durable_ts=data.get("submitted_at"))
        verify_durable_verdict(verdict, human_approval=True)
        return verdict
    match = re.fullmatch(
        rf"https://github\.com/{re.escape(repo)}/pull/{number}#issuecomment-([1-9][0-9]*)",
        durable_ref,
    )
    _require(match is not None, "human approval must be a comment URL on this exact PR")
    comment = _gh_json(["api", f"repos/{repo}/issues/comments/{match.group(1)}"])
    _require(isinstance(comment, dict), "unreadable human approval comment")
    lines = _verdict_lines(comment.get("body", ""))
    _require(len(lines) == 1, "human approval needs exactly one canonical VERDICT line")
    verdict = _verdict_fields(lines[0])
    _require(verdict["work_object"] == work_object and verdict["decision"] == "PASS",
             "human approval must PASS this exact work object")
    verdict.update(durable_ref=durable_ref, durable_ts=comment.get("created_at"))
    verify_durable_verdict(verdict, human_approval=True)
    return verdict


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
        _require(author in principals_for(obj_repo), f"evidence authored by {author!r}, not a principal")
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
    _require(
        parse_ts(comment.get("updated_at")) == parse_ts(comment.get("created_at")),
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
    lines = _decision_lines(comment.get("body", ""), GATE_LINE_RE, "GATE")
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
    _require(
        parse_ts(comment.get("updated_at")) == parse_ts(comment.get("created_at")),
        "ack evidence has been edited — dead",
    )
    lines = _decision_lines(comment.get("body", ""), ACK_LINE_RE, "ACK")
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
            author in principals_for(obj_repo),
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


def _later_block_count(
    verdict: dict, comments: list, carrier_id: int, extra_objectors: tuple[str, ...] = (),
) -> int:
    """Count source-bound canonical BLOCKs on the approved tuple.

    Counting uses the same carrier contract as verify_durable_verdict.
    Established reviewer/principal identities have a separate refusal-only
    path: their objections cannot disappear, but their PASS cannot authorize.
    Coordinator publication authenticates the carrier only; it does not
    separately prove reviewer-runtime identity.
    """
    repo, number = _split_work_object(verdict["work_object"])
    expected = _expected_verdict_key(verdict)
    count = 0
    # People on a protected-base roster are objectors too. They are only ever
    # added to the fixed set, so a roster can add vetoes but never remove one.
    objection_authors = (
        set(RUNTIME_ACK_AUTHORS.values()) | set(TRUSTED_PRINCIPALS) | set(extra_objectors)
    )
    for comment in comments:
        _require(isinstance(comment, dict), "unreadable comment in later-verdict history")
        comment_id = comment.get("id")
        _require(
            type(comment_id) is int and comment_id > 0,
            "unreadable comment id in later-verdict history",
        )
        if comment_id <= carrier_id:
            continue
        body = comment.get("body")
        _require(isinstance(body, str), "unreadable comment body in later-verdict history")
        user = comment.get("user")
        _require(
            isinstance(user, dict) and isinstance(user.get("login"), str) and bool(user["login"]),
            "later BLOCK carrier has unreadable author identity",
        )
        if (user["login"] not in TRUSTED_COMMENT_AUTHORS
                and user["login"] not in Logins(objection_authors)):
            continue
        # A trusted later comment may have held a BLOCK before an edit
        # removed the machine line. Check BEFORE parsing or tuple filtering.
        # This conservatively rejects edited trusted prose too; a body read
        # cannot reconstruct its prior contents or detect a deleted comment.
        _require(
            parse_ts(comment.get("updated_at")) == parse_ts(comment.get("created_at")),
            "later BLOCK history contains an edited trusted carrier — refusing unknown history",
        )
        # Malformed announcements must refuse for every trusted objector,
        # before distinguishing authoritative carriers from objections.
        lines = _verdict_lines(body)
        if user["login"] not in TRUSTED_COMMENT_AUTHORS:
            # No positive decision is recognized from this author. Passing no
            # canonical lines makes both plain and hidden BLOCKs refuse; using
            # parsed lines here would silently accept a plain objection.
            _refuse_hidden_block(body, [], expected)
            continue
        _refuse_hidden_block(body, lines, expected)
        if not any(_verdict_key(line) == expected for line in lines):
            continue
        fields = _verdict_fields(lines[0])
        reviewer, author = fields["reviewer_runtime"], fields["author_runtime"]
        _validate_runtime(reviewer, "later BLOCK reviewer")
        _validate_runtime(author, "later BLOCK author")
        _require(
            author == verdict["author_runtime"] and reviewer != author,
            "later BLOCK roles conflict with author identity or reviewer independence",
        )
        # Any valid independent reviewer can block this tuple, including a
        # human or a third runtime. It need not be the original PASS reviewer.
        _require(
            comment.get("issue_url") == f"https://api.github.com/repos/{repo}/issues/{number}"
            and comment.get("html_url")
            == f"https://github.com/{repo}/pull/{number}#issuecomment-{comment_id}",
            "later BLOCK carrier does not identify the exact comment and work object",
        )
        count += 1
    return count


def _base_rosters(
    repo: str, reviewed_base: str, live_base: str, *, reader: GateReader | None = None,
) -> tuple[Roster | None, Roster | None]:
    """The rosters on the reviewed and on the live protected base (read once
    when the base did not move). Never the head's copy."""
    roster = protected_base_roster(repo, reviewed_base, reader=reader)
    live = roster if live_base == reviewed_base else protected_base_roster(
        repo, live_base, reader=reader,
    )
    return roster, live


def _people_summary(roster: Roster | None, live: Roster | None) -> dict:
    """What the evaluator scores. ``size`` is P: the larger of the people on
    the reviewed base's roster and on the live base's roster (0 without
    one). A change in force when the landing happens therefore applies the
    two-person rule even to a verdict reviewed under one person."""
    reviewed_size = 0 if roster is None else roster.size
    live_size = 0 if live is None else live.size
    digest = None if roster is None else roster.sha256
    live_digest = None if live is None else live.sha256
    return {
        "size": max(reviewed_size, live_size),
        "reviewed_size": reviewed_size,
        "live_size": live_size,
        "logins": list(trusted_principals(roster)),
        "roster_sha256": digest,
        "live_roster_sha256": live_digest,
        "unchanged": digest == live_digest,
        "objectors": list(dict.fromkeys(trusted_principals(roster) + trusted_principals(live))),
    }


def _people_reading(
    repo: str, reviewed_base: str, live_base: str, *, reader: GateReader | None = None,
) -> dict:
    """The roster readings the gate scores, from the protected base only."""
    return _people_summary(*_base_rosters(repo, reviewed_base, live_base, reader=reader))


def gh_jit_snapshot(verdict: dict, merger_runtime: str, open_declared_gates: list[str], *, reader: GateReader | None = None) -> dict:
    """Round 4 criterion 1: the JIT snapshot is constructed here, from
    authenticated ``gh`` responses, and stamped with this function's own
    read time. The merge path never accepts a caller-authored snapshot."""
    repo, number = _split_work_object(verdict["work_object"])
    view = reader.pull_view() if reader is not None else _gh_json(
        [
            "pr",
            "view",
            str(number),
            "--repo",
            repo,
            "--json",
            "state,mergeable,headRefOid,baseRefName,reviewDecision",
        ]
    )
    # The target branch name is validated the moment it is read, before any
    # further primary source is consulted. Every later read that interpolates
    # it — the live ref, the protection object, the rulesets — would otherwise
    # be issued against a name this function has not yet established is one.
    base_ref_name = view.get("baseRefName")
    _require(
        isinstance(base_ref_name, str) and bool(base_ref_name),
        "PR base branch name is missing or invalid",
    )
    checks = (reader.rollup() if reader is not None else
              _gh_json(["pr", "checks", str(number), "--repo", repo, "--json", "name,bucket"]))
    # Round-9 finding 3: GitHub timestamps have second resolution, so a BLOCK
    # posted in the same second as the PASS carrier is invisible to a
    # created_at comparison. Order by the immutable comment id instead, and
    # exclude the carrier itself rather than everything sharing its second.
    # A formal review carrier (two or more people) has an id from another
    # sequence than issue comments, so it orders nothing among them: every
    # comment is "later" and scanned.
    carrier_id = (
        0 if _review_ref(repo, number, verdict["durable_ref"]) is not None
        else int(str(verdict["durable_ref"]).rsplit("-", 1)[-1])
    )
    # A timestamp API filter can discard same-second records before id ordering
    # ever sees them. Fetch all pages and filter solely by immutable comment id.
    later = (reader.comments() if reader is not None else _gh_json_all(f"repos/{repo}/issues/{number}/comments"))
    # Counted below, once the live base is known: under a carry-forward the
    # PASS is used against bases it never named, and a later BLOCK posted
    # against any of them is an objection it must not outrank.
    # A PR's baseRefOid can remain frozen after its target branch advances.
    # Bind approval to the live branch tip, read last to reduce staleness.
    # These separate reads still do not make evaluation and merge atomic.
    base_ref = (reader.live_base() if reader is not None else
                _gh_json(["api", f"repos/{repo}/git/ref/heads/{quote(base_ref_name, safe='')}"]))
    _require(
        isinstance(base_ref, dict) and base_ref.get("ref") == f"refs/heads/{base_ref_name}",
        "live base branch response does not identify the exact requested ref",
    )
    base_object = base_ref.get("object")
    _require(
        isinstance(base_object, dict)
        and base_object.get("type") == "commit"
        and isinstance(base_object.get("sha"), str)
        and bool(COMMIT_SHA_RE.fullmatch(base_object["sha"])),
        "live base branch response must contain a full commit SHA",
    )
    # The repository's declared CI contract for this base branch. Read here,
    # inside the boundary, from the same authenticated source as everything
    # else in the snapshot. A branch verifiably without a status-check policy
    # yields an empty list, and the evaluator then falls back to requiring
    # every present check to pass. A contract that could NOT be read yields
    # None, on which the evaluator refuses outright — an unreadable policy is
    # never treated as an absent one.
    required_contexts = (_required_contexts(repo, base_ref_name, reader=reader)
                         if reader is not None else _required_contexts(repo, base_ref_name))
    # Producer attribution for the observed checks. Read unconditionally so
    # the snapshot records what it saw rather than what the contract happened
    # to ask for; a contract read later cannot retroactively add evidence.
    head_sha = view.get("headRefOid")
    check_producers = (
        (_check_run_producers(repo, head_sha, reader=reader) if reader is not None
         else _check_run_producers(repo, head_sha)) if isinstance(head_sha, str) and head_sha else None
    )
    # Read only when the base actually moved and the head is still the
    # reviewed one; otherwise there is nothing to carry forward and the
    # extra authenticated reads would record nothing the gate can use.
    base_carry_forward = None
    if base_object["sha"] != verdict["base_sha"] and head_sha == verdict["head_sha"]:
        base_carry_forward = _base_carry_forward_reading(
            repo, number, verdict["head_sha"], verdict["base_sha"], base_object["sha"],
            **({"reader": reader} if reader is not None else {}),
        )
    # Every base the move spans is scanned for a later BLOCK on this head: the
    # reviewed one, each main commit between, and the live tip. When the base
    # did not move this is exactly the previous single scan. When the span
    # could not be listed, the two ends are still scanned here and the
    # carry-forward is refused by the evaluator for the unknown middle.
    spanned = [verdict["base_sha"]]
    if base_carry_forward is not None:
        for sha in list(base_carry_forward.get("bases") or []) + [base_object["sha"]]:
            if sha not in spanned:
                spanned.append(sha)
    # The people on the protected base: the roster the verdict's base carries
    # and, when the base moved, the live one too. Never the head's copy.
    reviewed_roster, live_roster = _base_rosters(
        repo, verdict["base_sha"], base_object["sha"], reader=reader,
    )
    people = _people_summary(reviewed_roster, live_roster)
    if people["size"] >= 2 and people["unchanged"] and reader is None:
        # Unchanged and two or more people: the reviewed roster is the one in
        # force. Across a change the evaluator refuses without this reading.
        # The bounded reader records none of it, so it never lands here.
        reviews = _gh_json_all(f"repos/{repo}/pulls/{number}/reviews")
        _require(isinstance(reviews, list), "unreadable pull request reviews")
        people["objections"] = _review_objections(
            verdict, reviewed_roster, reviews, _review_ref(repo, number, verdict["durable_ref"]),
        )
        tiers = {
            cooperation_tier(read_base_file(repo, sha, TIER_PATH))
            for sha in dict.fromkeys((verdict["base_sha"], base_object["sha"]))
        }
        # The relief needs both bases to declare exactly the same tier: a
        # base at T0, T1 or T3 beside one at T2 gives no relief (scored 3).
        people["tier"] = next(iter(tiers)) if len(tiers) == 1 else 3
        # The reviewed head's own diff against the reviewed base, read by
        # SHA: the pull request's live file list follows whatever head is
        # pushed between reads, so it could vouch for a head never reviewed.
        comparison = _gh_json(
            ["api", f"repos/{repo}/compare/{verdict['base_sha']}...{verdict['head_sha']}"]
        )
        people["docs_only"] = documentation_only(_paths_of(
            comparison.get("files") if isinstance(comparison, dict) else None,
            cap=_COMPARE_FILE_CAP,
        ))
        people["landing"] = _landing_reading(verdict, reviewed_roster, later, reviews)
    later_blocks = sum(
        _later_block_count(
            dict(verdict, base_sha=sha), later, carrier_id, tuple(people["objectors"]),
        )
        for sha in spanned
    )
    if people["size"] >= 2:
        # With two or more people a person's BLOCK refuses whenever it was
        # posted, on every route: an agent PASS published after it (the T2
        # relief route) must not outrank it. Only people's comments are
        # scanned from the first one; a Coordinator BLOCK keeps its ordering.
        # The fixed owner always objects too, as everywhere else: a roster
        # can add objectors but never removes one.
        persons = {login.casefold() for login in (*people["objectors"], *TRUSTED_PRINCIPALS)}
        theirs = [
            comment for comment in later
            if isinstance(comment, dict) and isinstance(comment.get("user"), dict)
            and isinstance(comment["user"].get("login"), str)
            and comment["user"]["login"].casefold() in persons
        ]
        for sha in spanned:
            _later_block_count(dict(verdict, base_sha=sha), theirs, 0, tuple(people["objectors"]))
        for comment in theirs:
            _refuse_person_block_on_head(str(comment.get("body") or ""), verdict)
    if reader is not None:
        # Score the final authenticated observation as well as checking its
        # tuple. Discarding Q01 here could hide a new conflict/change request.
        view, read_at = reader.finish(base_object["sha"])
    else:
        read_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    return {
        "head_sha": head_sha,
        "base_ref_name": base_ref_name,
        "base_sha": base_object["sha"],
        "base_carry_forward": base_carry_forward,
        "required_contexts": required_contexts,
        "check_producers": check_producers,
        "mergeable": view.get("mergeable") if view.get("state") == "OPEN" else "CLOSED",
        "review_decision": view.get("reviewDecision"),
        "later_blocks": later_blocks,
        "open_declared_gates": list(open_declared_gates),
        "checks": checks,
        "merger_runtime": merger_runtime,
        "people": people,
        "read_at": read_at,
    }


# GitHub silently truncates a comparison at 250 commits / 300 files and a pull
# request file listing at 3000 files. A listing at or past its cap may be
# incomplete, and an incomplete path set cannot prove non-overlap.
_COMPARE_COMMIT_CAP = 250
_COMPARE_FILE_CAP = 300
_PULL_FILES_CAP = 3000


def _paths_of(entries: object, *, cap: int) -> list[str] | None:
    """Changed paths from a GitHub file listing, or None when it may be incomplete.

    A rename is two paths; both count, because the pull request's touch of
    either side collides with a base that moved the other.
    """
    if not isinstance(entries, list) or len(entries) >= cap:
        return None
    paths: set[str] = set()
    for entry in entries:
        if not isinstance(entry, dict):
            return None
        filename = entry.get("filename")
        if not (isinstance(filename, str) and filename):
            return None
        paths.add(filename)
        previous = entry.get("previous_filename")
        if previous is not None:
            if not (isinstance(previous, str) and previous):
                return None
            paths.add(previous)
    return sorted(paths)


def _base_carry_forward_reading(
    repo: str, number: int, head_sha: str, verdict_base: str, live_base: str,
    *, reader: GateReader | None = None,
) -> dict:
    """The authenticated readings behind a Phase 2c carry-forward.

    Each field is read independently and recorded as ``None`` when its
    primary source could not be read whole, so the evaluator refuses on the
    field rather than on a crash, and the snapshot shows which reading was
    missing. Nothing here grants; ``_carry_forward_allows`` decides.
    """
    reading: dict = {
        "from": verdict_base, "to": live_base, "status": None,
        "bases": None, "base_paths_changed": None, "pr_paths": None,
        "merge_ref_sha": None, "merge_ref_parents": None, "merge_ref_check_runs": None,
    }
    try:
        comparison = (reader.compare(verdict_base, live_base) if reader is not None else _gh_json(
            ["api", f"repos/{repo}/compare/{verdict_base}...{live_base}?per_page=250&page=1"]
        ))
        if isinstance(comparison, dict):
            status = comparison.get("status")
            total = comparison.get("total_commits")
            if isinstance(status, str):
                reading["status"] = status
            if (
                isinstance(total, int) and not isinstance(total, bool)
                and total < _COMPARE_COMMIT_CAP
            ):
                reading["base_paths_changed"] = _paths_of(
                    comparison.get("files"), cap=_COMPARE_FILE_CAP
                )
                # The main commits the move spans, oldest first, ending at the
                # live tip. A later BLOCK may have been posted against any of
                # them. Complete or None: a partial span cannot be scanned.
                commits = comparison.get("commits")
                if (
                    isinstance(commits, list) and len(commits) == total
                    and all(
                        isinstance(c, dict) and isinstance(c.get("sha"), str)
                        and COMMIT_SHA_RE.fullmatch(c["sha"]) for c in commits
                    )
                    and commits and commits[-1]["sha"] == live_base
                ):
                    reading["bases"] = [c["sha"] for c in commits]
    except (ProtocolError, ValueError, OSError):
        pass
    try:
        reading["pr_paths"] = _paths_of(
            (reader.files() if reader is not None else _gh_json_all(f"repos/{repo}/pulls/{number}/files")), cap=_PULL_FILES_CAP
        )
    except (ProtocolError, ValueError, OSError):
        pass
    try:
        pull = reader.pull_for_merge() if reader is not None else _gh_json(["api", f"repos/{repo}/pulls/{number}"])
        merge_sha = pull.get("merge_commit_sha") if isinstance(pull, dict) else None
        pull_head = pull.get("head", {}).get("sha") if isinstance(pull, dict) else None
        if (
            isinstance(merge_sha, str) and COMMIT_SHA_RE.fullmatch(merge_sha)
            and pull_head == head_sha
        ):
            reading["merge_ref_sha"] = merge_sha
    except (ProtocolError, ValueError, OSError, AttributeError):
        pass
    merge_sha = reading["merge_ref_sha"]
    if merge_sha is not None:
        try:
            commit = reader.commit(merge_sha) if reader is not None else _gh_json(["api", f"repos/{repo}/git/commits/{merge_sha}"])
            parents = commit.get("parents") if isinstance(commit, dict) else None
            if (
                isinstance(commit, dict) and commit.get("sha") == merge_sha
                and isinstance(parents, list)
                and all(isinstance(p, dict) and isinstance(p.get("sha"), str) for p in parents)
            ):
                reading["merge_ref_parents"] = [p["sha"] for p in parents]
        except (ProtocolError, ValueError, OSError):
            pass
        # Check runs, not commit statuses: a check run carries its producing
        # app, which is what lets the evaluator apply the same producer
        # binding as ci-terminal-green. Every page is read; a page that is not
        # what it should be is an unreadable listing, recorded as None.
        try:
            runs = (reader.check_runs(merge_sha) if reader is not None else _gh_json_all_pages_field(
                f"repos/{repo}/commits/{merge_sha}/check-runs", "check_runs"
            ))
            recorded: list[dict] = []
            for run in runs:
                if not isinstance(run, dict):
                    raise ProtocolError("check-run entry is not an object")
                app = run.get("app")
                app_id = app.get("id") if isinstance(app, dict) else None
                recorded.append({
                    "name": run.get("name"),
                    "status": run.get("status"),
                    "conclusion": run.get("conclusion"),
                    "app_id": app_id if _is_app_id(app_id) else None,
                })
            reading["merge_ref_check_runs"] = recorded
        except (ProtocolError, ValueError, OSError):
            pass
    return reading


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
    *, reader: GateReader | None = None,
) -> tuple[bool, list[str]]:
    """THE merge-path entrypoint (round 4 criterion 7). Authenticates the
    EXECUTING runtime by its own App key and requires it to be the
    carrier-bound reviewer (round-7 finding 1), verifies the durable
    carrier against GitHub, loads the canonical ledger itself, constructs
    the JIT snapshot from authenticated responses, and evaluates the full
    gate. ``evaluate_gate_readings`` is the pure core — a PASS from it
    alone authorizes nothing (see the trust model in the module
    docstring). Merge only on (True, []). Unreadable gate or snapshot evidence
    may raise ProtocolError; the tool hook catches it and denies the merge."""
    allowed, failures, _snapshot = merge_gate_reading(verdict, runtime_credential, now,
                                                           **({"reader": reader} if reader is not None else {}))
    return allowed, failures


def merge_gate_reading(
    verdict: dict | None, runtime_credential: dict | None, now: datetime | None = None,
    *, human_approval: bool = False, reader: GateReader | None = None,
) -> tuple[bool, list[str], dict | None]:
    """Canonical gate, with an optional bounded authenticated source reader.

    The reader path selects its own primary PASS; caller expectations cannot
    replace discovery, carrier authentication, replay, or the evaluator.
    """
    if reader is None:
        return _merge_gate_reading(verdict, runtime_credential, now, human_approval=human_approval)
    if human_approval:
        return False, ["reader does not support human approval"], None
    # Import only on this optional path: standalone installed hooks retain
    # their dependency-free legacy behavior. Structural lookalikes must not
    # replace App authentication with caller-authored normalized observations.
    from agentic_task.review_gate_reader import VerifiedGateReader

    if type(reader) is not VerifiedGateReader:
        return False, ["reader must be the fixed authenticated VerifiedGateReader"], None
    result: tuple[bool, list[str], dict | None]
    try:
        with reader.session():
            selected = latest_pass_verdict(reader.work_object, reader.runtime, reader=reader)
            _require(verdict is None or verdict == selected, "caller verdict differs from authenticated discovery")
            _require(runtime_credential is None, "reader requires explicit App identities, not legacy credentials")
            reader.bind_verdict(selected)
            result = _merge_gate_reading(selected, {"runtime": reader.runtime}, now, reader=reader)
    except (ProtocolError, ValueError, TypeError, KeyError, AttributeError):
        result = False, [getattr(reader, "failure_reason", None) or "verified-reader: authenticated evidence unavailable"], None
    if reader.cleanup_status != "completed":
        return False, result[1] + ["verified-reader: credential cleanup " + reader.cleanup_status], result[2]
    return result


def _merge_gate_reading(
    verdict: dict,
    runtime_credential: dict,
    now: datetime | None = None,
    *, human_approval: bool = False, reader: GateReader | None = None,
) -> tuple[bool, list[str], dict | None]:
    """``run_merge_gate`` plus the snapshot it scored, for callers that must
    act on what the gate SAW rather than only on whether it allowed: the
    integrator binds the merge's first parent to the live base the snapshot
    read, which differs from the verdict's base under a carry-forward. The
    snapshot is ``None`` when the gate refused before reading GitHub."""
    if reader is None:
        try:
            authenticate_runtime(
                runtime_credential["runtime"],
                runtime_credential["app_id"],
                runtime_credential["private_key_file"],
            )
        except (ProtocolError, KeyError) as error:
            return False, [f"runtime-identity: {error}"], None
    try:
        if human_approval:
            verify_durable_verdict(verdict, human_approval=True)
        else:
            if reader is None:
                verify_durable_verdict(verdict)
            else:
                verify_durable_verdict(verdict, reader=reader)
    except ProtocolError as error:
        return False, [f"durable-verdict: {error}"], None
    executor = verdict["author_runtime"] if human_approval else verdict["reviewer_runtime"]
    if runtime_credential["runtime"] != executor:
        return (
            False,
            ["runtime-identity: the executing runtime is not the carrier-bound reviewer"],
            None,
        )
    merger_runtime = runtime_credential["runtime"]
    # A reader-bound read names the reviewed base; the plain path reads the
    # tip of this pull request's base branch.
    declared = (authenticated_gates(verdict["work_object"], reader=reader,
                                    base_sha=verdict["base_sha"]) if reader is not None
                else authenticated_gates(verdict["work_object"]))
    jit = (gh_jit_snapshot(verdict, merger_runtime, declared, reader=reader) if reader is not None
           else gh_jit_snapshot(verdict, merger_runtime, declared))
    if human_approval:
        # Human consent replaces cross-runtime review, never a BLOCK. Scan
        # the whole history, including objections predating the approval.
        repo, number = _split_work_object(verdict["work_object"])
        observed_blocks = jit.get("later_blocks")
        _require(type(observed_blocks) is int and observed_blocks >= 0,
                 "unreadable previously observed BLOCK count")
        history_blocks = _later_block_count(
            verdict, _gh_json_all(f"repos/{repo}/issues/{number}/comments"), 0,
            tuple(jit.get("people", {}).get("objectors", ())),
        )
        # A comment disappearing between reads cannot erase an observed veto.
        jit["later_blocks"] = max(observed_blocks, history_blocks)
    allowed, failures = evaluate_gate_readings(
        verdict, jit, now or datetime.now(timezone.utc), human_approval=human_approval,
    )
    return allowed, failures, jit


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


def _scan_paren_body(command: str, start: int) -> tuple[str, int]:
    """From just past an opening ``(``, return ``(body, index-past-close)``.

    Parens are balanced with QUOTE awareness: a ``(`` or ``)`` inside single or
    double quotes is literal shell data, not a delimiter — so
    ``$(gh --body '(')`` closes at the real unquoted ``)`` and not the quoted
    one. A nested ``$(…)`` inside double quotes is itself balanced within that
    quoted span, so skipping quoted parens leaves the outer depth correct and
    ``$(echo "$(gh …)")`` still yields the whole inner text. Nested unquoted
    parens — ``$(cat <(gh …))`` — are counted normally. An unclosed group
    returns the remainder; the caller re-lexes and a malformed body simply
    yields no merge site.
    """
    depth = 1
    index = start
    quote: str | None = None
    length = len(command)
    while index < length:
        char = command[index]
        if quote == "'":
            if char == "'":
                quote = None
            index += 1
            continue
        if quote == '"':
            if char == "\\" and index + 1 < length:
                index += 2
                continue
            if char == '"':
                quote = None
            index += 1
            continue
        if char == "\\" and index + 1 < length:
            index += 2
            continue
        if char in "'\"":
            quote = char
            index += 1
            continue
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0:
                return command[start:index], index + 1
        index += 1
    return command[start:], index


def _scan_substitutions(command: str) -> tuple[list[str], list[str]]:
    """One level of substitution splitting — see ``_substitution_bodies``.

    - Command substitution ``$(…)`` / `` `…` `` executes when it is UNQUOTED or
      inside DOUBLE quotes, and is inert only inside single quotes. The body is
      returned verbatim — inner quotes preserved — so ``$(gh pr 'merge' 49)``
      re-lexes to the real ``gh pr merge 49``.
    - Process substitution ``<(…)`` / ``>(…)`` executes ONLY when unquoted; a
      ``<(…)`` inside double quotes is literal text (``echo "<(…)"``).

    Apostrophes inside double quotes are literal bytes, never a single-quote
    delimiter — that was the primary defect.
    """
    command_subs: list[str] = []
    process_subs: list[str] = []
    quote: str | None = None
    index = 0
    length = len(command)
    while index < length:
        char = command[index]
        if quote == "'":
            if char == "'":
                quote = None
            index += 1
            continue
        if quote == '"':
            if char == "\\" and index + 1 < length:
                index += 2
                continue
            if char == '"':
                quote = None
                index += 1
                continue
            if char == "$" and index + 1 < length and command[index + 1] == "(":
                body, index = _scan_paren_body(command, index + 2)
                command_subs.append(body)
                continue
            if char == "`":
                end = command.find("`", index + 1)
                if end == -1:
                    break
                command_subs.append(command[index + 1 : end])
                index = end + 1
                continue
            index += 1
            continue
        # Unquoted context.
        if char == "\\" and index + 1 < length:
            index += 2
            continue
        if char in "'\"":
            quote = char
            index += 1
            continue
        if char == "$" and index + 1 < length and command[index + 1] == "(":
            body, index = _scan_paren_body(command, index + 2)
            command_subs.append(body)
            continue
        if char == "`":
            end = command.find("`", index + 1)
            if end == -1:
                break
            command_subs.append(command[index + 1 : end])
            index = end + 1
            continue
        if char in "<>" and index + 1 < length and command[index + 1] == "(":
            body, index = _scan_paren_body(command, index + 2)
            process_subs.append(body)
            continue
        index += 1
    return command_subs, process_subs


def _substitution_bodies(command: str) -> tuple[list[str], list[str]]:
    """Command- and process-substitution bodies that EXECUTE, RECURSIVELY.

    Round-9 finding (nesting): a substitution body is itself shell text that may
    contain further substitutions — ``$(echo "$(gh …)")`` (nested command sub)
    and ``$(cat <(gh …))`` (a process sub inside a command sub) both really
    invoke the inner merge. Each captured body is re-scanned in its own fresh
    context and the nested bodies are flattened in. Bodies strictly shrink at
    each level, so the recursion terminates.

    Returns ``(command_substitution_bodies, process_substitution_bodies)``.
    """
    command_subs, process_subs = _scan_substitutions(command)
    nested_command: list[str] = []
    nested_process: list[str] = []
    for body in command_subs + process_subs:
        deeper_command, deeper_process = _substitution_bodies(body)
        nested_command.extend(deeper_command)
        nested_process.extend(deeper_process)
    return command_subs + nested_command, process_subs + nested_process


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
    {
        "--match-head-commit",
        "--body",
        "-b",
        "--body-file",
        "-F",
        "--subject",
        "-t",
        "--author-email",
        "-A",
    }
)
_GH_FLAGS_BOOLEAN = frozenset(
    {
        "--auto",
        "--disable-auto",
        "--admin",
        "--merge",
        "-m",
        "--squash",
        "-s",
        "--rebase",
        "-r",
        "--delete-branch",
        "-d",
        "--help",
        "-h",
        "--version",
    }
)
# Attached boolean value truthiness, as pflag's ParseBool reads it. Round-9
# finding 1: `--help=false` and `--disable-auto=false` are NOT help/cancel —
# the last occurrence wins, so `--disable-auto --disable-auto=false` is a real
# merge. Only a definite true exempts a merge; an unparseable value would make
# gh error rather than merge, so treating it as not-exempt is the safe side.
_BOOL_TRUE = frozenset({"true", "1", "t"})


def _attached_bool_true(value: str) -> bool:
    return value.strip().lower() in _BOOL_TRUE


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


# Unquoted pathname expansion (globbing): `*`, `?`, and `[...]` character
# classes all let the shell substitute filenames the parser never saw, exactly
# like brace expansion. `g[h]` can resolve to `gh`; `--body **/*(.On)` can
# expand into a later `--repo=other/repo`. Judged on the same quote-tracked
# view as braces, so a quoted literal glob stays harmless data.
_GLOB_EXPANSION = re.compile(r"[*?]|\[[^\]]*\]")


def _unquoted_text(command: str) -> str:
    """The command's characters that lie OUTSIDE quotes, escapes removed.

    Backslash escapes the next character everywhere except inside single
    quotes — including inside double quotes, where ``\\"`` is a literal quote
    that does NOT end the string. Round-9 finding 2: the previous walk only
    honoured escapes while unquoted, so an escaped quote inside ``"…"`` flipped
    the quote state and a later unquoted brace/glob expansion was scored as if
    it were quoted data. Retaining that lexical information is the whole point.
    """
    exposed: list[str] = []
    quote: str | None = None
    index = 0
    while index < len(command):
        char = command[index]
        if char == "\\" and quote != "'":
            index += 2
            continue
        if quote is None and char in "'\"":
            quote = char
        elif quote is not None and char == quote:
            quote = None
        elif quote is None:
            exposed.append(char)
        index += 1
    return "".join(exposed)


def _unquoted_brace_expansion(command: str) -> bool:
    """True when an argv-changing brace expansion appears outside quotes."""
    return _BRACE_EXPANSION.search(_unquoted_text(command)) is not None


def _unquoted_glob(command: str) -> bool:
    """True when an argv-changing pathname (glob) expansion appears unquoted."""
    return _GLOB_EXPANSION.search(_unquoted_text(command)) is not None


def _unquoted_glob_tokens(command: str, words: list[str]) -> frozenset[int]:
    """Indices, ALIGNED to ``words`` (the posix split), of tokens whose value
    is produced by an UNQUOTED glob.

    A second non-posix split keeps the quote characters, so ``"g[h]"`` (quoted,
    harmless) is distinguished from bare ``g[h]`` (an expansion). This is the
    only place the two are told apart at the token level; a bare-token scan
    cannot. If the two splits disagree in length the mapping is unreliable, so
    the empty set is returned — the coarse raw-text checks remain as backstop
    and nothing is authorised on the strength of a bad alignment.
    """
    try:
        raw = shlex.split(command, posix=False)
    except ValueError:
        return frozenset()
    if len(raw) != len(words):
        return frozenset()
    return frozenset(
        index for index, token in enumerate(raw) if _GLOB_EXPANSION.search(_unquoted_text(token))
    )


def _literal_separator_tokens(command: str, words: list[str]) -> frozenset[int]:
    """Indices, ALIGNED to ``words`` (the posix split), of separator tokens that
    were QUOTED and are therefore argument DATA at this parse level.

    Same idiom as ``_unquoted_glob_tokens``: a second non-posix split keeps the
    quote characters, so ``echo ';' gh …`` (the ``;`` is one of echo's literal
    arguments) is told apart from ``echo ; gh …`` (a real command boundary). The
    posix split erases that difference, and erasing it is the single defect
    behind both pinned round-9 failures — once as an over-refusal (a quoted ``;``
    put ``gh`` in command position, so an inert ``echo`` was denied) and once as
    a bypass (``eval``'s operand collection stopped at a quoted ``;``, so the
    operands ``eval`` really joins and re-parses were never inspected).

    Only a token that is EXACTLY a separator is reported; a word that merely
    contains one is left alone. If the two splits disagree in length the mapping
    is unreliable and the empty set is returned, which treats every separator as
    real at the CURRENT parse level. That is the over-refusing direction there,
    but it is NOT over-refusing everywhere: inside ``eval`` the same empty mask
    means quote alignment is unknown, so a quoted ``;`` is taken for a real
    boundary and can stop operand collection before the operands ``eval``
    actually joins are inspected. Adjacent quoted/unquoted fragments (``"x"y``)
    are one way the two splits diverge in length. This is a documented
    out-of-corpus fail-open residual, not a closed case.
    """
    try:
        raw = shlex.split(command, posix=False)
    except ValueError:
        return frozenset()
    if len(raw) != len(words):
        return frozenset()
    return frozenset(
        index
        for index, token in enumerate(words)
        if token in SEGMENT_SEPARATORS and raw[index] != token
    )


# Words that run another command, so the word after them is also a command
# name. `env` additionally accepts NAME=value assignments first.
_COMMAND_WRAPPERS = frozenset(
    {"command", "builtin", "exec", "env", "nohup", "sudo", "time", "nice", "stdbuf"}
)
# Round-9 finding 3: several wrappers carry options that take an OPERAND
# (`env -u NAME`, `sudo -u root`, `nice -n 10`, `stdbuf -o L`, `exec -a name`).
# Skipping the option but not its operand left the operand standing where the
# real executable should be, so the `gh` that followed was never in command
# position and the whole invocation was invisible. Each wrapper's operand-
# bearing options are listed — BOTH short and long aliases, since the grammar
# must compose across several options and nested wrappers — so the operand is
# consumed with the option and the loop lands exactly on the executable.
# Long-option long aliases per the installed `sudo(8)` manpage and the GNU
# coreutils/util-linux docs for env/nice/stdbuf/timeout.
_WRAPPER_OPTARG = {
    # env's -S/--split-string is deliberately NOT listed here. Its argument is
    # not a discardable operand like `-u NAME`: it is a command STRING the shell
    # splits and runs, with any trailing argv appended. Treating it as an operand
    # both HID a real merge (its `gh` payload was skipped with the option, so gh
    # never stood in command position) and mis-scored an inert `env -S echo
    # '<data>'` as indirection (skipping `echo` pushed the quoted data word into
    # command position). It is command-producing indirection, resolved by
    # `_split_string_commands` and refused per the shell-command-string boundary.
    "env": frozenset({"-u", "--unset", "-C", "--chdir", "-P"}),
    "sudo": frozenset(
        {
            "-u",
            "--user",
            "-g",
            "--group",
            "-C",
            "--close-from",
            "-D",
            "--chdir",
            "-h",
            "--host",
            "-p",
            "--prompt",
            "-R",
            "--chroot",
            "-r",
            "--role",
            "-t",
            "--type",
            "-T",
            "--command-timeout",
            "-U",
            "--other-user",
        }
    ),
    "nice": frozenset({"-n", "--adjustment"}),
    "stdbuf": frozenset({"-i", "--input", "-o", "--output", "-e", "--error"}),
    "exec": frozenset({"-a"}),
    "time": frozenset({"-o", "--output", "-f", "--format"}),
}
# env's command-producing option: `-S PAYLOAD`, `-SPAYLOAD`, `--split-string
# PAYLOAD`, `--split-string=PAYLOAD`. The separate-word spellings are matched by
# membership here; the attached spellings are matched by prefix in
# `_split_string_commands`.
_ENV_SPLIT_STRING = frozenset({"-S", "--split-string"})
# Documented BOOLEAN (no-operand) options per wrapper. Used ONLY to tell a
# genuinely unknown-arity option from a recognised boolean, so the fail-closed
# for ambiguous merge-bearing wrapper forms does not fire on a legitimate
# boolean spelling (`sudo -H gh pr merge`). Completeness here is not
# safety-critical: a boolean option skips one word and never displaces the
# executable, so a merge behind it still forms a site and returns its target;
# the set only refines the ambiguity signal.
_WRAPPER_BOOLEAN = {
    "sudo": frozenset(
        {
            "-A",
            "--askpass",
            "-b",
            "--background",
            "-E",
            "--preserve-env",
            "-e",
            "--edit",
            "-H",
            "--set-home",
            "-i",
            "--login",
            "-K",
            "--remove-timestamp",
            "-k",
            "--reset-timestamp",
            "-l",
            "--list",
            "-n",
            "--non-interactive",
            "-N",
            "--no-update",
            "-P",
            "--preserve-groups",
            "-S",
            "--stdin",
            "-s",
            "--shell",
            "-V",
            "--version",
            "-v",
            "--validate",
            "--help",
        }
    ),
    "env": frozenset(
        {"-i", "--ignore-environment", "-0", "--null", "-v", "--debug", "--version", "--help"}
    ),
    "nice": frozenset({"--help", "--version"}),
    "stdbuf": frozenset({"--help", "--version"}),
    "exec": frozenset({"-c", "-l"}),
    "time": frozenset({"-p", "--portability", "-v", "--verbose", "--version", "--help"}),
    "command": frozenset({"-p", "-v", "-V"}),
    "nohup": frozenset({"--help", "--version"}),
    "builtin": frozenset(),
}
# Round-9 finding 3: `FOO+=1 gh …` is a real assignment prefix — the shell
# appends and runs gh — so `+=` must be recognised alongside `=`, or the
# prefix stands where the executable should and gh is never seen.
_ENV_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*\+?=")
# Round-9 finding 5: shell reserved words and grouping tokens are not commands;
# the command is what FOLLOWS them. Without this, `! gh …`, `if gh …`,
# `while gh …` left gh out of command position and the invocation returned no
# decision at all. A reserved word keeps us in command position for the next
# word; any real merge that then appears is recognised and judged (a `;` in
# `if …; then …` is refused as shell complexity once the site is found).
_SHELL_RESERVED = frozenset(
    {
        "!",
        "if",
        "then",
        "elif",
        "else",
        "fi",
        "while",
        "until",
        "for",
        "in",
        "do",
        "done",
        "case",
        "esac",
        "select",
        "function",
        "{",
        "}",
        "[[",
        "]]",
        "((",
        "coproc",
    }
)


def _command_positions(
    words: list[str], literal_separators: frozenset[int] = frozenset()
) -> set[int]:
    """Indices that are in COMMAND position, not argument position.

    Round 6, finding 1: without this, any argument could stand for `pr` and
    the next for `merge`, so `git diff "$BASE" "$HEAD"` and `rg "$PATTERN"
    "$FILE"` were read as merge sites and then denied for not being gh. A
    globally installed hook must not deny ordinary read-only work; argument
    data is not a subcommand.

    Round-9 finding (quote context): ``literal_separators`` names the indices of
    separator tokens that were QUOTED (see ``_literal_separator_tokens``). A
    quoted ``;`` is one of the current command's arguments, not a boundary, so it
    must NOT re-enter command position — otherwise ``echo ';' gh pr merge 49``
    puts ``gh`` in command position and an inert echo is refused. The default is
    the empty set, which is the pre-existing behaviour: treat every separator as
    real.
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
            # Round-9 finding 5: a reserved word is not a command; the command
            # is what follows it. Stay in command position for the next word.
            if word in _SHELL_RESERVED:
                index += 1
                continue
            positions.add(index)
            wrapper = Path(word).name
            if wrapper in _COMMAND_WRAPPERS:
                optarg = _WRAPPER_OPTARG.get(wrapper, frozenset())
                index += 1
                # Round-9 finding 3 (composition): consume the WHOLE option run —
                # any number of options, each either operand-taking (skip its
                # operand too) or boolean (skip alone) — and land on the wrapped
                # executable. That executable may itself be a wrapper, which the
                # outer loop then re-enters, so nested wrappers compose
                # (`sudo --user root env -u X gh …`). No fixed lookahead.
                while index < len(words):
                    nxt = words[index]
                    if _ENV_ASSIGNMENT.match(nxt):
                        index += 1
                        continue
                    if nxt == "--":
                        index += 1
                        break  # end of wrapper options; next word is the command
                    if nxt.startswith("-"):
                        # An attached value (`--x=y`, `-n10`) is self-contained.
                        # A known operand option (short or long alias) consumes
                        # the next word too, so the real executable after
                        # `env -u FOO` / `sudo --user root` is not mistaken for
                        # the operand. Every documented operand option of these
                        # wrappers is enumerated in _WRAPPER_OPTARG, so any other
                        # option is treated as boolean (skip alone). That is the
                        # safe default: a missed OPERAND option would only hide
                        # gh (a conservative None), whereas failing closed on any
                        # unenumerated option would over-refuse legitimate
                        # boolean-option merges (`sudo -H gh pr merge`) — which
                        # the review forbids. Composition and nested wrappers are
                        # handled by consuming the whole option run and letting
                        # the outer loop re-enter on the wrapped executable.
                        if "=" in nxt:
                            index += 1
                            continue
                        if nxt in optarg:
                            index += 2
                            continue
                        index += 1
                        continue
                    break  # the wrapped executable (possibly another wrapper)
                continue
            expect_command = False
            index += 1
            continue
        if index not in literal_separators and (
            word in SEGMENT_SEPARATORS or any(sep in word for sep in SEGMENT_SEPARATORS)
        ):
            expect_command = True
        index += 1
    return positions


def _wrapper_grammar_ambiguous(words: list[str]) -> bool:
    """True when a wrapper's option run carries an option of UNKNOWN arity.

    An option is resolvable when it is a documented operand option
    (``_WRAPPER_OPTARG``), a documented boolean (``_WRAPPER_BOOLEAN``), or an
    attached ``--opt=value`` form. Anything else after a wrapper leaves us
    unable to tell whether the next word is its operand or the executable — the
    caller fails closed for a merge-bearing form rather than guess. Mirrors the
    wrapper walk in ``_command_positions`` but reports resolvability instead of
    positions; it never authorises anything.
    """
    index = 0
    expect_command = True
    while index < len(words):
        word = words[index]
        if expect_command:
            if _ENV_ASSIGNMENT.match(word) or word in _SHELL_RESERVED:
                index += 1
                continue
            wrapper = Path(word).name
            if wrapper in _COMMAND_WRAPPERS:
                optarg = _WRAPPER_OPTARG.get(wrapper, frozenset())
                boolean = _WRAPPER_BOOLEAN.get(wrapper, frozenset())
                index += 1
                while index < len(words):
                    nxt = words[index]
                    if _ENV_ASSIGNMENT.match(nxt):
                        index += 1
                        continue
                    if nxt == "--":
                        index += 1
                        break
                    if nxt.startswith("-"):
                        if "=" in nxt:
                            index += 1
                            continue
                        if nxt in optarg:
                            index += 2
                            continue
                        if nxt in boolean:
                            index += 1
                            continue
                        # An attached short-operand cluster (`-uroot` == `-u
                        # root`) is self-contained and resolvable, not ambiguous.
                        if len(nxt) > 2 and not nxt.startswith("--") and nxt[:2] in optarg:
                            index += 1
                            continue
                        return True  # unknown arity — unresolvable
                    break
                continue
            expect_command = False
            index += 1
            continue
        if word in SEGMENT_SEPARATORS or any(sep in word for sep in SEGMENT_SEPARATORS):
            expect_command = True
        index += 1
    return False


# GNU `env --split-string` backslash escapes that map to a literal character
# INSIDE the current argument (they do not split). `\_` is handled separately
# because env treats it as an argument SEPARATOR, not a literal.
_ENV_S_ESCAPES = {
    "t": "\t",
    "n": "\n",
    "r": "\r",
    "f": "\f",
    "v": "\v",
    "#": "#",
    "$": "$",
    '"': '"',
    "'": "'",
    "\\": "\\",
    "c": "",
}
# env's -S splitter treats ALL ASCII whitespace as an (unquoted) argument
# separator — space, tab, newline, carriage-return, form-feed, vertical-tab —
# not only space/tab. `gh\npr\nmerge` (literal control chars) is a real
# `gh pr merge`; scanning only " \t" folded it into one inert token (fail-open).
_ENV_S_WHITESPACE = " \t\n\r\f\v"


def _env_split_string(payload: str) -> list[str]:
    """Split an env ``--split-string`` payload the way GNU env does, not shlex.

    The difference that matters for recognition: env treats ``\\_`` as an ARGUMENT
    SEPARATOR (a word boundary), so ``gh\\_pr\\_merge`` is three words ``gh pr
    merge`` — while ``shlex.split`` folds it into the single token ``gh_pr_merge``
    and hides the merge (a fail-open). env otherwise splits on unquoted blanks,
    honours single/double quotes, and applies its own backslash escapes. Values
    whose static form is unknown (``$``/``${…}`` expansion) are kept verbatim in
    the token, so a name-bearing slot stays unreadable and the caller refuses
    rather than guesses. This models splitting only; it never executes anything
    and never expands a variable.
    """
    args: list[str] = []
    current: list[str] = []
    started = False  # whether the current argument has begun (may be empty)
    quote: str | None = None
    index = 0
    length = len(payload)
    while index < length:
        char = payload[index]
        if quote == "'":
            if char == "'":
                quote = None
            else:
                current.append(char)
            index += 1
            continue
        if quote == '"':
            if char == '"':
                quote = None
                index += 1
                continue
            if char == "\\" and index + 1 < length:
                # env decodes its backslash escapes INSIDE double quotes too, so
                # `"gh\_pr\_merge"` becomes the single arg "gh pr merge" (the `\_`
                # is a literal space, not a separator — double quotes group), and
                # a downstream `bash -c` then splits it into a real merge. `\c`
                # stops; other escapes map to their character; an unknown escape
                # keeps the backslash literal.
                nxt = payload[index + 1]
                if nxt == "_":
                    current.append(" ")
                elif nxt == "c":
                    break
                elif nxt in _ENV_S_ESCAPES:
                    current.append(_ENV_S_ESCAPES[nxt])
                else:
                    current.append("\\")
                    current.append(nxt)
                started = True
                index += 2
                continue
            current.append(char)
            started = True
            index += 1
            continue
        # Unquoted context.
        if char in _ENV_S_WHITESPACE:
            if started:
                args.append("".join(current))
                current = []
                started = False
            index += 1
            continue
        if char == "#" and not started:
            # env treats an unquoted `#` that begins a word as a comment to the
            # end of the string, so `env -S 'gh # ignored' pr merge` runs
            # `gh pr merge` — the comment is discarded, not fed to gh as an arg.
            break
        if char in "'\"":
            quote = char
            started = True
            index += 1
            continue
        if char == "\\" and index + 1 < length:
            nxt = payload[index + 1]
            if nxt == "_":
                # env's argument separator — a word boundary, not a literal.
                if started:
                    args.append("".join(current))
                    current = []
                    started = False
                index += 2
                continue
            if nxt == "c":
                # env's `\c` STOPS processing and discards the rest of the
                # string, so `env -S 'gh\c ignored' pr merge` runs `gh pr merge`.
                break
            current.append(_ENV_S_ESCAPES.get(nxt, nxt))
            started = True
            index += 2
            continue
        current.append(char)
        started = True
        index += 1
    if started:
        args.append("".join(current))
    return args


def _split_string_commands(words: list[str]) -> list[list[str]]:
    """Effective command word-lists produced by env's ``--split-string``.

    ``env -S PAYLOAD`` (and ``-SPAYLOAD`` / ``--split-string=PAYLOAD``) does not
    treat PAYLOAD as a discardable operand the way ``-u NAME`` is treated: env
    splits PAYLOAD into words with its OWN rules (``_env_split_string``, not
    shlex) and runs them, with any argv that trails the env invocation appended.
    So the command that actually executes is ``env_split(PAYLOAD) + TRAILING``.
    The payload may carry only the executable (``env -S gh pr merge`` →
    ``env_split("gh") == ["gh"]``, with ``pr merge`` trailing), the whole
    invocation (``env -S 'gh pr merge 49'``), or an escape-fused form env splits
    but shlex would fold (``env -S gh\\_pr\\_merge`` → ``["gh", "pr", "merge"]``).

    Command-producing wrappers compose, so the leading wrapper options (``sudo
    -u root``, env's own assignments, other operand/boolean options) are resolved
    exactly as ``_command_positions`` resolves them, and only env's split-string
    is treated as command-producing rather than as an operand.

    Each reconstruction is returned as ``["env", *env_split(PAYLOAD), *TRAILING]``
    — a fresh ``env`` invocation — because env RE-PROCESSES the split words as its
    OWN argv: option first, then command. So ``env -S '-u X gh' pr merge`` runs
    ``gh pr merge`` (the ``-u X`` is env's option, not the command), and the
    caller must resolve it as env would, not treat ``-u`` as the executable. The
    reconstruction is a FLAT argv env execs directly; judge it with
    ``_argv_merges`` (no ``;`` operators, no substitutions), never by re-parsing
    it as a shell string.
    """
    results: list[list[str]] = []
    index = 0
    expect_command = True
    while index < len(words):
        word = words[index]
        if not expect_command:
            if word in SEGMENT_SEPARATORS or any(sep in word for sep in SEGMENT_SEPARATORS):
                expect_command = True
            index += 1
            continue
        if _ENV_ASSIGNMENT.match(word) or word in _SHELL_RESERVED:
            index += 1
            continue
        wrapper = Path(word).name
        if wrapper not in _COMMAND_WRAPPERS:
            expect_command = False
            index += 1
            continue
        optarg = _WRAPPER_OPTARG.get(wrapper, frozenset())
        is_env = wrapper == "env"
        index += 1
        while index < len(words):
            nxt = words[index]
            if _ENV_ASSIGNMENT.match(nxt):
                index += 1
                continue
            if nxt == "--":
                index += 1
                break
            if nxt.startswith("-"):
                if is_env:
                    # Command-producing split-string, not an ordinary operand.
                    payload = None
                    trailing_start = index + 1
                    if nxt in _ENV_SPLIT_STRING:
                        if index + 1 < len(words):
                            payload = words[index + 1]
                            trailing_start = index + 2
                    elif nxt.startswith("-S") and len(nxt) > 2:
                        payload = nxt[2:]
                    elif nxt.startswith("--split-string="):
                        payload = nxt[len("--split-string=") :]
                    if payload is not None:
                        # env splits the payload with ITS OWN rules, not shlex —
                        # `\_` is a separator, so `gh\_pr\_merge` is three words.
                        # Prepend `env`: the split words are env's continued argv,
                        # re-processed as option-then-command (`-S '-u X gh'`).
                        effective = ["env", *_env_split_string(payload), *words[trailing_start:]]
                        if len(effective) > 1:
                            results.append(effective)
                        # The split-string consumes the remainder of this
                        # segment; nothing more to resolve here.
                        return results
                if "=" in nxt:
                    index += 1
                    continue
                if nxt in optarg:
                    index += 2
                    continue
                index += 1
                continue
            break  # the wrapped executable (possibly another wrapper) — re-enter
    return results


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


def _merge_sites(
    words: list[str],
    glob_tokens: frozenset[int] = frozenset(),
    literal_separators: frozenset[int] = frozenset(),
) -> list[dict]:
    """Every position in argv that is shaped like a ``pr merge`` invocation.

    Scanning forward from each candidate executable handles both inherited
    flag positions — ``gh --repo o/r pr merge`` and ``gh pr --repo o/r
    merge`` — which are equally valid CLI and were both invisible before.
    A site is recorded whenever the verb resolves to ``merge`` OR cannot be
    resolved at all; the caller decides what to do about an executable or
    verb it cannot read.

    Round-9 finding 3 (continued): ``glob_tokens`` names the token indices
    carrying an UNQUOTED pathname (glob) expansion — ``g[h]``, ``p[r]``,
    ``m[e]rge`` — which the shell can expand into a real executable/subcommand/
    verb. Those slots are treated as unresolved so the site is recorded and the
    caller refuses it, exactly as it does for ``$()``-spliced slots. The set is
    quote-aware (see ``_unquoted_glob_tokens``), so a quoted ``"g[h]"`` is not a
    glob and stays a harmless literal.

    ``literal_separators`` carries the same kind of quote context for separator
    tokens (see ``_literal_separator_tokens``) and is forwarded to
    ``_command_positions``, so a quoted ``;`` does not open a new command slot.
    """
    # Keyed by the verb's position: one verb is one invocation, however many
    # candidate executables happen to precede it. Scanning forward from every
    # word means a flag VALUE sitting just before `pr` — the o/r in
    # `gh --repo o/r pr merge` — also looks like an executable, and counting
    # those separately made one ordinary command look like two.
    by_verb: dict[int, dict] = {}
    positions = _command_positions(words, literal_separators)
    for start in range(len(words)):
        if start not in positions:
            continue
        # A LITERAL executable that is not gh is definitively not a gh
        # invocation, whatever follows it. Only gh itself, or a name we
        # cannot read, can begin one. This is what keeps `rg "$A" "$B"` from
        # being interpreted as `rg <pr> <merge>`.
        executable = words[start]
        exec_unresolved = _unreadable(executable) or start in glob_tokens
        if not exec_unresolved and Path(executable).name != "gh":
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
        sub_unresolved = _unreadable(subcommand) or cursor in glob_tokens
        if _decomposed(subcommand) != "pr" and not sub_unresolved:
            continue
        cursor, mid, unknown_mid = _scan_flags(words, cursor + 1)
        if cursor >= len(words):
            continue
        verb = words[cursor]
        unresolved = _unreadable(verb) or cursor in glob_tokens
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


# Interpreters whose ``-c`` operand is a shell command STRING (bash -c "…").
_DASH_C_INTERPRETERS = frozenset({"bash", "sh", "zsh", "dash", "ksh", "fish"})

_MAX_RECURSION_DEPTH = 8


# A short-option cluster CONTAINING ``-c`` (``-c``, ``-xc``, ``-ce``, ``-ec`` …).
# bash's ``-c`` is a flag, so ``c`` need NOT be last in the cluster; the command
# string is the NEXT operand regardless of the other letters around it.
_DASH_C_FLAG = re.compile(r"-[A-Za-z]*c[A-Za-z]*")


def _interpreter_string_merges(
    words: list[str], depth: int, literal_separators: frozenset[int] = frozenset()
) -> bool:
    """True when a ``bash``/``sh`` interpreter with ``-c STRING`` carries a STRING
    that itself invokes a merge.

    The command string is a shell command in its own right, so it is recursed
    into with SHELL semantics. This recognises ``env -S 'bash -c "gh pr merge"'``
    once env's reconstruction lands ``bash -c …`` at the executable, a short
    cluster containing ``-c`` (``-xc``, ``-ce`` — next-word operand), and an
    attached ``-c'STRING'`` (special/space chars after ``-c``). The top-level
    bash -c boundary is also handled in ``merge_target_from_hook``.

    ``literal_separators`` is the quote context for separator tokens: an
    interpreter sitting after a QUOTED ``;`` is echo's argument data, not a
    command, so it must not gain command position. The operand scan still stops
    at any separator, quoted or not — a quoted ``;`` reaching the interpreter is
    its first non-flag operand, which ends the option run either way.
    """
    for start in sorted(_command_positions(words, literal_separators)):
        if Path(words[start]).name not in _DASH_C_INTERPRETERS:
            continue
        index = start + 1
        while index < len(words):
            word = words[index]
            if word in SEGMENT_SEPARATORS:
                break
            if _DASH_C_FLAG.fullmatch(word):  # a short cluster containing -c
                if index + 1 < len(words) and _shell_command_merges(words[index + 1], depth + 1):
                    return True
                break
            if word.startswith("-c") and len(word) > 2 and "=" not in word:
                if _shell_command_merges(word[2:], depth + 1):  # attached -c'STR'
                    return True
                break
            if word.startswith("-"):
                index += 1
                continue
            break  # first non-flag operand of a non -c interpreter run
    return False


def _eval_operand_merges(
    words: list[str], depth: int, literal_separators: frozenset[int] = frozenset()
) -> bool:
    """True when an ``eval`` in command position runs a merge.

    ``eval a b c`` joins its operands with spaces and executes the result as a
    shell command, so ``eval gh pr merge 49`` runs ``gh pr merge 49``. This
    preserves the established eval refusal boundary in a RECURSIVE shell context
    (``bash -c 'eval gh pr merge …'``): only when ``eval`` is genuinely the
    command (command position, not an argument to ``echo``) are its operands
    joined and inspected under the same recogniser. No payload is executed.

    Round-9 finding (eval re-parse): a QUOTED separator among the operands is
    data at THIS parse level but becomes syntax one level down, because ``eval``
    joins every operand and re-parses the result. ``eval echo ';' 'gh pr merge
    49'`` really runs ``echo ; gh pr merge 49``. Stopping operand collection at
    that quoted ``;`` inspected only ``echo`` and returned no decision while the
    merge executed — a fail-open. ``literal_separators`` therefore keeps quoted
    separators IN the operand run; the join hands them to
    ``_shell_command_merges``, where — now genuinely unquoted — they are read as
    the boundaries eval's re-parse makes them. An UNQUOTED separator still ends
    the operand run: it terminates the eval command itself.
    """
    for start in sorted(_command_positions(words, literal_separators)):
        if Path(words[start]).name != "eval":
            continue
        operand: list[str] = []
        index = start + 1
        while index < len(words):
            word = words[index]
            if word in SEGMENT_SEPARATORS and index not in literal_separators:
                break
            operand.append(word)
            index += 1
        if operand and _shell_command_merges(" ".join(operand), depth + 1):
            return True
    return False


def _skip_wrapper_run_flat(words: list[str], index: int, wrapper: str) -> int:
    """From a command wrapper at ``index`` in a FLAT argv, skip its option run
    (operands and booleans) and return the index of the wrapped executable.

    Mirrors the option-consuming inner loop of ``_command_positions`` but for a
    single flat command — there is no ``;`` to re-enter command position. env's
    split-string is resolved separately by ``_split_string_commands`` before this
    is reached, so here an unrecognised ``-flag`` is skipped alone.
    """
    optarg = _WRAPPER_OPTARG.get(wrapper, frozenset())
    index += 1
    while index < len(words):
        nxt = words[index]
        if _ENV_ASSIGNMENT.match(nxt):
            index += 1
            continue
        if nxt == "--":
            return index + 1
        if nxt.startswith("-"):
            if "=" in nxt:
                index += 1
                continue
            if nxt in optarg:
                index += 2
                continue
            index += 1
            continue
        return index
    return index


def _argv_merges(words: list[str], depth: int = 0) -> bool:
    """True if a program exec'd with this FLAT argv invokes ``gh pr merge``.

    A flat argv (what env execs after ``-S`` reconstruction) runs ONE program
    with NO shell: no ``;`` operators, no ``$()``/``<()`` substitutions, no
    globbing — every word after the executable is a literal argument. So a
    literal ``;`` handed to ``echo`` is an argument, never a separator. This:

    * resolves a nested ``env -S`` (``_split_string_commands`` → recurse), so
      ``env -S 'env -S "gh pr merge"'`` and the ``-u X`` reinsertion are seen;
    * resolves leading assignments and command wrappers to the real executable;
    * for a ``bash``/``sh`` ``-c`` interpreter, recurses the command string with
      SHELL semantics (``_interpreter_string_merges``);
    * otherwise reports a merge only when the resolved executable itself begins
      the ``gh pr merge`` site (start-of-argv), so a ``;``/``gh`` sitting in
      ``echo``'s arguments never counts.
    """
    if depth > _MAX_RECURSION_DEPTH:
        return True
    if not words:
        return False
    # A nested env split-string inside this argv (env re-exec'ing env).
    for effective in _split_string_commands(words):
        if _argv_merges(effective, depth + 1):
            return True
    # Resolve leading assignments and wrappers to the executable.
    index = 0
    while index < len(words):
        word = words[index]
        if _ENV_ASSIGNMENT.match(word):
            index += 1
            continue
        name = Path(word).name
        if name not in _COMMAND_WRAPPERS:
            break
        index = _skip_wrapper_run_flat(words, index, name)
    else:
        return False
    if index >= len(words):
        return False
    if Path(words[index]).name in _DASH_C_INTERPRETERS:
        return _interpreter_string_merges(words[index:], depth)
    # A flat single command: it merges only if the resolved executable itself
    # begins the site. Spurious sites after a literal separator (``echo ; gh``)
    # start past position 0 in the slice and are rejected.
    return any(site["start"] == 0 for site in _merge_sites(words[index:]))


def _shell_command_merges(command: str, depth: int = 0) -> bool:
    """True if a SHELL executing ``command`` would invoke ``gh pr merge``.

    One recursive recogniser shared by the reconstruction and substitution
    paths, so a merge cannot hide by NESTING one command-producing form inside
    another. As a shell command string it accounts for:

    * a direct or wrapper-nested merge site, in any ``;``-separated segment
      (``_merge_sites``);
    * ``env --split-string`` reconstructed with env's OWN splitter, judged as the
      FLAT argv env execs (``_argv_merges`` — never re-parsed for ``;``/``$()``);
    * an interpreter command string (``bash -c "gh pr merge …"``, incl. a short
      cluster ``-ce``/``-xc``);
    * an ``eval`` in command position whose joined operands run a merge
      (``bash -c 'eval gh pr merge …'``); and
    * an EXECUTING ``$(…)``/``<(…)`` whose body itself merges — including a body
      that is itself an ``env -S`` form (``$(env -S 'gh pr merge' …)``).

    Inert data — single-quoted substitutions, an ``echo`` payload — is not a
    merge. Recursion is bounded and fails closed on pathological depth. This
    inspects only; it never executes a command or expands a variable.
    """
    if depth > _MAX_RECURSION_DEPTH:
        return True  # pathological nesting — refuse rather than guess
    try:
        words = shlex.split(command)
    except ValueError:
        return False
    if not words:
        return False
    # Quote context is recovered ONCE per parse level and threaded, exactly as
    # the glob mask already is: which separators were quoted is a property of
    # this command STRING, and it is lost the moment `words` alone is passed on.
    literal_separators = _literal_separator_tokens(command, words)
    if _merge_sites(words, _unquoted_glob_tokens(command, words), literal_separators):
        return True
    for effective in _split_string_commands(words):
        if _argv_merges(effective, depth + 1):
            return True
    if _interpreter_string_merges(words, depth, literal_separators):
        return True
    if _eval_operand_merges(words, depth, literal_separators):
        return True
    command_subs, process_subs = _substitution_bodies(command)
    for body in command_subs + process_subs:
        if body.strip() and _shell_command_merges(body, depth + 1):
            return True
    return False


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


def _refuse_executing_substitution_merges(command: str) -> None:
    """Refuse when an EXECUTING command/process substitution itself merges.

    The outer shell evaluates ``$(…)``/`` `…` `` (unquoted or double-quoted) and
    ``<(…)``/``>(…)`` (unquoted only) BEFORE running the surrounding command, so
    the merge inside one really runs even when the visible command is inert —
    ``env -S echo "$(gh pr merge …)"`` and ``env -S cat <(gh pr merge …)`` both
    merge. ``_substitution_bodies`` tracks lexical context exactly, so a
    single-quoted ``'$(gh pr merge …)'`` yields no executing body and is left
    alone, and each body is re-lexed in its own fresh context (round-9 findings
    on nesting and inner quoting). The body is judged by the full recursive
    recogniser, not a flat site scan, so a body that is itself an ``env -S`` form
    — ``$(env -S 'gh pr merge' …)`` — is still caught. This inspects only.
    """
    command_subs, process_subs = _substitution_bodies(command)
    for bodies, why in (
        (command_subs, "command substitution that itself invokes a merge"),
        (process_subs, "process substitution that itself invokes a merge"),
    ):
        for body in bodies:
            if body.strip() and _shell_command_merges(body):
                raise ProtocolError(
                    f"merge command contains a {why}; invoke the merge as a single plain command"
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
    # /usr/local/bin/gh is gh. Compare on the basename. Glob-bearing structural
    # slots (executable/subcommand/verb) are marked so a site still forms and is
    # refused; the mapping is quote-aware so quoted literals are untouched.
    glob_tokens = _unquoted_glob_tokens(command, words)
    # Same quote recovery for separators: a `;` that was quoted is one command's
    # argument, not a boundary, so it must not put the next word in command
    # position. Without this, `env -S echo ';' gh pr merge 49` — which echo
    # prints and never executes — was refused, and so was any diagnostic or
    # message that merely quoted the phrase after a separator.
    literal_separators = _literal_separator_tokens(command, words)
    starts = _merge_sites(words, glob_tokens, literal_separators)
    # env --split-string (-S) is command-producing indirection: its operand is a
    # command string ENV ITSELF splits (not shlex — see `_env_split_string`) and
    # runs, with any trailing argv appended, so `env -S 'gh pr merge …'`,
    # `env -S gh pr merge …`, `env -S gh\_pr\_merge …`, a nested `env -S`/`bash -c`
    # payload, or a reinserted `-u` option all execute a merge the flat argv scan
    # cannot see. When a split-string form is present, decide over the WHOLE
    # command with the recursive recogniser rather than short-circuiting: an
    # executing `$(…)`/`<(…)` around the (possibly inert) env command is refused
    # with its own message first; then any merge anywhere in the command — the
    # env reconstruction, a `bash -c`, or a plain `gh pr merge` in another
    # `;`-segment — is refused. Only a genuinely inert whole command (no merge in
    # any segment) yields no decision, so a real merge before/after the env part
    # is never swallowed (the earlier blanket early-return regressed exactly that).
    if _split_string_commands(words):
        _refuse_executing_substitution_merges(command)
        if _shell_command_merges(command):
            raise ProtocolError(
                "merge through a shell command string is not JIT-safe; invoke the merge directly"
            )
        return None
    if len(starts) != 1:
        # The phrase matched the raw string but is not an argv sequence, so
        # this is not an invocation. Denying here blocked prose, grep
        # patterns and coordination messages that merely mention the
        # command — including an outage report about this gate, and the
        # command that authored this fix. Indirection through a shell is
        # still refused: there the phrase really is a command being run.
        within_one_word = any(re.search("\\bgh\\s+pr\\s+merge\\b", word) for word in words)
        spans_words = re.search("\\bgh\\s+pr\\s+merge\\b", " ".join(words)) is not None
        command_slots = _command_positions(words, literal_separators)
        # Indirection through an interpreter that runs a command STRING
        # (`bash -c "…"`, `eval "…"`) hides the merge inside one argument the
        # argv scan cannot read. (`env --split-string`/`-S` is the same hazard
        # but is resolved earlier, above, by reconstructing its payload+trailing
        # argv — it never reaches here.) Round-9 finding: key this on the
        # RESOLVED executable (the last command-position word, after wrapper
        # resolution), NOT on the raw first word. `env -u X … echo '$(gh pr
        # merge)' pr` has env in command position too, but env there is a plain
        # WRAPPER around an inert echo — the resolved executable is echo, so it
        # is not indirection. It is refused only if the resolved command is an
        # interpreter, or is itself a single word that carries the whole phrase.
        resolved = max(command_slots) if command_slots else None
        resolved_word = words[resolved] if resolved is not None else ""
        resolved_indirects = Path(resolved_word).name in SHELL_INDIRECTION or bool(
            re.search(r"\bgh\s+pr\s+merge\b", resolved_word)
        )
        if within_one_word and resolved_indirects:
            raise ProtocolError(
                "merge through a shell command string is not JIT-safe; invoke the merge directly"
            )
        # Only when a gh actually stands in COMMAND position. Without that,
        # `echo gh pr merge` matched the joined phrase and was denied, though
        # it merges nothing — the phrase appearing in argument data is prose.
        gh_in_command_position = any(Path(words[index]).name == "gh" for index in command_slots)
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
        # Round-9 finding 5: lexical context decides what actually executes.
        # Command substitution `$(…)`/`` `…` `` executes when unquoted or inside
        # double quotes, but NOT inside single quotes — so `echo '$(gh pr merge
        # 49)'` is inert while `echo "$(gh pr merge 49)"` runs. Process
        # substitution `<(…)`/`>(…)` executes only when UNQUOTED — so
        # `echo "<(gh pr merge …)"` is literal text. `_substitution_bodies`
        # tracks that context exactly and returns each body verbatim, so the
        # inner command re-lexes correctly (`$(gh pr 'merge' 49)` → real merge).
        _refuse_executing_substitution_merges(command)
        # Round-9 finding 4: an unquoted pathname (glob) expansion in an
        # executable/subcommand/verb slot can resolve to `gh`/`pr`/`merge`, so
        # no site was found yet the command can still execute a merge. The
        # primary handling marks those slots in `_merge_sites` (via
        # `glob_tokens`) so a site forms and is refused; this is the fallback
        # for when the quote-aware token mapping could not align. Refuse only
        # when the command is shaped like a pr-merge AND either the glob is in a
        # command-position word, or a literal `gh` stands in command position
        # (so a glob elsewhere is in the sub/verb slot that hid the site). That
        # keeps `g[h] --version` and `echo pr merge *.txt` from being refused,
        # and quoted globs (preserved by `_unquoted_glob`) stay harmless.
        merge_shaped = head_flag or (
            "pr" in words and any(_decomposed(word) == "merge" for word in words)
        )
        glob_in_command_position = any(
            _GLOB_EXPANSION.search(words[position]) for position in command_slots
        )
        gh_literal_in_command = any(
            Path(words[position]).name == "gh" for position in command_slots
        )
        structural_glob = _unquoted_glob(command) and (
            glob_in_command_position or gh_literal_in_command
        )
        _require(
            not (structural_glob and merge_shaped),
            "merge command contains an unquoted pathname expansion (glob) in a "
            "command/subcommand/verb slot that can resolve to a gh invocation; "
            "invoke the merge as a single plain command",
        )
        # Round-9 finding 3 (fail-closed, per review): a wrapper option run whose
        # arity we genuinely cannot resolve — an option in NEITHER the documented
        # operand set NOR the documented boolean set — leaves us unable to tell
        # whether the next word is its operand or the executable. When that
        # ambiguity coincides with a merge-bearing command that names `gh` yet no
        # site formed, fail closed rather than return None. A known operand run
        # (`sudo -u root echo …`) is NOT ambiguous, so an inert wrapped echo is
        # not refused; and a merge whose gh DID resolve to command position never
        # reaches here (it formed a site).
        gh_word_present = any(Path(word).name == "gh" for word in words)
        _require(
            not (
                _wrapper_grammar_ambiguous(words)
                and merge_shaped
                and gh_word_present
                and not gh_literal_in_command
            ),
            "merge-bearing command routes gh through a wrapper option whose arity "
            "cannot be resolved; invoke the merge as a single plain command",
        )
        # A command substitution runs a command of its own, whatever the outer
        # word is. So a substitution anywhere also counts as suspect for the
        # backstop below, even when the outer executable is a literal non-gh
        # name. Round-9 finding (fallback lexical context): this must use the
        # QUOTE-AWARE result, not a literal `"$("`/backtick byte scan — else
        # `echo '$(gh pr merge 49)' pr` (single-quoted, INERT data, with a
        # trailing `pr` word) was refused as an unresolvable word. A substitution
        # only counts when it actually executes (unquoted or double-quoted).
        command_subs, process_subs = _substitution_bodies(command)
        has_executing_substitution = bool(command_subs or process_subs)
        command_word_suspect = (
            any(
                _unreadable(words[index]) or Path(words[index]).name == "gh"
                for index in command_slots
            )
            or has_executing_substitution
        )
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
    # Round-9 finding 4: an unquoted glob in an argument (`--body **/*(.On)`)
    # can expand into a later `--repo=other/repo`, so shlex's argv is not the
    # one gh receives — same hazard as brace expansion. Quoted globs are data.
    _require(
        not _unquoted_glob(command),
        "merge command contains an unquoted pathname expansion (glob), which can "
        "change the argv gh receives; invoke the merge as a single plain command",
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
    repo = None
    number = None
    positionals: list[str] = []
    matched_head = None
    # Round-9 finding 1: classification is arity-aware and last-write-wins, in
    # ONE pass, so a `--help`/`--disable-auto`/`--auto` that is really the VALUE
    # of `--body`/`--subject` never exempts or blocks the merge, and the
    # attached `=false` form of a boolean is honoured. The naive "is this word
    # anywhere in the tail" scans this replaces read flag values as flags.
    help_effective = False
    disable_effective = False
    auto_seen = False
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
                elif key in ("--help", "-h"):
                    help_effective = _attached_bool_true(value)
                elif key == "--disable-auto":
                    disable_effective = _attached_bool_true(value)
                elif key == "--auto":
                    auto_seen = True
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
            # Bare boolean flag; the last occurrence wins for the classifiers.
            if word in ("--help", "-h"):
                help_effective = True
            elif word == "--disable-auto":
                disable_effective = True
            elif word == "--auto":
                auto_seen = True
            index += 1
            continue
        positionals.append(word)
        if number is None:
            number = word
        index += 1
    # Round 8, finding 4: classify before applying merge prerequisites.
    # `gh pr merge --help` prints help and merges nothing. `--disable-auto`
    # CANCELS a scheduled auto-merge — refusing it for lack of a PASS blocks a
    # safety-reducing operation, which makes the gate the hazard. Both are read
    # arity-aware above, so only a real (not value-positioned) flag exempts.
    if help_effective:
        return None
    if disable_effective:
        return None
    # Round 5, finding 3 / Round 9 finding 1: `--auto` in any spelling
    # (`--auto`, `--auto=true`, `--auto=false`) is refused as not-JIT-safe when
    # it is a real flag, but an `--auto` that is the VALUE of another flag is
    # consumed above and never reaches here.
    _require(not auto_seen, "scheduled --auto merges are not JIT-safe")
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
    _require(
        matched_head is not None and COMMIT_SHA_RE.fullmatch(matched_head) is not None,
        "merge hook requires --match-head-commit with a full SHA",
    )
    return repo, int(number), matched_head


def latest_pass_verdict(work_object: str, reviewer_runtime: str, *, reader: GateReader | None = None) -> dict:
    """Load the newest canonical PASS carrier for one work object."""
    repo, number = _split_work_object(work_object)
    candidates: list[tuple[int, dict]] = []
    history = reader.comments() if reader is not None else _gh_json_all(f"repos/{repo}/issues/{number}/comments")
    for comment in history:
        # Only eligible carriers participate in discovery/ranking. Otherwise
        # an untrusted canonical PASS can outrank a genuine one and deny work
        # when verification later rejects its author. Eligibility is not
        # authentication: the selected trusted carrier is still verified,
        # including edits, without falling back to an older trusted PASS.
        user = comment.get("user")
        if not isinstance(user, dict) or user.get("login") not in TRUSTED_COMMENT_AUTHORS:
            continue
        lines = _verdict_lines(str(comment.get("body", "")), refuse_malformed=False)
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
    selected = max(candidates, key=lambda item: item[0])[1]
    if reader is not None:
        reader.remember_carrier(selected, history)
    return selected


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


_GATE_REMEDIES = {
    "tuple-unchanged": (
        "Reviewer: re-read the live head and base; obtain a new review for changed "
        "code, or verify an eligible base carry-forward before retrying."
    ),
    "mergeable": (
        "Author: check that the PR is still open and applicable, then resolve "
        "conflicts or wait for GitHub to compute mergeability; the reviewer must "
        "then re-read the gate."
    ),
    "review-decision": (
        "Reviewer: resolve outstanding change requests or a later BLOCK with "
        "their issuer, then publish an applicable canonical PASS."
    ),
    "declared-gates": (
        "Declaring runtime: publish authenticated clearance for its open gates "
        "after their conditions are met; the reviewer must then re-read the gate."
    ),
    "ci-terminal-green": (
        "CI maintainer: check the required-check policy and producer evidence; "
        "restore unreadable evidence or fix or rerun failing or missing required jobs. "
        "The reviewer must wait for terminal green checks from the configured producers."
    ),
    "independence": (
        "Reviewer: route integration to the authenticated reviewer runtime "
        "different from the author."
    ),
    "people": (
        "Maintainer: the roster reading is malformed; read the protected base's "
        ".agents/people.json again and fix it there through a reviewed change."
    ),
    "roster-changed": (
        "Reviewer: the roster changed between the reviewed and the live base; "
        "review again against the current base before integration."
    ),
    "review-objection": (
        "People on the roster: a person on the roster requests changes, or the approver "
        "approved again after the cited approval. Resolve the request, or cite the latest "
        "approval, before integration."
    ),
    "landing-approval": (
        "People on the roster: with two or more people an agent's review never lands "
        "a change. The directing person confirms the pull request first; then a person "
        "other than them approves the exact head with a formal review carrying the "
        "VERDICT line, and the author runtime integrates with --human-approval."
    ),
    "verdict-provenance": (
        "Reviewer: verify the durable verdict timestamp and read GitHub again "
        "after the durable verdict was published."
    ),
    "jit-freshness": (
        "Reviewer: obtain fresh GitHub readings immediately before integration; "
        "check the clock if new readings are still outside the allowed window."
    ),
    "verdict-is-not-pass": (
        "Reviewer: resolve the findings and publish an applicable canonical PASS "
        "before requesting integration."
    ),
    "verdict-invalid": (
        "Reviewer: publish a valid canonical verdict bound to the reviewed "
        "repository, PR, head and base."
    ),
    "runtime-identity": (
        "Reviewer: run from the carrier-bound runtime using its own configured "
        "credential; ask the operator to correct missing configuration."
    ),
    "durable-verdict": (
        "Reviewer: verify or republish the applicable verdict through an "
        "unedited authenticated carrier bound to the reviewed head and base."
    ),
    "command-target": (
        "Caller: use one supported command with an explicit repository, PR and "
        "reviewed head, without shell composition or automatic merge options."
    ),
    "human-token-merge": (
        "Reviewer: integrate with `agentic-task integrate <repo> --owner OWNER "
        "--repo-name NAME --pull N --reviewer RUNTIME --receipt PATH`, which "
        "runs this gate and merges as the Coordinator App. gh runs under the "
        "human's login, so GitHub would record the human as the merger."
    ),
}
_DETAILED_GATE_FAILURES = frozenset({
    "verdict-invalid", "runtime-identity", "durable-verdict", "command-target", "gate-error",
    "human-token-merge",
})
_UNKNOWN_GATE_REMEDY = (
    "Reviewer: inspect the refusal and current authenticated evidence, correct "
    "the cause, and rerun the gate."
)


def format_gate_refusal(failures: list[str]) -> str:
    """Add next actions for people; keep gate decisions and failure codes intact."""
    messages = []
    for failure in failures or ["unspecified gate refusal"]:
        code, separator, _ = failure.partition(": ")
        key = code if separator and code in _DETAILED_GATE_FAILURES else failure
        remedy = _GATE_REMEDIES.get(key, _UNKNOWN_GATE_REMEDY)
        messages.append(f"{failure}. Next: {remedy}")
    return "; ".join(messages)


# `gh api` endpoints that integrate a pull request or join refs. GET on
# `pulls/N/merge` only asks whether the PR is merged, so it stays a read.
_API_PULL_MERGE = re.compile(r"(?:^|/)pulls/[^/\s]+/merge(?=$|[/?])")
_API_REF_MERGES = re.compile(r"(?:^|/)merges(?=$|[/?])")
_API_GRAPHQL_ENDPOINT = re.compile(r"(?:^|/)graphql/?(?:\?.*)?$")
_API_GRAPHQL_MERGE_FIELDS = frozenset({
    "mergePullRequest", "enablePullRequestAutoMerge", "mergeBranch", "enqueuePullRequest",
})
# gh api flags, as pflag parses them. Short value flags take the rest of the
# cluster (after an optional `=`) or the next word; `-i` and `-h` are boolean.
_API_SHORT_VALUE = frozenset("XHfFpqt")
_API_LONG_VALUE = {
    "--method": "X", "--header": "H", "--raw-field": "f", "--field": "F",
    "--preview": "p", "--jq": "q", "--template": "t", "--input": "input",
    "--hostname": "hostname", "--cache": "cache",
}
_API_INTERPRETERS = frozenset({"bash", "sh", "zsh", "dash", "ksh"})
# `-c`, and combined short flags that include it: `-lc`, `-ec`, `-xec`.
_API_SCRIPT_FLAG = re.compile(r"-[A-Za-z]*c[A-Za-z]*")
# Signs that an unparseable `gh api` command is not a plain GET, including
# short clusters such as -iX and -fquery=.
_API_MUTATION_SIGN = re.compile(
    r"(?:^|\s)(?:-[A-Za-z]*[XfF]|--method|--field|--raw-field|--input)|\bgraphql\b"
)
_SHELL_OPERATORS = (
    "&>>", "<<<", "<<-", "&&", "||", ";;", "|&", ">>", "<<", ">&", "<&", ">|", "&>",
    ";", "&", "|", "<", ">", "(", ")",
)
_SHELL_CONTROL = frozenset({";", "&&", "||", ";;", "|&", "&", "|", "(", ")"})


@dataclass(frozen=True)
class _ShellWord:
    """One shell word: its unquoted text, and whether the shell would expand it."""

    text: str
    expanded: bool = False


class _ShellSyntaxError(ValueError):
    pass


def _shell_capture(command: str, start: int, opener: str, closer: str) -> int:
    """Index just past the `closer` that balances `opener` at `start`."""
    depth, index, quote = 0, start, ""
    while index < len(command):
        char = command[index]
        if quote:
            if char == "\\" and quote == '"':
                index += 1
            elif char == quote:
                quote = ""
        elif char == "\\":
            index += 1
        elif char in "'\"":
            quote = char
        elif char == opener:
            depth += 1
        elif char == closer:
            depth -= 1
            if depth == 0:
                return index + 1
        index += 1
    raise _ShellSyntaxError("unterminated substitution")


def _expansion_substitutions(text: str, double_quoted: bool) -> list[str]:
    """Command substitutions in the word part of a `${...}` expansion.

    The shell runs them. Inside double quotes a single quote is an ordinary
    character there, and `#` never starts a comment in an expansion word.
    """
    found: list[str] = []
    index = 0
    while index < len(text):
        char = text[index]
        if char == "\\":
            index += 2
        elif char == "'" and not double_quoted:
            end = text.find("'", index + 1)
            if end < 0:
                raise _ShellSyntaxError("unterminated single quote")
            index = end + 1
        elif text.startswith("$(", index):
            end = _shell_capture(text, index + 1, "(", ")")
            found.append(text[index + 2:end - 1])
            index = end
        elif text.startswith("${", index):
            end = _shell_capture(text, index + 1, "{", "}")
            found += _expansion_substitutions(text[index + 2:end - 1], double_quoted)
            index = end
        elif char == "`":
            end = text.find("`", index + 1)
            if end < 0:
                raise _ShellSyntaxError("unterminated backtick")
            found.append(text[index + 1:end])
            index = end + 1
        else:
            index += 1
    return found


def _shell_lex(command: str) -> tuple[list[list[_ShellWord]], list[str]]:
    """Split a command into simple commands, the way the shell reads it.

    Returns the simple commands (control operators and redirections removed)
    and the bodies of any command substitutions, which run as commands too.
    Only an unquoted operator separates commands; `#` starts a comment only at
    the start of a word; `$`, `${`, `$(` and backticks outside single quotes
    mark the word as expanded, since its final text is unknown here.
    """
    segments: list[list[_ShellWord]] = [[]]
    nested: list[str] = []
    text: list[str] = []
    in_word = expanded = False
    skip_target = False
    index = 0

    def finish() -> None:
        nonlocal in_word, expanded, skip_target
        if in_word:
            if skip_target:
                skip_target = False
            else:
                segments[-1].append(_ShellWord("".join(text), expanded))
        text.clear()
        in_word = expanded = False

    def dollar(at: int, double_quoted: bool = False) -> int:
        nonlocal expanded
        expanded = True
        if command.startswith("$(", at):
            end = _shell_capture(command, at + 1, "(", ")")
            nested.append(command[at + 2:end - 1])
            text.append(command[at:end])
            return end
        if command.startswith("${", at):
            end = _shell_capture(command, at + 1, "{", "}")
            # `${X:-$(cmd)}` and `${X:+$(cmd)}` run cmd: scan the word part too,
            # in its own quoting context rather than as a separate command.
            nested.extend(_expansion_substitutions(command[at + 2:end - 1], double_quoted))
            text.append(command[at:end])
            return end
        text.append("$")
        return at + 1

    def backtick(at: int) -> int:
        nonlocal expanded
        end = command.find("`", at + 1)
        if end < 0:
            raise _ShellSyntaxError("unterminated backtick")
        expanded = True
        nested.append(command[at + 1:end])
        text.append(command[at:end + 1])
        return end + 1

    while index < len(command):
        char = command[index]
        if char in " \t":
            finish()
            index += 1
        elif char == "\n":
            finish()
            segments.append([])
            index += 1
        elif char == "#" and not in_word:
            while index < len(command) and command[index] != "\n":
                index += 1
        elif char == "\\":
            if index + 1 < len(command) and command[index + 1] == "\n":
                index += 2  # line continuation
                continue
            in_word = True
            text.append(command[index + 1:index + 2])
            index += 2
        elif char == "'":
            end = command.find("'", index + 1)
            if end < 0:
                raise _ShellSyntaxError("unterminated single quote")
            in_word = True
            text.append(command[index + 1:end])
            index = end + 1
        elif char == '"':
            in_word = True
            index += 1
            while True:
                if index >= len(command):
                    raise _ShellSyntaxError("unterminated double quote")
                inner = command[index]
                if inner == '"':
                    index += 1
                    break
                if inner == "\\" and index + 1 < len(command) and command[index + 1] in '$`"\\\n':
                    if command[index + 1] != "\n":
                        text.append(command[index + 1])
                    index += 2
                elif inner == "$":
                    index = dollar(index, double_quoted=True)
                elif inner == "`":
                    index = backtick(index)
                else:
                    text.append(inner)
                    index += 1
        elif char == "$":
            in_word = True
            index = dollar(index)
        elif char == "`":
            in_word = True
            index = backtick(index)
        elif char in "<>" and command.startswith("(", index + 1):
            end = _shell_capture(command, index + 1, "(", ")")  # process substitution
            nested.append(command[index + 2:end - 1])
            in_word = True
            expanded = True
            text.append(command[index:end])
            index = end
        elif char in ";&|<>()":
            digits = in_word and not expanded and "".join(text).isdigit() and char in "<>"
            if digits:
                text.clear()
                in_word = False
            finish()
            operator = next(op for op in _SHELL_OPERATORS if command.startswith(op, index))
            index += len(operator)
            if operator in _SHELL_CONTROL:
                segments.append([])
            else:
                skip_target = True  # the redirect target is not an argument
        else:
            in_word = True
            text.append(char)
            index += 1
    finish()
    return [segment for segment in segments if segment], nested


_GRAPHQL_TOKEN = re.compile(
    r'"""(?:\\"""|[^"]|"(?!""))*"""|"(?:\\.|[^"\\\n])*"|#[^\n]*|\.\.\.'
    r"|[_A-Za-z][_0-9A-Za-z]*|-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?|[!$&()\[\]{}:=@|]|[,\s]+|."
)
_GRAPHQL_NAME = re.compile(r"[_A-Za-z][_0-9A-Za-z]*")


class _GraphQLSyntaxError(ValueError):
    pass


def _graphql_tokens(document: str) -> list[str]:
    tokens = []
    for match in _GRAPHQL_TOKEN.finditer(document):
        token = match.group()
        if token.startswith('"'):
            tokens.append('"')  # a string value; its content is never a selection
        elif token.startswith("#") or not token.strip(", \t\r\n"):
            continue
        elif len(token) == 1 and not re.match(r"[!$&()\[\]{}:=@|_A-Za-z0-9]", token):
            raise _GraphQLSyntaxError(f"unexpected character {token!r}")
        else:
            tokens.append(token)
    return tokens


def _graphql_merge_mutation(document: str, operation_name: str | None = None) -> bool | None:
    """True if a mutation invokes a merge field; None if not inspectable.

    Parses definitions structurally: operation type, optional name, variable
    definitions and directives are consumed before the selection set, and only
    field selections (aliases resolved, arguments skipped) are collected, so
    an operation named `query` or a `$mergePullRequest` variable is not
    mistaken for anything else. Argument lists, value nesting, variable
    definitions (constant defaults) and type references are checked
    structurally; lexical number and string forms and the schema are not.
    Fragment spreads are resolved. With
    `operation_name`, only that operation runs, as GitHub executes it.
    """
    try:
        tokens = _graphql_tokens(document)
    except _GraphQLSyntaxError:
        return None
    position = 0

    def peek() -> str | None:
        return tokens[position] if position < len(tokens) else None

    def take(expected: str | None = None) -> str:
        nonlocal position
        token = peek()
        if token is None or (expected is not None and token != expected):
            raise _GraphQLSyntaxError(f"expected {expected!r}, found {token!r}")
        position += 1
        return token

    def name() -> str:
        token = take()
        if not _GRAPHQL_NAME.fullmatch(token):
            raise _GraphQLSyntaxError(f"expected a name, found {token!r}")
        return token

    def value(const: bool = False) -> None:
        token = peek()
        if token == "$":
            if const:
                raise _GraphQLSyntaxError("variable in a constant value")
            take("$")
            name()
        elif token == '"':
            take()
        elif token == "[":
            take("[")
            while peek() != "]":
                value(const)
            take("]")
        elif token == "{":
            take("{")
            while peek() != "}":
                name()
                take(":")
                value(const)
            take("}")
        elif token is not None and re.fullmatch(r"-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?", token):
            take()
        else:
            name()  # true, false, null or an enum value

    def arguments(const: bool = False) -> None:
        take("(")
        if peek() == ")":
            raise _GraphQLSyntaxError("empty argument list")
        while peek() != ")":
            name()
            take(":")
            value(const)
        take(")")

    def type_reference() -> None:
        if peek() == "[":
            take("[")
            type_reference()
            take("]")
        else:
            name()
        if peek() == "!":
            take("!")

    def variable_definitions() -> None:
        take("(")
        if peek() == ")":
            raise _GraphQLSyntaxError("empty variable definitions")
        while peek() != ")":
            take("$")
            name()
            take(":")
            type_reference()
            if peek() == "=":
                take("=")
                value(const=True)
            directives(const=True)
        take(")")

    def directives(const: bool = False) -> None:
        while peek() == "@":
            take("@")
            name()
            if peek() == "(":
                arguments(const)

    def selection_set() -> tuple[list[str], list[str]]:
        fields: list[str] = []
        spreads: list[str] = []
        take("{")
        while peek() != "}":
            if peek() == "...":
                take("...")
                if peek() == "on":
                    take("on")
                    name()
                if peek() in ("@", "{"):
                    directives()
                    inner_fields, inner_spreads = selection_set()
                    fields += inner_fields
                    spreads += inner_spreads
                else:
                    spreads.append(name())
                    directives()
                continue
            field = name()
            if peek() == ":":
                take(":")
                field = name()
            fields.append(field)
            if peek() == "(":
                arguments()
            directives()
            if peek() == "{":
                inner_fields, inner_spreads = selection_set()
                fields += inner_fields
                spreads += inner_spreads
        take("}")
        return fields, spreads

    try:
        operations: list[tuple[str, str | None, list[str], list[str]]] = []
        fragments: dict[str, tuple[str, list[str], list[str]]] = {}
        while peek() is not None:
            if peek() == "{":
                operations.append(("query", None, *selection_set()))
            elif peek() in ("query", "mutation", "subscription"):
                kind = take()
                operation = None
                if peek() not in ("(", "@", "{"):
                    operation = name()
                if peek() == "(":
                    variable_definitions()
                directives()
                operations.append((kind, operation, *selection_set()))
            elif peek() == "fragment":
                take("fragment")
                fragment = name()
                take("on")
                type_name = name()
                directives()
                fragments[fragment] = (type_name, *selection_set())
            else:
                raise _GraphQLSyntaxError(f"unexpected definition {peek()!r}")
    except _GraphQLSyntaxError:
        return None
    if operation_name is not None:
        operations = [op for op in operations if op[1] == operation_name]
    if not operations:
        return None

    def reached(fields: list[str], spreads: list[str], seen: set[str]) -> list[str]:
        out = list(fields)
        for spread in spreads:
            if spread in seen:
                continue
            seen.add(spread)
            if spread not in fragments:
                return out + ["<unknown fragment>"]
            out += reached(fragments[spread][1], fragments[spread][2], seen)
        return out

    mutating: list[str] = []
    for kind, _operation, fields, spreads in operations:
        if kind == "mutation":
            mutating += reached(fields, spreads, set())
    if operation_name is None:
        for type_name, fields, spreads in fragments.values():
            if type_name == "Mutation":
                mutating += reached(fields, spreads, set())
    if "<unknown fragment>" in mutating:
        return None
    return any(field in _API_GRAPHQL_MERGE_FIELDS for field in mutating)


def _api_merge_reason(args: list[_ShellWord]) -> str | None:
    """Name the merge one ``gh api`` argument list performs, if it performs one."""
    method = None
    endpoint = None
    fields: list[tuple[str, str, bool]] = []  # (option letter, "key=value", expanded)
    reads_input = False
    index = 0
    while index < len(args):
        word = args[index]
        arg = word.text
        if arg.startswith("--"):
            name, has_value, value = arg.partition("=")
            option = _API_LONG_VALUE.get(name)
            expanded = word.expanded
            if option is not None and not has_value:
                value = args[index + 1].text if index + 1 < len(args) else ""
                expanded = index + 1 < len(args) and args[index + 1].expanded
                index += 1
            if option == "X":
                method = value
            elif option in ("f", "F"):
                fields.append((option, value, expanded))
            elif option == "input":
                reads_input = True
        elif arg.startswith("-") and len(arg) > 1:
            for position, letter in enumerate(arg[1:], start=1):
                if letter not in _API_SHORT_VALUE:
                    continue  # boolean cluster member such as -i
                value = arg[position + 1:]
                expanded = word.expanded
                if value.startswith("="):
                    value = value[1:]
                if not value:
                    value = args[index + 1].text if index + 1 < len(args) else ""
                    expanded = index + 1 < len(args) and args[index + 1].expanded
                    index += 1
                if letter == "X":
                    method = value
                elif letter in "fF":
                    fields.append((letter, value, expanded))
                break
        elif endpoint is None:
            endpoint = arg
        index += 1
    if endpoint is None:
        return None
    # gh sends GET unless told otherwise or given a body, which turns it into
    # POST. A method we cannot read (`-X "$M"`) is not GET.
    has_body = bool(fields) or reads_input
    effective = method.upper() if method is not None else ("POST" if has_body else "GET")
    if _API_PULL_MERGE.search(endpoint) and effective != "GET":
        return f"gh api {effective} {endpoint} merges a pull request"
    if _API_REF_MERGES.search(endpoint) and effective != "GET":
        return f"gh api {effective} {endpoint} merges refs"
    if _API_GRAPHQL_ENDPOINT.search(endpoint):
        if reads_input:
            return "gh api graphql reads its request from a file; it may merge a pull request"
        operation_name = None
        for _option, field, expanded in fields:
            key, _, value = field.partition("=")
            if key == "operationName" and not expanded:
                operation_name = value
        for option, field, expanded in fields:
            key, _, value = field.partition("=")
            if key != "query":
                continue
            if option == "F" and value.startswith("@"):
                return "gh api graphql reads its query from a file; it may merge a pull request"
            if expanded:
                return "gh api graphql query contains shell expansion; it may merge a pull request"
            verdict = _graphql_merge_mutation(value, operation_name)
            if verdict is None:
                return "gh api graphql query cannot be inspected; it may merge a pull request"
            if verdict:
                return "gh api graphql runs a merge mutation"
    return None


def _api_merge_in_words(command: str, depth: int) -> str | None:
    segments, nested = _shell_lex(command)
    for words in segments:
        texts = [word.text for word in words]
        # The lexer already split at real, unquoted operators; a word that
        # merely contains `;` (quoted or escaped) is data, not a separator.
        for position in sorted(_command_positions(texts, frozenset(range(len(texts))))):
            executable = Path(texts[position]).name
            rest = words[position + 1:]
            if executable == "gh" and rest[:1] and rest[0].text == "api":
                reason = _api_merge_reason(rest[1:])
                if reason:
                    return reason
            elif depth < 4 and executable in _API_INTERPRETERS:
                flag = next(
                    (i for i, word in enumerate(rest) if _API_SCRIPT_FLAG.fullmatch(word.text)),
                    None,
                )
                if flag is not None and flag + 1 < len(rest):
                    reason = _api_merge_in_command(rest[flag + 1].text, depth + 1)
                    if reason:
                        return reason
            elif depth < 4 and executable == "eval" and rest:
                reason = _api_merge_in_command(" ".join(word.text for word in rest), depth + 1)
                if reason:
                    return reason
    if depth < 4:
        for body in nested:
            reason = _api_merge_in_command(body, depth + 1)
            if reason:
                return reason
    return None


def _api_merge_in_command(command: str, depth: int = 0) -> str | None:
    """Find a merging ``gh api`` call in COMMAND position, including inside
    ``bash -c``, ``eval`` and command substitutions. Arguments that merely
    mention one are data.

    The whole command is read first, and its result stands: quoted multi-line
    text stays one argument. Only when the whole command cannot be lexed (a
    heredoc body with an apostrophe) is each line read on its own.
    """
    try:
        return _api_merge_in_words(command, depth)
    except _ShellSyntaxError as error:
        if "\n" in command and depth < 4:
            for line in command.splitlines():
                reason = _api_merge_in_command(line, depth + 1)
                if reason:
                    return reason
            return None
        # Unparseable text that only reads must not be refused; one that may
        # write is.
        if (
            re.search(r"\bgh\b.*\bapi\b", command)
            and re.search(r"/merges?\b|\bgraphql\b", command)
            and _API_MUTATION_SIGN.search(command)
        ):
            raise ProtocolError(f"cannot parse gh api command: {error}") from error
        return None


def api_merge_from_hook(payload: dict) -> str | None:
    """Describe a ``gh api`` merge in a PreToolUse Bash payload, or None."""
    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, dict):
        return None
    command = tool_input.get("command")
    if not isinstance(command, str) or not command.strip():
        return None
    return _api_merge_in_command(command)


def _merge_target_on_a_line(payload: dict) -> tuple[str, int, str] | None:
    """``merge_target_from_hook`` on each line of a multi-line command.

    POSIX shlex folds an unquoted newline into whitespace, so ``cd x`` on one
    line and the merge on the next read as one command whose executable is
    ``cd``, and the merge was never seen.
    """
    tool_input = payload.get("tool_input")
    command = tool_input.get("command") if isinstance(tool_input, dict) else None
    if not isinstance(command, str) or "\n" not in command:
        return None
    # Read real command boundaries first, so a quoted multi-line argument that
    # merely shows an example stays data; fall back to raw lines only when the
    # command cannot be lexed.
    try:
        segments, nested = _shell_lex(command)
    except _ShellSyntaxError:
        lines = command.splitlines()
    else:
        lines = [shlex.join(word.text for word in words) for words in segments] + nested
    for line in lines:
        target = merge_target_from_hook({"tool_input": {"command": line}})
        if target is not None:
            return target
    return None


def hook_merge_gate(payload: dict, runtime: str, home: Path | None = None) -> dict | None:
    """Fail-closed PreToolUse refusal of merges run through the human's gh login.

    ``gh pr merge`` and ``gh api`` merges authenticate as whoever is logged in
    to gh, which in an agent session is the human, so GitHub records the human
    as the merger of agent work (multi-agentic#163, 2026-10-08). They are
    refused even with a canonical PASS. ``agentic-task integrate`` runs the
    same gate and merges as the Coordinator App. ``runtime`` and ``home`` are
    kept for the installed hook's call signature.
    """
    try:
        target = merge_target_from_hook(payload) or _merge_target_on_a_line(payload)
        api_merge = None if target is not None else api_merge_from_hook(payload)
    except ProtocolError as error:
        failures = [f"command-target: {error}"]
    else:
        if target is not None:
            repo, number, _ = target
            failures = [
                f"human-token-merge: gh pr merge would merge {repo}#{number} "
                "under the human's gh login"
            ]
        elif api_merge is not None:
            failures = [f"human-token-merge: {api_merge} under the human's gh login"]
        else:
            return None
    return {
        "hookSpecificOutput": {
            "hookEventName": str(payload.get("hook_event_name") or "PreToolUse"),
            "permissionDecision": "deny",
            "permissionDecisionReason": (
                "comms merge gate failed closed: " + format_gate_refusal(failures)
            ),
        }
    }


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
                    "comms merge gate failed closed: "
                    + format_gate_refusal([f"gate-error: {type(error).__name__}: {error}"])
                ),
            }
        }
    if result is not None:
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":  # installed hook payload entry point
    raise SystemExit(_merge_hook_main())
