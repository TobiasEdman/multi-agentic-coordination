from __future__ import annotations

import json
import subprocess
from datetime import datetime, timedelta, timezone
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from agentic_task.pilot_watcher import (
    WatcherConfigurationError,
    WatcherWakeError,
    build_watcher,
    command_wake_handler,
    run_supervisor,
)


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
        self.started_at = datetime.now(timezone.utc).isoformat()

    def capabilities(self) -> Mapping[str, Any]:
        return {"features": {"session_binding_receipts": True, "legacy_session_heartbeat": True}}

    def _lease(self) -> dict[str, Any]:
        now = datetime.now(timezone.utc)
        return {
            "ok": True,
            "started_at": self.started_at,
            "status": "active",
            "session_id": "session-watcher",
            "server_time": now.isoformat(),
            "expires_at": (now + timedelta(seconds=300)).isoformat(),
        }

    def start_session(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        self.sessions.append(dict(request))
        result = self._lease()
        result["session"] = {**request, **result,
            "credential_id": "credential-watcher", "agent_principal_id": "agent-watcher",
            "human_principal_id": "human-watcher", "delegation_root_id": "root-watcher",
            "device_id": "device-watcher"}
        return result

    def heartbeat(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        self.heartbeats.append(dict(request))
        result = self._lease()
        if request.get("require_session_binding") is True:
            result["session_binding"] = {**request, **result, "schema_version": "1",
                "credential_id": "credential-watcher", "agent_principal_id": "agent-watcher",
                "human_principal_id": "human-watcher", "delegation_root_id": "root-watcher",
                "device_id": "device-watcher"}
        return result

    def read_deliveries(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        assert request["project_id"] == "example-consumer-pilot"
        self.polls += 1
        return {"ok": True, "deliveries": [dict(item) for item in self.deliveries]}

    def acknowledge_delivery(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        self.acknowledged.append(str(request["delivery_id"]))
        self.deliveries = [
            item for item in self.deliveries if item["delivery_id"] != request["delivery_id"]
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
    watcher, poll_seconds = build_watcher(environment(tmp_path), backend=backend)
    assert poll_seconds == 60
    assert len(backend.sessions) == 1
    session = backend.sessions[0]
    assert session["roles"] == ["monitor"]
    assert session["runtime"] == "claude"
    journal = tmp_path / "journal"
    assert journal.is_dir()
    assert (journal.stat().st_mode & 0o777) == 0o700
    assert watcher.poll_once() == 0


def test_supervisor_polls_wakes_and_acknowledges(tmp_path: Path) -> None:
    backend = FakeBackend([dict(DELIVERY)])
    wake_log = tmp_path / "wake.log"
    script = tmp_path / "wake.sh"
    script.write_text(f"#!/bin/sh\ncat >> {wake_log}\n")
    script.chmod(0o700)
    env = environment(tmp_path, AGENTIC_WATCHER_WAKE_COMMAND_JSON=json.dumps([str(script)]))
    exit_code = run_supervisor(
        env,
        backend=backend,
        sleep=lambda _seconds: None,
        should_stop=lambda: bool(backend.acknowledged),
    )
    assert exit_code == 0
    assert backend.acknowledged == ["delivery-1"]
    assert json.loads(wake_log.read_text())["delivery_id"] == "delivery-1"
    handled = tmp_path / "journal" / "delivery-1.handled.json"
    assert json.loads(handled.read_text())["wake_status"] == "delivered"


def test_supervisor_leaves_delivery_unacknowledged_when_wake_fails(tmp_path: Path) -> None:
    backend = FakeBackend([dict(DELIVERY)])
    env = environment(tmp_path, AGENTIC_WATCHER_WAKE_COMMAND_JSON=json.dumps(["/usr/bin/false"]))
    stopped = []
    exit_code = run_supervisor(
        env,
        backend=backend,
        sleep=lambda _seconds: stopped.append(True),
        should_stop=lambda: bool(stopped),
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
