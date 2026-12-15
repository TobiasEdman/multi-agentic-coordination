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


# --------------------------------------------------------------------------
# The gate's own base reader and the trusted people (step 3)
# --------------------------------------------------------------------------

REPO = "TobiasEdman/multi-agentic"


def _fake_sha(*parts: object) -> str:
    import hashlib

    return hashlib.sha1(repr(parts).encode()).hexdigest()


class FakeGitStore:
    """GitHub's git database API over in-memory commits, for the gate's reader."""

    def __init__(self, repo: str = REPO) -> None:
        self.repo = repo
        self.objects: dict[tuple[str, str], dict] = {}
        self.tip: str | None = None
        self.calls: list[list[str]] = []

    def _blob(self, data: bytes, mode: str) -> dict:
        import base64
        import hashlib

        sha = hashlib.sha1(b"blob %d\x00" % len(data) + data).hexdigest()
        self.objects[("blobs", sha)] = {
            "sha": sha, "encoding": "base64", "content": base64.encodebytes(data).decode(),
        }
        return {"type": "blob", "mode": mode, "sha": sha, "size": len(data)}

    def _tree(self, files: dict, truncated: bool) -> str:
        nested: dict[str, dict] = {}
        entries = []
        for path, value in files.items():
            head, _, rest = path.partition("/")
            if rest:
                nested.setdefault(head, {})[rest] = value
            elif isinstance(value, dict):
                entries.append(dict(value, path=head))
            else:
                entries.append(dict(self._blob(value, "100644"), path=head))
        for name, children in nested.items():
            entries.append({"path": name, "type": "tree", "mode": "040000",
                            "sha": self._tree(children, False)})
        sha = _fake_sha("tree", sorted((e["path"], e["sha"]) for e in entries), truncated)
        self.objects[("trees", sha)] = {"sha": sha, "tree": entries, "truncated": truncated}
        return sha

    def commit(self, files: dict, *, truncated: bool = False, tip: bool = False) -> str:
        tree = self._tree(files, truncated)
        sha = _fake_sha("commit", tree, len(self.objects))
        self.objects[("commits", sha)] = {"sha": sha, "tree": {"sha": tree}}
        if tip:
            self.tip = sha
        return sha

    def symlink(self, target: bytes) -> dict:
        return self._blob(target, "120000")

    def gh_json(self, args: list[str]) -> dict:
        self.calls.append(args)
        assert args[0] == "api", args
        path = args[1]
        if path == f"repos/{self.repo}":
            return {"default_branch": "main"}
        if path == f"repos/{self.repo}/git/ref/heads/main":
            return {"ref": "refs/heads/main", "object": {"type": "commit", "sha": self.tip}}
        if path == f"repos/{self.repo}/pulls/47":
            return {"base": {"ref": "main", "repo": {"full_name": self.repo}}}
        prefix = f"repos/{self.repo}/git/"
        assert path.startswith(prefix), path
        kind, sha = path[len(prefix):].split("/")
        return self.objects[(kind, sha)]


@pytest.fixture
def git_store(monkeypatch: pytest.MonkeyPatch) -> FakeGitStore:
    store = FakeGitStore()
    monkeypatch.setattr(cp, "_gh_json", store.gh_json)
    return store


TWO = _roster(OWNER, SECOND)


@pytest.mark.real_base_roster
def test_base_file_is_the_committed_bytes_and_absence_is_a_complete_listing(git_store) -> None:
    with_roster = git_store.commit({".agents/people.json": TWO, "README.md": b"x"})
    without_file = git_store.commit({".agents/other.json": b"{}"})
    without_dir = git_store.commit({"README.md": b"x"})
    assert cp.read_base_file(REPO, with_roster, cp.PEOPLE_PATH) == TWO
    assert cp.read_base_file(REPO, without_file, cp.PEOPLE_PATH) is None
    assert cp.read_base_file(REPO, without_dir, cp.PEOPLE_PATH) is None


@pytest.mark.real_base_roster
def test_truncated_listing_is_not_absence(git_store) -> None:
    base = git_store.commit({"README.md": b"x"}, truncated=True)
    with pytest.raises(cp.ProtocolError, match="truncated"):
        cp.read_base_file(REPO, base, cp.PEOPLE_PATH)


