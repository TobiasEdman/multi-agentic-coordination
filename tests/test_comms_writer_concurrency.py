"""Separate-process races at the actual comms-ledger write boundary."""
from __future__ import annotations

import multiprocessing
import queue
from pathlib import Path

import pytest

from agentic_task import comms_protocol as cp


def _writer(path, record, entered, result, paused_read=None, resume=None, watermark=None):
    if paused_read is not None:
        original = cp.load_ledger

        def pause_after_read(target):
            records = original(target)
            paused_read.set()
            if not resume.wait(15):
                raise TimeoutError("parent did not release the first writer")
            return records

        cp.load_ledger = pause_after_read
    entered.set()
    try:
        options = {"expected_watermark": watermark} if watermark is not None else {}
        cp.append_record(Path(path), record, initialize=True, **options)
        result.put("accepted")
    except cp.ProtocolError:
        result.put("rejected")


def _registration():
    return {
        "schema_version": "1",
        "kind": "expectation",
        "event": "registered",
        "expectation_id": "review-round-1",
        "work_object": "Example/project#3",
        "from_runtime": "codex",
        "addressee_runtime": "claude",
        "what": "Independent review",
        "ts": "2026-09-24T12:00:00Z",
    }


@pytest.mark.parametrize("use_watermark", [False, True])
def test_competing_registrations_have_one_winner(tmp_path, use_watermark):
    """The losing writer must validate after the winner, not append stale state."""
    context = multiprocessing.get_context("spawn")
    result = context.Queue()
    first_entered, second_entered = context.Event(), context.Event()
    paused_read, resume = context.Event(), context.Event()
    path = tmp_path / "ledger.jsonl"
    record = _registration()
    other = dict(record, expectation_id="different-review") if use_watermark else record
    watermark = cp.ledger_watermark([], path=path) if use_watermark else None
    first = context.Process(
        target=_writer,
        args=(str(path), record, first_entered, result, paused_read, resume, watermark),
    )
    second = context.Process(
        target=_writer, args=(str(path), other, second_entered, result, None, None, watermark)
    )
    outcomes = []
    try:
        first.start()
        assert paused_read.wait(10), "first writer did not reach validation"
        second.start()
        assert second_entered.wait(10), "second writer did not start"
        try:
            outcomes.append(result.get(timeout=1))
        except queue.Empty:
            pass  # Expected: second writer is waiting on the same ledger lock.
        resume.set()
        while len(outcomes) < 2:
            outcomes.append(result.get(timeout=15))
        first.join(10)
        second.join(10)
        assert first.exitcode == second.exitcode == 0
        assert sorted(outcomes) == ["accepted", "rejected"]
        assert cp.load_ledger(path) == [record]
    finally:
        resume.set()
        for process in (first, second):
            if process.pid is not None:
                process.join(2)
                if process.is_alive():
                    process.terminate()
                    process.join(2)
        result.close()


def test_failed_transition_does_not_change_committed_history(tmp_path):
    path = tmp_path / "ledger.jsonl"
    record = _registration()
    cp.append_record(path, record, initialize=True)
    before = path.read_bytes()
    with pytest.raises(cp.ProtocolError, match="re-registered"):
        cp.append_record(path, record, initialize=True)
    assert path.read_bytes() == before


def test_lock_symlink_cannot_redirect_locking(tmp_path):
    path = tmp_path / "ledger.jsonl"
    other = tmp_path / "other"
    other.write_text("untouched")
    path.with_name(path.name + ".lock").symlink_to(other)
    with pytest.raises(OSError):
        cp.append_record(path, _registration(), initialize=True)
    assert not path.exists()
    assert other.read_text() == "untouched"


@pytest.mark.parametrize("populated", [False, True])
def test_watermark_cannot_be_reused_on_another_ledger(tmp_path, populated):
    first, second = tmp_path / "repo-a.jsonl", tmp_path / "repo-b.jsonl"
    record = _registration()
    if populated:
        for path in (first, second):
            cp.append_record(path, record, initialize=True)
    token = cp.ledger_watermark(cp.load_ledger(first), path=first)
    assert token != cp.ledger_watermark(cp.load_ledger(second), path=second)
    before = second.read_bytes() if populated else None
    with pytest.raises(cp.ProtocolError, match="changed since observation"):
        cp.append_record(second, dict(record, expectation_id="next"),
                         initialize=True, expected_watermark=token)
    assert (second.read_bytes() if second.exists() else None) == before


def test_direct_writer_requires_initialization(tmp_path):
    with pytest.raises(cp.ProtocolError, match="missing or empty"):
        cp.append_record(tmp_path / "new.jsonl", _registration())


def test_record_and_directory_are_fsynced_before_success(tmp_path, monkeypatch):
    import os
    import stat

    path = tmp_path / "ledger.jsonl"
    kinds = []
    real = cp.os.fsync

    def observe(fd):
        mode = os.fstat(fd).st_mode
        kinds.append("directory" if stat.S_ISDIR(mode) else "file")
        if stat.S_ISREG(mode):
            assert path.read_bytes().endswith(b"\n")
        real(fd)

    monkeypatch.setattr(cp.os, "fsync", observe)
    cp.append_record(path, _registration(), initialize=True)
    assert kinds == ["file", "directory"]
    assert path.stat().st_mode & 0o777 == 0o600


def test_lock_timeout_is_bounded_and_does_not_remove_lock(tmp_path):
    path = tmp_path / "ledger.jsonl"
    with cp.ledger_write_lock(path):
        inode = path.with_suffix(".jsonl.lock").stat().st_ino
        with pytest.raises(cp.ProtocolError, match="lock timed out"):
            with cp.ledger_write_lock(path, timeout_seconds=0.02):
                pytest.fail("Another descriptor cannot acquire the held lock")
        assert path.with_suffix(".jsonl.lock").stat().st_ino == inode
    assert not path.exists()


def test_non_regular_lock_refused_without_hanging(tmp_path):
    import os
    import subprocess
    import sys

    path = tmp_path / "ledger.jsonl"
    os.mkfifo(path.with_suffix(".jsonl.lock"))
    result = subprocess.run(
        [sys.executable, "-c",
         "from pathlib import Path; import sys; "
         "from agentic_task.comms_protocol import ledger_write_lock; "
         "lock=ledger_write_lock(Path(sys.argv[1])); lock.__enter__()", str(path)],
        text=True, capture_output=True, timeout=3,
    )
    assert result.returncode != 0 and "lock is not a regular file" in result.stderr
    assert not path.exists()
