"""The App-backed claim path in the CLI: prepare, recover at every boundary, publish (spec §6).

A fake fixed-token transport stands in for GitHub; every Git side effect is
real. Failure injection arms the named boundary in ``cli._FAULT_INJECTION`` so
the interruption happens after the primitive has taken effect, and the next
``--resume`` must finish or refuse from the record alone.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import stat
import subprocess
from typing import Any

import pytest
import typer
from typer.testing import CliRunner

from agentic_task import cli, claim_state
from agentic_task.cli import app
from agentic_task.claim_state import PreparedStore
from agentic_task.github_integration import GitHubError, GitHubTargetMoved

runner = CliRunner()
REMOTE_URL = "https://github.com/owner/repo.git"
TOKEN = "ghs_" + "a" * 40


def _git(
    repo: Path, *arguments: str, check: bool = True, stdin: str | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *arguments],
        capture_output=True,
        text=True,
        check=check,
        input=stdin,
    )


def _raise(error):
    def fail(*args, **kwargs):
        raise error()

    return fail


def _text(result) -> str:
    output = result.output
    try:
        output += result.stderr
    except (ValueError, AttributeError):
        pass
    return output


class FakeTransport:
    """In-memory authority refs with real Git for commit and task reads."""

    def __init__(self, repo: Path) -> None:
        self.repo = repo
        self.refs: dict[str, str] = {}
        self.pushed: set[str] = set()
        self.winner: str | None = None
        self.calls: list[tuple[str, ...]] = []

    def list_claim_refs(self) -> dict[str, str]:
        self.calls.append(("list",))
        return dict(self.refs)

    def read_claim_ref(self, task_id: str) -> str | None:
        self.calls.append(("read", task_id))
        return self.refs.get(task_id)

    def read_commit(self, sha: str) -> dict[str, Any]:
        self.calls.append(("commit", sha))
        if sha not in self.pushed:
            raise GitHubError("not_found")
        name, email = _git(self.repo, "show", "-s", "--format=%an%n%ae", sha).stdout.splitlines()
        return {"sha": sha, "author": {"name": name, "email": email}}

    def read_task(self, task_id: str, sha: str) -> dict[str, Any]:
        self.calls.append(("task", task_id, sha))
        return json.loads(_git(self.repo, "show", f"{sha}:.agents/tasks/{task_id}.json").stdout)

    def _write(self, task_id: str, before: str | None, after: str) -> str:
        observed = self.refs.get(task_id)
        if observed == after:
            return after
        if self.winner is not None:
            self.refs[task_id] = self.winner
            raise GitHubTargetMoved(self.winner)
        if observed != before:
            if observed is None:
                raise GitHubError("github_claim_ref_missing")
            raise GitHubTargetMoved(observed)
        self.refs[task_id] = after
        return after

    def create_claim_ref(self, task_id: str, after: str) -> str:
        self.calls.append(("create", task_id, after))
        return self._write(task_id, None, after)

    def compare_and_swap_claim_ref(self, task_id: str, before: str, after: str) -> str:
        self.calls.append(("cas", task_id, before, after))
        return self._write(task_id, before, after)


@pytest.fixture(autouse=True)
def _identity(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENT_ID", "te-claude")
    monkeypatch.setenv("AGENT_RUNTIME", "claude")
    monkeypatch.setenv("AGENT_MODEL", "Test Model 1")
    monkeypatch.setattr(cli, "_FAULT_INJECTION", set())


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    path = tmp_path / "repo"
    path.mkdir()
    _git(path, "init", "-q", "-b", "main")
    for key, value in (("user.email", "t@t.t"), ("user.name", "t"), ("commit.gpgsign", "false")):
        _git(path, "config", key, value)
    _git(path, "remote", "add", "origin", REMOTE_URL)
    (path / ".agents" / "tasks").mkdir(parents=True)
    (path / ".agents" / "tasks" / ".gitkeep").write_text("")
    (path / "README.md").write_text("fixture\n")
    _git(path, "add", ".")
    _git(path, "commit", "-q", "-m", "init")
    return path


def _add_pending(repo: Path, task_id: str) -> None:
    task = {
        "id": task_id,
        "subject": f"task {task_id}",
        "status": "pending",
        "coordination_authority": cli._coordination_remote_identity(repo, "origin"),
        "created_at": "2026-09-18T07:00:00Z",
        "updated_at": "2026-09-18T07:00:00Z",
    }
    (repo / ".agents" / "tasks" / f"{task_id}.json").write_text(json.dumps(task, indent=2) + "\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", f"add {task_id}")


@pytest.fixture
def verified(repo: Path, monkeypatch: pytest.MonkeyPatch) -> FakeTransport:
    """Verified mode with a bound transport; the transport itself is the fake."""
    expires = (datetime.now(timezone.utc) + timedelta(minutes=50)).replace(microsecond=0)
    monkeypatch.setenv("AGENTIC_VERIFIED_MODE", "1")
    monkeypatch.setenv("AGENTIC_VERIFIED_HTTPS_ONLY", "1")
    monkeypatch.setenv("AGENTIC_CLAIM_AUTHORITY_TOKEN", TOKEN)
    monkeypatch.setenv("AGENTIC_CLAIM_AUTHORITY_REPOSITORY_ID", "123")
    monkeypatch.setenv("AGENTIC_CLAIM_AUTHORITY_REPOSITORY_NODE_ID", "R_kgDOAbCdEf")
    monkeypatch.setenv("AGENTIC_CLAIM_AUTHORITY_EXPIRES_AT", expires.isoformat().replace("+00:00", "Z"))
    monkeypatch.setenv("AGENTIC_CLAIM_AUTHORITY_APP_ID", "17")
    fake = FakeTransport(repo)
    monkeypatch.setattr(cli, "_claim_transport", lambda repo_, remote: fake if remote else None)
    _add_pending(repo, "0001")
    return fake


def _store(repo: Path) -> PreparedStore:
    return PreparedStore(cli._common_dir(repo))


def _head(repo: Path) -> str:
    return _git(repo, "rev-parse", "HEAD").stdout.strip()


def _pin(repo: Path, task_id: str = "0001") -> str | None:
    result = _git(repo, "rev-parse", "--verify", "--quiet", f"refs/agentic-task/prepared/{task_id}", check=False)
    return result.stdout.strip() or None


def _claim(repo: Path, *extra: str):
    return runner.invoke(app, ["claim", str(repo), "--remote", "origin", *extra])


def _complete(repo: Path, task_id: str, *extra: str):
    return runner.invoke(app, ["complete", str(repo), task_id, "--remote", "origin", *extra])


def _prepare_claim(repo: Path):
    base = _head(repo)
    result = _claim(repo)
    assert result.exit_code == 3, _text(result)
    record = _store(repo).load("0001")
    assert record is not None and record["phase"] == "prepared" and record["base_head"] == base
    return record


# --- the happy path -----------------------------------------------------------


def test_claim_prepares_locally_and_resume_publishes_through_the_transport(repo, verified):
    base = _head(repo)
    result = _claim(repo)
    assert result.exit_code == 3
    text = _text(result)
    assert "claim prepared on branch refs/heads/main at" in text and "push the branch" in text
    assert result.output.strip().splitlines()[-1] == "0001"
    record = _store(repo).load("0001")
    new_sha = record["new_sha"]
    assert record["phase"] == "prepared" and record["expected_authority_sha"] is None
    assert record["actor"] == {"agent_id": "te-claude", "runtime": "claude", "model": "Test Model 1"}
    assert _head(repo) == new_sha and _git(repo, "rev-parse", f"{new_sha}^").stdout.strip() == base
    assert _pin(repo) == new_sha
    assert _git(repo, "status", "--porcelain").stdout == ""
    assert _git(repo, "show", "-s", "--format=%an <%ae>", new_sha).stdout.strip() == "claude-agent <noreply@anthropic.com>"
    task = json.loads((repo / ".agents/tasks/0001.json").read_text())
    assert task["status"] == "claimed" and task["claimed_by"] == "te-claude"
    assert verified.calls == [("list",)]

    # Publication before the push is refused; nothing moves.
    result = _claim(repo, "--resume", "0001")
    assert result.exit_code == 1 and "push the branch refs/heads/main first" in _text(result)
    assert verified.refs == {} and _store(repo).load("0001")["phase"] == "prepared"

    verified.pushed.add(new_sha)
    result = _claim(repo, "--resume", "0001")
    assert result.exit_code == 0, _text(result)
    assert verified.refs == {"0001": new_sha}
    assert verified.calls[-1] == ("create", "0001", new_sha)
    assert _store(repo).load("0001") is None
    (tombstone,) = _store(repo).tombstones("0001")
    assert tombstone["confirmed_authority_sha"] == new_sha and tombstone["operation"] == "claim"
    assert _pin(repo) is None
    assert _git(repo, "rev-parse", "refs/agentic-task/claims/0001").stdout.strip() == new_sha

    # Replay: no mutation, exit 0, the published operation is named.
    calls = len(verified.calls)
    result = _claim(repo, "--resume", "0001")
    assert result.exit_code == 0 and f"operation {tombstone['operation_id']} already published" in _text(result)
    assert verified.calls[calls:] == [("read", "0001")]


def test_resume_of_a_never_prepared_task_exits_2(repo, verified):
    result = _claim(repo, "--resume", "0002")
    assert result.exit_code == 2 and "no prepared operation for task 0002" in _text(result)
    assert verified.calls == []


def test_complete_is_two_phase_and_leaves_operation_scoped_tombstones(repo, verified):
    claim = _prepare_claim(repo)
    verified.pushed.add(claim["new_sha"])
    assert _claim(repo, "--resume", "0001").exit_code == 0
    result = _complete(repo, "0001")
    assert result.exit_code == 3, _text(result)
    assert "complete prepared on branch refs/heads/main" in _text(result)
    record = _store(repo).load("0001")
    assert record["operation"] == "complete" and record["expected_authority_sha"] == claim["new_sha"]
    assert _git(repo, "rev-parse", f"{record['new_sha']}^").stdout.strip() == claim["new_sha"]
    assert json.loads((repo / ".agents/tasks/0001.json").read_text())["status"] == "completed"

    # Wrong operation on resume is refused with the right hint.
    result = _claim(repo, "--resume", "0001")
    assert result.exit_code == 1 and "has a prepared complete, not a claim" in _text(result)

    result = _complete(repo, "0001", "--resume")
    assert result.exit_code == 1 and "not on the coordination remote" in _text(result)
    verified.pushed.add(record["new_sha"])
    result = _complete(repo, "0001", "--resume")
    assert result.exit_code == 0, _text(result)
    assert verified.refs == {"0001": record["new_sha"]}
    assert verified.calls[-1] == ("cas", "0001", claim["new_sha"], record["new_sha"])
    assert [t["operation"] for t in _store(repo).tombstones("0001")] == ["claim", "complete"]

    # Completion replay with both tombstones present selects the completion.
    result = _complete(repo, "0001", "--resume")
    assert result.exit_code == 0 and "already published" in _text(result)
    # A stale claim replay after completion is reported as superseded, exit 0.
    result = _claim(repo, "--resume", "0001")
    assert result.exit_code == 0 and "since superseded by completion" in _text(result)


# --- exclusion and contention -------------------------------------------------


def test_second_linked_worktree_cannot_prepare_the_same_task(repo, verified, tmp_path):
    first = _prepare_claim(repo)
    other = tmp_path / "other"
    _git(repo, "worktree", "add", "-q", "-b", "other", str(other), first["base_head"])
    _git(other, "remote", "set-url", "origin", REMOTE_URL)
    before = (repo / ".git/agentic-task/prepared/0001.json").read_bytes()
    result = _claim(other)
    assert result.exit_code == 1
    text = _text(result)
    assert "task 0001 is already prepared" in text and "te-claude/claude" in text
    assert (repo / ".git/agentic-task/prepared/0001.json").read_bytes() == before
    assert _head(other) == first["base_head"]
    assert _git(other, "status", "--porcelain").stdout == ""


def test_contended_publication_reports_the_winner_and_keeps_everything(repo, verified):
    record = _prepare_claim(repo)
    verified.pushed.add(record["new_sha"])
    verified.winner = "c" * 40
    result = _claim(repo, "--resume", "0001")
    assert result.exit_code == 1
    assert f"held by {'c' * 40}" in _text(result) and "kept for reconciliation" in _text(result)
    assert _store(repo).load("0001")["phase"] == "prepared"
    assert _pin(repo) == record["new_sha"] and _head(repo) == record["new_sha"]
    assert _store(repo).tombstones("0001") == []


def test_resume_refuses_another_actor_and_a_dirty_worktree(repo, verified, monkeypatch):
    _prepare_claim(repo)
    monkeypatch.setenv("AGENT_ID", "someone-else")
    result = _claim(repo, "--resume", "0001")
    assert result.exit_code == 1 and "belongs to another repository or actor" in _text(result)
    monkeypatch.setenv("AGENT_ID", "te-claude")
    (repo / "scratch.txt").write_text("x")
    result = _claim(repo, "--resume", "0001")
    assert result.exit_code == 1 and "changes beyond the prepared task record" in _text(result)


# --- failure injection at every boundary -----------------------------------------


@pytest.mark.parametrize(
    "boundary", ["after-reserve", "after-write", "after-commit-tree", "after-pin", "after-committed", "after-advance"]
)
def test_interruption_at_each_prepare_boundary_is_recovered_by_resume(repo, verified, boundary, monkeypatch):
    base = _head(repo)
    monkeypatch.setattr(cli, "_FAULT_INJECTION", {boundary})
    with pytest.raises(cli._InjectedFault):
        runner.invoke(app, ["claim", str(repo), "--remote", "origin"], catch_exceptions=False)
    record = _store(repo).load("0001")
    assert record is not None
    expected_phase = {
        "after-reserve": "reserved",
        "after-write": "reserved",
        "after-commit-tree": "reserved",
        "after-pin": "reserved",
        "after-committed": "committed",
        "after-advance": "committed",
    }[boundary]
    assert record["phase"] == expected_phase
    pin_before = _pin(repo)
    if boundary in {"after-pin", "after-committed", "after-advance"}:
        assert pin_before is not None
    if boundary == "after-advance":
        assert _head(repo) == record["new_sha"]
    else:
        assert _head(repo) == base

    monkeypatch.setattr(cli, "_FAULT_INJECTION", set())
    result = _claim(repo, "--resume", "0001")
    # Recovery finishes the preparation; publication then waits for the push.
    assert result.exit_code == 1 and "not on the coordination remote" in _text(result), _text(result)
    record = _store(repo).load("0001")
    assert record["phase"] == "prepared"
    new_sha = record["new_sha"]
    assert _head(repo) == new_sha and _pin(repo) == new_sha
    assert _git(repo, "rev-parse", f"{new_sha}^").stdout.strip() == base
    if pin_before is not None:
        # A pinned commit is adopted, never recreated.
        assert new_sha == pin_before
    assert _git(repo, "status", "--porcelain").stdout == ""
    assert json.loads((repo / ".agents/tasks/0001.json").read_text())["status"] == "claimed"

    verified.pushed.add(new_sha)
    result = _claim(repo, "--resume", "0001")
    assert result.exit_code == 0, _text(result)
    assert verified.refs == {"0001": new_sha}


def test_interruption_after_publication_completes_without_a_second_write(repo, verified, monkeypatch):
    record = _prepare_claim(repo)
    verified.pushed.add(record["new_sha"])
    monkeypatch.setattr(cli, "_FAULT_INJECTION", {"after-publish"})
    with pytest.raises(cli._InjectedFault):
        runner.invoke(app, ["claim", str(repo), "--remote", "origin", "--resume", "0001"], catch_exceptions=False)
    assert verified.refs == {"0001": record["new_sha"]}
    assert _store(repo).load("0001")["phase"] == "prepared"
    writes = [call for call in verified.calls if call[0] in {"create", "cas"}]
    monkeypatch.setattr(cli, "_FAULT_INJECTION", set())
    result = _claim(repo, "--resume", "0001")
    assert result.exit_code == 0, _text(result)
    assert [call for call in verified.calls if call[0] in {"create", "cas"}][len(writes):] == [
        ("create", "0001", record["new_sha"])
    ]
    assert _store(repo).load("0001") is None and _store(repo).tombstones("0001")


def test_branch_moved_between_commit_and_advance_is_refused_with_evidence_kept(repo, verified, monkeypatch):
    monkeypatch.setattr(cli, "_FAULT_INJECTION", {"after-committed"})
    with pytest.raises(cli._InjectedFault):
        runner.invoke(app, ["claim", str(repo), "--remote", "origin"], catch_exceptions=False)
    record = _store(repo).load("0001")
    _git(repo, "checkout", "-q", "--", ".agents/tasks/0001.json")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "owner moved the branch")
    monkeypatch.setattr(cli, "_FAULT_INJECTION", set())
    result = _claim(repo, "--resume", "0001")
    assert result.exit_code == 1
    assert "without the prepared commit" in _text(result) and "record and pin kept" in _text(result)
    assert _store(repo).load("0001") == record and _pin(repo) == record["new_sha"]


def test_pinned_commit_that_does_not_match_the_reservation_is_refused(repo, verified, monkeypatch):
    monkeypatch.setattr(cli, "_FAULT_INJECTION", {"after-pin"})
    with pytest.raises(cli._InjectedFault):
        runner.invoke(app, ["claim", str(repo), "--remote", "origin"], catch_exceptions=False)
    record = _store(repo).load("0001")
    assert record["phase"] == "reserved" and _pin(repo) is not None
    # Replace the pin with a commit that touches something else on the same base.
    (repo / "README.md").write_text("changed\n")
    blob = _git(repo, "hash-object", "-w", "README.md").stdout.strip()
    _git(repo, "update-index", "--add", "--cacheinfo", f"100644,{blob},README.md")
    tree = _git(repo, "write-tree").stdout.strip()
    _git(repo, "read-tree", record["base_head"])
    other = _git(repo, "commit-tree", tree, "-p", record["base_head"], "-m", "other").stdout.strip()
    _git(repo, "update-ref", "refs/agentic-task/prepared/0001", other)
    (repo / "README.md").write_text("fixture\n")
    monkeypatch.setattr(cli, "_FAULT_INJECTION", set())
    result = _claim(repo, "--resume", "0001")
    assert result.exit_code == 1 and "touches more than the task record" in _text(result)
    assert _store(repo).load("0001") == record and _pin(repo) == other


# --- the transport switch and the interim path --------------------------------------


def test_verified_mode_without_binding_fails_closed_and_interim_path_is_untouched(repo, monkeypatch):
    _add_pending(repo, "0001")
    monkeypatch.setenv("AGENTIC_VERIFIED_MODE", "1")
    for key in cli._CLAIM_AUTHORITY_ENVIRONMENT:
        monkeypatch.delenv(key, raising=False)
    result = _claim(repo)
    assert result.exit_code == 1 and "requires the claim-authority binding" in _text(result)
    assert _store(repo).load("0001") is None and _git(repo, "status", "--porcelain").stdout == ""
    # Outside verified mode the transport is absent and --resume is not a path.
    monkeypatch.delenv("AGENTIC_VERIFIED_MODE")
    assert cli._claim_transport(repo, "origin") is None
    assert cli._claim_transport(repo, None) is None
    result = _claim(repo, "--resume", "0001")
    assert result.exit_code == 2 and "applies only to the App-backed claim path" in _text(result)


def test_claim_transport_binds_the_child_token_to_the_canonical_github_remote(repo, monkeypatch):
    expires = (datetime.now(timezone.utc) + timedelta(minutes=50)).replace(microsecond=0)
    monkeypatch.setenv("AGENTIC_VERIFIED_MODE", "1")
    monkeypatch.setenv("AGENTIC_VERIFIED_HTTPS_ONLY", "1")
    values = {
        "AGENTIC_CLAIM_AUTHORITY_TOKEN": TOKEN,
        "AGENTIC_CLAIM_AUTHORITY_REPOSITORY_ID": "123",
        "AGENTIC_CLAIM_AUTHORITY_REPOSITORY_NODE_ID": "R_kgDOAbCdEf",
        "AGENTIC_CLAIM_AUTHORITY_EXPIRES_AT": expires.isoformat().replace("+00:00", "Z"),
        "AGENTIC_CLAIM_AUTHORITY_APP_ID": "17",
    }
    for key, value in values.items():
        monkeypatch.setenv(key, value)
    transport = cli._claim_transport(repo, "origin")
    assert type(transport).__name__ == "FixedTokenClaimTransport"
    assert transport._repo_prefix == "/repos/owner/repo" and transport._repository_id == 123
    monkeypatch.setenv("AGENTIC_CLAIM_AUTHORITY_EXPIRES_AT", "2020-01-01T00:00:00Z")
    with pytest.raises(typer.Exit) as exit_:
        cli._claim_transport(repo, "origin")
    assert exit_.value.exit_code == 1
    monkeypatch.setenv("AGENTIC_CLAIM_AUTHORITY_EXPIRES_AT", values["AGENTIC_CLAIM_AUTHORITY_EXPIRES_AT"])
    _git(repo, "remote", "set-url", "origin", "https://gitlab.com/owner/repo.git")
    with pytest.raises(typer.Exit) as exit_:
        cli._claim_transport(repo, "origin")
    assert exit_.value.exit_code == 1


def test_list_remote_shows_authority_and_doctor_reports_the_binding(repo, verified, monkeypatch):
    record = _prepare_claim(repo)
    verified.pushed.add(record["new_sha"])
    assert _claim(repo, "--resume", "0001").exit_code == 0
    result = runner.invoke(app, ["list", str(repo), "--remote", "origin"])
    assert result.exit_code == 0, _text(result)
    header, row = [line for line in result.output.splitlines() if line.strip()][:2]
    assert header.split()[-1] == "authority" and row.split()[-1] == record["new_sha"][:12]
    result = runner.invoke(app, ["list", str(repo)])
    assert "authority" not in result.output

    assert cli._claim_authority_binding_line() == (
        "claim-authority binding: present (token minted by the verified launcher)"
    )
    monkeypatch.delenv("AGENTIC_CLAIM_AUTHORITY_TOKEN")
    monkeypatch.setenv("AGENTIC_CLAIM_AUTHORITY_BINDING", "verified-offline")
    assert "verified offline" in cli._claim_authority_binding_line()
    monkeypatch.delenv("AGENTIC_CLAIM_AUTHORITY_BINDING")
    assert cli._claim_authority_binding_line() == "claim-authority binding: absent"
    result = runner.invoke(app, ["doctor", str(repo)])
    assert "claim-authority binding: absent" in result.output


# --- interruption inside the store and index operations -------------------------
#
# The boundaries above sit *between* operations. These three windows sit inside
# them, and each was found by the independent review of this PR (BLOCK at
# 82acd64, findings 1-3): a rewrite temporary that outlives its rename, a
# tombstone linked before the prepared record is removed, and a branch advanced
# before its index update. Each is driven by interrupting the exact primitive.


class _Interrupted(BaseException):
    """Stop inside a persistence step without running normal error cleanup."""


def test_resume_recovers_an_interrupted_rewrite_temporary(repo, verified, monkeypatch):
    monkeypatch.setattr(cli, "_FAULT_INJECTION", {"after-pin"})
    interrupted = _claim(repo)
    assert isinstance(interrupted.exception, cli._InjectedFault)
    monkeypatch.setattr(cli, "_FAULT_INJECTION", set())
    pinned = _pin(repo)
    assert pinned is not None

    real_rename = claim_state.os.rename
    monkeypatch.setattr(claim_state.os, "rename", _raise(_Interrupted))
    with pytest.raises(_Interrupted):
        _claim(repo, "--resume", "0001")
    monkeypatch.setattr(claim_state.os, "rename", real_rename)
    prepared_dir = repo / ".git/agentic-task/prepared"
    assert [name for name in os.listdir(prepared_dir) if name.endswith(".tmp")]
    assert _store(repo).load("0001")["phase"] == "reserved"

    verified.pushed.add(pinned)
    resumed = _claim(repo, "--resume", "0001")
    assert resumed.exit_code == 0, _text(resumed)
    assert verified.refs == {"0001": pinned}
    assert _store(repo).load("0001") is None and _pin(repo) is None
    assert _git(repo, "status", "--porcelain").stdout == ""
    assert not [name for name in os.listdir(prepared_dir) if name.endswith(".tmp")]


def test_resume_finishes_an_already_written_tombstone_without_a_second_write(repo, verified, monkeypatch):
    record = _prepare_claim(repo)
    verified.pushed.add(record["new_sha"])
    real_unlink = claim_state.os.unlink

    def interrupt_prepared_unlink(path, *args, **kwargs):
        if path == "0001.json":
            raise _Interrupted()
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(claim_state.os, "unlink", interrupt_prepared_unlink)
    with pytest.raises(_Interrupted):
        _claim(repo, "--resume", "0001")
    monkeypatch.setattr(claim_state.os, "unlink", real_unlink)
    assert verified.refs == {"0001": record["new_sha"]}
    (tombstone,) = _store(repo).tombstones("0001")
    assert _store(repo).load("0001") is not None
    writes = [call for call in verified.calls if call[0] in {"create", "cas"}]

    resumed = _claim(repo, "--resume", "0001")
    assert resumed.exit_code == 0, _text(resumed)
    assert _store(repo).load("0001") is None
    assert _store(repo).tombstones("0001") == [tombstone]  # byte-identical, same published_at
    assert verified.refs == {"0001": record["new_sha"]}
    assert [call for call in verified.calls if call[0] in {"create", "cas"}] == writes
    assert _pin(repo) is None and _git(repo, "status", "--porcelain").stdout == ""


def test_resume_repairs_an_interrupted_index_update(repo, verified, monkeypatch):
    real_plumbing = cli._git_plumbing

    def interrupt_index(path, *args, **kwargs):
        if args[0] == "update-index":
            raise _Interrupted()
        return real_plumbing(path, *args, **kwargs)

    monkeypatch.setattr(cli, "_git_plumbing", interrupt_index)
    with pytest.raises(_Interrupted):
        _claim(repo)
    monkeypatch.setattr(cli, "_git_plumbing", real_plumbing)
    record = _store(repo).load("0001")
    assert record is not None and record["phase"] == "committed"
    assert _head(repo) == record["new_sha"]
    assert _git(repo, "status", "--porcelain").stdout.strip().startswith("MM")

    verified.pushed.add(record["new_sha"])
    resumed = _claim(repo, "--resume", "0001")
    assert resumed.exit_code == 0, _text(resumed)
    assert _git(repo, "status", "--porcelain").stdout == ""
    assert (
        _git(repo, "show", ":.agents/tasks/0001.json").stdout
        == _git(repo, "show", "HEAD:.agents/tasks/0001.json").stdout
    )
    assert verified.refs == {"0001": record["new_sha"]}
    assert _store(repo).load("0001") is None


def test_recovery_refuses_when_the_owner_moved_the_branch_past_a_dirty_task_path(repo, verified, monkeypatch):
    real_plumbing = cli._git_plumbing

    def interrupt_index(path, *args, **kwargs):
        if args[0] == "update-index":
            raise _Interrupted()
        return real_plumbing(path, *args, **kwargs)

    monkeypatch.setattr(cli, "_git_plumbing", interrupt_index)
    with pytest.raises(_Interrupted):
        _claim(repo)
    monkeypatch.setattr(cli, "_git_plumbing", real_plumbing)
    record = _store(repo).load("0001")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "owner work on top")
    assert _head(repo) != record["new_sha"]

    resumed = _claim(repo, "--resume", "0001")
    assert resumed.exit_code == 1
    assert "is not consistent with it" in _text(resumed)
    assert _store(repo).load("0001") == record and _pin(repo) == record["new_sha"]
    assert verified.refs == {}


def test_recovery_never_replaces_an_owner_staged_task_edit(repo, verified, monkeypatch):
    """A partial-staging state is the owner's, not ours (round-2 review, #98).

    The index repair used to run `update-index` before looking at what was
    staged, so an owner who staged their own edit to the task record and left
    the prepared content in the worktree lost that staged work on resume.
    """
    real_plumbing = cli._git_plumbing

    def interrupt_index(path, *args, **kwargs):
        if args[0] == "update-index":
            raise _Interrupted()
        return real_plumbing(path, *args, **kwargs)

    monkeypatch.setattr(cli, "_git_plumbing", interrupt_index)
    with pytest.raises(_Interrupted):
        _claim(repo)
    monkeypatch.setattr(cli, "_git_plumbing", real_plumbing)
    record = _store(repo).load("0001")
    assert record is not None and record["phase"] == "committed"

    path = repo / ".agents/tasks/0001.json"
    prepared = path.read_text()
    owner = json.loads(prepared)
    owner["subject"] = "owner staged work to preserve"
    path.write_text(json.dumps(owner, indent=2) + "\n")
    _git(repo, "add", ".agents/tasks/0001.json")
    staged_before = _git(repo, "show", ":.agents/tasks/0001.json").stdout
    path.write_text(prepared)  # the worktree holds the prepared content again

    verified.pushed.add(record["new_sha"])
    resumed = _claim(repo, "--resume", "0001")
    assert resumed.exit_code == 1, _text(resumed)
    assert "is staged as" in _text(resumed) and "left as the owner staged it" in _text(resumed)
    assert _git(repo, "show", ":.agents/tasks/0001.json").stdout == staged_before
    assert json.loads(staged_before)["subject"] == "owner staged work to preserve"
    assert verified.refs == {}
    assert _store(repo).load("0001") == record and _pin(repo) == record["new_sha"]


def test_index_repair_is_idempotent_once_the_prepared_blob_is_staged(repo, verified, monkeypatch):
    real_plumbing = cli._git_plumbing

    def interrupt_index(path, *args, **kwargs):
        if args[0] == "update-index":
            raise _Interrupted()
        return real_plumbing(path, *args, **kwargs)

    monkeypatch.setattr(cli, "_git_plumbing", interrupt_index)
    with pytest.raises(_Interrupted):
        _claim(repo)
    monkeypatch.setattr(cli, "_git_plumbing", real_plumbing)
    record = _store(repo).load("0001")
    # Someone already staged exactly the prepared content: the index now
    # matches HEAD and the worktree, so there is nothing left to repair.
    _git(repo, "add", ".agents/tasks/0001.json")
    assert _git(repo, "show", ":.agents/tasks/0001.json").stdout == (
        repo / ".agents/tasks/0001.json"
    ).read_text()

    verified.pushed.add(record["new_sha"])
    resumed = _claim(repo, "--resume", "0001")
    assert resumed.exit_code == 0, _text(resumed)
    assert _git(repo, "status", "--porcelain").stdout == ""
    assert verified.refs == {"0001": record["new_sha"]}


def test_recovery_refuses_an_unresolved_index_without_touching_it(repo, verified, monkeypatch):
    """Three index stages are the owner's merge, not a state we may collapse.

    `ls-files --stage` emits one row per stage for an unmerged path, so reading
    only the first row mistook the merge base for what the owner staged; the
    repair then replaced all three rows with one (round-3 review, #98).
    """
    monkeypatch.setattr(cli, "_FAULT_INJECTION", {"after-advance"})
    with pytest.raises(cli._InjectedFault):
        runner.invoke(app, ["claim", str(repo), "--remote", "origin"], catch_exceptions=False)
    monkeypatch.setattr(cli, "_FAULT_INJECTION", set())
    record = _store(repo).load("0001")
    assert record is not None and record["phase"] == "committed"

    # The index state a conflicted merge of this path leaves behind: stage 1
    # the base, stage 2 the prepared content, stage 3 the owner's side. The
    # worktree keeps the prepared content, as it did at the interruption.
    path = ".agents/tasks/0001.json"
    prepared = (repo / path).read_text()
    owner = json.loads(prepared)
    owner["subject"] = "owner conflict side"
    owner_blob = _git(
        repo, "hash-object", "-w", "--stdin", check=True, stdin=json.dumps(owner, indent=2) + "\n"
    ).stdout.strip()
    base_blob = _git(repo, "rev-parse", f"{record['base_head']}:{path}").stdout.strip()
    prepared_blob = _git(repo, "rev-parse", f"{record['new_sha']}:{path}").stdout.strip()
    _git(repo, "update-index", "--force-remove", "--", path)
    _git(
        repo,
        "update-index",
        "--index-info",
        stdin="".join(
            f"100644 {blob} {stage}\t{path}\n"
            for stage, blob in ((1, base_blob), (2, prepared_blob), (3, owner_blob))
        ),
    )
    stages_before = _git(repo, "ls-files", "--stage", "--", ".agents/tasks/0001.json").stdout
    assert len(stages_before.strip().splitlines()) == 3
    assert _git(repo, "status", "--porcelain").stdout.strip().startswith("UU")

    verified.pushed.add(record["new_sha"])
    resumed = _claim(repo, "--resume", "0001")
    assert resumed.exit_code == 1, _text(resumed)
    assert "has an unresolved index" in _text(resumed)
    assert "left exactly as the owner has it" in _text(resumed)
    assert _git(repo, "ls-files", "--stage", "--", ".agents/tasks/0001.json").stdout == stages_before
    assert _git(repo, "status", "--porcelain").stdout.strip().startswith("UU")
    assert verified.refs == {}
    assert _store(repo).load("0001") == record and _pin(repo) == record["new_sha"]


def test_explicit_claim_prepares_and_publishes_only_selected_task(repo, verified):
    _add_pending(repo, "0039")
    result = _claim(repo, "--task-id", "0039")
    assert result.exit_code == 3, _text(result)
    assert _store(repo).load("0039")["phase"] == "prepared"
    assert _store(repo).load("0001") is None
    assert json.loads((repo / ".agents/tasks/0001.json").read_text())["status"] == "pending"
    new_sha = _head(repo)
    result = _claim(repo, "--resume", "0039")
    assert result.exit_code == 1 and "push the branch" in _text(result)
    assert verified.refs == {}
    verified.pushed.add(new_sha)
    result = _claim(repo, "--resume", "0039")
    assert result.exit_code == 0, _text(result)
    assert verified.refs == {"0039": new_sha}


def test_explicit_claim_missing_does_not_reserve_another_task(repo, verified):
    before = _head(repo)
    result = _claim(repo, "--task-id", "0039")
    assert result.exit_code == 1, _text(result)
    assert "task 0039 is not available to claim" in _text(result)
    assert _head(repo) == before
    assert _store(repo).load("0001") is None
    assert _store(repo).load("0039") is None
    assert verified.calls == [("list",)]


@pytest.mark.parametrize("resume", ["0001", "0039"])
def test_explicit_claim_rejects_resume_before_verified_preparation(repo, verified, resume):
    _add_pending(repo, "0039")
    before = _head(repo)
    files = {p: p.read_bytes() for p in (repo / ".agents/tasks").glob("*.json")}
    refs = _git(repo, "show-ref").stdout
    result = runner.invoke(
        app,
        ["claim", str(repo), "--remote", "origin", "--task-id", "0039", "--resume", resume],
        catch_exceptions=False,
    )
    assert result.exit_code == 2, _text(result)
    assert "--task-id cannot be combined with --resume" in _text(result)
    assert verified.calls == [] and verified.refs == {}
    assert _head(repo) == before and _git(repo, "show-ref").stdout == refs
    assert _git(repo, "status", "--porcelain").stdout == ""
    assert all(p.read_bytes() == data for p, data in files.items())
    assert not (_store(repo).common_dir / "agentic-task").exists()


@pytest.mark.parametrize("unavailable", ["authority", "completed"])
def test_explicit_claim_unavailable_has_no_fallback_or_reservation(repo, verified, unavailable):
    _add_pending(repo, "0039")
    if unavailable == "authority":
        verified.refs["0039"] = _head(repo)
    else:
        path = repo / ".agents/tasks/0039.json"
        task = json.loads(path.read_text())
        task["status"] = "completed"
        path.write_text(json.dumps(task))
        _git(repo, "add", ".")
        _git(repo, "commit", "-qm", "completed fixture")
    before = _head(repo)
    files = {p: p.read_bytes() for p in (repo / ".agents/tasks").glob("*.json")}
    refs = dict(verified.refs)
    result = _claim(repo, "--task-id", "0039")
    assert result.exit_code == 1, _text(result)
    assert "task 0039 is not available to claim" in _text(result)
    assert _head(repo) == before and verified.refs == refs
    assert all(p.read_bytes() == data for p, data in files.items())
    assert _store(repo).load("0001") is None and _store(repo).load("0039") is None
    assert verified.calls == [("list",)]


# --- abandon and re-claim (task 0085) ------------------------------------------

REASON = "superseded by 0002"


def _abandon(repo: Path, task_id: str, *extra: str, reason: str | None = REASON):
    arguments = ["abandon", str(repo), task_id, "--remote", "origin", *extra]
    if reason is not None:
        arguments += ["--reason", reason]
    return runner.invoke(app, arguments)


def _published_claim(repo: Path, verified: FakeTransport) -> str:
    claim = _prepare_claim(repo)
    verified.pushed.add(claim["new_sha"])
    assert _claim(repo, "--resume", "0001").exit_code == 0
    return claim["new_sha"]


def _published_abandon(repo: Path, verified: FakeTransport) -> str:
    result = _abandon(repo, "0001")
    assert result.exit_code == 3, _text(result)
    record = _store(repo).load("0001")
    verified.pushed.add(record["new_sha"])
    result = _abandon(repo, "0001", "--resume", reason=None)
    assert result.exit_code == 0, _text(result)
    return record["new_sha"]


def test_abandon_is_two_phase_and_swaps_the_claim_ref(repo, verified):
    claim_sha = _published_claim(repo, verified)
    result = _abandon(repo, "0001")
    assert result.exit_code == 3, _text(result)
    assert "abandon prepared on branch refs/heads/main" in _text(result)
    assert "agentic-task abandon <repo> 0001 --remote <name> --resume" in _text(result)
    record = _store(repo).load("0001")
    assert record["operation"] == "abandon" and record["expected_authority_sha"] == claim_sha
    assert record["abandon_reason"] == REASON
    assert _git(repo, "rev-parse", f"{record['new_sha']}^").stdout.strip() == claim_sha
    task = json.loads((repo / ".agents/tasks/0001.json").read_text())
    assert task["status"] == "abandoned" and task["abandon_reason"] == REASON
    assert task["abandoned_at"] == record["prepared_at"]

    result = _abandon(repo, "0001", "--resume", reason=None)
    assert result.exit_code == 1 and "not on the coordination remote" in _text(result)
    assert verified.refs == {"0001": claim_sha}
    verified.pushed.add(record["new_sha"])
    result = _abandon(repo, "0001", "--resume", reason=None)
    assert result.exit_code == 0, _text(result)
    assert verified.refs == {"0001": record["new_sha"]}
    assert verified.calls[-1] == ("cas", "0001", claim_sha, record["new_sha"])
    assert [t["operation"] for t in _store(repo).tombstones("0001")] == ["claim", "abandon"]
    assert _pin(repo) is None

    result = _abandon(repo, "0001", "--resume", reason=None)
    assert result.exit_code == 0 and "already published" in _text(result)
    result = _claim(repo, "--resume", "0001")
    assert result.exit_code == 0 and "since superseded by abandonment" in _text(result)


def test_abandon_resume_refuses_a_reason(repo, verified):
    _published_claim(repo, verified)
    result = _abandon(repo, "0001", "--resume")
    assert result.exit_code == 2 and "--resume publishes it unchanged" in _text(result)


@pytest.mark.parametrize(
    "boundary", ["after-reserve", "after-write", "after-commit-tree", "after-pin", "after-committed", "after-advance"]
)
def test_abandon_interrupted_at_each_prepare_boundary_is_recovered_by_resume(
    repo, verified, boundary, monkeypatch
):
    claim_sha = _published_claim(repo, verified)
    monkeypatch.setattr(cli, "_FAULT_INJECTION", {boundary})
    with pytest.raises(cli._InjectedFault):
        runner.invoke(
            app,
            ["abandon", str(repo), "0001", "--remote", "origin", "--reason", REASON],
            catch_exceptions=False,
        )
    assert _store(repo).load("0001")["operation"] == "abandon"
    monkeypatch.setattr(cli, "_FAULT_INJECTION", set())
    result = _abandon(repo, "0001", "--resume", reason=None)
    assert result.exit_code == 1 and "not on the coordination remote" in _text(result), _text(result)
    record = _store(repo).load("0001")
    assert record["phase"] == "prepared"
    assert _git(repo, "rev-parse", f"{record['new_sha']}^").stdout.strip() == claim_sha
    task = json.loads(_git(repo, "show", f"{record['new_sha']}:.agents/tasks/0001.json").stdout)
    assert task["status"] == "abandoned" and task["abandon_reason"] == REASON
    assert _git(repo, "status", "--porcelain").stdout == ""
    verified.pushed.add(record["new_sha"])
    result = _abandon(repo, "0001", "--resume", reason=None)
    assert result.exit_code == 0, _text(result)
    assert verified.refs == {"0001": record["new_sha"]}


@pytest.mark.parametrize("how", ["contended", "moved-before-resume"])
def test_abandon_publication_refuses_a_moved_ref_and_keeps_everything(repo, verified, how):
    _published_claim(repo, verified)
    assert _abandon(repo, "0001").exit_code == 3
    record = _store(repo).load("0001")
    verified.pushed.add(record["new_sha"])
    if how == "contended":
        verified.winner = "c" * 40
    else:
        # The ref moved between prepare and resume: the swap must be from the
        # recorded claim, never from whatever the ref holds now.
        verified.refs["0001"] = "c" * 40
    result = _abandon(repo, "0001", "--resume", reason=None)
    assert result.exit_code == 1 and f"held by {'c' * 40}" in _text(result)
    assert _store(repo).load("0001")["phase"] == "prepared" and _pin(repo) == record["new_sha"]
    assert [t["operation"] for t in _store(repo).tombstones("0001")] == ["claim"]


@pytest.mark.parametrize(
    ("case", "message"),
    [("other-agent", "owned by another"), ("pending", "has no authoritative claim")],
)
def test_abandon_prepare_refuses_without_changing_anything(repo, verified, monkeypatch, case, message):
    if case == "other-agent":
        _published_claim(repo, verified)
        monkeypatch.setenv("AGENT_ID", "someone-else")
    head = _head(repo)
    refs = dict(verified.refs)
    result = _abandon(repo, "0001")
    assert result.exit_code == 1 and message in _text(result)
    assert _head(repo) == head and verified.refs == refs
    assert _store(repo).load("0001") is None and _pin(repo) is None
    assert _git(repo, "status", "--porcelain").stdout == ""


def test_reclaim_after_abandon_swaps_from_the_abandonment_and_keeps_history(
    repo, verified, monkeypatch
):
    claim_sha = _published_claim(repo, verified)
    first = json.loads(_git(repo, "show", f"{claim_sha}:.agents/tasks/0001.json").stdout)
    abandon_sha = _published_abandon(repo, verified)
    abandoned = json.loads((repo / ".agents/tasks/0001.json").read_text())

    # Default selection never picks an abandoned task.
    result = _claim(repo)
    assert result.exit_code == 1 and "no pending tasks" in _text(result)

    monkeypatch.setenv("AGENT_ID", "te-claude-2")
    result = _claim(repo, "--task-id", "0001")
    assert result.exit_code == 3, _text(result)
    record = _store(repo).load("0001")
    assert record["operation"] == "claim" and record["expected_authority_sha"] == abandon_sha
    verified.pushed.add(record["new_sha"])
    result = _claim(repo, "--resume", "0001")
    assert result.exit_code == 0, _text(result)
    assert verified.calls[-1] == ("cas", "0001", abandon_sha, record["new_sha"])
    assert verified.refs == {"0001": record["new_sha"]}
    task = json.loads((repo / ".agents/tasks/0001.json").read_text())
    assert task["status"] == "claimed" and task["claimed_by"] == "te-claude-2"
    assert "abandoned_at" not in task and "abandon_reason" not in task
    assert task["claim_history"] == [
        {
            "claimed_by": first["claimed_by"],
            "runtime": first["runtime"],
            "claimed_at": first["claimed_at"],
            "abandoned_at": abandoned["abandoned_at"],
            "abandon_reason": REASON,
        }
    ]


# --- Task 0101: a repository bound by init -------------------------------------


def test_app_backed_claim_works_on_a_repository_bound_by_init(repo, verified):
    # Init under the usual umask creates <common-dir>/agentic-task as 0755 for
    # its receipts. The App-backed claim used to refuse that parent as an
    # unsafe prepared-state directory on every init-bound repository.
    from agentic_task.installer import apply_plan, plan_init

    previous = os.umask(0o022)
    try:
        apply_plan(plan_init(repo))
    finally:
        os.umask(previous)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "bind")
    shared = cli._common_dir(repo) / "agentic-task"
    assert stat.S_IMODE(shared.stat().st_mode) == 0o755
    assert (shared / "receipts").is_dir()

    record = _prepare_claim(repo)
    assert stat.S_IMODE((shared / "prepared").stat().st_mode) == 0o700
    verified.pushed.add(record["new_sha"])
    result = _claim(repo, "--resume", "0001")
    assert result.exit_code == 0, _text(result)
    assert verified.refs == {"0001": record["new_sha"]}
    assert stat.S_IMODE(shared.stat().st_mode) == 0o755


def test_resume_reports_an_unsafe_state_directory_instead_of_nothing_prepared(repo, verified):
    record = _prepare_claim(repo)
    shared = cli._common_dir(repo) / "agentic-task"
    shared.chmod(0o777)
    try:
        result = _claim(repo, "--resume", "0001")
    finally:
        shared.chmod(0o700)
    assert result.exit_code != 0
    assert "unsafe prepared-state directory" in _text(result)
    assert "no prepared operation" not in _text(result)
    assert verified.refs == {} and _store(repo).load("0001")["new_sha"] == record["new_sha"]


# --- Task 0103: a shared parent the owner cannot use --------------------------
# Before 0103 such a parent passed the check and the first mkdir or open
# escaped as a raw PermissionError traceback, after --resume had already
# moved the authority ref.

UNUSABLE = "not readable, writable and searchable by its owner"


def _clean_exit(result) -> bool:
    return result.exit_code == 1 and isinstance(result.exception, (SystemExit, type(None)))


@pytest.mark.parametrize("operation", ["claim", "complete", "abandon"])
def test_every_prepare_refuses_an_unusable_shared_parent_without_a_traceback(repo, verified, operation):
    if operation != "claim":
        _published_claim(repo, verified)
    shared = cli._common_dir(repo) / "agentic-task"
    shared.mkdir(mode=0o700, exist_ok=True)
    if (shared / "prepared").exists():
        (shared / "prepared").rmdir()  # the published claim left it empty
    head, refs = _head(repo), dict(verified.refs)
    task = (repo / ".agents/tasks/0001.json").read_bytes()
    prepare = {
        "claim": lambda: _claim(repo),
        "complete": lambda: _complete(repo, "0001"),
        "abandon": lambda: _abandon(repo, "0001"),
    }[operation]
    shared.chmod(0o555)
    try:
        result = prepare()
    finally:
        shared.chmod(0o700)
    assert _clean_exit(result), (result.exception, _text(result))
    assert UNUSABLE in _text(result)
    assert _head(repo) == head and verified.refs == refs
    assert (repo / ".agents/tasks/0001.json").read_bytes() == task
    assert _git(repo, "status", "--porcelain").stdout == ""
    assert not (shared / "prepared").exists() and _pin(repo) is None


def test_resume_refuses_an_unusable_shared_parent_before_any_publication(repo, verified):
    record = _prepare_claim(repo)
    verified.pushed.add(record["new_sha"])
    shared = cli._common_dir(repo) / "agentic-task"
    assert (shared / "prepared").is_dir() and not (shared / "published").exists()
    shared.chmod(0o555)
    try:
        result = _claim(repo, "--resume", "0001")
    finally:
        shared.chmod(0o700)
    assert _clean_exit(result), (result.exception, _text(result))
    assert UNUSABLE in _text(result)
    assert verified.refs == {}
    assert not [call for call in verified.calls if call[0] in {"create", "cas"}]
    assert _store(repo).load("0001")["new_sha"] == record["new_sha"]
