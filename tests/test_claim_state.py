"""Prepared-operation records: exclusive, atomic, no-replace, and recoverable (spec §6)."""

from __future__ import annotations

import errno
import json
import os
from pathlib import Path
import pwd
import shutil
import stat
import struct
import subprocess
import sys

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


# --- Task 0101: the installer-created shared parent ---------------------------
# Init creates <common-dir>/agentic-task with mode 0755 under umask 022. The
# store must accept that owner-only-writable parent, keep its own directories
# exactly 0700, and never report an unsafe directory as "nothing there".


def _parent(store: PreparedStore) -> Path:
    return Path(store.common_dir) / "agentic-task"


@pytest.mark.parametrize("mode", [0o755, 0o750, 0o711, 0o700])
def test_owner_only_writable_shared_parent_is_accepted(store, mode):
    _parent(store).mkdir(mode=0o700)
    _parent(store).chmod(mode)
    try:
        store.reserve(_record())
        assert store.load("0001")["phase"] == "reserved"
        assert stat.S_IMODE((_parent(store) / "prepared").stat().st_mode) == 0o700
    finally:
        _parent(store).chmod(0o700)


@pytest.mark.parametrize("mode", [0o775, 0o757, 0o777, 0o722, 0o770])
def test_group_or_other_writable_shared_parent_is_refused(store, mode):
    _parent(store).mkdir(mode=0o700)
    _parent(store).chmod(mode)
    try:
        with pytest.raises(PreparedStateError, match="unsafe prepared-state directory"):
            store.reserve(_record())
    finally:
        _parent(store).chmod(0o700)


def test_shared_parent_must_be_a_real_directory(store, tmp_path):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir(mode=0o700)
    _parent(store).symlink_to(elsewhere)
    with pytest.raises(PreparedStateError, match="symlinked prepared-state directory"):
        store.reserve(_record())
    _parent(store).unlink()
    _parent(store).write_text("not a directory\n")
    with pytest.raises(PreparedStateError, match="unsafe prepared-state directory"):
        store.reserve(_record())


@pytest.mark.parametrize("sub", ["prepared", "published"])
def test_store_directories_stay_exactly_owner_only(store, sub):
    # Leave one live prepared record and one published tombstone behind.
    prepared = store.rewrite({**store.reserve(_record()), "phase": "prepared", "new_sha": B})
    store.publish(prepared, B, "2026-09-18T08:05:00Z")
    store.reserve(_record(operation="complete", operation_id="2" * 32, expected_authority_sha=B))
    (_parent(store) / sub).chmod(0o755)
    try:
        with pytest.raises(PreparedStateError, match="unsafe prepared-state directory"):
            if sub == "prepared":
                store.load("0001")
            else:
                store.tombstones("0001")
    finally:
        (_parent(store) / sub).chmod(0o700)


def test_absent_state_reads_as_empty_but_unsafe_state_is_reported(store):
    # Absence: nothing prepared or published yet.
    assert store.load("0001") is None and store.tombstones("0001") == []
    _parent(store).mkdir(mode=0o700)
    assert store.load("0001") is None and store.tombstones("0001") == []
    # An unsafe parent is reported as itself, not swallowed as "nothing there".
    _parent(store).chmod(0o777)
    try:
        with pytest.raises(PreparedStateError, match="unsafe prepared-state directory"):
            store.load("0001")
        with pytest.raises(PreparedStateError, match="unsafe prepared-state directory"):
            store.tombstones("0001")
    finally:
        _parent(store).chmod(0o700)


def test_foreign_owned_shared_parent_is_refused():
    # Chowning to another user needs root, so the owner rule is driven
    # through the production predicate with fabricated stat results.
    def marker(uid: int) -> os.stat_result:
        return os.stat_result((stat.S_IFDIR | 0o755, 1, 1, 2, uid, 0, 0, 0, 0, 0))

    claim_state._safe_shared_parent(marker(os.geteuid()), "parent")
    with pytest.raises(PreparedStateError, match="unsafe prepared-state directory"):
        claim_state._safe_shared_parent(marker(os.geteuid() + 1), "parent")


