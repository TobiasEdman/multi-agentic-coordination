from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import agentic_task.continuity as continuity

from agentic_task.continuity import (
    CORRECTION_KIND,
    ContinuityError,
    format_corrections_table,
    list_corrections,
    main as continuity_main,
    normalize_correction_rule,
    record_correction,
    repository_identity,
    validate_correction,
)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "demo"
    subprocess.run(["git", "init", "-q", "-b", "main", str(root)], check=True)
    subprocess.run(["git", "-C", str(root), "config", "user.name", "Test"], check=True)
    subprocess.run(["git", "-C", str(root), "config", "user.email", "test@example.com"], check=True)
    (root / "README.md").write_text("# demo\n")
    subprocess.run(["git", "-C", str(root), "add", "README.md"], check=True)
    subprocess.run(["git", "-C", str(root), "commit", "-qm", "init"], check=True)
    return root


def _add(repo: Path, root: Path, **overrides: object) -> dict:
    arguments = {
        "severity": "wrong",
        "what": "Edited running fetch code while the user asked a status question",
        "root": root,
    }
    arguments.update(overrides)
    return record_correction(repo, "claude", "session-a", **arguments)  # type: ignore[arg-type]


def test_correction_is_typed_real_utc_and_private(repo: Path, tmp_path: Path) -> None:
    root = tmp_path / "continuity"
    before = datetime.now(timezone.utc).replace(microsecond=0)

    receipt = _add(repo, root, rule="1", quote="nej, det var bara en fråga")

    record = receipt["correction"]
    assert record["kind"] == CORRECTION_KIND
    assert record["rule"] == "§1"
    assert record["severity"] == "wrong"
    assert record["runtime"] == "claude"
    assert record["session_id"] == "session-a"
    assert record["session"] == continuity._session_component("claude", "session-a")
    assert record["repository_key"] == repository_identity(repo)["key"]
    assert record["quote"] == "nej, det var bara en fråga"
    stamp = datetime.strptime(record["ts"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    assert before <= stamp <= datetime.now(timezone.utc) + timedelta(seconds=1)

    path = Path(receipt["path"])
    assert path == root / "corrections" / f"{record['repository_key']}.jsonl"
    assert os.stat(path).st_mode & 0o777 == 0o600
    assert json.loads(path.read_text().splitlines()[0]) == record
    # Only the corrections log exists: never the inbox, never the comms ledger.
    assert sorted(child.name for child in root.iterdir()) == ["corrections"]


@pytest.mark.parametrize(
    ("given", "expected"),
    [
        ("1", "§1"),
        ("§12", "§12"),
        ("s3", "§3"),
        ("S7", "§7"),
        ("rule-4", "§4"),
        ("rule 9", "§9"),
        ("", "unknown"),
        (None, "unknown"),
        ("Unknown", "unknown"),
    ],
)
def test_rule_normalisation(given: str | None, expected: str) -> None:
    assert normalize_correction_rule(given) == expected


@pytest.mark.parametrize("given", ["0", "13", "§0", "one", "§1a", "§"])
def test_rule_outside_the_twelve_is_refused(given: str) -> None:
    with pytest.raises(ContinuityError, match="rule must be"):
        normalize_correction_rule(given)


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"severity": "fatal"}, "severity must be one of"),
        ({"what": "   "}, "what must not be empty"),
        ({"what": "x" * 501}, "what exceeds 500"),
        ({"quote": "q" * 1001}, "quote exceeds 1000"),
        ({"turn": -1}, "turn must be a non-negative"),
        ({"rule": "§99"}, "rule must be"),
    ],
)
def test_invalid_fields_are_refused_before_append(
    repo: Path, tmp_path: Path, overrides: dict, message: str
) -> None:
    root = tmp_path / "continuity"
    with pytest.raises(ContinuityError, match=message):
        _add(repo, root, **overrides)
    assert not (root / "corrections").exists()


def test_multiline_what_collapses_to_one_line(repo: Path, tmp_path: Path) -> None:
    record = _add(repo, tmp_path / "c", what="first\nsecond\t  third ")["correction"]
    assert record["what"] == "first second third"


@pytest.mark.parametrize("session_id", ["", " ", "../x", "a b", "x" * 257])
def test_unsafe_session_id_is_refused(repo: Path, tmp_path: Path, session_id: str) -> None:
    with pytest.raises(ContinuityError, match="session id"):
        record_correction(
            repo, "claude", session_id, severity="nit", what="x", root=tmp_path / "c"
        )


def test_unsupported_runtime_is_refused(repo: Path, tmp_path: Path) -> None:
    with pytest.raises(ContinuityError, match="unsupported runtime"):
        record_correction(repo, "gemini", "s", severity="nit", what="x", root=tmp_path / "c")


