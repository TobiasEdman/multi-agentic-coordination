"""Fail-closed tests for the comms-protocol state machine.

Each test encodes one acceptance criterion from
docs/governance/comms-protocol-rules.md — the rule names in the doc point
here by test name, so renaming a test is a doc change."""

from datetime import datetime, timedelta, timezone

import pytest

from agentic_task import comms_protocol as cp

NOW = datetime(2026, 9, 8, 12, 0, tzinfo=timezone.utc)
WO = "TobiasEdman/multi-agentic#46"


def _iso(moment):
    return moment.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _expectation(event, eid="e1", ts=NOW, **extra):
    record = {
        "schema_version": "1",
        "kind": "expectation",
        "event": event,
        "expectation_id": eid,
        "ts": _iso(ts),
        "from_runtime": "claude",
    }
    if event == "registered":
        record.update({"work_object": WO, "addressee_runtime": "codex", "what": "review the PR"})
    record.update(extra)
    return record


def _flip(ts, flip_id="f1", work_object=WO):
    return {
        "schema_version": "1",
        "kind": "actionability_flip",
        "flip_id": flip_id,
        "work_object": work_object,
        "description": "CI red→green",
        "ts": _iso(ts),
        "from_runtime": "claude",
    }


def _intent(ts=NOW, reversible=True, scope="docs/governance/*", **extra):
    record = {
        "schema_version": "1",
        "kind": "intent",
        "intent_id": "i1",
        "work_object": WO,
        "scope": scope,
        "expected_effect": "replacement branch published",
        "reversible": reversible,
        "ts": _iso(ts),
        "from_runtime": "claude",
    }
    record.update(extra)
    return record


def _authority(origin, stance="allow", granted=NOW - timedelta(days=1), subject="merge", **extra):
    record = {
        "schema_version": "1",
        "kind": "authority",
        "origin": origin,
        "stance": stance,
        "subject": subject,
        "granted_at": _iso(granted),
        "ts": _iso(NOW),
        "from_runtime": "codex",
    }
    record.update(extra)
    return record


# ---------------------------------------------------------------- rule 0


def test_unqualified_work_object_rejected():
    for bad in ("PR #46", "#46", "46", "multi-agentic#46", "", None):
        with pytest.raises(cp.ProtocolError):
            cp.validate_work_object(bad)


def test_qualified_work_object_accepted():
    assert cp.validate_work_object(WO) == WO


# ------------------------------------------------------- US-COMMS-07 (07)


def test_narrative_wait_is_unrepresentable():
    """Criterion 1: a wait without addressee/object/what cannot be recorded."""
    record = _expectation("registered")
    del record["addressee_runtime"]
    with pytest.raises(cp.ProtocolError):
        cp.validate_record(record)


def test_expectation_lifecycle_state():
    records = [
        _expectation("registered"),
        _expectation("addressed", ts=NOW + timedelta(minutes=1)),
        _expectation("resolved", ts=NOW + timedelta(minutes=2)),
    ]
    assert cp.expectation_state(records, "e1") == "resolved"
    assert cp.expectation_state(records, "missing") is None


def test_rearm_within_deadline():
    flip_ts = NOW + timedelta(minutes=5)
    records = [
        _expectation("registered"),
        _flip(flip_ts),
        _expectation("rearmed", ts=flip_ts + timedelta(minutes=5), flip_id="f1"),
    ]
    assert cp.detect_missed_rearms(records, NOW + timedelta(hours=1)) == []


def test_missed_rearm_is_violation():
    records = [_expectation("registered"), _flip(NOW + timedelta(minutes=5))]
    violations = cp.detect_missed_rearms(records, NOW + timedelta(hours=1))
    assert len(violations) == 1
    assert violations[0]["rule"] == "US-COMMS-07"
    cp.validate_record(violations[0])  # violations are themselves valid ledger records


