"""Real ledger/journal transitions, routing and interrupted-attempt recovery."""

import hashlib
import json
import os
import stat
import subprocess
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from datetime import datetime, timedelta, timezone
from threading import Event

import pytest

from agentic_task import comms_protocol as cp
from agentic_task.continuity import ContinuityError, _session_component, hook_cadence, hook_inbox
from agentic_task.expectation_consumer import ConsumerError, ExpectationConsumer


@pytest.fixture
def flow(tmp_path):
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    consumer = ExpectationConsumer(repo, root=tmp_path / "state")
    consumer.initialize(watermark=cp.ledger_watermark([], path=consumer.ledger))
    return consumer


def append(consumer, event="registered", actor="codex", eid="review", **extra):
    value = {"schema_version": "1", "kind": "expectation", "event": event,
             "ts": datetime.now(timezone.utc).isoformat(), "from_runtime": actor,
             "expectation_id": eid}
    if event == "registered":
        value.update(work_object="Example/project#1", what="Review current PR",
                     addressee_runtime="claude")
    value.update(extra)
    cp.append_record(consumer.ledger, value, initialize=True)


def status(consumer, runtime="claude", session="receiver"):
    return consumer.status(runtime, session)


def bind(consumer, runtime="codex", recipient_runtime="claude", recipient_session="receiver",
         eid="review", **kwargs):
    state = status(consumer)
    return consumer.bind(eid, runtime=runtime, recipient_runtime=recipient_runtime,
                         recipient_session=recipient_session,
                         watermark=kwargs.get("watermark", state["watermark"]),
                         revision=kwargs.get("revision", state["revision"]))


def progress(consumer, event, *, runtime="claude", session="receiver", binding=None, **kwargs):
    state = status(consumer)
    binding = binding or state["bindings"][0]
    return consumer.progress(event, "review", runtime=runtime, session=session,
                             generation=binding["generation"], watermark=state["watermark"],
                             **kwargs)


def started(consumer):
    append(consumer)
    bind(consumer)
    progress(consumer, "accept")
    return progress(consumer, "begin")


def observation(binding, outcome="effect-present"):
    return {"attempt_id": binding["attempt_id"], "work_object": binding["work_object"],
            "outcome": outcome, "source_url": "https://api.github.com/repos/Example/project/pulls/1",
            "response_sha256": "a" * 64, "observed_at": datetime.now(timezone.utc).isoformat()}


@pytest.mark.parametrize("author,receiver", [("codex", "claude"), ("claude", "codex")])
def test_existing_expectation_consumed_by_only_designated_session(flow, author, receiver):
    append(flow, actor=author, addressee_runtime=receiver)
    bound = bind(flow, runtime=author, recipient_runtime=receiver)["binding"]
    assert status(flow, receiver, "bystander")["bindings"] == []
    assert status(flow, author, "receiver")["bindings"] == []
    state = status(flow, receiver)
    args = dict(generation=bound["generation"], watermark=state["watermark"])
    for wrong_runtime, wrong_session in ((receiver, "bystander"), (author, "receiver")):
        with pytest.raises(ConsumerError, match="wrong recipient"):
            flow.progress("accept", "review", runtime=wrong_runtime, session=wrong_session, **args)
    with pytest.raises(ConsumerError, match="explicit acceptance"):
        flow.progress("begin", "review", runtime=receiver, session="receiver", **args)
    flow.progress("accept", "review", runtime=receiver, session="receiver", **args)
    receipt = flow.progress("begin", "review", runtime=receiver, session="receiver", **args)
    assert receipt["first_attempt"] and not receipt["completion_verified"]
    assert cp.expectation_state(cp.load_ledger(flow.ledger), "review") == "registered"


def test_restart_duplicate_begin_keeps_one_attempt(flow):
    first = started(flow)
    resumed = ExpectationConsumer(flow.repo, root=flow.root)
    for event in ("accept", "begin", "begin"):
        again = progress(resumed, event)
        assert not again["first_attempt"] and again["reconcile_only"]
        assert again["binding"]["attempt_id"] == first["binding"]["attempt_id"]


def test_concurrent_begin_reserves_only_one_attempt(flow):
    append(flow)
    bind(flow)
    progress(flow, "accept")
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda _: progress(flow, "begin"), range(8)))
    assert sum(r["first_attempt"] for r in results) == 1
    assert len({r["binding"]["attempt_id"] for r in results}) == 1


