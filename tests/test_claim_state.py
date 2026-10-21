"""Prepared-operation records: exclusive, atomic, no-replace, and recoverable (spec §6)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import stat

import pytest

from agentic_task import claim_state
from agentic_task.claim_state import (
    PreparedRecordExists,
    PreparedStateError,
    PreparedStore,
    validate_record,
)

A = "a" * 40
B = "b" * 40


def _record(**overrides):
    value = {
        "schema_version": "1",
        "phase": "reserved",
        "operation_id": "0" * 32,
        "operation": "claim",
        "task_id": "0001",
        "repository_identity": {"dev_ino": "1:2", "authority": "sha256:" + "c" * 64},
        "expected_authority_sha": None,
        "branch": "refs/heads/main",
        "base_head": A,
        "actor": {"agent_id": "te-claude", "runtime": "claude", "model": "Test Model 1"},
        "prepared_at": "2026-09-18T08:00:00Z",
    }
    value.update(overrides)
    return value


@pytest.fixture
def store(tmp_path: Path) -> PreparedStore:
    common = tmp_path / "common"
    common.mkdir(mode=0o700)
    return PreparedStore(common)


def _names(store: PreparedStore, sub: str) -> list[str]:
    root = store.common_dir / "agentic-task" / sub
    return sorted(os.listdir(root)) if root.exists() else []


def test_reserve_publishes_a_complete_record_atomically_and_no_replace(store):
    assert store.load("0001") is None
    first = store.reserve(_record())
    assert store.load("0001") == first
    assert _names(store, "prepared") == ["0001.json"]
    root = store.common_dir / "agentic-task"
    for path in (root, root / "prepared"):
        assert stat.S_IMODE(path.stat().st_mode) == 0o700
    assert stat.S_IMODE((root / "prepared" / "0001.json").stat().st_mode) == 0o600
    with pytest.raises(PreparedRecordExists) as error:
        store.reserve(_record(operation_id="1" * 32, actor={"agent_id": "other", "runtime": "codex", "model": "m"}))
    assert error.value.existing == first
    assert "run --resume 0001 from that worktree" in str(error.value)
    # Nothing of the loser survives: no temporary, the winner's bytes intact.
    assert _names(store, "prepared") == ["0001.json"]
    assert store.load("0001") == first


def test_interrupted_reservation_leaves_only_a_temporary_that_the_next_reserve_sweeps(store, monkeypatch):
    calls = {"link": 0}
    real_link = os.link

    def failing_link(*args, **kwargs):
        calls["link"] += 1
        raise OSError(5, "interrupted before link")

    monkeypatch.setattr(claim_state.os, "link", failing_link)
    with pytest.raises(OSError):
        store.reserve(_record())
    monkeypatch.setattr(claim_state.os, "link", real_link)
    # The temporary was removed by the failing path itself...
    assert _names(store, "prepared") == []
    # ...and a temporary left behind by a hard crash is swept before publication.
    stale = store.common_dir / "agentic-task" / "prepared" / f".0001.{'f' * 32}.tmp"
    stale.write_text("{}")
    stale.chmod(0o600)
    store.reserve(_record())
    assert _names(store, "prepared") == ["0001.json"]
    assert store.load("0001") is not None


def test_rewrite_advances_the_phase_only_for_the_same_operation(store):
    reserved = store.reserve(_record())
    committed = store.rewrite({**reserved, "phase": "committed", "new_sha": B})
    assert store.load("0001")["phase"] == "committed"
    with pytest.raises(PreparedStateError, match="another operation"):
        store.rewrite({**committed, "operation_id": "1" * 32})
    with pytest.raises(PreparedStateError, match="new sha"):
        store.rewrite({**reserved, "phase": "committed"})
    with pytest.raises(PreparedStateError, match="tombstone"):
        store.rewrite({**committed, "phase": "published", "confirmed_authority_sha": B})
    prepared = store.rewrite({**committed, "phase": "prepared"})
    assert store.load("0001") == prepared


def test_publish_moves_the_record_to_an_operation_scoped_tombstone(store):
    reserved = store.reserve(_record())
    prepared = store.rewrite({**reserved, "phase": "prepared", "new_sha": B})
    tombstone = store.publish(prepared, B, "2026-09-18T08:05:00Z")
    assert store.load("0001") is None
    assert _names(store, "prepared") == []
    assert _names(store, "published") == [f"0001.claim.{'0' * 32}.json"]
    assert store.tombstones("0001") == [tombstone]
    assert tombstone["confirmed_authority_sha"] == B and tombstone["phase"] == "published"
    # A later completion leaves a second tombstone, distinguished by operation.
    completion = store.reserve(_record(operation="complete", operation_id="2" * 32, expected_authority_sha=B))
    completion = store.rewrite({**completion, "phase": "prepared", "new_sha": "d" * 40})
    store.publish(completion, "d" * 40, "2026-09-18T09:00:00Z")
    assert [t["operation"] for t in store.tombstones("0001")] == ["claim", "complete"]
    assert store.tombstones("0002") == []


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"phase": "sideways"}, "phase is invalid"),
        ({"operation": "delete"}, "operation is invalid"),
        ({"task_id": "1"}, "task id is invalid"),
        ({"operation_id": "xyz"}, "operation id is invalid"),
        ({"base_head": "short"}, "base head is invalid"),
        ({"branch": "main"}, "branch is invalid"),
        ({"expected_authority_sha": "nope"}, "expected authority is invalid"),
        ({"operation": "complete"}, "completion must record"),
        ({"operation": "abandon", "abandon_reason": "gone"}, "abandonment must record the claim"),
        ({"operation": "abandon", "expected_authority_sha": A}, "must record its reason"),
        (
            {"operation": "abandon", "expected_authority_sha": A, "abandon_reason": " \t"},
            "must record its reason",
        ),
        (
            {"operation": "abandon", "expected_authority_sha": A, "abandon_reason": " padded "},
            "must record its reason",
        ),
        (
            {"operation": "abandon", "expected_authority_sha": A, "abandon_reason": "x" * 1001},
            "must record its reason",
        ),
        ({"operation": "abandon", "expected_authority_sha": A, "abandon_reason": 7}, "must record its reason"),
        ({"abandon_reason": "claims carry no reason"}, "only an abandonment records a reason"),
        ({"repository_identity": {"dev_ino": "1:2"}}, "repository identity is invalid"),
        ({"actor": {"agent_id": "x"}}, "actor is invalid"),
        ({"new_sha": A}, "reserved record cannot carry"),
        ({"phase": "committed"}, "new sha is missing"),
        ({"phase": "published", "new_sha": A}, "confirmed authority"),
        ({"schema_version": "2"}, "schema version"),
    ],
)
def test_validate_record_rejects_every_malformed_shape(change, message):
    with pytest.raises(PreparedStateError, match=message):
        validate_record(_record(**change))
    with pytest.raises(PreparedStateError, match="not an object"):
        validate_record([_record()])


def test_load_rejects_unsafe_files_and_symlinked_directories(store, tmp_path):
    store.reserve(_record())
    record = store.common_dir / "agentic-task" / "prepared" / "0001.json"
    record.chmod(0o644)
    with pytest.raises(PreparedStateError, match="unsafe prepared record"):
        store.load("0001")
    record.chmod(0o600)
    record.write_text("not json")
    with pytest.raises(PreparedStateError, match="not valid JSON"):
        store.load("0001")
    record.write_text(json.dumps(_record(task_id="0002")))
    with pytest.raises(PreparedStateError, match="names another state"):
        store.load("0001")
    other = tmp_path / "elsewhere"
    other.mkdir(mode=0o700)
    prepared = store.common_dir / "agentic-task" / "prepared"
    record.unlink()
    prepared.rmdir()
    prepared.symlink_to(other)
    with pytest.raises(PreparedStateError, match="symlinked"):
        store.reserve(_record())
    with pytest.raises(PreparedStateError, match="task id must be four digits"):
        store.load("../x")


def test_rewrite_sweeps_a_temporary_left_by_an_interrupted_rename(store, monkeypatch):
    reserved = store.reserve(_record())
    real_rename = claim_state.os.rename

    def interrupted(*args, **kwargs):
        raise RuntimeError("interrupted before rename")

    monkeypatch.setattr(claim_state.os, "rename", interrupted)
    with pytest.raises(RuntimeError):
        store.rewrite({**reserved, "phase": "committed", "new_sha": B})
    monkeypatch.setattr(claim_state.os, "rename", real_rename)
    # The interruption leaves the temporary behind under the operation's own
    # deterministic name — the window that used to block every later attempt.
    assert [name for name in _names(store, "prepared") if name.endswith(".tmp")] == [
        f".0001.{'0' * 32}.tmp"
    ]
    # The reservation itself survives and the next attempt is not blocked.
    assert store.load("0001") == reserved
    committed = store.rewrite({**reserved, "phase": "committed", "new_sha": B})
    assert store.load("0001") == committed
    assert [name for name in _names(store, "prepared") if name.endswith(".tmp")] == []


def test_publish_accepts_its_own_tombstone_and_rejects_a_different_outcome(store):
    reserved = store.reserve(_record())
    prepared = store.rewrite({**reserved, "phase": "prepared", "new_sha": B})
    first = store.publish(prepared, B, "2026-09-18T08:05:00Z")
    # Replay of the same operation keeps the original tombstone byte-for-byte.
    store.reserve(_record())  # the interrupted window leaves the record behind
    again = store.publish(prepared, B, "2026-09-18T09:99:00Z".replace("99", "10"))
    assert again == first and store.tombstones("0001") == [first]
    assert store.load("0001") is None
    # A different outcome under the same operation id is never silently kept.
    store.reserve(_record())
    with pytest.raises(PreparedStateError, match="different published record"):
        store.publish(prepared, "d" * 40, "2026-09-18T09:20:00Z")


def test_tombstones_published_in_the_same_second_keep_publication_order(store):
    # published_at has one-second resolution; CI published a claim and its
    # abandon in the same second and name order put "abandon" first.
    claim = store.reserve(_record())
    claim = store.rewrite({**claim, "phase": "prepared", "new_sha": B})
    store.publish(claim, B, "2026-09-18T08:05:00Z")
    abandon = store.reserve(_record(operation="abandon", operation_id="3" * 32,
                                    expected_authority_sha=B, abandon_reason="same second"))
    abandon = store.rewrite({**abandon, "phase": "prepared", "new_sha": "e" * 40})
    store.publish(abandon, "e" * 40, "2026-09-18T08:05:00Z")
    assert [t["operation"] for t in store.tombstones("0001")] == ["claim", "abandon"]


def test_abandon_is_an_operation_with_its_own_tombstone_and_reason(store):
    claim = store.reserve(_record())
    claim = store.rewrite({**claim, "phase": "prepared", "new_sha": B})
    store.publish(claim, B, "2026-09-18T08:05:00Z")
    abandon = store.reserve(
        _record(
            operation="abandon",
            operation_id="3" * 32,
            expected_authority_sha=B,
            abandon_reason="superseded by 0002",
        )
    )
    assert store.load("0001")["abandon_reason"] == "superseded by 0002"
    abandon = store.rewrite({**abandon, "phase": "prepared", "new_sha": "e" * 40})
    tombstone = store.publish(abandon, "e" * 40, "2026-09-18T09:00:00Z")
    assert f"0001.abandon.{'3' * 32}.json" in _names(store, "published")
    assert [t["operation"] for t in store.tombstones("0001")] == ["claim", "abandon"]
    assert tombstone["abandon_reason"] == "superseded by 0002"
    # A replay of the same operation id under another reason is a different outcome.
    store.reserve(_record(operation="abandon", operation_id="3" * 32, expected_authority_sha=B,
                          abandon_reason="other"))
    with pytest.raises(PreparedStateError, match="differs in abandon_reason"):
        store.publish({**abandon, "abandon_reason": "other"}, "e" * 40, "2026-09-18T09:10:00Z")
