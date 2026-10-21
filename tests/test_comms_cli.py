"""Exercise the CLI and real append/replay boundary in a disposable Git repo."""

import json
import subprocess
from datetime import datetime, timedelta, timezone

import pytest
from typer.testing import CliRunner

from agentic_task import comms_protocol as cp
from agentic_task.cli import app
from agentic_task.continuity import enable_forge_key_scheme, repository_identity

NOW = datetime.now(timezone.utc) - timedelta(minutes=30)
WORK = "Example/project#3"


def _record(event, actor, **extra):
    value = {
        "schema_version": "1", "kind": "expectation", "event": event,
        "expectation_id": "review-1", "ts": NOW.isoformat(), "from_runtime": actor,
    }
    value.update(extra)
    return value


@pytest.fixture
def cli(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    root = tmp_path / "continuity"
    monkeypatch.setattr(cp, "CONTINUITY_ROOT", root)
    path = cp.ledger_path(root, repository_identity(repo)["key"])
    runner = CliRunner()

    def call(*args):
        return runner.invoke(app, ["comms", args[0], str(repo), *args[1:]])

    def write(value, watermark, initialize=False, runtime=None):
        source = tmp_path / "input.json"
        source.write_text(json.dumps(value))
        args = ["record", "--record", str(source), "--runtime", runtime or value["from_runtime"],
                "--if-watermark", watermark]
        if initialize:
            args.append("--initialize")
        return call(*args)

    return call, write, path


def _status(call):
    result = call("status")
    assert result.exit_code == 0, result.output
    return json.loads(result.output)


@pytest.mark.parametrize("author,receiver", [("codex", "claude"), ("claude", "codex")])
def test_consumer_cli_full_local_cycle_and_duplicate_receipt(tmp_path, monkeypatch, author, receiver):
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    monkeypatch.setattr(cp, "CONTINUITY_ROOT", tmp_path / "state")
    path = cp.ledger_path(cp.CONTINUITY_ROOT, repository_identity(repo)["key"])
    runner = CliRunner()

    def call(command, *args, expected=0):
        result = runner.invoke(app, ["comms", "consumer", command, str(repo), *args])
        assert result.exit_code == expected, result.output
        return json.loads(result.output) if expected == 0 else result.output

    initial = call("initialize", "--if-watermark", cp.ledger_watermark([], path=path))
    registration = _record("registered", author, work_object=WORK,
                           addressee_runtime=receiver, what="Review",
                           ts=datetime.now(timezone.utc).isoformat())
    cp.append_record(path, registration, initialize=True)
    wm = cp.ledger_watermark(cp.load_ledger(path), path=path)
    bound = call("bind", "--expectation", "review-1", "--runtime", author,
                 "--to-runtime", receiver, "--to-session", "recipient",
                 "--if-watermark", wm, "--if-revision", initial["revision"])
    common = ["--expectation", "review-1", "--runtime", receiver, "--session", "recipient",
              "--generation", bound["binding"]["generation"], "--if-watermark", wm]
    assert "explicit acceptance" in call("begin", *common, expected=2)
    accepted = call("accept", *common)
    assert accepted["binding"]["state"] == "accepted" and not accepted["completion_verified"]
    first = call("begin", *common)
    assert first["first_attempt"]
    repeated = call("begin", *common)
    assert not repeated["first_attempt"] and repeated["reconcile_only"]
    assert repeated["binding"]["attempt_id"] == first["binding"]["attempt_id"]
    report = {"attempt_id": first["binding"]["attempt_id"], "work_object": WORK,
              "source_url": "https://api.github.com/repos/Example/project/pulls/3",
              "response_sha256": "e" * 64, "observed_at": datetime.now(timezone.utc).isoformat(),
              "outcome": "effect-present"}
    source = tmp_path / "observation.json"
    source.write_text(json.dumps(report))
    observed = call("observe", *common, "--observation", str(source))
    assert observed["binding"]["state"] == "observed" and not observed["completion_verified"]
    assert cp.expectation_state(cp.load_ledger(path), "review-1") == "registered"
    pending = call("status", "--runtime", receiver, "--session", "recipient")
    assert pending["bindings"][0]["attempt_id"] == first["binding"]["attempt_id"]


@pytest.mark.parametrize("ending", [b"\n", b"\r\n", b"", b"\r", b" \t"])
def test_complete_tail_requires_separator_before_append(cli, ending):
    call, write, path = cli
    registered = _record("registered", "codex", work_object=WORK,
                         addressee_runtime="claude", what="Granska ändringen")
    initial = cp.ledger_watermark([], path=path)
    assert write(registered, initial, initialize=True).exit_code == 0
    watermark = _status(call)["watermark"]
    before = path.read_bytes().removesuffix(b"\n") + ending
    path.write_bytes(before)
    assert _status(call)["watermark"] == watermark

    # A lost response cannot duplicate the fully persisted record, even if
    # the final newline was lost. A stale retry must not alter the old bytes.
    assert write(registered, initial, initialize=True).exit_code == 2
    assert path.read_bytes() == before

    addressed = _record("addressed", "claude")
    result = write(addressed, watermark)
    if not ending.endswith(b"\n"):
        assert result.exit_code == 2 and "final newline" in result.output
        assert path.read_bytes() == before
        return
    assert result.exit_code == 0, result.output
    assert path.read_bytes().startswith(before), "existing history must remain byte-for-byte"
    assert cp.load_ledger(path) == [registered, addressed]
    assert _status(call)["expectations"][0]["next_runtime"] == "codex"


@pytest.mark.parametrize("tail", [b'{"schema_version":', b'\xc3'])
def test_partial_tail_is_refused_without_repair(cli, tail):
    call, write, path = cli
    registered = _record("registered", "codex", work_object=WORK,
                         addressee_runtime="claude", what="Review")
    assert write(registered, cp.ledger_watermark([], path=path), initialize=True).exit_code == 0
    watermark = _status(call)["watermark"]
    before = path.read_bytes() + tail
    path.write_bytes(before)
    assert call("status").exit_code == 2
    assert write(_record("addressed", "claude"), watermark).exit_code == 2
    assert path.read_bytes() == before


@pytest.mark.parametrize("author,reviewer", [("codex", "claude"), ("claude", "codex")])
def test_round_trip_roles_closure_and_no_reopen(cli, author, reviewer):
    call, write, path = cli
    missing = call("status")
    assert missing.exit_code == 2
    empty = json.loads(missing.output)
    assert empty["ledger_state"] == "missing"
    assert empty["watermark"] is None
    assert not path.parent.exists(), "read-only status must not create missing state"
    registered = _record("registered", author, work_object=WORK,
                         addressee_runtime=reviewer, what="Review exact PR tuple")
    assert write(registered, empty["initial_watermark"]).exit_code == 2
    appended = write(registered, empty["initial_watermark"], initialize=True)
    assert appended.exit_code == 0, appended.output
    assert json.loads(appended.output)["execution_verified"] is False
    first = _status(call)
    row = first["expectations"][0]
    assert (row["next_runtime"], row["next_protocol_step"]) == (reviewer, "address")
    # Same lost-response retry cannot append again, even with initialization.
    assert write(registered, empty["initial_watermark"], initialize=True).exit_code == 2
    assert len(cp.load_ledger(path)) == 1
    addressed = _record("addressed", reviewer)
    assert write(addressed, first["watermark"]).exit_code == 0
    second = _status(call)
    row = second["expectations"][0]
    assert (row["next_runtime"], row["next_protocol_step"]) == (author, "verify_result")
    assert row["completion_verified"] is False
    resolved = _record("resolved", author)
    assert write(resolved, first["watermark"]).exit_code == 2  # stale observation
    assert write(resolved, second["watermark"]).exit_code == 0
    terminal = _status(call)
    assert terminal["expectations"][0]["next_protocol_step"] is None
    assert terminal["expectations"][0]["completion_verified"] is False
    assert write(addressed, terminal["watermark"]).exit_code == 2
    assert len(cp.load_ledger(path)) == 3


def test_flip_requires_registrant_rearm_and_keeps_violation(cli):
    call, write, path = cli
    registered = _record("registered", "codex", work_object=WORK,
                         addressee_runtime="claude", what="Review")
    assert write(registered, cp.ledger_watermark([], path=path), initialize=True).exit_code == 0
    flip = {"schema_version": "1", "kind": "actionability_flip", "flip_id": "green-1",
            "work_object": WORK, "description": "CI red to green", "ts": NOW.isoformat(),
            "from_runtime": "codex"}
    assert write(flip, _status(call)["watermark"]).exit_code == 0
    waiting = _status(call)
    assert waiting["expectations"][0]["pending_flip_ids"] == ["green-1"]
    assert waiting["expectations"][0]["next_runtime"] == "codex"
    assert waiting["expectations"][0]["next_protocol_step"] == "rearm"
    assert len(waiting["missed_rearms"]) == 1
    rearm = _record("rearmed", "claude", flip_id="green-1")
    before = path.read_bytes()
    assert write(rearm, waiting["watermark"]).exit_code == 2
    assert path.read_bytes() == before
    rearm.update(from_runtime="codex", ts=datetime.now(timezone.utc).isoformat())
    assert write(rearm, waiting["watermark"]).exit_code == 0
    after = _status(call)
    assert after["expectations"][0]["pending_flip_ids"] == []
    assert after["expectations"][0]["next_runtime"] == "claude"
    assert len(after["missed_rearms"]) == 1, "late rearm must not erase missed deadline"


def test_missing_or_corrupt_cache_cannot_report_clear(cli):
    call, write, path = cli
    registration = _record("registered", "codex", work_object=WORK,
                           addressee_runtime="claude", what="Review")
    assert write(registration, cp.ledger_watermark([], path=path), initialize=True).exit_code == 0
    state = _status(call)
    path.unlink()
    assert call("status").exit_code == 2
    assert write(_record("resolved", "codex"), state["watermark"]).exit_code == 2
    path.write_text('{"partial":')
    assert call("status").exit_code == 2
    before = path.read_bytes()
    assert write(registration, cp.ledger_watermark([], path=path), initialize=True).exit_code == 2
    assert path.read_bytes() == before


def test_declared_runtime_must_match_record(cli):
    call, write, path = cli
    registered = _record("registered", "codex", work_object=WORK,
                         addressee_runtime="claude", what="Review")
    result = write(registered, cp.ledger_watermark([], path=path), initialize=True, runtime="claude")
    assert result.exit_code == 2
    assert "does not match" in result.output
    assert not path.exists()


@pytest.mark.parametrize("field,bad", [
    ("kind", []), ("kind", {}), ("expectation_id", ["review-1"]),
    ("expectation_id", 1), ("what", {"description": "Review"}),
])
def test_malformed_record_has_diagnostic_without_write(cli, field, bad):
    _, write, path = cli
    registered = _record("registered", "codex", work_object=WORK,
                         addressee_runtime="claude", what="Review")
    registered[field] = bad
    result = write(registered, cp.ledger_watermark([], path=path), initialize=True, runtime="codex")
    assert result.exit_code == 2
    assert result.output.startswith("comms:")
    assert not path.exists()


@pytest.mark.parametrize("extra", [
    {"kind": "actionability_flip", "flip_id": ["f1"], "description": "CI green"},
    {"kind": "expectation", "event": "rearmed", "flip_id": ["f1"]},
    {"kind": "intent", "intent_id": ["i1"], "scope": "docs/*", "expected_effect": "Review",
     "addressee_runtime": "claude", "reversible": True},
    {"kind": "ack", "intent_id": ["i1"]},
    {"kind": "objection", "intent_id": ["i1"]},
    {"kind": "gate", "event": "declared", "gate_id": ["g1"], "description": "Block",
     "evidence_ref": "https://github.com/Example/project/issues/3#issuecomment-1"},
])
def test_unhashable_identifier_rejected_on_write_and_read(cli, extra):
    call, write, path = cli
    malformed = _record("registered", "codex", work_object=WORK,
                        addressee_runtime="claude", what="Review")
    malformed.update(extra)
    result = write(malformed, cp.ledger_watermark([], path=path), initialize=True)
    assert result.exit_code == 2
    assert "non-empty string" in result.output
    assert not path.exists()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(malformed) + "\n")
    before = path.read_bytes()
    result = call("status")
    assert result.exit_code == 2
    assert "non-empty string" in result.output
    assert path.read_bytes() == before


