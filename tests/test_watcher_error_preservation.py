"""Faults during wake supervision must preserve authority recovery decisions."""

from __future__ import annotations

import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import threading
import time
from typing import Any

import pytest

from agentic_task import pilot_watcher as watcher
from agentic_task.remote import RemoteAPIError
from tests.test_pilot_watcher import DELIVERY, FakeBackend, environment


@pytest.mark.parametrize("kind", ["session", "remote", "interrupt", "exit"])
@pytest.mark.parametrize("stage", ["signal", "drain", "close", "reap", "input", "report", "join"])
def test_cleanup_cannot_replace_primary_error(
    monkeypatch: Any,
    capsys: Any,
    kind: str,
    stage: str,
) -> None:
    errors = {
        "session": watcher.WatcherSessionError("private-session"),
        "remote": RemoteAPIError("session_expired", "private-remote", request_id=None, status=401),
        "interrupt": KeyboardInterrupt("private-interrupt"),
        "exit": SystemExit("private-exit"),
    }
    primary = errors[kind]
    calls: list[str] = []

    class Stream:
        def close(self) -> None:
            calls.append("close")
            if stage == "close":
                raise OSError("private-close")

    class Process:
        pid = 123456789
        stdin = None
        stdout = Stream()
        stderr = Stream()
        returncode = -9

        def communicate(self, **kwargs: Any) -> tuple[bytes, bytes]:
            calls.append("communicate")
            if calls.count("communicate") == 1 or stage in {"close", "reap"}:
                raise subprocess.TimeoutExpired(["private-argv"], kwargs["timeout"])
            if stage in {"drain", "report"}:
                raise OSError("private-drain")
            return b"", b""

        def wait(self, **kwargs: Any) -> int:
            calls.append("wait")
            if stage == "reap":
                raise OSError("private-reap")
            return self.returncode

        def kill(self) -> None:
            calls.append("fallback-kill")

    temporary_file = watcher.tempfile.TemporaryFile

    class Input:
        def __enter__(self) -> Any:
            self.file = temporary_file()
            return self.file

        def __exit__(self, *_: Any) -> None:
            self.file.close()
            if stage == "input":
                raise OSError("private-input")

    def kill_group(*_: Any) -> None:
        calls.append("kill")
        if stage == "signal":
            raise OSError("private-signal")

    beats = 0

    def heartbeat() -> None:
        nonlocal beats
        beats += 1
        if beats == 2:
            raise primary

    monkeypatch.setattr(watcher.subprocess, "Popen", lambda *a, **kw: Process())
    monkeypatch.setattr(watcher.tempfile, "TemporaryFile", Input)
    monkeypatch.setattr(watcher.os, "killpg", kill_group)
    if stage == "report":

        def report(*_: Any) -> None:
            raise RuntimeError("private-report")

        monkeypatch.setattr(watcher, "_emit", report)
    if stage == "join":
        join = threading.Thread.join

        def fail_join(self: Any, *args: Any, **kwargs: Any) -> None:
            join(self, *args, **kwargs)
            raise RuntimeError("private-join")

        monkeypatch.setattr(threading.Thread, "join", fail_join)
    wake = watcher.command_wake_handler(
        ["/fake/command"],
        timeout_seconds=3,
        heartbeat=heartbeat,
        heartbeat_interval=lambda: 0,
    )
    with pytest.raises(type(primary)) as caught:
        wake(DELIVERY)
    assert caught.value is primary
    assert "kill" in calls and calls.count("communicate") == 2
    if stage in {"drain", "close", "reap", "report"}:
        assert calls.count("close") == 2 and "wait" in calls
    if stage == "signal":
        assert "fallback-kill" in calls
    output = capsys.readouterr()
    assert "private-" not in output.out + output.err
    assert not any(t.name == "watcher-wake-deadline" for t in threading.enumerate())