def test_lost_response_after_commit_is_reconcile_only(flow, monkeypatch):
    append(flow)
    bind(flow)
    progress(flow, "accept")
    original = flow._write

    def lose(fd, value):
        original(fd, value)
        raise OSError("response lost after durable write")

    monkeypatch.setattr(flow, "_write", lose)
    with pytest.raises(OSError, match="response lost"):
        progress(flow, "begin")
    resumed = ExpectationConsumer(flow.repo, root=flow.root)
    result = progress(resumed, "begin")
    assert not result["first_attempt"] and result["reconcile_only"]


def test_begin_fsyncs_parent_before_returning(flow, monkeypatch):
    append(flow)
    bind(flow)
    progress(flow, "accept")
    from agentic_task import continuity
    original = continuity.os.fsync
    synced = []

    def sync(fd):
        synced.append(stat.S_ISDIR(os.fstat(fd).st_mode))
        return original(fd)

    monkeypatch.setattr(continuity.os, "fsync", sync)
    assert progress(flow, "begin")["first_attempt"]
    assert synced == [False, True]


def test_ledger_writer_cannot_advance_during_attempt_reservation(flow, monkeypatch):
    append(flow)
    bind(flow)
    progress(flow, "accept")
    original = flow._write
    requested = Event()

    def advance():
        requested.set()
        append(flow, "addressed", "claude")

    with ThreadPoolExecutor(max_workers=1) as pool:
        futures = []

        def write(fd, value):
            futures.append(pool.submit(advance))
            assert requested.wait(2)
            with pytest.raises(TimeoutError):
                futures[0].result(timeout=0.1)
            original(fd, value)

        monkeypatch.setattr(flow, "_write", write)
        assert progress(flow, "begin")["first_attempt"]
        futures[0].result(timeout=5)
    assert not status(flow)["bindings"][0]["current_action_matches"]


def test_accepted_rebinding_fences_old_recipient(flow):
    append(flow)
    old = bind(flow)["binding"]
    progress(flow, "accept")
    replacement = bind(flow, recipient_session="replacement")["binding"]
    assert replacement["generation"] != old["generation"]
    with pytest.raises(ConsumerError, match="superseded"):
        progress(flow, "begin", binding=old)
    assert status(flow)["bindings"] == []
    assert len(status(flow, session="replacement")["bindings"]) == 1


def test_started_attempt_survives_ledger_advance_and_terminal_closure(flow):
    first = started(flow)["binding"]
    append(flow, "addressed", "claude")
    with pytest.raises(ConsumerError, match="unresolved attempt"):
        bind(flow, recipient_runtime="codex", recipient_session="author")
    append(flow, "resolved", "codex")
    pending = status(flow)["bindings"][0]
    assert pending["attempt_id"] == first["attempt_id"]
    assert not pending["current_action_matches"] and pending["reconcile_only"]
    with pytest.raises(ConsumerError, match="advanced or closed"):
        progress(flow, "begin")
    final = progress(flow, "observe", observation=observation(first))
    assert not final["completion_verified"]
    assert final["binding"]["state"] == "observed"
    with pytest.raises(ConsumerError, match="not next runtime"):
        bind(flow)


@pytest.mark.parametrize("outcome", ["effect-present", "terminal-no-effect", "uncertain"])
def test_local_observation_never_unlocks_same_action(flow, outcome):
    first = started(flow)["binding"]
    report = progress(flow, "observe", observation=observation(first, outcome))
    assert not report["completion_verified"]
    repeated = progress(flow, "begin")
    assert not repeated["first_attempt"] and repeated["binding"]["attempt_id"] == first["attempt_id"]
    assert bind(flow)["binding"]["attempt_id"] == first["attempt_id"]
    with pytest.raises(ConsumerError, match="reconcile|already observed"):
        bind(flow, recipient_session="replacement")


def test_new_protocol_step_retains_previous_attempt(flow):
    first = started(flow)["binding"]
    progress(flow, "observe", observation=observation(first))
    append(flow, "addressed", "claude")
    new = bind(flow, recipient_runtime="codex", recipient_session="author")["binding"]
    assert new["step"] == "verify_result" and new["attempt_id"] is None
    data = json.loads((flow.directory / flow.filename).read_text())
    assert data["history"][0]["binding"]["attempt_id"] == first["attempt_id"]