def _grant_nobody(path: Path, *, deny: bool) -> None:
    """Add an ACL entry for ``nobody`` on ``path``, or skip where unsupported.

    The entry names ``nobody``, not ``everyone``, so the owner can still clean
    up. On Linux the named entry is read-only: the ACL mask then keeps the
    group bits at r-x, so only the ACL check, not the mode check, can refuse.
    """
    if sys.platform == "darwin":
        effect = "deny" if deny else "allow"
        command = ["/bin/chmod", "+a", f"user:nobody {effect} add_file", str(path)]
    elif deny:
        pytest.skip("POSIX ACLs have no deny entries")
    else:
        setfacl = shutil.which("setfacl")
        if setfacl is None:
            pytest.skip("setfacl is not installed")
        command = [setfacl, "-m", "u:65534:r-x", str(path)]
    result = subprocess.run(command, capture_output=True, text=True, check=False)
    if result.returncode != 0:
        pytest.skip(f"cannot set an ACL here: {result.stderr.strip()}")


def test_non_deny_acl_on_the_shared_parent_is_refused(store):
    _parent(store).mkdir(mode=0o700)
    _parent(store).chmod(0o755)
    _grant_nobody(_parent(store), deny=False)
    with pytest.raises(PreparedStateError, match="unsupported access controls"):
        store.reserve(_record())
    assert not (_parent(store) / "prepared").exists()
    with pytest.raises(PreparedStateError, match="unsupported access controls"):
        store.load("0001")
    with pytest.raises(PreparedStateError, match="unsupported access controls"):
        store.tombstones("0001")


def test_deny_only_acl_on_the_shared_parent_is_accepted(store):
    _parent(store).mkdir(mode=0o700)
    _parent(store).chmod(0o755)
    _grant_nobody(_parent(store), deny=True)
    store.reserve(_record())
    assert store.load("0001")["phase"] == "reserved"


# --- Task 0103: the store's own directories and an unusable parent ------------
# prepared/ and published/ get the same access-control check as the parent and
# the coordination lock, and a parent the owner cannot read, write or search is
# refused up front instead of failing later with a raw PermissionError.

C = "c" * 40
UNUSABLE = "not readable, writable and searchable by its owner"