def test_malformed_kind_in_stored_history_fails_with_diagnostic(cli):
    call, _, path = cli
    path.parent.mkdir(parents=True)
    bad = _record("registered", "codex", kind=[])
    path.write_text(json.dumps(bad) + "\n")
    before = path.read_bytes()
    result = call("status")
    assert result.exit_code == 2
    assert "unknown record kind" in result.output
    assert path.read_bytes() == before


@pytest.mark.parametrize("content", [b"", b" \t\n\r\n"])
def test_empty_history_requires_explicit_initialization(cli, content):
    call, write, path = cli
    path.parent.mkdir(parents=True)
    path.write_bytes(content)
    result = call("status")
    assert result.exit_code == 2
    state = json.loads(result.output)
    assert state["ledger_state"] == "empty" and state["watermark"] is None
    record = _record("registered", "codex", work_object=WORK,
                     addressee_runtime="claude", what="Review")
    result = write(record, state["initial_watermark"])
    assert result.exit_code == 2 and "empty" in result.output
    assert path.read_bytes() == content
    assert write(record, state["initial_watermark"], initialize=True).exit_code == 0


@pytest.mark.parametrize("surrogate", ["\ud800", "\udfff"])
@pytest.mark.parametrize("field", ["what", "nested", "key"])
def test_unencodable_record_refused_before_file_creation(cli, surrogate, field):
    call, write, path = cli
    record = _record("registered", "codex", work_object=WORK,
                     addressee_runtime="claude", what="Review")
    if field == "key":
        record[surrogate] = "invalid key"
    elif field == "nested":
        record["extension"] = {"values": [surrogate]}
    else:
        record[field] = surrogate
    with pytest.raises(cp.ProtocolError, match="UTF-8"):
        cp.validate_record(record)
    result = write(record, cp.ledger_watermark([], path=path), initialize=True)
    assert result.exit_code == 2 and "UTF-8" in result.output
    assert not path.exists()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(record) + "\n")
    before = path.read_bytes()
    result = call("status")
    assert result.exit_code == 2
    assert f"{path}:1:" in result.output and "UTF-8" in result.output
    assert path.read_bytes() == before