def test_ledger_rollback_cannot_repeat_retired_attempt(flow):
    first = started(flow)["binding"]
    saved = flow.ledger.read_bytes()
    progress(flow, "observe", observation=observation(first))
    append(flow, "addressed", "claude")
    bind(flow, recipient_runtime="codex", recipient_session="author")
    flow.ledger.write_bytes(saved)
    with pytest.raises(ConsumerError, match="previously attempted"):
        bind(flow)


def test_missing_history_reinitialization_cannot_repeat_existing_effect(flow):
    first = started(flow)
    path = flow.directory / flow.filename
    saved = path.read_bytes()
    path.unlink()
    with pytest.raises(ConsumerError, match="history missing"):
        status(flow)
    wm = cp.ledger_watermark(cp.load_ledger(flow.ledger), path=flow.ledger)
    initialized = flow.initialize(watermark=wm)
    assert initialized["recovery_required"] == ["review"]
    bind(flow)
    progress(flow, "accept")
    assert status(flow)["bindings"][0]["history_unknown"]
    with pytest.raises(ConsumerError, match="prior execution unknown"):
        progress(flow, "begin")
    path.write_bytes(saved)
    recovered = progress(flow, "begin")
    assert not recovered["first_attempt"]
    assert recovered["binding"]["attempt_id"] == first["binding"]["attempt_id"]


def test_restoring_old_ledger_after_reinitialization_stays_recovery_only(flow):
    started(flow)
    saved = flow.ledger.read_bytes()
    flow.ledger.unlink()
    (flow.directory / flow.filename).unlink()
    flow.initialize(watermark=cp.ledger_watermark([], path=flow.ledger))
    flow.ledger.write_bytes(saved)
    bind(flow)
    progress(flow, "accept")
    assert status(flow)["bindings"][0]["history_unknown"]
    with pytest.raises(ConsumerError, match="prior execution unknown"):
        progress(flow, "begin")


def test_future_registration_cannot_begin_before_or_after_lost_history(flow):
    append(flow, ts=(datetime.now(timezone.utc) + timedelta(hours=1)).isoformat())
    bind(flow)
    progress(flow, "accept")
    with pytest.raises(ConsumerError, match="prior execution unknown"):
        progress(flow, "begin")
    saved = flow.ledger.read_bytes()
    flow.ledger.unlink()
    (flow.directory / flow.filename).unlink()
    flow.initialize(watermark=cp.ledger_watermark([], path=flow.ledger))
    flow.ledger.write_bytes(saved)
    bind(flow)
    progress(flow, "accept")
    with pytest.raises(ConsumerError, match="prior execution unknown"):
        progress(flow, "begin")


@pytest.mark.parametrize("attack", ["symlink", "hardlink", "permissions"])
def test_unsafe_journal_cannot_be_consumed(flow, tmp_path, attack):
    started(flow)
    path = flow.directory / flow.filename
    before = path.read_bytes()
    elsewhere = tmp_path / "elsewhere.json"
    if attack == "symlink":
        path.rename(elsewhere)
        path.symlink_to(elsewhere)
    elif attack == "hardlink":
        os.link(path, elsewhere)
    else:
        path.chmod(0o644)
    with pytest.raises((ConsumerError, ContinuityError, OSError)):
        status(flow)
    assert path.read_bytes() == before


def test_unsafe_journal_directory_cannot_be_consumed(flow):
    started(flow)
    path = flow.directory / flow.filename
    before = path.read_bytes()
    flow.directory.chmod(0o755)
    with pytest.raises(ConsumerError, match="unsafe consumer journal directory"):
        status(flow)
    assert path.read_bytes() == before


def test_actionability_flip_invalidates_old_action_without_erasing_acceptance(flow):
    append(flow)
    bind(flow)
    accepted = progress(flow, "accept")["binding"]
    flip = {"schema_version": "1", "kind": "actionability_flip", "flip_id": "ci-green",
            "work_object": "Example/project#1", "description": "CI changed",
            "ts": datetime.now(timezone.utc).isoformat(), "from_runtime": "codex"}
    cp.append_record(flow.ledger, flip)
    with pytest.raises(ConsumerError, match="advanced or closed"):
        progress(flow, "begin")
    replacement = bind(flow, recipient_runtime="codex", recipient_session="author")["binding"]
    assert replacement["step"] == "rearm"
    assert replacement["generation"] != accepted["generation"]


