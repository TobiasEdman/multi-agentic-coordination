"""Renew only when due, without skipping fresh authority before a wake."""

from __future__ import annotations

from datetime import datetime, timedelta
import json
import sys
import time
from typing import Any

import pytest

from agentic_task import pilot_watcher
from agentic_task.pilot_watcher import (
    WatcherSessionError,
    _RenewingDeliveryClient,
    _SessionLease,
    build_watcher,
    command_wake_handler,
)
from agentic_task.remote import RemoteAPIError
from tests.test_pilot_watcher import DELIVERY, FakeBackend, environment


class Clock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def lease_context(tmp_path: Any, monkeypatch: Any) -> Any:
    clock = Clock()
    monkeypatch.setattr(pilot_watcher, "monotonic", clock)
    backend = FakeBackend()
    lease = _SessionLease(backend, environment(tmp_path))
    lease.bootstrap()
    return clock, backend, lease


def test_skipped_renewals_do_not_postpone_exact_deadline(lease_context: Any) -> None:
    clock, backend, lease = lease_context
    for _ in range(12):
        lease.renew_if_due()
        clock.advance(5)
    assert backend.heartbeats == []
    assert lease.seconds_until_renewal() == 0
    lease.renew_if_due()
    assert len(backend.heartbeats) == 1
    assert lease.seconds_until_renewal() == 60
    lease.renew_if_due()
    assert len(backend.heartbeats) == 1


@pytest.mark.parametrize("operation", ["read_deliveries", "acknowledge_delivery"])
def test_poll_and_ack_skip_renewal_but_keep_pinned_identity(
    lease_context: Any, monkeypatch: Any, operation: str
) -> None:
    clock, backend, lease = lease_context
    requests = []
    monkeypatch.setattr(
        backend, operation, lambda request: requests.append(request) or {"ok": True}
    )
    client = _RenewingDeliveryClient(lease)
    for _ in range(12):
        getattr(client, operation)({"delivery_id": "message"})
        clock.advance(5)
    assert backend.heartbeats == []
    assert len(requests) == 12
    assert all(request["session_id"] == "session-watcher" for request in requests)
    assert all(request["credential_id"] == "credential-watcher" for request in requests)
    assert all(request["human_principal_id"] == "human-watcher" for request in requests)
    getattr(client, operation)({"delivery_id": "message"})
    assert len(backend.heartbeats) == 1


def test_short_idle_calls_share_the_same_renewal_deadline(lease_context: Any) -> None:
    clock, backend, lease = lease_context
    for _ in range(11):
        lease.idle(5, clock.advance, lambda: False)
    assert backend.heartbeats == []
    lease.idle(5, clock.advance, lambda: False)
    assert len(backend.heartbeats) == 1
    lease.idle(190, clock.advance, lambda: False)
    assert len(backend.heartbeats) == 4
    assert lease.seconds_until_renewal() == 50


def test_idle_stopping_at_due_boundary_does_not_renew(lease_context: Any) -> None:
    clock, backend, lease = lease_context
    lease.idle(300, clock.advance, lambda: clock.now >= 160)
    assert clock.now == 160
    assert backend.heartbeats == []


def test_poll_wake_ack_and_idle_share_the_latest_deadline(lease_context: Any) -> None:
    clock, backend, lease = lease_context
    clock.advance(59)
    client = _RenewingDeliveryClient(lease)
    client.read_deliveries({})
    assert backend.heartbeats == []
    wake = command_wake_handler(
        ["/usr/bin/true"],
        timeout_seconds=2,
        heartbeat=lease.renew,
        heartbeat_due_in=lease.seconds_until_renewal,
    )
    wake(DELIVERY)
    client.acknowledge_delivery({"delivery_id": "message"})
    assert len(backend.heartbeats) == 1
    lease.idle(59, clock.advance, lambda: False)
    assert len(backend.heartbeats) == 1
    lease.idle(1, clock.advance, lambda: False)
    assert len(backend.heartbeats) == 2


def test_local_wall_clock_jumps_do_not_change_renewal_due_time(
    lease_context: Any, monkeypatch: Any
) -> None:
    clock, backend, lease = lease_context
    for wall_time in [0, 1e12, -1e12]:
        monkeypatch.setattr(pilot_watcher.time, "time", lambda: wall_time)
        clock.advance(10)
        lease.renew_if_due()
    assert backend.heartbeats == []
    assert lease.seconds_until_renewal() == 30


@pytest.mark.parametrize("fault", ["missing_receipt", "wrong_binding", "denied"])
@pytest.mark.parametrize("before_due", [False, True])
def test_failed_receipt_does_not_advance_the_due_time(
    lease_context: Any, monkeypatch: Any, fault: str, before_due: bool
) -> None:
    clock, backend, lease = lease_context
    clock.advance(5 if before_due else 60)
    heartbeat = backend.heartbeat

    def broken(request: Any) -> Any:
        result = heartbeat(request)
        if fault == "missing_receipt":
            result.pop("session_binding")
        elif fault == "wrong_binding":
            result["session_binding"]["human_principal_id"] = "another-human"
        else:
            result = {"ok": False, "error": {"code": "credential_revoked"}}
        return result

    monkeypatch.setattr(backend, "heartbeat", broken)
    with pytest.raises(WatcherSessionError):
        lease.renew()
    assert lease.seconds_until_renewal() == 0
    with pytest.raises(WatcherSessionError):
        lease.renew_if_due()
    assert lease.seconds_until_renewal() == 0
    assert len(backend.heartbeats) == 2