def test_validate_correction_rejects_schema_drift() -> None:
    base = {
        "schema_version": "1",
        "kind": CORRECTION_KIND,
        "id": "1700000000000-0badf00d",
        "ts": "2026-10-11T19:00:00Z",
        "runtime": "codex",
        "session": "codex-0123456789abcdef",
        "session_id": "thread-1",
        "repository_key": "demo--0123456789ab",
        "rule": "unknown",
        "severity": "costly",
        "what": "lost a research pass unsaved",
        "turn": None,
        "turn_source": None,
        "transcript": None,
        "quote": None,
    }
    assert validate_correction(base) == base
    for broken, match in (
        ({**base, "extra": 1}, "Additional properties"),
        ({**base, "ts": "2026-10-11T19:00:00+02:00"}, "ts"),
        ({**base, "ts": "2026-13-40T19:00:00Z"}, "timestamp"),
        ({**base, "severity": "bad"}, "severity"),
        ({**base, "rule": "§13"}, "rule"),
        ({**base, "what": "two\nlines"}, "what"),
        ({**base, "turn": 3}, "turn and turn_source"),
        ({**base, "turn_source": "explicit"}, "turn and turn_source"),
        ({k: v for k, v in base.items() if k != "quote"}, "quote"),
    ):
        with pytest.raises(ContinuityError, match=match):
            validate_correction(broken)


def test_turn_pointer_is_explicit_or_taken_from_the_live_session_record(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "continuity"
    home = tmp_path / "home"
    monkeypatch.setattr(Path, "home", staticmethod(lambda: home))
    cwd = str(repo)
    project = home / ".claude" / "projects" / "".join(
        c if c.isalnum() else "-" for c in cwd
    )
    project.mkdir(parents=True)
    transcript = project / "session-a.jsonl"
    transcript.write_text("{}\n")
    live = root / "active-sessions" / f"{continuity._session_component('claude', 'session-a')}.json"
    live.parent.mkdir(parents=True)
    live.write_text(json.dumps({"turns": 42, "cwd": cwd, "runtime": "claude"}))

    derived = _add(repo, root)["correction"]
    assert (derived["turn"], derived["turn_source"]) == (42, "active-session")
    assert derived["transcript"] == str(transcript)

    explicit = _add(repo, root, turn=7)["correction"]
    assert (explicit["turn"], explicit["turn_source"]) == (7, "explicit")
    assert explicit["transcript"] == str(transcript)

    given = _add(repo, root, turn=0, transcript="/elsewhere/t.jsonl")["correction"]
    assert (given["turn"], given["turn_source"], given["transcript"]) == (
        0,
        "explicit",
        "/elsewhere/t.jsonl",
    )

    live.write_text("not json")
    unreadable = _add(repo, root)["correction"]
    assert (unreadable["turn"], unreadable["turn_source"], unreadable["transcript"]) == (
        None,
        None,
        None,
    )


def test_append_only_log_keeps_order_and_never_rewrites(repo: Path, tmp_path: Path) -> None:
    root = tmp_path / "continuity"
    first = _add(repo, root, what="first")
    path = Path(first["path"])
    inode = os.stat(path).st_ino
    first_line = path.read_bytes()

    second = _add(repo, root, what="second", severity="nit")

    assert os.stat(path).st_ino == inode
    assert path.read_bytes().startswith(first_line)
    lines = [json.loads(line) for line in path.read_text().splitlines()]
    assert [line["what"] for line in lines] == ["first", "second"]
    assert lines == [first["correction"], second["correction"]]


def test_concurrent_appends_produce_intact_lines(repo: Path, tmp_path: Path) -> None:
    root = tmp_path / "continuity"
    identity = repository_identity(repo)
    errors: list[BaseException] = []

    def worker(index: int) -> None:
        try:
            record_correction(
                repo,
                "codex",
                f"thread-{index}",
                severity="nit",
                what=f"correction {index} " + "x" * 300,
                root=root,
            )
        except BaseException as exc:  # pragma: no cover - surfaced below
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(index,)) for index in range(24)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert errors == []
    listing = list_corrections(repo, root=root)
    assert listing["malformed"] == 0
    assert sorted(item["session_id"] for item in listing["corrections"]) == sorted(
        f"thread-{index}" for index in range(24)
    )
    assert listing["paths"] == [str(root / "corrections" / f"{identity['key']}.jsonl")]