def test_unicode_and_json_surrogate_pair_are_valid(cli):
    call, write, path = cli
    record = _record("registered", "codex", work_object=WORK,
                     addressee_runtime="claude", what="Granska " + json.loads('"\\ud83d\\ude00"'))
    assert write(record, cp.ledger_watermark([], path=path), initialize=True).exit_code == 0
    assert _status(call)["expectations"][0]["what"] == record["what"]


def test_synthetic_runtime_cannot_declare_cli_records(cli):
    _, write, path = cli
    record = {"schema_version": "1", "kind": "violation", "ts": NOW.isoformat(),
              "from_runtime": "comms-protocol", "rule": "test", "description": "accusation",
              "work_object": WORK}
    cp.validate_record(record)
    result = write(record, cp.ledger_watermark([], path=path), initialize=True)
    assert result.exit_code == 2 and "unknown declaring runtime" in result.output
    assert not path.exists()


def test_failed_initial_write_leaves_empty_history_guarded(cli, monkeypatch):
    import builtins
    from contextlib import contextmanager

    call, write, path = cli
    record = _record("registered", "codex", work_object=WORK,
                     addressee_runtime="claude", what="Review")

    @contextmanager
    def fail_write(*args, **kwargs):
        with builtins.open(*args, **kwargs):
            class FailedWriter:
                def write(self, payload):
                    raise OSError(28, "No space left on device")
            yield FailedWriter()

    with monkeypatch.context() as patch:
        patch.setattr(cp, "open", fail_write, raising=False)
        result = write(record, cp.ledger_watermark([], path=path), initialize=True)
    assert result.exit_code == 2 and path.read_bytes() == b""
    state = json.loads(call("status").output)
    assert state["ledger_state"] == "empty"
    assert write(record, state["initial_watermark"]).exit_code == 2
    assert path.read_bytes() == b""