def test_late_rearm_is_still_a_violation():
    flip_ts = NOW + timedelta(minutes=5)
    records = [
        _expectation("registered"),
        _flip(flip_ts),
        _expectation("rearmed", ts=flip_ts + timedelta(minutes=30), flip_id="f1"),
    ]
    assert len(cp.detect_missed_rearms(records, NOW + timedelta(hours=1))) == 1


def test_open_deadline_is_not_yet_a_violation():
    records = [_expectation("registered"), _flip(NOW)]
    assert cp.detect_missed_rearms(records, NOW + timedelta(minutes=5)) == []


def test_resolution_within_window_answers_the_flip():
    flip_ts = NOW + timedelta(minutes=5)
    records = [
        _expectation("registered"),
        _flip(flip_ts),
        _expectation("resolved", ts=flip_ts + timedelta(minutes=5)),
    ]
    assert cp.detect_missed_rearms(records, NOW + timedelta(hours=1)) == []


def test_late_resolution_does_not_excuse_missed_window():
    flip_ts = NOW + timedelta(minutes=5)
    records = [
        _expectation("registered"),
        _flip(flip_ts),
        _expectation("resolved", ts=flip_ts + timedelta(hours=2)),
    ]
    assert len(cp.detect_missed_rearms(records, NOW + timedelta(hours=3))) == 1


def test_flip_before_registration_is_not_owed():
    records = [_flip(NOW), _expectation("registered", ts=NOW + timedelta(minutes=1))]
    assert cp.detect_missed_rearms(records, NOW + timedelta(hours=1)) == []


# ------------------------------------------------------- US-COMMS-08 (08)


def test_silence_consents_only_reversible():
    intent = _intent(reversible=True)
    after = cp.parse_ts(intent["ts"]) + timedelta(seconds=cp.DEFAULT_OBJECTION_WINDOW_SECONDS)
    allowed, _ = cp.may_act(intent, [], after)
    assert allowed
    blocked, reason = cp.may_act(_intent(reversible=False), [], after + timedelta(days=1))
    assert not blocked and "irreversible" in reason


def test_window_still_open_blocks():
    allowed, _ = cp.may_act(_intent(reversible=True), [], NOW + timedelta(seconds=10))
    assert not allowed


def test_objection_blocks_even_after_window():
    objection = {
        "schema_version": "1",
        "kind": "objection",
        "intent_id": "i1",
        "ts": _iso(NOW + timedelta(minutes=1)),
        "from_runtime": "codex",
    }
    allowed, _ = cp.may_act(_intent(reversible=True), [objection], NOW + timedelta(days=1))
    assert not allowed


def test_ack_allows_irreversible():
    ack = {
        "schema_version": "1",
        "kind": "ack",
        "intent_id": "i1",
        "ts": _iso(NOW + timedelta(minutes=1)),
        "from_runtime": "codex",
    }
    allowed, reason = cp.may_act(_intent(reversible=False), [ack], NOW + timedelta(minutes=2))
    assert allowed and reason == "explicit ack"


def test_scope_change_needs_new_intent():
    intent = _intent(scope="docs/governance/*")
    assert cp.action_within_scope(intent, "docs/governance/*")
    assert not cp.action_within_scope(intent, "src/agentic_task/*")
    assert not cp.action_within_scope(intent, "")


def test_intent_must_state_reversibility():
    record = _intent()
    del record["reversible"]
    with pytest.raises(cp.ProtocolError):
        cp.validate_record(record)


def test_claim_and_negative_claim_are_binding():
    def claim(runtime, negative, minutes):
        return {
            "schema_version": "1",
            "kind": "claim",
            "work_object": WO,
            "negative": negative,
            "ts": _iso(NOW + timedelta(minutes=minutes)),
            "from_runtime": runtime,
        }

    records = [claim("codex", True, 0), claim("claude", False, 1)]
    status = cp.claim_status(records, WO)
    assert status["claimed_by"] == "claude"
    assert status["declined_by"] == ["codex"]
    # a later negative claim releases the earlier positive one
    records.append(claim("claude", True, 2))
    assert cp.claim_status(records, WO)["claimed_by"] is None


# ---------------------------------------------------------------- rule 3c