def test_rearm_requires_fresh_generation_even_with_same_next_runtime(flow):
    append(flow)
    bind(flow)
    progress(flow, "accept")
    cp.append_record(flow.ledger, {
        "schema_version": "1", "kind": "actionability_flip", "flip_id": "ci-green",
        "work_object": "Example/project#1", "description": "CI changed",
        "ts": datetime.now(timezone.utc).isoformat(), "from_runtime": "codex"})
    append(flow, "rearmed", "codex", flip_id="ci-green")
    with pytest.raises(ConsumerError, match="advanced or closed"):
        progress(flow, "begin")


@pytest.mark.parametrize("corrupt", [b"null", b"{}", b'{"broken":', b"[]"])
def test_corrupt_journal_refuses_status_and_initialization(flow, corrupt):
    append(flow)
    path = flow.directory / flow.filename
    path.write_bytes(corrupt)
    for call in (lambda: status(flow), lambda: flow.initialize(
            watermark=cp.ledger_watermark(cp.load_ledger(flow.ledger), path=flow.ledger))):
        with pytest.raises((ConsumerError, ContinuityError), match="invalid"):
            call()
        assert path.read_bytes() == corrupt


def test_stale_watermark_revision_wrong_registrant_and_missing_expectation(flow):
    append(flow)
    initial = status(flow)
    bind(flow)
    with pytest.raises(ConsumerError, match="revision changed"):
        bind(flow, revision=initial["revision"])
    with pytest.raises(ConsumerError, match="only registrant"):
        bind(flow, runtime="claude")
    with pytest.raises(ConsumerError, match="absent"):
        bind(flow, eid="nonexistent")
    append(flow, eid="other")
    with pytest.raises(ConsumerError, match="ledger changed"):
        bind(flow, watermark=initial["watermark"])


def test_notify_inactive_session_is_addressed_without_acceptance(flow, monkeypatch):
    append(flow)
    bound = bind(flow)
    # No live wake targets are registered in this isolated continuity root.
    monkeypatch.setattr("agentic_task.continuity._codex_queue_executable", lambda _: None)
    for _ in range(2):
        receipt = flow.notify("review", runtime="codex", session="author",
                              generation=bound["binding"]["generation"], watermark=bound["watermark"])
        assert not receipt["accepted"] and not receipt["execution_verified"]
    inbox = flow.root / "session-inbox" / (flow.identity["key"] + ".jsonl")
    messages = [json.loads(line) for line in inbox.read_text().splitlines()]
    assert len(messages) == 2
    assert all(m["to"] == _session_component("claude", "receiver") for m in messages)
    assert status(flow)["bindings"][0]["state"] == "bound"
    progress(flow, "accept")
    assert progress(flow, "begin")["first_attempt"]
    assert not progress(flow, "begin")["first_attempt"]


def test_notify_rejects_non_registrant_without_appending_inbox(flow, monkeypatch):
    append(flow)
    bound = bind(flow)
    monkeypatch.setattr("agentic_task.continuity._codex_queue_executable", lambda _: None)
    inbox = flow.root / "session-inbox" / (flow.identity["key"] + ".jsonl")
    before = (flow.directory / flow.filename).read_bytes()
    assert not inbox.exists()
    with pytest.raises(ConsumerError, match="only registrant may notify"):
        flow.notify("review", runtime="claude", session="receiver",
                    generation=bound["binding"]["generation"], watermark=bound["watermark"])
    assert not inbox.exists()
    assert (flow.directory / flow.filename).read_bytes() == before


@pytest.mark.parametrize("first,second", [("effect-present", "terminal-no-effect"),
                                        ("terminal-no-effect", "effect-present")])
def test_terminal_observation_cannot_be_overwritten(flow, first, second):
    binding = started(flow)["binding"]
    report = observation(binding, first)
    progress(flow, "observe", observation=report)
    before = (flow.directory / flow.filename).read_bytes()
    with pytest.raises(ConsumerError, match="terminal observation already recorded"):
        progress(flow, "observe", observation={**report, "outcome": second})
    assert (flow.directory / flow.filename).read_bytes() == before
    assert status(flow)["bindings"][0]["observation"] == report


