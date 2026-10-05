"""Regressions for the PR116 receipt defects.

Offline only: fake transports, no credentials, no network and no live
repository state.

The concurrency case is driven from inside the winner's critical section
rather than from a thread barrier. Exclusive reservation deliberately
removes the synchronisation point the earlier probe used -- "both
invocations past a separate existence check" is no longer a reachable
state -- so the interleaving is produced by running the duplicate while
the winner sits between its reservation and its single mutation. The
invariant is unchanged: a duplicate must refuse without opening a
publisher and without altering the winner's receipt.

The write-integrity cases drive `os.write` directly: a descriptor that
accepts one byte at a time, one that accepts nothing while reporting
success, and one that refuses outright. The patch is narrowed to the
descriptor the command reserved, so nothing else in the process sees it.
"""
from __future__ import annotations

import errno
import json
import os
from concurrent.futures import ThreadPoolExecutor

import pytest

import test_pull_integration_command as command_tests
from agentic_task import pull_integration as command
from agentic_task.github_integration import GitHubError
from test_pull_integration_command import BASE, HEAD, FakeTransport, _run

# `wired` is bound by assignment rather than imported under its own name:
# a plain `from ... import wired` leaves an unused module-level import that
# every `wired` parameter below shadows, which is what pyflakes reports as
# F811. Rebinding through the module keeps the fixture discoverable by
# pytest without a noqa and without relaxing the rule.
wired = command_tests.wired


def test_the_receipt_is_reserved_before_any_transport_is_constructed(wired, monkeypatch):
    """Ordering is the guarantee: reserve the path, then build a publisher."""
    order: list[str] = []

    class Ordered(FakeTransport):
        def __init__(self, target, *, private_key_pem):
            order.append(f"construct:{wired['receipt'].exists()}")
            super().__init__(target, private_key_pem=private_key_pem)

        def open_publisher(self):
            order.append(f"open:{wired['receipt'].exists()}")
            super().open_publisher()

    monkeypatch.setattr(command, "PullIntegrationTransport", Ordered)
    assert _run(wired)["integration"] == "confirmed"
    assert order == ["construct:True", "open:True"]


def test_a_duplicate_in_the_mutation_window_cannot_overwrite_the_winner(wired, monkeypatch):
    """The reviewer's concurrent-overwrite finding, made deterministic.

    The duplicate runs while the first invocation is between its
    reservation and its single mutation: it must refuse, construct no
    transport, and leave the winner's receipt byte-identical.
    """
    observed: dict[str, object] = {}

    class Reentrant(FakeTransport):
        def integrate(self, *, commit_message):
            before = wired["receipt"].read_text()
            with pytest.raises(command.IntegrationRefused) as refusal:
                _run(wired)
            observed["refusal"] = str(refusal.value)
            observed["transports"] = len(FakeTransport.instances)
            observed["untouched"] = wired["receipt"].read_text() == before
            return super().integrate(commit_message=commit_message)

    monkeypatch.setattr(command, "PullIntegrationTransport", Reentrant)
    receipt = _run(wired)

    assert receipt["integration"] == "confirmed"
    assert "receipt already exists" in observed["refusal"]
    assert observed["transports"] == 1
    assert observed["untouched"] is True
    # The duplicate refused before reading the verdict or the gate at all.
    assert len(wired["gate_calls"]) == 1
    saved = json.loads(wired["receipt"].read_text())
    assert saved["integration"] == "confirmed"
    assert saved["result"]["parents"] == [BASE, HEAD]


def test_two_real_invocations_leave_exactly_one_winning_receipt(wired, monkeypatch):
    """Two threads, one receipt, one mutation; no ordering is assumed."""

    class Counting(FakeTransport):
        integrations = 0

        def integrate(self, *, commit_message):
            type(self).integrations += 1
            return super().integrate(commit_message=commit_message)

    monkeypatch.setattr(command, "PullIntegrationTransport", Counting)

    def run(_):
        try:
            return _run(wired)["integration"]
        except command.IntegrationRefused:
            return "refused_duplicate"

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = sorted(pool.map(run, range(2)))

    assert outcomes == ["confirmed", "refused_duplicate"]
    assert Counting.integrations == 1
    saved = json.loads(wired["receipt"].read_text())
    assert saved["integration"] == "confirmed"
    assert saved["result"]["parents"] == [BASE, HEAD]


def test_a_refusal_before_the_first_mint_frees_the_path_for_a_corrected_run(wired):
    """A refusal that changed nothing must not leave a receipt to clear.

    The reservation is taken before the preconditions run, so it has to be
    handed back when they refuse: otherwise fixing the gate and rerunning
    would be blocked by a receipt that describes no outcome at all.
    """
    wired["gate"] = (False, ["review-decision"])
    with pytest.raises(command.IntegrationRefused, match="merge gate refused"):
        _run(wired)
    assert not wired["receipt"].exists()
    assert FakeTransport.instances == []

    wired["gate"] = (True, [])
    assert _run(wired)["integration"] == "confirmed"


def test_an_unexpected_precondition_failure_also_frees_the_reservation(wired, monkeypatch):
    def exploding(owner, repository):
        raise RuntimeError("read-only query crashed")

    monkeypatch.setattr(command, "_default_branch", exploding)
    with pytest.raises(RuntimeError):
        _run(wired)
    assert not wired["receipt"].exists()
    assert FakeTransport.instances == []