@pytest.mark.parametrize("stage", ["construct", "start", "started"])
@pytest.mark.parametrize("control", ["ordinary", "interrupt", "exit"])
def test_monitor_setup_failure_retires_real_child(
    monkeypatch: Any,
    stage: str,
    control: str,
) -> None:
    popen = watcher.subprocess.Popen
    thread = watcher.threading.Thread
    processes: list[Any] = []
    primary = {
        "ordinary": RuntimeError("private-setup"),
        "interrupt": KeyboardInterrupt("private-setup"),
        "exit": SystemExit("private-setup"),
    }[control]

    def spawn(*args: Any, **kwargs: Any) -> Any:
        process = popen(*args, **kwargs)
        processes.append(process)
        return process

    def make_thread(*args: Any, **kwargs: Any) -> Any:
        if kwargs.get("name") != "watcher-wake-deadline":
            return thread(*args, **kwargs)
        if stage == "construct":
            raise primary
        monitor = thread(*args, **kwargs)
        start = monitor.start

        def fail() -> None:
            if stage == "started":
                start()
            raise primary

        monitor.start = fail
        return monitor

    monkeypatch.setattr(watcher.subprocess, "Popen", spawn)
    monkeypatch.setattr(watcher.threading, "Thread", make_thread)
    wake = watcher.command_wake_handler(
        [sys.executable, "-c", "import time; time.sleep(10)"],
        timeout_seconds=2,
        heartbeat=lambda: None,
    )
    try:
        with pytest.raises(
            type(primary) if control != "ordinary" else watcher.WatcherWakeError
        ) as caught:
            wake(DELIVERY)
        if control != "ordinary":
            assert caught.value is primary
        assert len(processes) == 1 and processes[0].poll() is not None
        assert not any(t.name == "watcher-wake-deadline" for t in threading.enumerate())
    finally:
        for process in processes:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=2)
            for stream in (process.stdout, process.stderr):
                if stream is not None:
                    stream.close()


@pytest.mark.parametrize(
    "kind,signal_failure",
    [
        ("ordinary", False),
        ("session", False),
        ("remote", False),
        ("interrupt", False),
        ("exit", False),
        ("ordinary", True),
    ],
)
def test_watchdog_callback_failure_kills_child_during_blocked_renewal(
    tmp_path: Path,
    monkeypatch: Any,
    kind: str,
    signal_failure: bool,
) -> None:
    pid_file = tmp_path / "wake.pid"
    effect = tmp_path / "late-effect"
    stalled = threading.Event()
    beats = 0
    primary = {
        "ordinary": ValueError("private-stop"),
        "session": watcher.WatcherSessionError("callback_failed"),
        "remote": RemoteAPIError("session_expired", "private-stop", request_id=None, status=401),
        "interrupt": KeyboardInterrupt("private-stop"),
        "exit": SystemExit("private-stop"),
    }[kind]
    killpg = os.killpg

    def signal_group(pid: int, sig: int) -> None:
        if signal_failure and threading.current_thread().name == "watcher-wake-deadline":
            raise OSError("private-group-signal")
        killpg(pid, sig)

    monkeypatch.setattr(os, "killpg", signal_group)

    def heartbeat() -> None:
        nonlocal beats
        beats += 1
        if beats == 2:
            deadline = time.monotonic() + 5
            while not pid_file.exists() and time.monotonic() < deadline:
                time.sleep(0.005)
            assert pid_file.exists()
            stalled.set()
            time.sleep(0.5)

    def stop() -> bool:
        if threading.current_thread().name == "watcher-wake-deadline" and stalled.is_set():
            raise primary
        return False

    script = (
        "import os,pathlib,sys,time; pathlib.Path(sys.argv[1]).write_text(str(os.getpid())); "
        "time.sleep(.25); pathlib.Path(sys.argv[2]).write_text('late'); time.sleep(10)"
    )
    wake = watcher.command_wake_handler(
        [sys.executable, "-c", script, str(pid_file), str(effect)],
        timeout_seconds=1,
        heartbeat=heartbeat,
        heartbeat_interval=lambda: 0.02,
        should_stop=stop,
    )
    try:
        with pytest.raises(
            watcher.WatcherWakeError if kind == "ordinary" else type(primary)
        ) as caught:
            wake(DELIVERY)
        if kind != "ordinary":
            assert caught.value is primary
        assert not effect.exists()
        with pytest.raises(ProcessLookupError):
            os.kill(int(pid_file.read_text()), 0)
        assert not any(t.name == "watcher-wake-deadline" for t in threading.enumerate())
    finally:
        if pid_file.exists():
            try:
                os.killpg(int(pid_file.read_text()), signal.SIGKILL)
            except ProcessLookupError:
                pass


@pytest.mark.parametrize("ambient_error", [False, True])
def test_successful_monitor_finish_is_single_shot(monkeypatch: Any, ambient_error: bool) -> None:
    join = threading.Thread.join
    joins = []

    def one_join(self: Any, *args: Any, **kwargs: Any) -> None:
        if self.name == "watcher-wake-deadline":
            joins.append(self)
            if len(joins) > 1:
                raise KeyboardInterrupt("private-second-join")
        join(self, *args, **kwargs)

    monkeypatch.setattr(threading.Thread, "join", one_join)
    wake = watcher.command_wake_handler(
        ["/usr/bin/true"], timeout_seconds=2, heartbeat=lambda: None
    )
    failure = None
    try:
        if ambient_error:
            try:
                raise ValueError("unrelated caller exception")
            except ValueError:
                wake(DELIVERY)
        else:
            wake(DELIVERY)
    except BaseException as exc:
        failure = exc
    assert failure is None
    assert len(joins) == 1