@pytest.mark.parametrize("field,value", [("attempt_id", "wrong"), ("work_object", "Other/repo#2"),
                                        ("response_sha256", ""), ("source_url", "file:///tmp/x")])
def test_observation_must_identify_original_attempt_and_primary_source(flow, field, value):
    binding = started(flow)["binding"]
    report = observation(binding)
    report[field] = value
    before = (flow.directory / flow.filename).read_bytes()
    with pytest.raises(ConsumerError):
        progress(flow, "observe", observation=report)
    assert (flow.directory / flow.filename).read_bytes() == before


def _derived(runtime, native):
    """Independent pin of the one-time derivation; deliberately not imported."""
    return f"{runtime}-{hashlib.sha256(native.encode()).hexdigest()[:16]}"


@pytest.mark.parametrize("form", ["native", "derived"])
def test_bind_and_notify_reach_the_bound_session_by_either_id_form(flow, monkeypatch, form):
    payload = {"session_id": "receiver", "cwd": str(flow.repo)}
    hook_cadence(payload, "claude", root=flow.root)
    append(flow)
    recipient = "receiver" if form == "native" else _derived("claude", "receiver")
    bound = bind(flow, recipient_session=recipient)
    assert bound["binding"]["session"] == _derived("claude", "receiver")
    for seen_as in ("receiver", _derived("claude", "receiver")):
        assert len(status(flow, session=seen_as)["bindings"]) == 1
    monkeypatch.setattr("agentic_task.continuity._codex_queue_executable", lambda _: None)
    receipt = flow.notify("review", runtime="codex", session="author",
                          generation=bound["binding"]["generation"], watermark=bound["watermark"])
    assert receipt["delivery"]["message"]["to"] == _derived("claude", "receiver")
    delivered = hook_inbox(payload, "claude", root=flow.root)
    assert delivered is not None
    assert bound["binding"]["generation"] in delivered["hookSpecificOutput"]["additionalContext"]
    progress(flow, "accept", session=recipient)


def test_legacy_double_hashed_binding_stays_readable_and_notify_reaches_session(flow, monkeypatch):
    append(flow)
    bind(flow)
    journal = flow.directory / flow.filename
    value = json.loads(journal.read_text())
    legacy = value["bindings"]["review"]
    legacy["native_session"] = _derived("claude", "receiver")
    legacy["session"] = _derived("claude", legacy["native_session"])
    journal.write_text(json.dumps(value, sort_keys=True) + "\n")
    state = status(flow, session="unrelated")
    assert state["bindings"] == []
    monkeypatch.setattr("agentic_task.continuity._codex_queue_executable", lambda _: None)
    receipt = flow.notify("review", runtime="codex", session="author",
                          generation=legacy["generation"], watermark=state["watermark"])
    assert receipt["delivery"]["message"]["to"] == _derived("claude", "receiver")


def test_notify_refuses_a_derived_sender_id(flow, monkeypatch):
    append(flow)
    bound = bind(flow)
    state = status(flow, session="unrelated")
    monkeypatch.setattr("agentic_task.continuity._codex_queue_executable", lambda _: None)
    with pytest.raises(ConsumerError, match="native session id"):
        flow.notify("review", runtime="codex", session=_derived("codex", "author"),
                    generation=bound["binding"]["generation"], watermark=state["watermark"])


def test_consumer_refuses_a_derived_id_of_another_runtime(flow):
    append(flow)
    with pytest.raises(ContinuityError, match="is a codex session id"):
        bind(flow, recipient_session=_derived("codex", "receiver"))


# ---------------------------------------------------------------------------
# Forge-neutral repository key (task 0083): journal migration and tokens.
# ---------------------------------------------------------------------------
def _path_keyed_consumer(tmp_path):
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    consumer = ExpectationConsumer(repo, root=tmp_path / "state")
    consumer.initialize(watermark=cp.ledger_watermark([], path=consumer.ledger))
    return repo, consumer