def test_list_filters_by_since_and_counts_malformed_lines(repo: Path, tmp_path: Path) -> None:
    root = tmp_path / "continuity"
    kept = _add(repo, root, what="kept")["correction"]
    path = Path(_add(repo, root, what="also kept")["path"])
    old = dict(kept, id="1600000000000-00000000", ts="2020-01-01T00:00:00Z", what="old")
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(old) + "\n")
        handle.write("not json\n")
        handle.write(json.dumps({"kind": "something-else"}) + "\n")
        handle.write("\n")

    everything = list_corrections(repo, root=root)
    assert [item["what"] for item in everything["corrections"]] == ["old", "kept", "also kept"]
    assert everything["malformed"] == 2

    recent = list_corrections(repo, root=root, since="2026-01-01")
    assert [item["what"] for item in recent["corrections"]] == ["kept", "also kept"]

    assert list_corrections(repo, root=root, since=kept["ts"])["corrections"][0]["what"] == "kept"
    with pytest.raises(ContinuityError, match="--since"):
        list_corrections(repo, root=root, since="yesterday")


def test_list_all_spans_repositories_and_missing_log_is_empty(
    repo: Path, tmp_path: Path
) -> None:
    root = tmp_path / "continuity"
    assert list_corrections(repo, root=root) == {
        "paths": [str(root / "corrections" / f"{repository_identity(repo)['key']}.jsonl")],
        "corrections": [],
        "malformed": 0,
    }
    _add(repo, root)
    other = root / "corrections" / "other--000000000000.jsonl"
    foreign = dict(_add(repo, root)["correction"], repository_key="other--000000000000")
    other.write_text(json.dumps(foreign) + "\n")

    listing = list_corrections(None, root=root)
    assert len(listing["corrections"]) == 3
    assert {item["repository_key"] for item in listing["corrections"]} == {
        repository_identity(repo)["key"],
        "other--000000000000",
    }


def test_table_renders_one_row_per_record_with_untruncated_what() -> None:
    long_what = "w" * 120
    text = format_corrections_table(
        [
            {
                "ts": "2026-10-11T19:00:00Z",
                "rule": "§1",
                "severity": "wrong",
                "runtime": "claude",
                "session": "claude-0123456789abcdef",
                "turn": None,
                "what": long_what,
            }
        ]
    )
    lines = text.splitlines()
    assert lines[0].split() == ["ts", "rule", "severity", "runtime", "session", "turn", "what"]
    assert lines[1].endswith(long_what)
    assert "  -  " in lines[1]
    assert lines[-1] == "1 correction(s)"
    assert format_corrections_table([]).splitlines()[-1] == "0 correction(s)"