@pytest.mark.real_base_roster
def test_blob_bytes_must_match_their_object_id(git_store) -> None:
    import base64

    base = git_store.commit({".agents/people.json": TWO})
    [blob_key] = [key for key in git_store.objects if key[0] == "blobs"]
    forged = _roster(OWNER, SECOND, dict(SECOND, login="attacker"))
    git_store.objects[blob_key]["content"] = base64.encodebytes(forged).decode()
    with pytest.raises(cp.ProtocolError, match="object id"):
        cp.read_base_file(REPO, base, cp.PEOPLE_PATH)


@pytest.mark.real_base_roster
def test_a_roster_that_is_not_a_regular_file_is_refused(git_store) -> None:
    base = git_store.commit({".agents/people.json": git_store.symlink(b"../evil.json")})
    with pytest.raises(cp.ProtocolError, match="regular file"):
        cp.read_base_file(REPO, base, cp.PEOPLE_PATH)


@pytest.mark.real_base_roster
def test_trusted_people_are_the_owner_without_a_roster_and_the_roster_with_one(git_store) -> None:
    bare = git_store.commit({"README.md": b"x"})
    one = git_store.commit({".agents/people.json": _roster(OWNER)})
    two = git_store.commit({".agents/people.json": TWO})
    assert cp.principals_for(REPO, bare) == ("TobiasEdman",) == cp.TRUSTED_PRINCIPALS
    assert cp.principals_for(REPO, one) == ("TobiasEdman",)
    assert cp.principals_for(REPO, two) == ("TobiasEdman", "highlunder")


@pytest.mark.real_base_roster
def test_a_roster_edited_on_the_head_does_not_change_the_trusted_people(git_store) -> None:
    base = git_store.commit({".agents/people.json": _roster(OWNER)}, tip=True)
    head = git_store.commit({".agents/people.json": _roster(OWNER, dict(SECOND, login="attacker"))})
    assert cp.principals_for(REPO, base) == ("TobiasEdman",)
    assert cp.principals_for(REPO) == ("TobiasEdman",)  # the protected tip, not the head
    assert "attacker" in cp.principals_for(REPO, head)  # only ever read when named as a base


@pytest.mark.real_base_roster
def test_a_malformed_base_roster_fails_closed(git_store) -> None:
    base = git_store.commit({".agents/people.json": b'{"schema_version": "1", "people": []}'})
    with pytest.raises(cp.ProtocolError):
        cp.principals_for(REPO, base)


@pytest.mark.real_base_roster
def test_a_reader_bound_roster_read_names_its_base() -> None:
    with pytest.raises(cp.ProtocolError, match="explicit base"):
        cp.protected_base_roster(REPO, None, reader=object())


def _carrier(comment_id: int, login: str, body: str) -> dict:
    wo = f"{REPO}#47"
    return {
        "id": comment_id, "body": body, "user": {"login": login, "type": "User"},
        "html_url": f"https://github.com/{REPO}/pull/47#issuecomment-{comment_id}",
        "issue_url": f"https://api.github.com/repos/{REPO}/issues/47",
        "created_at": "2026-12-15T10:00:00Z", "updated_at": "2026-12-15T10:00:00Z",
        "work_object": wo,
    }


@pytest.mark.real_base_roster
def test_a_roster_person_can_object_but_a_roster_never_removes_an_objector(git_store) -> None:
    head, base = "e3f30c8faaa52e5dd2707ad011502060b3aef7ab", "1ce961d57776533cb329459380847b49b9374a58"
    wo = f"{REPO}#47"
    verdict = {"work_object": wo, "head_sha": head, "base_ref_name": "main", "base_sha": base,
               "decision": "PASS", "reviewer_runtime": "codex", "author_runtime": "claude"}
    line = f"VERDICT BLOCK {wo} head={head} baseRefName=main base={base} reviewer=human author=claude"
    by_colleague = _carrier(101, "highlunder", line)
    by_owner = _carrier(102, "TobiasEdman", line)
    assert cp._later_block_count(verdict, [by_colleague], 1) == 0  # today: not an objector
    with pytest.raises(cp.ProtocolError):
        cp._later_block_count(verdict, [by_colleague], 1, ("highlunder",))
    with pytest.raises(cp.ProtocolError):
        cp._later_block_count(verdict, [by_owner], 1, ())