class ShortLease(FakeBackend):
    ttl = 90.0

    def _lease(self) -> Any:
        result = super()._lease()
        result["expires_at"] = (
            datetime.fromisoformat(result["server_time"]) + timedelta(seconds=self.ttl)
        ).isoformat()
        return result


@pytest.mark.parametrize("ttl", [0.000001, 0.001, 0.03, 0.299999])
def test_unsupported_tiny_lease_fails_before_poll_or_wake(tmp_path: Any, ttl: float) -> None:
    backend = ShortLease([dict(DELIVERY)])
    backend.ttl = ttl
    with pytest.raises(WatcherSessionError, match="could not be renewed"):
        build_watcher(environment(tmp_path), backend=backend)
    assert backend.polls == 0
    assert backend.acknowledged == []


def test_minimum_effective_lease_is_accepted(tmp_path: Any, monkeypatch: Any) -> None:
    monkeypatch.setattr(pilot_watcher, "monotonic", Clock())
    backend = ShortLease()
    backend.ttl = 0.3
    lease = _SessionLease(backend, environment(tmp_path))
    lease.bootstrap()
    assert lease.seconds_until_renewal() == pytest.approx(0.1)


def test_transport_time_is_deducted_before_scheduling_next_renewal(
    tmp_path: Any, monkeypatch: Any
) -> None:
    clock = Clock()
    monkeypatch.setattr(pilot_watcher, "monotonic", clock)
    backend = ShortLease()
    lease = _SessionLease(backend, environment(tmp_path))
    lease.bootstrap()
    assert lease.seconds_until_renewal() == 30
    clock.advance(30)
    heartbeat = backend.heartbeat

    def delayed(request: Any) -> Any:
        result = heartbeat(request)
        clock.advance(30)
        return result

    monkeypatch.setattr(backend, "heartbeat", delayed)
    lease.renew_if_due()
    assert lease.seconds_until_renewal() == 20
    assert lease.interval == 20


def test_response_that_outlived_its_lease_is_not_accepted(tmp_path: Any, monkeypatch: Any) -> None:
    clock = Clock()
    monkeypatch.setattr(pilot_watcher, "monotonic", clock)
    backend = ShortLease()
    lease = _SessionLease(backend, environment(tmp_path))
    lease.bootstrap()
    heartbeat = backend.heartbeat

    def delayed(request: Any) -> Any:
        result = heartbeat(request)
        clock.advance(90)
        return result

    monkeypatch.setattr(backend, "heartbeat", delayed)
    with pytest.raises(WatcherSessionError):
        lease.renew()
    assert lease.seconds_until_renewal() == 0


def test_25_deliveries_keep_25_pre_wake_checks_without_poll_ack_renewals(tmp_path: Any) -> None:
    deliveries = [{**DELIVERY, "delivery_id": f"delivery-{i}"} for i in range(25)]
    backend = FakeBackend(deliveries)
    watcher, _ = build_watcher(environment(tmp_path), backend=backend)
    assert watcher.poll_once() == 25
    assert backend.polls == 1
    assert len(backend.acknowledged) == 25
    assert len(backend.heartbeats) == 25
    assert all(request["require_session_binding"] is True for request in backend.heartbeats)


def test_revocation_after_poll_is_checked_before_wake(tmp_path: Any) -> None:
    class RevokedAfterPoll(FakeBackend):
        def heartbeat(self, request: Any) -> Any:
            if self.polls:
                raise RemoteAPIError("credential_revoked", "revoked", request_id=None, status=401)
            return super().heartbeat(request)

    backend = RevokedAfterPoll([dict(DELIVERY)])
    effect = tmp_path / "effect"
    watcher, _ = build_watcher(
        environment(
            tmp_path,
            AGENTIC_WATCHER_WAKE_COMMAND_JSON=json.dumps(
                [
                    sys.executable,
                    "-c",
                    "from pathlib import Path; import sys; Path(sys.argv[1]).touch()",
                    str(effect),
                ]
            ),
        ),
        backend=backend,
    )
    with pytest.raises(RemoteAPIError):
        watcher.poll_once()
    assert not effect.exists()
    assert backend.acknowledged == []
    assert not (tmp_path / "journal" / "delivery-1.handled.json").exists()


def test_long_wake_uses_shared_due_time_instead_of_fallback_interval(tmp_path: Any) -> None:
    renewals = []
    deadline = 0.0

    def heartbeat() -> None:
        nonlocal deadline
        renewals.append(time.monotonic())
        deadline = time.monotonic() + 0.03

    wake = command_wake_handler(
        [sys.executable, "-c", "import time; time.sleep(.2)"],
        timeout_seconds=2,
        heartbeat=heartbeat,
        heartbeat_interval=lambda: 60,
        heartbeat_due_in=lambda: max(0.0, deadline - time.monotonic()),
    )
    wake(DELIVERY)
    assert len(renewals) >= 3