def test_receipt_fingerprint_is_distinct_from_ack_digest(cli):
    call, write, path = cli
    record = _record("registered", "codex", work_object=WORK,
                     addressee_runtime="claude", what="Review")
    result = write(record, cp.ledger_watermark([], path=path), initialize=True)
    assert result.exit_code == 0, result.output
    receipt = json.loads(result.output)
    assert receipt["local_record_fingerprint"] == cp.local_record_fingerprint(record)
    assert "record_sha256" not in receipt
    assert receipt["local_record_fingerprint"] != cp.intent_digest(record)
    assert _status(call)["watermark"] != receipt["local_record_fingerprint"]


def test_ack_intent_digest_serialization_contract_stays_unchanged():
    assert cp.intent_digest({"intent_id": "i1", "payload": "Granska å"}) == (
        "7928609f368eb3b5c531eb677f549eff05f95ba0852e78f66e3aeaba196e5045"
    )


def test_status_reads_pending_legacy_ledger_and_write_migrates_it(cli, tmp_path):
    call, write, legacy_path = cli
    registered = _record("registered", "codex", work_object=WORK,
                         addressee_runtime="claude", what="Review")
    assert write(registered, cp.ledger_watermark([], path=legacy_path),
                 initialize=True).exit_code == 0
    before = _status(call)
    repo = tmp_path / "repo"
    subprocess.run(["git", "-C", str(repo), "remote", "add", "origin",
                    "https://git.example.org/team/project.git"], check=True)
    enable_forge_key_scheme(root=cp.CONTINUITY_ROOT)
    identity = repository_identity(repo)
    legacy_bytes = legacy_path.read_bytes()
    tree = sorted(str(path) for path in cp.CONTINUITY_ROOT.rglob("*"))

    pending = _status(call)

    # Status stays read-only: it reads the legacy ledger and says so.
    assert pending["key_migration"] == "pending"
    assert pending["legacy_key"] == identity["legacy_key"] == before["repository_key"]
    assert pending["repository_key"] == identity["key"] != before["repository_key"]
    assert pending["source"] == str(legacy_path) and pending["watermark"] == before["watermark"]
    assert legacy_path.read_bytes() == legacy_bytes
    assert sorted(str(path) for path in cp.CONTINUITY_ROOT.rglob("*")) == tree

    refused = write(_record("addressed", "claude"), pending["watermark"])
    assert refused.exit_code == 2
    assert "re-read 'comms status'" in refused.output and identity["key"] in refused.output
    assert not legacy_path.exists()
    after = _status(call)
    assert "key_migration" not in after and after["source"] != pending["source"]
    assert after["record_count"] == 1 and after["watermark"] != pending["watermark"]
    accepted = write(_record("addressed", "claude"), after["watermark"])
    assert accepted.exit_code == 0, accepted.output
    assert json.loads(accepted.output)["repository_key"] == identity["key"]


