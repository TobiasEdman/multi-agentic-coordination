"""The people roster: strict parsing, base-only loading, doctor validation."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from agentic_task import comms_protocol as cp
from agentic_task import people
from agentic_task.doctor import check_people

ROOT = Path(__file__).resolve().parents[1]
SCHEMA = (ROOT / ".agents/people.schema.json").read_bytes()


def _roster(*entries: dict, **top: object) -> bytes:
    document = {"schema_version": "1", "people": list(entries), **top}
    return json.dumps(document).encode()


OWNER = {"login": "TobiasEdman", "role": "owner", "binding": "confirm"}
SECOND = {"login": "highlunder", "role": "member", "binding": "confirm"}


def test_repository_roster_lists_only_the_owner() -> None:
    roster = people.validate_roster((ROOT / ".agents/people.json").read_bytes(), SCHEMA)
    assert roster.logins == ("TobiasEdman",)
    assert roster.size == 1
    assert roster.people[0].binding == "confirm"


def test_two_people_parse_with_a_fallback() -> None:
    roster = cp.parse_roster(_roster(dict(OWNER, fallback="highlunder"), SECOND))
    assert roster.size == 2
    assert roster.person("HIGHLUNDER") == roster.people[1]
    assert roster.person("someone-else") is None
    assert roster.people[0].fallback == "highlunder"


@pytest.mark.parametrize(
    "raw, reason",
    [
        (b"not json", "not valid JSON"),
        (b'{"schema_version": "1", "people": [], "schema_version": "1"}', "repeats a JSON key"),
        (_roster(), "1 to 64"),
        (_roster(OWNER, schema_version="2"), "schema_version"),
        (_roster(OWNER, extra=True), "unknown top-level"),
        (_roster(dict(OWNER, email="x@example.org")), "unknown keys"),
        (_roster({"login": "TobiasEdman", "role": "owner"}), "missing or unknown keys"),
        (_roster(dict(OWNER, login="bad login")), "not a GitHub login"),
        (_roster(dict(OWNER, login="double--dash")), "not a GitHub login"),
        (_roster(dict(OWNER, role="admin")), "role"),
        (_roster(dict(OWNER, binding="trailer")), "binding"),
        (_roster(OWNER, dict(SECOND, login="tobiasedman")), "more than once"),
        (_roster(dict(OWNER, fallback="nobody")), "another person on the roster"),
        (_roster(dict(OWNER, fallback="TOBIASEDMAN")), "another person on the roster"),
        (_roster(dict(OWNER, role="member")), "no owner"),
    ],
)
def test_parser_refuses_malformed_rosters(raw: bytes, reason: str) -> None:
    with pytest.raises(cp.ProtocolError, match=reason):
        cp.parse_roster(raw)


def test_schema_and_parser_agree_on_shape() -> None:
    # A shape the schema refuses is refused before the parser runs.
    with pytest.raises(people.RosterError, match="fails its schema"):
        people.validate_roster(_roster(dict(OWNER, role="admin")), SCHEMA)
    # A rule only the parser can state is still enforced through the loader.
    with pytest.raises(people.RosterError, match="more than once"):
        people.validate_roster(_roster(OWNER, dict(SECOND, login="TOBIASEDMAN")), SCHEMA)


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True,
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@example.org")
    _git(repo, "config", "user.name", "t")
    (repo / "README.md").write_text("x\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "init")
    return repo


def _commit_roster(repo: Path, raw: bytes, message: str) -> str:
    (repo / ".agents").mkdir(exist_ok=True)
    (repo / ".agents/people.json").write_bytes(raw)
    (repo / ".agents/people.schema.json").write_bytes(SCHEMA)
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def test_absent_roster_on_the_base_is_none(repo: Path) -> None:
    assert people.load_roster(repo, _git(repo, "rev-parse", "HEAD")) is None


def test_roster_is_read_at_the_base_not_the_head_or_working_tree(repo: Path) -> None:
    base = _commit_roster(repo, _roster(OWNER), "base roster")
    head = _commit_roster(repo, _roster(OWNER, SECOND), "head adds a person")
    (repo / ".agents/people.json").write_bytes(_roster(OWNER, SECOND, dict(SECOND, login="third")))
    assert people.load_roster(repo, base).logins == ("TobiasEdman",)
    assert people.load_roster(repo, head).logins == ("TobiasEdman", "highlunder")


def test_roster_without_its_schema_on_the_base_is_refused(repo: Path) -> None:
    (repo / ".agents").mkdir()
    (repo / ".agents/people.json").write_bytes(_roster(OWNER))
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "roster only")
    with pytest.raises(people.RosterError, match="schema"):
        people.load_roster(repo, _git(repo, "rev-parse", "HEAD"))


def test_doctor_validates_the_checkout_roster(repo: Path) -> None:
    assert check_people(repo) == []
    _commit_roster(repo, _roster(OWNER), "valid")
    assert check_people(repo) == []
    (repo / ".agents/people.json").write_bytes(_roster(dict(OWNER, role="admin")))
    [finding] = check_people(repo)
    assert (finding.severity, finding.code) == ("error", "people-invalid")
    (repo / ".agents/people.json").write_bytes(_roster(OWNER, dict(SECOND, binding="claim")))
    [finding] = check_people(repo)
    assert (finding.severity, finding.code) == ("warning", "people-binding-unsupported")
    (repo / ".agents/people.schema.json").unlink()
    [finding] = check_people(repo)
    assert finding.code == "people-schema-missing"