def _add_remote(repo, root, *, enable=True):
    subprocess.run(["git", "-C", str(repo), "remote", "add", "origin",
                    "git@gitlab.example.org:team/sub/repo.git"], check=True)
    if enable:
        from agentic_task.continuity import enable_forge_key_scheme

        enable_forge_key_scheme(root=root)


def test_key_migration_moves_journal_and_names_pre_migration_tokens(tmp_path):
    repo, old = _path_keyed_consumer(tmp_path)
    append(old)
    before = status(old)
    _add_remote(repo, tmp_path / "state")

    new = ExpectationConsumer(repo, root=tmp_path / "state")

    assert new.identity["key"] != old.identity["key"]
    assert new.identity["legacy_key"] == old.identity["key"]
    assert not old.ledger.exists() and new.ledger.exists()
    journals = tmp_path / "state" / "expectation-consumers"
    assert not (journals / f"{old.identity['key']}.json").exists()
    assert json.loads((journals / f"{new.identity['key']}.json").read_text())[
        "repository_key"] == new.identity["key"]
    arguments = dict(runtime="codex", recipient_runtime="claude", recipient_session="receiver")
    with pytest.raises(ConsumerError, match=r"ledger watermark was issued before .*re-read"):
        new.bind("review", watermark=before["watermark"], revision=before["revision"],
                 **arguments)
    fresh = status(new)
    assert fresh["repository_key"] == new.identity["key"]
    with pytest.raises(ConsumerError, match=r"consumer revision was issued before .*re-read"):
        new.bind("review", watermark=fresh["watermark"], revision=before["revision"],
                 **arguments)
    stale = cp.ledger_watermark(cp.load_ledger(new.ledger)[:0], path=new.ledger)
    with pytest.raises(ConsumerError, match="ledger changed since observation"):
        new.bind("review", watermark=stale, revision=fresh["revision"], **arguments)
    bound = new.bind("review", watermark=fresh["watermark"], revision=fresh["revision"],
                     **arguments)
    assert bound["changed"] and bound["repository_key"] == new.identity["key"]


def test_key_migration_merges_journals_without_rearming_an_attempt(tmp_path):
    repo, old = _path_keyed_consumer(tmp_path)
    started(old)
    journals = tmp_path / "state" / "expectation-consumers"
    legacy_value = json.loads((journals / f"{old.identity['key']}.json").read_text())
    attempted = legacy_value["bindings"]["review"]
    assert attempted["state"] == "started"
    _add_remote(repo, tmp_path / "state")
    from agentic_task.continuity import repository_identity

    key = repository_identity(repo)["key"]
    rival = {**attempted, "generation": "b" * 32, "state": "bound", "attempt_id": None,
             "observation": None}
    current = {**legacy_value, "repository_key": key, "bindings": {"review": rival},
               "recovery_required": ["elsewhere"],
               "initialized_at": "2026-01-01T00:00:00+00:00"}
    descriptor = os.open(journals / f"{key}.json", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w") as handle:
        handle.write(json.dumps(current, sort_keys=True) + "\n")

    new = ExpectationConsumer(repo, root=tmp_path / "state")

    journal = json.loads((journals / f"{key}.json").read_text())
    assert journal["bindings"] == {"review": rival}
    assert {"expectation_id": "review", "binding": attempted} in journal["history"]
    assert journal["recovery_required"] == ["elsewhere", "review"]
    assert journal["initialized_at"] == legacy_value["initialized_at"]
    assert not (journals / f"{old.identity['key']}.json").exists()
    with pytest.raises(ConsumerError, match="previously attempted"):
        bind(new)


def test_without_the_scheme_marker_the_journal_and_tokens_stay_on_the_path_key(tmp_path):
    repo, old = _path_keyed_consumer(tmp_path)
    append(old)
    before = status(old)
    _add_remote(repo, tmp_path / "state", enable=False)

    new = ExpectationConsumer(repo, root=tmp_path / "state")

    assert new.identity["key"] == old.identity["key"] == new.identity["legacy_key"]
    assert new.identity["forge_key"] != new.identity["key"]
    assert new.ledger == old.ledger and old.ledger.exists()
    bound = new.bind("review", runtime="codex", recipient_runtime="claude",
                     recipient_session="receiver", watermark=before["watermark"],
                     revision=before["revision"])
    assert bound["changed"] and bound["repository_key"] == old.identity["key"]