def test_cli_add_and_list_round_trip(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    root = tmp_path / "continuity"
    monkeypatch.setattr(continuity, "continuity_root", lambda: root)

    code = continuity_main(
        [
            "corrections",
            "add",
            "--repo",
            str(repo),
            "--runtime",
            "claude",
            "--session",
            "session-a",
            "--severity",
            "costly",
            "--rule",
            "12",
            "--what",
            "research pass lost unsaved",
            "--quote",
            "sparade du resultaten?",
        ]
    )
    assert code == 0
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["correction"]["rule"] == "§12"
    assert receipt["correction"]["severity"] == "costly"

    assert continuity_main(["corrections", "list", "--repo", str(repo)]) == 0
    table = capsys.readouterr().out
    assert "research pass lost unsaved" in table
    assert table.rstrip().endswith("1 correction(s)")

    assert continuity_main(["corrections", "list", "--repo", str(repo), "--json"]) == 0
    listing = json.loads(capsys.readouterr().out)
    assert listing["corrections"] == [receipt["correction"]]

    assert continuity_main(["corrections", "list", "--all", "--repo", str(repo)]) == 1
    assert "exactly one of" in json.loads(capsys.readouterr().out)["message"]
    assert continuity_main(["corrections", "list"]) == 1


def test_cli_refuses_bad_severity_and_rule_without_writing(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    root = tmp_path / "continuity"
    monkeypatch.setattr(continuity, "continuity_root", lambda: root)
    common = ["corrections", "add", "--repo", str(repo), "--runtime", "codex", "--session", "t"]
    with pytest.raises(SystemExit):
        continuity_main([*common, "--severity", "huge", "--what", "x"])
    capsys.readouterr()
    assert continuity_main([*common, "--severity", "nit", "--rule", "§13", "--what", "x"]) == 1
    assert "rule must be" in json.loads(capsys.readouterr().out)["message"]
    assert not (root / "corrections").exists()


def test_cli_subprocess_honours_continuity_home(repo: Path, tmp_path: Path) -> None:
    env = {**os.environ, "AGENT_CONTINUITY_HOME": str(tmp_path / "state")}
    add = subprocess.run(
        [
            sys.executable,
            "-m",
            "agentic_task.continuity",
            "corrections",
            "add",
            "--repo",
            str(repo),
            "--runtime",
            "claude",
            "--session",
            "session-a",
            "--severity",
            "nit",
            "--what",
            "subprocess round trip",
        ],
        capture_output=True,
        text=True,
        env=env,
    )
    assert add.returncode == 0, add.stderr
    path = Path(json.loads(add.stdout)["path"])
    assert path.parent == tmp_path / "state" / "corrections"

    listing = subprocess.run(
        [sys.executable, "-m", "agentic_task.continuity", "corrections", "list", "--repo", str(repo)],
        capture_output=True,
        text=True,
        env=env,
    )
    assert listing.returncode == 0, listing.stderr
    assert "subprocess round trip" in listing.stdout


def test_truncated_tail_is_terminated_not_extended(repo: Path, tmp_path: Path) -> None:
    root = tmp_path / "continuity"
    first = _add(repo, root, what="first")
    path = Path(first["path"])
    with path.open("ab") as handle:
        handle.write(b'{"kind":')  # a crashed writer left no newline

    second = _add(repo, root, what="second")

    raw = path.read_bytes()
    assert raw.startswith(json.dumps(first["correction"], ensure_ascii=False, sort_keys=True).encode())
    assert b'{"kind":\n{' in raw
    listing = list_corrections(repo, root=root)
    assert [item["id"] for item in listing["corrections"]] == [
        first["correction"]["id"],
        second["correction"]["id"],
    ]
    assert listing["malformed"] == 1


def test_invalid_utf8_line_is_counted_not_fatal(repo: Path, tmp_path: Path) -> None:
    root = tmp_path / "continuity"
    first = _add(repo, root, what="before the bad byte")
    path = Path(first["path"])
    with path.open("ab") as handle:
        handle.write(b'{"what": "\xff"}\n')
    second = _add(repo, root, what="after the bad byte")

    listing = list_corrections(repo, root=root)
    assert [item["what"] for item in listing["corrections"]] == [
        "before the bad byte",
        "after the bad byte",
    ]
    assert listing["malformed"] == 1
    assert second["correction"]["id"] == listing["corrections"][1]["id"]


def test_quote_and_transcript_keep_their_bytes(repo: Path, tmp_path: Path) -> None:
    root = tmp_path / "continuity"
    quote = 'No: "a  b"\tthird line follows\nsecond line '
    transcript = "/tmp/a  b/session.jsonl"
    record = _add(repo, root, turn=1, quote=quote, transcript=transcript)["correction"]
    assert record["quote"] == quote
    assert record["transcript"] == transcript
    assert record["what"] == "Edited running fetch code while the user asked a status question"
    stored = json.loads(Path(root / "corrections").glob("*.jsonl").__next__().read_text())
    assert stored["quote"] == quote and stored["transcript"] == transcript
    assert list_corrections(repo, root=root)["corrections"][0]["quote"] == quote
    assert _add(repo, root, quote="", transcript="")["correction"]["quote"] is None


def test_existing_permissive_log_is_made_private_before_write(repo: Path, tmp_path: Path) -> None:
    root = tmp_path / "continuity"
    path = Path(_add(repo, root)["path"])
    os.chmod(path, 0o644)

    _add(repo, root, quote="private words")

    assert os.stat(path).st_mode & 0o777 == 0o600
    assert len(list_corrections(repo, root=root)["corrections"]) == 2


def test_symlinked_log_destination_is_refused(repo: Path, tmp_path: Path) -> None:
    root = tmp_path / "continuity"
    target = tmp_path / "unrelated.txt"
    target.write_text("untouched\n")
    link = root / "corrections" / f"{repository_identity(repo)['key']}.jsonl"
    link.parent.mkdir(parents=True)
    link.symlink_to(target)

    with pytest.raises(ContinuityError, match="symlinked"):
        _add(repo, root)

    assert target.read_text() == "untouched\n"
    assert link.is_symlink()


def test_short_writes_are_completed_before_success(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "continuity"
    real_write = os.write
    calls: list[int] = []

    def capped(fd: int, data: bytes) -> int:
        count = real_write(fd, bytes(data[:20]))
        calls.append(count)
        return count

    monkeypatch.setattr(continuity.os, "write", capped)
    receipt = _add(repo, root, what="short write probe")
    monkeypatch.undo()

    assert len(calls) > 1 and all(count <= 20 for count in calls)
    listing = list_corrections(repo, root=root)
    assert listing["malformed"] == 0
    assert listing["corrections"] == [receipt["correction"]]


def test_zero_progress_write_is_refused_not_reported_as_success(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "continuity"
    monkeypatch.setattr(continuity.os, "write", lambda fd, data: 0)
    with pytest.raises(ContinuityError, match="no progress"):
        _add(repo, root)
    monkeypatch.undo()

    listing = list_corrections(repo, root=root)
    assert listing["corrections"] == []
    # The next append still succeeds and nothing is concatenated onto the empty log.
    receipt = _add(repo, root, what="after the refusal")
    assert list_corrections(repo, root=root)["corrections"] == [receipt["correction"]]