def test_authority_initial():
    granted = _authority("repo-policy", granted=NOW - timedelta(hours=1))
    assert cp.evaluate_authority([granted], "merge", NOW) == (True, "standing")
    # before the grant exists there is none
    assert cp.evaluate_authority([granted], "merge", NOW - timedelta(days=1))[0] is False


def test_authority_standing_needs_no_reconfirmation():
    granted = _authority("principal-direct", granted=NOW - timedelta(days=30))
    assert cp.evaluate_authority([granted], "merge", NOW) == (True, "standing")


def test_authority_expired():
    record = _authority("repo-policy", expires_at=_iso(NOW - timedelta(minutes=1)))
    allowed, reason = cp.evaluate_authority([record], "merge", NOW)
    assert not allowed and reason == "no-live-authority"


def test_authority_revoked():
    record = _authority("principal-direct", revoked_at=_iso(NOW - timedelta(minutes=1)))
    assert cp.evaluate_authority([record], "merge", NOW)[0] is False


def test_authority_conflicting_fails_closed():
    records = [
        _authority("repo-policy", stance="allow"),
        _authority("principal-direct", stance="deny"),
    ]
    assert cp.evaluate_authority(records, "merge", NOW) == (False, "conflicting-fail-closed")


def test_authority_relay_never():
    record = _authority("relay")
    allowed, reason = cp.evaluate_authority([record], "merge", NOW)
    assert not allowed and reason == "relay-never-authorizes"
    # relay does not tip a conflict either — only live non-relay sources count
    records = [_authority("repo-policy", stance="deny"), _authority("relay", stance="allow")]
    assert cp.evaluate_authority(records, "merge", NOW) == (False, "denied")


# ----------------------------------------------------------------- rule 4


def test_escalation_requires_default_and_object():
    escalation = {
        "work_object": WO,
        "fråga": "merge trots sekvensvillkor?",
        "alternativ": ["vänta", "merga"],
        "förval": "vänta",
        "förfaller_om": "4h",
        "förvalets_konsekvens": "fail-closed, ingen mutation",
    }
    cp.validate_escalation(escalation)
    for missing in ("förval", "work_object", "förfaller_om"):
        broken = dict(escalation)
        del broken[missing]
        with pytest.raises(cp.ProtocolError):
            cp.validate_escalation(broken)
    with pytest.raises(cp.ProtocolError):
        cp.validate_escalation({**escalation, "work_object": "PR #46"})


# ----------------------------------------------------------------- ledger


def test_invalid_record_never_reaches_disk(tmp_path):
    path = tmp_path / "ledger.jsonl"
    with pytest.raises(cp.ProtocolError):
        cp.append_record(path, {"schema_version": "1", "kind": "expectation"})
    assert not path.exists()


def test_ledger_roundtrip(tmp_path):
    path = tmp_path / "ledger.jsonl"
    cp.append_record(path, _expectation("registered"))
    cp.append_record(path, _flip(NOW + timedelta(minutes=1)))
    assert [r["kind"] for r in cp.load_ledger(path)] == ["expectation", "actionability_flip"]


def test_malformed_ledger_line_fails_closed(tmp_path):
    path = tmp_path / "ledger.jsonl"
    cp.append_record(path, _expectation("registered"))
    with path.open("a") as handle:
        handle.write("{not json\n")
    with pytest.raises(cp.ProtocolError, match="ledger.jsonl:2"):
        cp.load_ledger(path)


def test_invalid_timestamp_fails_closed(tmp_path):
    path = tmp_path / "ledger.jsonl"
    record = _expectation("registered")
    record["ts"] = "yesterday-ish"
    with path.open("w") as handle:
        import json

        handle.write(json.dumps(record) + "\n")
    with pytest.raises(cp.ProtocolError):
        cp.load_ledger(path)


def test_ledger_path_lives_beside_the_inbox(tmp_path):
    path = cp.ledger_path(tmp_path, "multi-agentic--f568c175aabc")
    assert path == tmp_path / "comms-protocol" / "multi-agentic--f568c175aabc.jsonl"
