from __future__ import annotations

import json
import subprocess
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from agentic_task.pilot_watcher import (
    MAX_HEARTBEAT_FAILURES,
    SessionRenewal,
    WatcherConfigurationError,
    WatcherWakeError,
    _SessionBinding,
    build_watcher,
    command_wake_handler,
    run_supervisor,
)
from agentic_task.remote import RemoteAPIError, RemoteCoordinationError


DELIVERY: dict[str, Any] = {
    "delivery_id": "delivery-1",
    "signature": "hmac-sha256:" + "a" * 64,
    "payload": {"artifact_sha": "b" * 64},
}


class FakeBackend:
    """Authenticated remote client stand-in for the watcher supervisor."""

    def __init__(self, deliveries: list[dict[str, Any]] | None = None) -> None:
        self.deliveries = deliveries if deliveries is not None else []
        self.sessions: list[Mapping[str, Any]] = []
        self.acknowledged: list[str] = []
        self.polls = 0
        self.heartbeats: list[Mapping[str, Any]] = []

    def start_session(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        self.sessions.append(dict(request))
        # The service binds identity, so it returns the session and credential
        # the watcher must present when renewing.
        return {
            "ok": True,
            "session": {
                "session_id": "session-watcher",
                "credential_id": "credential-watcher",
            },
        }

    def heartbeat(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        assert request["session_id"] == "session-watcher"
        assert request["credential_id"] == "credential-watcher"
        self.heartbeats.append(dict(request))
        return {"ok": True, "session_id": "session-watcher"}

    def read_deliveries(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        assert request["project_id"] == "example-consumer-pilot"
        self.polls += 1
        return {"ok": True, "deliveries": [dict(item) for item in self.deliveries]}

    def acknowledge_delivery(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        self.acknowledged.append(str(request["delivery_id"]))
        self.deliveries = [
            item
            for item in self.deliveries
            if item["delivery_id"] != request["delivery_id"]
        ]
        return {"ok": True, "state": "acknowledged"}


def environment(tmp_path: Path, **overrides: str) -> dict[str, str]:
    values = {
        "AGENTIC_WATCHER_PROJECT_ID": "example-consumer-pilot",
        "AGENTIC_WATCHER_JOURNAL_ROOT": str(tmp_path / "journal"),
        "AGENTIC_WATCHER_WAKE_COMMAND_JSON": json.dumps(["/usr/bin/true"]),
        "AGENTIC_WATCHER_CLONE_ID": "clone-watcher",
        "AGENTIC_WATCHER_WORKTREE_ID": "main",
        "AGENTIC_WATCHER_ROLE": "monitor",
        "AGENTIC_WATCHER_RUNTIME": "claude",
        "AGENTIC_WATCHER_MODEL": "claude-opus",
    }
    values.update(overrides)
    return values


def test_wake_handler_forwards_signed_record_and_succeeds() -> None:
    captured: dict[str, Any] = {}

    def runner(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        captured["argv"] = argv
        captured["input"] = kwargs["input"]
        assert kwargs["shell"] is False
        return subprocess.CompletedProcess(argv, 0, b"", b"")

    wake = command_wake_handler(["/usr/local/bin/wake"], timeout_seconds=5, runner=runner)
    wake(DELIVERY)
    assert captured["argv"] == ["/usr/local/bin/wake"]
    assert json.loads(captured["input"]) == DELIVERY


def test_wake_handler_fails_closed_on_nonzero_exit_and_timeout() -> None:
    def failing(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        return subprocess.CompletedProcess(argv, 3, b"", b"")

    wake = command_wake_handler(["/usr/local/bin/wake"], timeout_seconds=5, runner=failing)
    with pytest.raises(WatcherWakeError):
        wake(DELIVERY)

    def hanging(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        raise subprocess.TimeoutExpired(argv, kwargs["timeout"])

    hung = command_wake_handler(["/usr/local/bin/wake"], timeout_seconds=5, runner=hanging)
    with pytest.raises(WatcherWakeError):
        hung(DELIVERY)


def test_build_watcher_bootstraps_receiver_session(tmp_path: Path) -> None:
    backend = FakeBackend()
    runtime = build_watcher(environment(tmp_path), backend=backend)
    assert runtime.poll_seconds == 60
    assert len(backend.sessions) == 1
    session = backend.sessions[0]
    assert session["roles"] == ["monitor"]
    assert session["runtime"] == "claude"
    journal = tmp_path / "journal"
    assert journal.is_dir()
    assert (journal.stat().st_mode & 0o777) == 0o700
    assert runtime.watcher.poll_once() == 0


def test_build_watcher_binds_a_renewable_session(tmp_path: Path) -> None:
    backend = FakeBackend()
    runtime = build_watcher(environment(tmp_path), backend=backend)
    # Renewal must reach the service with the identifiers heartbeat needs.
    runtime.renewal.heartbeat_once()
    assert runtime.renewal.renewals == 1
    assert backend.heartbeats[0]["project_id"] == "example-consumer-pilot"


def test_build_watcher_fails_closed_without_a_renewable_session(tmp_path: Path) -> None:
    class NoBindingBackend(FakeBackend):
        def start_session(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
            self.sessions.append(dict(request))
            return {"ok": True, "session": {"session_id": "session-watcher"}}

    # Without a credential the watcher could never renew.  Degrading silently to
    # "no renewal" is the defect this check exists to prevent, so it must raise.
    with pytest.raises(WatcherConfigurationError):
        build_watcher(environment(tmp_path), backend=NoBindingBackend())


def test_supervisor_polls_wakes_and_acknowledges(tmp_path: Path) -> None:
    backend = FakeBackend([dict(DELIVERY)])
    wake_log = tmp_path / "wake.log"
    script = tmp_path / "wake.sh"
    script.write_text(f"#!/bin/sh\ncat >> {wake_log}\n")
    script.chmod(0o700)
    env = environment(
        tmp_path, AGENTIC_WATCHER_WAKE_COMMAND_JSON=json.dumps([str(script)])
    )
    stops = iter((False, True))
    exit_code = run_supervisor(
        env,
        backend=backend,
        sleep=lambda _seconds: None,
        should_stop=lambda: next(stops, True),
    )
    assert exit_code == 0
    assert backend.acknowledged == ["delivery-1"]
    assert json.loads(wake_log.read_text())["delivery_id"] == "delivery-1"
    handled = tmp_path / "journal" / "delivery-1.handled.json"
    assert json.loads(handled.read_text())["wake_status"] == "delivered"


def test_supervisor_leaves_delivery_unacknowledged_when_wake_fails(tmp_path: Path) -> None:
    backend = FakeBackend([dict(DELIVERY)])
    env = environment(
        tmp_path, AGENTIC_WATCHER_WAKE_COMMAND_JSON=json.dumps(["/usr/bin/false"])
    )
    stops = iter((False, True))
    exit_code = run_supervisor(
        env,
        backend=backend,
        sleep=lambda _seconds: None,
        should_stop=lambda: next(stops, True),
    )
    assert exit_code == 0
    assert backend.acknowledged == []
    assert not (tmp_path / "journal" / "delivery-1.handled.json").exists()


def test_supervisor_exits_nonzero_after_persistent_failure(tmp_path: Path) -> None:
    class BrokenBackend(FakeBackend):
        def read_deliveries(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
            return {"ok": False}

    exit_code = run_supervisor(
        environment(tmp_path),
        backend=BrokenBackend(),
        sleep=lambda _seconds: None,
    )
    assert exit_code == 1


@pytest.mark.parametrize(
    "overrides",
    [
        {"AGENTIC_WATCHER_POLL_SECONDS": "4"},
        {"AGENTIC_WATCHER_POLL_SECONDS": "301"},
        {"AGENTIC_WATCHER_WAKE_COMMAND_JSON": json.dumps(["relative/path"])},
        {"AGENTIC_WATCHER_WAKE_COMMAND_JSON": json.dumps([])},
        {"AGENTIC_WATCHER_WAKE_COMMAND_JSON": "not-json"},
        {"AGENTIC_WATCHER_RUNTIME": "gemini"},
        {"AGENTIC_WATCHER_PROJECT_ID": ""},
    ],
)
def test_configuration_is_fail_closed(tmp_path: Path, overrides: dict[str, str]) -> None:
    with pytest.raises(WatcherConfigurationError):
        build_watcher(environment(tmp_path, **overrides), backend=FakeBackend())


def _expired() -> RemoteAPIError:
    return RemoteAPIError(
        "session_expired",
        "session heartbeat lease has expired",
        request_id="watcher-test-request",
        status=403,
    )


def test_supervisor_exits_managed_when_poll_reports_session_expired(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    class ExpiringBackend(FakeBackend):
        def read_deliveries(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
            self.polls += 1
            raise _expired()

    backend = ExpiringBackend()
    exit_code = run_supervisor(
        environment(tmp_path),
        backend=backend,
        sleep=lambda _seconds: None,
        should_stop=lambda: False,
    )
    # Expiry is unrecoverable in-process because identity is bound once at
    # bootstrap, so the supervisor must exit immediately for a clean restart
    # rather than burn ten backoff rounds against a dead lease.
    assert exit_code == 1
    assert backend.polls == 1
    events = [
        json.loads(line)["event"]
        for line in capsys.readouterr().out.splitlines()
        if line.startswith("{")
    ]
    assert "watcher.session_expired" in events


def test_supervisor_exits_when_heartbeat_reports_session_expired(
    tmp_path: Path,
) -> None:
    class ExpiringHeartbeat(FakeBackend):
        def heartbeat(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
            raise _expired()

    runtime = build_watcher(environment(tmp_path), backend=ExpiringHeartbeat())
    renewal = SessionRenewal(
        ExpiringHeartbeat(),
        _SessionBinding("session-watcher", "credential-watcher"),
        project_id="example-consumer-pilot",
        interval_seconds=0,
        emit=lambda _event, _detail=None: None,
    )
    renewal.start()
    renewal.stop()
    assert renewal.expired is True
    assert isinstance(renewal.failure, RemoteAPIError)
    assert runtime.renewal.expired is False


def test_renewal_continues_while_a_wake_outlasts_the_lease() -> None:
    backend = FakeBackend()
    renewal = SessionRenewal(
        backend,
        _SessionBinding("session-watcher", "credential-watcher"),
        project_id="example-consumer-pilot",
        interval_seconds=0.01,
        emit=lambda _event, _detail=None: None,
    )
    renewal.start()
    # Stand in for a wake command that runs longer than one session lease: the
    # caller's thread is busy, and renewal must still be making progress.
    time.sleep(0.25)
    renewal.stop()
    assert renewal.renewals >= 2, renewal.renewals
    assert renewal.failure is None


def test_renewal_gives_up_after_consecutive_heartbeat_failures() -> None:
    class RefusingBackend(FakeBackend):
        def heartbeat(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
            return {"ok": False}

    renewal = SessionRenewal(
        RefusingBackend(),
        _SessionBinding("session-watcher", "credential-watcher"),
        project_id="example-consumer-pilot",
        interval_seconds=0,
        emit=lambda _event, _detail=None: None,
    )
    renewal.start()
    renewal.stop()
    # A refused heartbeat is never treated as success.
    assert isinstance(renewal.failure, RemoteCoordinationError)
    assert renewal.renewals == 0
    assert MAX_HEARTBEAT_FAILURES >= 1