@pytest.mark.parametrize("kind", ["session", "remote", "wake", "interrupt", "exit"])
def test_foreground_stop_callback_preserves_authority_and_control_errors(kind: str) -> None:
    primary = {
        "session": watcher.WatcherSessionError("callback_failed"),
        "remote": RemoteAPIError("session_expired", "private-stop", request_id=None, status=401),
        "wake": watcher.WatcherWakeError("private-wake"),
        "interrupt": KeyboardInterrupt("private-stop"),
        "exit": SystemExit("private-stop"),
    }[kind]

    def stop() -> bool:
        raise primary

    wake = watcher.command_wake_handler(
        ["/usr/bin/true"], timeout_seconds=2, heartbeat=lambda: None, should_stop=stop
    )
    with pytest.raises(type(primary)) as caught:
        wake(DELIVERY)
    assert caught.value is primary


@pytest.mark.parametrize("stage", ["input", "join"])
def test_successful_command_cleanup_failure_never_acknowledges(
    tmp_path: Path,
    monkeypatch: Any,
    stage: str,
) -> None:
    temporary_file = watcher.tempfile.TemporaryFile

    class Input:
        def __enter__(self) -> Any:
            self.file = temporary_file()
            return self.file

        def __exit__(self, *_: Any) -> None:
            self.file.close()
            raise OSError("private-input")

    if stage == "input":
        monkeypatch.setattr(watcher.tempfile, "TemporaryFile", Input)
    else:
        join = threading.Thread.join

        def fail_join(self: Any, *args: Any, **kwargs: Any) -> None:
            join(self, *args, **kwargs)
            if self.name == "watcher-wake-deadline":
                raise RuntimeError("private-join")

        monkeypatch.setattr(threading.Thread, "join", fail_join)
    backend = FakeBackend([dict(DELIVERY)])
    stopped: list[float] = []
    assert (
        watcher.run_supervisor(
            environment(tmp_path),
            backend=backend,
            sleep=stopped.append,
            should_stop=lambda: bool(stopped),
        )
        == 0
    )
    assert backend.acknowledged == []
    assert not (tmp_path / "journal" / "delivery-1.handled.json").exists()


def test_session_failure_with_cleanup_error_still_rebootstraps(
    tmp_path: Path,
    monkeypatch: Any,
    capsys: Any,
) -> None:
    class Backend(FakeBackend):
        failed = False

        def _lease(self) -> dict[str, Any]:
            from datetime import datetime, timedelta

            result = super()._lease()
            result["expires_at"] = (
                datetime.fromisoformat(result["server_time"]) + timedelta(seconds=0.6)
            ).isoformat()
            return result

        def heartbeat(self, request: Any) -> Any:
            if len(self.heartbeats) == 2 and not self.failed:
                self.failed = True
                raise RemoteAPIError(
                    "session_expired", "private-remote", request_id=None, status=401
                )
            return super().heartbeat(request)

        def start_session(self, request: Any) -> Any:
            if self.sessions:
                self.deliveries = []
            return super().start_session(request)

    backend = Backend([dict(DELIVERY)])
    temporary_file = watcher.tempfile.TemporaryFile
    popen = watcher.subprocess.Popen
    processes: list[Any] = []

    class Input:
        def __enter__(self) -> Any:
            self.file = temporary_file()
            return self.file

        def __exit__(self, *_: Any) -> None:
            self.file.close()
            if backend.failed:
                raise OSError("private-input")

    def spawn(*args: Any, **kwargs: Any) -> Any:
        process = popen(*args, **kwargs)
        processes.append(process)
        return process

    monkeypatch.setattr(watcher.tempfile, "TemporaryFile", Input)
    monkeypatch.setattr(watcher.subprocess, "Popen", spawn)
    env = environment(
        tmp_path,
        AGENTIC_WATCHER_WAKE_COMMAND_JSON=json.dumps(
            [
                sys.executable,
                "-c",
                "import time; time.sleep(10)",
            ]
        ),
    )
    sleeps: list[float] = []
    assert (
        watcher.run_supervisor(
            env,
            backend=backend,
            sleep=sleeps.append,
            should_stop=lambda: len(backend.sessions) >= 2 or len(sleeps) >= 2,
        )
        == 0
    )
    assert backend.failed and len(backend.sessions) == 2
    assert backend.acknowledged == []
    assert not (tmp_path / "journal" / "delivery-1.handled.json").exists()
    assert len(processes) == 1 and processes[0].poll() is not None
    output = capsys.readouterr()
    assert "private-" not in output.out + output.err
    failures = [json.loads(line) for line in output.out.splitlines()]
    assert any(
        item.get("event") == "watcher.poll_failed" and item.get("error") == "RemoteAPIError"
        for item in failures
    )