@pytest.mark.real_base_roster
def test_people_reading_scores_both_bases_and_records_a_roster_change(git_store) -> None:
    reviewed = git_store.commit({".agents/people.json": _roster(OWNER)})
    live = git_store.commit({".agents/people.json": TWO})
    same = cp._people_reading(REPO, reviewed, reviewed)
    assert (same["size"], same["unchanged"], same["objectors"]) == (1, True, ["TobiasEdman"])
    moved = cp._people_reading(REPO, reviewed, live)
    assert (moved["size"], moved["reviewed_size"], moved["live_size"]) == (2, 1, 2)
    assert moved["unchanged"] is False
    assert moved["objectors"] == ["TobiasEdman", "highlunder"]
    bare = git_store.commit({"README.md": b"x"})
    none = cp._people_reading(REPO, bare, bare)
    assert (none["size"], none["roster_sha256"], none["logins"]) == (0, None, ["TobiasEdman"])


@pytest.mark.real_base_roster
def test_a_human_gate_line_is_authenticated_against_the_base_roster(git_store, monkeypatch) -> None:
    wo = f"{REPO}#47"
    git_store.tip = git_store.commit({".agents/people.json": TWO})
    gate = _carrier(201, "highlunder", f"GATE declared hold-1 {wo} by human")
    monkeypatch.setattr(cp, "_gh_json_all", lambda path: [gate])
    assert cp.authenticated_gates(wo) == ["hold-1"]
    git_store.tip = git_store.commit({".agents/people.json": _roster(OWNER)})
    assert cp.authenticated_gates(wo) == []  # not a person on this base: a spoof, ignored


# --------------------------------------------------------------------------
# Vendors declared on the protected base (step 4)
# --------------------------------------------------------------------------

DISPATCH_SCHEMA = (ROOT / ".agents/review-dispatch.schema.json").read_bytes()
HEADLESS = {"lenses": ["quality"], "max_minutes": 30}


def _dispatch(runtimes: dict) -> bytes:
    return json.dumps({"schema_version": "1", "runtimes": runtimes}).encode()


def stub_path(directory: Path, *commands: str) -> str:
    """A PATH holding only ``commands``, each a script that records being
    run in ``<directory>/RAN``: the probe must never run any of them."""
    directory.mkdir(parents=True, exist_ok=True)
    for command in commands:
        script = directory / command
        script.write_text(f"#!/bin/sh\necho {command} >> '{directory}/RAN'\n")
        script.chmod(0o755)
    return str(directory)


def _commit_dispatch(repo: Path, raw: bytes, message: str) -> str:
    (repo / ".agents").mkdir(exist_ok=True)
    (repo / ".agents/review-dispatch.json").write_bytes(raw)
    (repo / ".agents/review-dispatch.schema.json").write_bytes(DISPATCH_SCHEMA)
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def test_the_repository_declaration_stays_valid_and_counts_two_vendors(repo: Path, tmp_path) -> None:
    base = _commit_dispatch(repo, (ROOT / ".agents/review-dispatch.json").read_bytes(), "ours")
    both = stub_path(tmp_path / "both", "claude", "codex")
    assert people.load_vendor_count(repo, base, path=both) == 2
    assert people.load_vendor_count(repo, base, path=stub_path(tmp_path / "one", "claude")) == 1
    assert not (tmp_path / "both" / "RAN").exists() and not (tmp_path / "one" / "RAN").exists()


def test_any_vendor_may_be_declared_and_unavailable_ones_do_not_count(repo: Path, tmp_path) -> None:
    from agentic_task import review_dispatch as rd

    base = _commit_dispatch(repo, _dispatch({
        "claude": HEADLESS,
        "codex": {"available": False, "max_turns": 5},  # caps of an unavailable entry are inert
        "mistral": HEADLESS,
        "gemini": {"available": False},
    }), "range of vendors")
    declaration = rd.load_declaration(repo, base)
    assert declaration.available_vendors() == ("anthropic", "mistral")
    assert declaration.runtime("codex") is None and declaration.runtime("claude") is not None
    every = stub_path(tmp_path / "bin", "claude", "codex", "mistral", "gemini")
    assert people.load_vendor_count(repo, base, path=every) == 2