def _grant_other_keeping_mode(path: Path) -> None:
    """Give ``nobody`` write access on ``path`` without changing its mode bits.

    On Linux a named entry normally recomputes the ACL mask, which shows up as
    group bits, so the mode check would refuse before the ACL check runs. The
    access ACL is therefore written with an explicit empty mask: the mode stays
    0700 and only the ACL check can refuse. CI must exercise this, not skip it.
    """
    if sys.platform == "darwin":
        result = subprocess.run(
            ["/bin/chmod", "+a", "user:nobody allow add_file", str(path)],
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode != 0:
            pytest.skip(f"cannot set an ACL here: {result.stderr.strip()}")
        return
    if not sys.platform.startswith("linux"):
        pytest.skip("no ACL construction for this platform")
    undefined = 0xFFFFFFFF
    entries = (
        (0x01, 0o7, undefined),  # owner
        (0x02, 0o7, 65534),  # nobody, rwx
        (0x04, 0o0, undefined),  # owning group
        (0x10, 0o0, undefined),  # mask: keeps the group bits at ---
        (0x20, 0o0, undefined),  # other
    )
    value = struct.pack("<I", 2) + b"".join(struct.pack("<HHI", *entry) for entry in entries)
    try:
        os.setxattr(path, "system.posix_acl_access", value)
    except OSError as exc:
        if os.environ.get("CI"):
            raise
        pytest.skip(f"cannot set an ACL here: {exc}")


def _published_and_live(store: PreparedStore) -> dict:
    """One published claim tombstone and one live prepared completion."""
    claim = store.rewrite({**store.reserve(_record()), "phase": "prepared", "new_sha": B})
    store.publish(claim, B, "2026-09-18T08:05:00Z")
    live = store.reserve(_record(operation="complete", operation_id="2" * 32, expected_authority_sha=B))
    return store.rewrite({**live, "phase": "prepared", "new_sha": C})


def _state(store: PreparedStore) -> tuple[list[str], list[str]]:
    return _names(store, "prepared"), _names(store, "published")


def test_non_deny_acl_on_prepared_is_refused_by_every_operation_that_opens_it(store):
    live = _published_and_live(store)
    prepared = _parent(store) / "prepared"
    _grant_other_keeping_mode(prepared)
    assert stat.S_IMODE(prepared.stat().st_mode) == 0o700
    before = _state(store)
    for operation in (
        lambda: store.reserve(_record(task_id="0002", operation_id="3" * 32)),
        lambda: store.rewrite(live),
        lambda: store.load("0001"),
    ):
        with pytest.raises(PreparedStateError, match="unsupported access controls"):
            operation()
    assert _state(store) == before


def test_non_deny_acl_on_published_is_refused_by_every_operation_that_opens_it(store):
    live = _published_and_live(store)
    published = _parent(store) / "published"
    _grant_other_keeping_mode(published)
    assert stat.S_IMODE(published.stat().st_mode) == 0o700
    before = _state(store)
    with pytest.raises(PreparedStateError, match="unsupported access controls"):
        store.publish(live, C, "2026-09-18T08:10:00Z")
    with pytest.raises(PreparedStateError, match="unsupported access controls"):
        store.tombstones("0001")
    assert _state(store) == before


@pytest.mark.parametrize("sub", ["prepared", "published"])
def test_deny_only_acl_on_a_store_directory_is_accepted(store, sub):
    live = _published_and_live(store)
    _grant_nobody(_parent(store) / sub, deny=True)
    assert store.load("0001") == live
    store.publish(live, C, "2026-09-18T08:10:00Z")
    assert [t["operation"] for t in store.tombstones("0001")] == ["claim", "complete"]


def test_publish_checks_prepared_before_it_writes_a_tombstone(store):
    live = _published_and_live(store)
    (_parent(store) / "prepared").chmod(0o755)
    try:
        before = _state(store)
        with pytest.raises(PreparedStateError, match="unsafe prepared-state directory"):
            store.publish(live, C, "2026-09-18T08:10:00Z")
        assert _state(store) == before
    finally:
        (_parent(store) / "prepared").chmod(0o700)
    store.publish(live, C, "2026-09-18T08:10:00Z")
    assert [t["operation"] for t in store.tombstones("0001")] == ["claim", "complete"]


@pytest.mark.parametrize("mode", [0o555, 0o500, 0o644, 0o600, 0o300])
def test_shared_parent_the_owner_cannot_use_is_refused_before_any_write(store, mode):
    _parent(store).mkdir(mode=0o700)
    _parent(store).chmod(mode)
    try:
        for operation in (
            lambda: store.reserve(_record()),
            lambda: store.load("0001"),
            lambda: store.tombstones("0001"),
        ):
            with pytest.raises(PreparedStateError, match=UNUSABLE):
                operation()
    finally:
        _parent(store).chmod(0o700)
    assert os.listdir(_parent(store)) == []


def test_unusable_shared_parent_is_refused_even_with_its_store_directories_in_place(store):
    # This state works with the store directories already created, but the
    # parent rule refuses it on purpose: it is the same unusable parent.
    live = _published_and_live(store)
    _parent(store).chmod(0o555)
    try:
        for operation in (
            lambda: store.reserve(_record(task_id="0002", operation_id="3" * 32)),
            lambda: store.load("0001"),
            lambda: store.tombstones("0001"),
            lambda: store.publish(live, C, "2026-09-18T08:10:00Z"),
        ):
            with pytest.raises(PreparedStateError, match=UNUSABLE):
                operation()
    finally:
        _parent(store).chmod(0o700)
    assert store.load("0001") == live


@pytest.mark.parametrize("call", ["stat", "mkdir", "open"])
def test_os_refusal_on_a_state_directory_is_reported_not_raised(store, monkeypatch, call):
    real = getattr(os, call)

    def refuse(path, *args, **kwargs):
        if path == "prepared":
            raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), path)
        return real(path, *args, **kwargs)

    monkeypatch.setattr(claim_state.os, call, refuse)
    with pytest.raises(PreparedStateError, match="refused by the operating system"):
        store.reserve(_record())
    if call != "mkdir":  # a failed mkdir leaves nothing for a read to find
        with pytest.raises(PreparedStateError, match="refused by the operating system"):
            store.load("0001")


def test_owner_deny_entry_on_the_shared_parent_is_reported_not_raised(store):
    if sys.platform != "darwin":
        pytest.skip("only macOS ACLs can deny the owner")
    _parent(store).mkdir(mode=0o700)
    _parent(store).chmod(0o755)
    entry = f"user:{pwd.getpwuid(os.geteuid()).pw_name} deny add_subdirectory"
    subprocess.run(["/bin/chmod", "+a", entry, str(_parent(store))], check=True)
    try:
        # Some sandboxes store the entry but do not enforce it for the owner;
        # without a real refusal there is nothing for this test to observe.
        probe = _parent(store) / "probe"
        try:
            probe.mkdir()
        except PermissionError:
            pass
        else:
            probe.rmdir()
            pytest.skip("this environment does not enforce an owner deny entry")
        with pytest.raises(PreparedStateError, match="refused by the operating system"):
            store.reserve(_record())
    finally:
        subprocess.run(["/bin/chmod", "-N", str(_parent(store))], check=True)
