"""Fault injection at receipt publication boundaries; real outbox and filesystem."""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import stat
import subprocess
import sys

import pytest

from agentic_task.delivery import DeliveryError, DurableRuntimeWatcher
from tests.test_delivery import Clock, OutboxClient, PROJECT, outbox, submitted_wakeup


def setup_watcher(tmp_path: Path):
    clock = Clock()
    box = outbox(clock)
    record = submitted_wakeup(box, clock)
    client = OutboxClient(box, clock)
    wakes = []
    watcher = DurableRuntimeWatcher(
        client,
        project_id=PROJECT,
        journal_root=tmp_path / "journal",
        wake=wakes.append,
    )
    return record, client, wakes, watcher


@pytest.mark.parametrize("phase", ["partial_write", "file_fsync", "publish"])
def test_failure_before_publication_never_leaves_a_torn_final_receipt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    phase: str,
) -> None:
    record, client, wakes, watcher = setup_watcher(tmp_path)
    final = watcher._handled_path(record["delivery_id"])
    original_write = os.write

    def failed_write(descriptor, data):
        original_write(descriptor, data[:1])
        raise OSError("injected partial write")

    def failed(*args):
        raise OSError("injected receipt failure")

    with monkeypatch.context() as patch:
        if phase == "partial_write":
            patch.setattr(os, "write", failed_write)
        elif phase == "file_fsync":
            patch.setattr(os, "fsync", failed)
        else:
            patch.setattr(os, "link", failed)
        with pytest.raises(OSError, match="injected"):
            watcher.poll_once()
    assert client.ack_calls == 0
    assert not final.exists()
    assert list(final.parent.iterdir()) == []
    assert watcher.poll_once() == 1
    assert len(wakes) == 2  # At-least-once wake; receiver-side dedup is still required.
    assert final.stat().st_mode & 0o777 == 0o600


def test_directory_sync_failure_cannot_be_acknowledged_on_the_next_poll(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    record, client, wakes, watcher = setup_watcher(tmp_path)
    original_fsync = os.fsync

    def failed_directory_sync(descriptor):
        if stat.S_ISDIR(os.fstat(descriptor).st_mode):
            raise OSError("injected directory sync failure")
        original_fsync(descriptor)

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", failed_directory_sync)
        for _ in range(2):
            with pytest.raises(OSError, match="directory sync"):
                watcher.poll_once()
        assert client.ack_calls == 0
        assert len(wakes) == 1
    assert watcher.poll_once() == 1
    assert len(wakes) == 1
    assert (
        json.loads(watcher._handled_path(record["delivery_id"]).read_text())["wake_status"]
        == "delivered"
    )


def test_competing_receipt_must_match_and_is_never_overwritten(tmp_path: Path) -> None:
    record, _, _, watcher = setup_watcher(tmp_path)
    watcher._write_handled(record, wake_status="delivered")
    path = watcher._handled_path(record["delivery_id"])
    original = path.read_bytes()
    watcher._write_handled(record, wake_status="delivered")
    assert path.read_bytes() == original
    changed = {**record, "signature": "different-signature"}
    with pytest.raises(DeliveryError, match="does not match"):
        watcher._write_handled(changed, wake_status="delivered")
    assert path.read_bytes() == original
    assert list(path.parent.iterdir()) == [path]


def test_concurrent_receipt_publication_has_one_complete_winner(tmp_path: Path) -> None:
    record, _, _, watcher = setup_watcher(tmp_path)
    with ThreadPoolExecutor(max_workers=4) as executor:
        futures = [
            executor.submit(watcher._write_handled, record, wake_status="delivered")
            for _ in range(8)
        ]
        for future in futures:
            future.result()
    assert watcher._handled(record)
    assert list((tmp_path / "journal").iterdir()) == [watcher._handled_path(record["delivery_id"])]


@pytest.mark.parametrize("contents", [b"", b"\xff", b"{}"])
def test_corrupt_legacy_receipt_is_not_silently_accepted_or_overwritten(
    tmp_path: Path,
    contents: bytes,
) -> None:
    record, client, wakes, watcher = setup_watcher(tmp_path)
    final = watcher._handled_path(record["delivery_id"])
    final.write_bytes(contents)
    with pytest.raises(DeliveryError, match="receipt"):
        watcher.poll_once()
    assert client.ack_calls == 0
    assert not wakes
    assert final.read_bytes() == contents


def test_process_exit_mid_write_leaves_only_an_ignored_temporary_file(tmp_path: Path) -> None:
    record, client, wakes, watcher = setup_watcher(tmp_path)
    script = r"""
import json, os, sys
from pathlib import Path
from agentic_task.delivery import DurableRuntimeWatcher
record = json.loads(sys.stdin.read())
watcher = DurableRuntimeWatcher(None, project_id=sys.argv[2], journal_root=Path(sys.argv[1]), wake=lambda _: None)
original = os.write
def crash(descriptor, data):
    original(descriptor, data[:1])
    os._exit(73)
os.write = crash
watcher._write_handled(record, wake_status="delivered")
"""
    result = subprocess.run(
        [sys.executable, "-c", script, str(tmp_path / "journal"), PROJECT],
        input=json.dumps(record),
        text=True,
        capture_output=True,
        timeout=10,
    )
    assert result.returncode == 73, result.stderr
    assert not watcher._handled_path(record["delivery_id"]).exists()
    assert len(list((tmp_path / "journal").glob(".handled-*.tmp"))) == 1
    assert watcher.poll_once() == 1
    assert client.ack_calls == 1
    assert len(wakes) == 1