def test_a_failure_after_the_mint_keeps_the_receipt_and_blocks_a_retry(wired, monkeypatch):
    """Once a credential exists, this run owns its evidence either way."""

    class FailingOpen(FakeTransport):
        def open_publisher(self):
            self.events.append("open")
            raise GitHubError("github_permission_denied")

    monkeypatch.setattr(command, "PullIntegrationTransport", FailingOpen)
    with pytest.raises(GitHubError):
        _run(wired)
    written = json.loads(wired["receipt"].read_text())
    assert written["integration"] == "refused"
    assert written["error"] == "github_permission_denied"
    assert "result" not in written
    with pytest.raises(command.IntegrationRefused, match="receipt already exists"):
        _run(wired)


def test_post_merge_disagreement_records_uncertain_rather_than_confirmed(wired, monkeypatch):
    """The wrong-target case as the command sees it: uncertain, no result."""

    class Unverified(FakeTransport):
        def integrate(self, *, commit_message):
            self.events.append("integrate")
            self.integration_attempted = True
            raise GitHubError("pull_integration_effect_unverified")

    monkeypatch.setattr(command, "PullIntegrationTransport", Unverified)
    with pytest.raises(GitHubError):
        _run(wired)
    written = json.loads(wired["receipt"].read_text())
    assert written["integration"] == "uncertain"
    assert written["error"] == "pull_integration_effect_unverified"
    assert "result" not in written
    assert written["cleanup"] == "completed"


def _reserved_descriptor(monkeypatch):
    """Capture the descriptor the command reserves for its own receipt."""
    reserved: list[int] = []
    reserve = command._reserve_receipt

    def recording(receipt_path):
        handle = reserve(receipt_path)
        reserved.append(handle)
        return handle

    monkeypatch.setattr(command, "_reserve_receipt", recording)
    return reserved


def _writes_to(reserved, behaviour, monkeypatch):
    """Make `os.write` misbehave for the reserved descriptor and nothing else.

    Every other descriptor in the process -- pytest's own capture included --
    is delegated to the real `os.write` unchanged.
    """
    real_write = os.write

    def write(fd, data):
        if reserved and fd == reserved[-1]:
            return behaviour(real_write, fd, data)
        return real_write(fd, data)

    monkeypatch.setattr(os, "write", write)
    return real_write


def _accepts_one_byte(real_write, fd, data):
    return real_write(fd, data[:1])


def _accepts_nothing(real_write, fd, data):
    """Reports success while storing nothing, as a full filesystem may."""
    return 0


def _refuses(real_write, fd, data):
    raise OSError(errno.ENOSPC, "No space left on device")


def test_a_short_write_is_completed_rather_than_left_truncated(wired, monkeypatch):
    """`os.write` may accept part of its payload; the receipt must still parse.

    The defect is silent: the unchecked return value made a truncated,
    unparseable receipt indistinguishable from a recorded one.
    """
    reserved = _reserved_descriptor(monkeypatch)
    _writes_to(reserved, _accepts_one_byte, monkeypatch)

    receipt = _run(wired)

    assert receipt["integration"] == "confirmed"
    written = json.loads(wired["receipt"].read_text())
    assert written["integration"] == "confirmed"
    assert written["result"]["parents"] == [BASE, HEAD]
    assert written["verdict"]["head_sha"] == HEAD


@pytest.mark.parametrize("behaviour", [_accepts_nothing, _refuses],
                         ids=["accepts-nothing", "enospc"])
def test_a_receipt_that_cannot_be_written_frees_the_path_and_the_descriptor(
    wired, monkeypatch, behaviour,
):
    """The first write is a pre-effect step, so its failure has to clean up.

    Nothing is minted and no transport exists at that point, so a write that
    stores nothing must not leave a reserved path and a live descriptor for an
    operator to clear -- and must never report a confirmed outcome from a file
    that was never written.
    """
    reserved = _reserved_descriptor(monkeypatch)
    _writes_to(reserved, behaviour, monkeypatch)

    with pytest.raises(OSError) as failure:
        _run(wired)

    assert failure.value.errno == errno.ENOSPC
    assert FakeTransport.instances == []  # no transport was ever constructed
    with pytest.raises(OSError) as closed:
        os.fstat(reserved[-1])
    assert closed.value.errno == errno.EBADF  # the descriptor was handed back
    assert not wired["receipt"].exists()  # and so was the reservation


def test_a_write_failure_after_the_mint_keeps_the_reservation(wired, monkeypatch):
    """A minted credential makes this run the owner of its path either way.

    Handing the path back here would let a retry mint a second credential
    against a pull request this run may already have mutated, so the
    reservation stands even though its contents may be partial.
    """
    reserved = _reserved_descriptor(monkeypatch)
    minted: list[str] = []
    accepted: list[int] = []

    class Minting(FakeTransport):
        def open_publisher(self):
            minted.append("open")
            super().open_publisher()

    def first_write_only(real_write, fd, data):
        if accepted:
            raise OSError(errno.ENOSPC, "No space left on device")
        accepted.append(len(data))
        return real_write(fd, data)

    monkeypatch.setattr(command, "PullIntegrationTransport", Minting)
    real_write = _writes_to(reserved, first_write_only, monkeypatch)

    with pytest.raises(OSError):
        _run(wired)

    assert minted == ["open"]  # the credential was minted before the failure
    with pytest.raises(OSError) as closed:
        os.fstat(reserved[-1])
    assert closed.value.errno == errno.EBADF
    assert wired["receipt"].exists()
    monkeypatch.setattr(os, "write", real_write)
    with pytest.raises(command.IntegrationRefused, match="receipt already exists"):
        _run(wired)