def test_key_migration_combines_both_ledgers_in_timestamp_order(cli, tmp_path):
    call, write, legacy_path = cli
    repo = tmp_path / "repo"
    first = _record("registered", "codex", work_object=WORK, addressee_runtime="claude",
                    what="Review", expectation_id="one", ts=NOW.isoformat())
    second = _record("registered", "claude", work_object=WORK, addressee_runtime="codex",
                     what="Review back", expectation_id="two",
                     ts=(NOW + timedelta(minutes=1)).isoformat())
    third = _record("addressed", "claude", expectation_id="one",
                    ts=(NOW + timedelta(minutes=2)).isoformat())
    cp.append_record(legacy_path, first, initialize=True)
    cp.append_record(legacy_path, third)
    stale = cp.ledger_watermark(cp.load_ledger(legacy_path), path=legacy_path)
    subprocess.run(["git", "-C", str(repo), "remote", "add", "origin",
                    "git@git.example.org:team/project.git"], check=True)
    enable_forge_key_scheme(root=cp.CONTINUITY_ROOT)
    current = cp.ledger_path(cp.CONTINUITY_ROOT, repository_identity(repo)["key"])
    cp.append_record(current, first, initialize=True)
    cp.append_record(current, second)

    unknown = call("status")
    assert unknown.exit_code == 2 and "both" in unknown.output
    assert write(_record("addressed", "codex", expectation_id="two"), stale).exit_code == 2

    assert cp.load_ledger(current) == [first, second, third]
    assert _status(call)["record_count"] == 3 and not legacy_path.exists()


def test_without_the_scheme_marker_status_and_record_keep_the_path_ledger(cli, tmp_path):
    call, write, legacy_path = cli
    registered = _record("registered", "codex", work_object=WORK,
                         addressee_runtime="claude", what="Review")
    assert write(registered, cp.ledger_watermark([], path=legacy_path),
                 initialize=True).exit_code == 0
    repo = tmp_path / "repo"
    subprocess.run(["git", "-C", str(repo), "remote", "add", "origin",
                    "https://git.example.org/team/project.git"], check=True)

    current = _status(call)
    recorded = write(_record("addressed", "claude"), current["watermark"])

    assert "key_migration" not in current and current["source"] == str(legacy_path)
    assert current["repository_key"] == repository_identity(repo)["legacy_key"]
    assert recorded.exit_code == 0, recorded.output
    assert len(cp.load_ledger(legacy_path)) == 2
    assert not (cp.CONTINUITY_ROOT / "key-migrations").exists()
