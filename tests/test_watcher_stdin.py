"""Exercise real stdin delivery across renewal waits, including the CI Python floor."""

from __future__ import annotations

import json
import errno
from pathlib import Path
import sys
import time
from typing import Any

import pytest

from agentic_task import pilot_watcher
from agentic_task.pilot_watcher import command_wake_handler, run_supervisor
from tests.test_pilot_watcher import DELIVERY, FakeBackend, environment


def large_delivery() -> dict[str, Any]:
    # Receiver succession can add history without changing the signed envelope.
    # Exceed both macOS and Linux pipe buffers to exercise partial stdin writes.
    record = {
        **DELIVERY,
        "history": [
            {
                "from": "externally_observed",
                "to": "submitted",
                "at": "2026-09-10T12:00:00Z",
                "reason": "receiver_session_rebound",
            }
        ]
        * 1500,
    }
    assert len(json.dumps(record).encode()) > 64 * 1024
    return record


def receiver(output: Path, delay: float) -> list[str]:
    return [
        sys.executable,
        "-c",
        "import json,pathlib,sys,time; time.sleep(float(sys.argv[2])); "
        "record=json.load(sys.stdin); pathlib.Path(sys.argv[1]).write_text(json.dumps(record))",
        str(output),
        str(delay),
    ]


def test_supervisor_delivers_large_record_to_eof_after_cancel_poll_timeout(tmp_path: Path) -> None:
    record = large_delivery()
    backend = FakeBackend([record])
    output = tmp_path / "received.json"
    sleeps = []
    env = environment(
        tmp_path,
        AGENTIC_WATCHER_WAKE_COMMAND_JSON=json.dumps(receiver(output, 1.25)),
        AGENTIC_WATCHER_WAKE_TIMEOUT_SECONDS="5",
    )
    # A failed wake exits after its first backoff. This bounds the failing
    # regression on Python 3.11/3.12 without suppressing its missing-ACK failure.
    assert (
        run_supervisor(
            env,
            backend=backend,
            sleep=sleeps.append,
            should_stop=lambda: bool(backend.acknowledged or sleeps),
        )
        == 0
    )
    assert backend.acknowledged == [record["delivery_id"]]
    assert json.loads(output.read_text()) == record


def test_renewal_waits_preserve_the_entire_stdin_record(tmp_path: Path) -> None:
    record = large_delivery()
    output = tmp_path / "received.json"
    renewals = []
    wake = command_wake_handler(
        receiver(output, 0.25),
        timeout_seconds=3,
        heartbeat=lambda: renewals.append(True),
        heartbeat_interval=lambda: 0.025,
    )
    wake(record)
    assert len(renewals) > 2
    assert json.loads(output.read_text()) == record


def test_input_close_failure_cannot_leave_an_unsupervised_child(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    temporary_file = pilot_watcher.tempfile.TemporaryFile
    processes = []
    popen = pilot_watcher.subprocess.Popen

    class CloseFailure:
        def __enter__(self) -> Any:
            self.file = temporary_file()
            return self.file

        def __exit__(self, *_: Any) -> None:
            self.file.close()
            raise OSError(errno.EIO, "injected input close failure")

    def spawn(*args: Any, **kwargs: Any) -> Any:
        process = popen(*args, **kwargs)
        processes.append(process)
        return process

    monkeypatch.setattr(pilot_watcher.tempfile, "TemporaryFile", CloseFailure)
    monkeypatch.setattr(pilot_watcher.subprocess, "Popen", spawn)
    output = tmp_path / "late-effect.json"
    wake = command_wake_handler(
        receiver(output, 0.4),
        timeout_seconds=0.1,
        heartbeat=lambda: None,
        heartbeat_interval=lambda: 60,
    )
    try:
        with pytest.raises(pilot_watcher.WatcherWakeError):
            wake(DELIVERY)
        assert len(processes) == 1
        assert processes[0].poll() is not None
        time.sleep(0.45)
        assert not output.exists()
    finally:
        # Also clean up the intentionally failing pre-fix reproduction.
        for process in processes:
            if process.poll() is None:
                process.kill()
            process.communicate(timeout=2)