def test_two_runtimes_of_one_vendor_count_once(repo: Path, tmp_path) -> None:
    base = _commit_dispatch(repo, _dispatch({
        "claude": HEADLESS, "claude-fast": dict(HEADLESS, vendor="anthropic"),
    }), "one vendor")
    assert people.load_vendor_count(repo, base, path=stub_path(tmp_path, "claude", "claude-fast")) == 1


def test_no_declaration_is_no_vendor_and_a_malformed_one_is_an_error(repo: Path) -> None:
    from agentic_task import review_dispatch as rd

    assert people.load_vendor_count(repo, _git(repo, "rev-parse", "HEAD")) == 0
    bad = _commit_dispatch(repo, _dispatch({"mistral": {}}), "no lenses")
    with pytest.raises(rd.DispatchError, match="schema"):
        people.load_vendor_count(repo, bad)


def test_vendors_are_counted_on_the_base_not_the_head(repo: Path, tmp_path) -> None:
    base = _commit_dispatch(repo, _dispatch({"claude": HEADLESS, "codex": {"available": False}}), "one")
    head = _commit_dispatch(repo, _dispatch({"claude": HEADLESS, "codex": HEADLESS}), "head adds one")
    (repo / ".agents/review-dispatch.json").write_bytes(_dispatch({"x": HEADLESS, "y": HEADLESS, "z": HEADLESS}))
    every = stub_path(tmp_path, "claude", "codex", "x", "y", "z")
    assert people.load_vendor_count(repo, base, path=every) == 1
    assert people.load_vendor_count(repo, head, path=every) == 2



# --------------------------------------------- V is probed for each session


def _declaration(runtimes: dict):
    from agentic_task import review_dispatch as rd

    return rd.Declaration(raw={"schema_version": "1", "runtimes": runtimes}, sha256="x")


def test_v_counts_the_declared_vendors_whose_command_is_on_the_path(tmp_path) -> None:
    from agentic_task import review_dispatch as rd

    declaration = _declaration({
        "claude": HEADLESS, "codex": HEADLESS, "mistral": {"available": False},
        "gemini": dict(HEADLESS, command="gemini-cli"),
    })
    path = stub_path(tmp_path, "claude", "mistral", "gemini-cli")
    probe = rd.vendor_probe(declaration, path=path)
    assert probe == {
        "runtimes": {"claude": "on-path", "codex": "not-on-path",
                     "mistral": "declared-unavailable", "gemini": "on-path"},
        "vendors": ["anthropic", "gemini"], "V": 2,
    }
    assert not (tmp_path / "RAN").exists()  # nothing was run


def test_the_probe_reads_the_process_path_by_default(tmp_path, monkeypatch) -> None:
    from agentic_task import review_dispatch as rd

    monkeypatch.setenv("PATH", stub_path(tmp_path, "codex"))
    assert rd.vendor_probe(_declaration({"claude": HEADLESS, "codex": HEADLESS}))["V"] == 1
    assert rd.vendor_probe(None) == {"runtimes": {}, "vendors": [], "V": 0}
    assert not (tmp_path / "RAN").exists()


def test_the_probe_never_follows_a_command_path(tmp_path) -> None:
    from agentic_task import review_dispatch as rd

    stub_path(tmp_path / "elsewhere", "agent")
    probe = rd.vendor_probe(
        _declaration({"x": dict(HEADLESS, command=str(tmp_path / "elsewhere" / "agent"))}),
        path=stub_path(tmp_path / "empty"),
    )
    assert probe["runtimes"] == {"x": "invalid-command"} and probe["V"] == 0


def test_the_probe_runs_nothing_even_when_every_command_is_present(tmp_path, monkeypatch) -> None:
    import subprocess as sp

    from agentic_task import review_dispatch as rd

    def refuse(*args, **kwargs):
        raise AssertionError("the vendor probe started a process")

    monkeypatch.setattr(sp, "run", refuse)
    monkeypatch.setattr(sp, "Popen", refuse)
    path = stub_path(tmp_path, "claude", "codex")
    assert rd.vendor_probe(_declaration({"claude": HEADLESS, "codex": HEADLESS}), path=path)["V"] == 2
