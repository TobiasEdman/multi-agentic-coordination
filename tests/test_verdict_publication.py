"""Reviewer VERDICT preparation must produce exactly what the merge gate reads."""

from __future__ import annotations

import hashlib
import json

import pytest
from typer.testing import CliRunner

from agentic_task import comms_protocol as cp
from agentic_task import verdict_publication as vp
from agentic_task.cli import app

REPO = "acme/widget"
HEAD = "a" * 40
BASE = "b" * 40
STALE_BASE = "c" * 40
CREATED = "2026-10-11T20:00:00Z"
COMMENT_URL = f"https://github.com/{REPO}/pull/7#issuecomment-99"


def _commit(email: str, message: str = "change") -> dict:
    return {"commit": {"author": {"email": email}, "message": message}}


CLAUDE_COMMIT = _commit(
    "noreply@anthropic.com", "feat: x\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n"
)
CODEX_COMMIT = _commit("noreply@openai.com")
HUMAN_COMMIT = _commit("someone@example.org")


class FakeGitHub:
    def __init__(self, commits=None, *, head=HEAD, fork=False, state="open", base_ref="main"):
        self.commits = [CLAUDE_COMMIT] if commits is None else commits
        self.head, self.fork, self.state = head, fork, state
        self.count, self.live_base, self.base_ref = len(self.commits), BASE, base_ref
        self.comment: dict | None = None

    def json(self, args):
        assert args[0] == "api", args
        path = args[-1]
        if path == f"repos/{REPO}/pulls/7":
            return {
                "state": self.state, "node_id": "PR_kwDOAAAA", "commits": self.count,
                "head": {"sha": self.head, "ref": "agent/te/claude/x",
                         "repo": {"full_name": "fork/widget" if self.fork else REPO}},
                # The recorded base OID is historical; the live ref wins.
                "base": {"ref": self.base_ref, "sha": STALE_BASE,
                         "repo": {"full_name": REPO, "id": 4242, "node_id": "R_kgDOAAAA"}},
            }
        if path == f"repos/{REPO}/git/ref/heads/main":
            return {"ref": "refs/heads/main", "object": {"type": "commit", "sha": self.live_base}}
        if path == f"apps/{vp.COORDINATOR_APP_SLUG}":
            return {"id": 1001, "node_id": "A_kwHOAAAA", "slug": vp.COORDINATOR_APP_SLUG}
        if path == f"users/{vp.COORDINATOR_APP_SLUG}[bot]":
            return {"id": 2002, "node_id": "BOT_kgDOAAAA"}
        if path == f"repos/{REPO}/issues/comments/99":
            return self.comment
        raise AssertionError(f"unexpected read {path}")

    def json_all(self, path):
        assert path == f"repos/{REPO}/pulls/7/commits", path
        return self.commits

    def publish(self, body: str, login: str = "multi-agentic-coordinator[bot]") -> None:
        """What a confirmed agentic-coordinator-comment publication leaves on GitHub."""
        self.comment = {
            "html_url": COMMENT_URL,
            "issue_url": f"https://api.github.com/repos/{REPO}/issues/7",
            "user": {"login": login, "type": "Bot"},
            "created_at": CREATED, "updated_at": CREATED, "body": body,
        }


@pytest.fixture
def github(monkeypatch):
    fake = FakeGitHub()
    monkeypatch.setattr(cp, "_gh_json", fake.json)
    monkeypatch.setattr(cp, "_gh_json_all", fake.json_all)
    return fake


def _prepare(**overrides):
    arguments = dict(decision="PASS", reviewer="codex", reviewed_head=HEAD, installation_id=55)
    arguments.update(overrides)
    return vp.prepare(REPO, 7, **arguments)


def test_codex_pass_on_claude_pr_is_accepted_by_the_gate_verifier(github):
    intent, body = _prepare()
    assert body.splitlines()[0] == (
        f"VERDICT PASS {REPO}#7 head={HEAD} baseRefName=main base={BASE} "
        "reviewer=codex author=claude"
    )
    github.publish(body)
    result = vp.check(COMMENT_URL)
    assert result["carrier"] == "verified" and result["head_current"] is True
    assert result["carrier_only"] is True and result["base_current"] is True
    assert (result["reviewer_runtime"], result["author_runtime"]) == ("codex", "claude")
    assert intent["body_sha256"] == hashlib.sha256(body.encode()).hexdigest()
    assert intent["base_sha"] == BASE and intent["head_sha"] == HEAD
    assert intent["app_slug"] == vp.COORDINATOR_APP_SLUG and intent["installation_id"] == 55


def test_carrier_by_a_reviewer_app_is_refused_by_the_gate(github):
    _intent, body = _prepare()
    github.publish(body, login="multi-agentic-reviewer-codex[bot]")
    with pytest.raises(cp.ProtocolError, match="not a trusted verdict carrier"):
        vp.check(COMMENT_URL)


def test_same_vendor_review_is_refused(github):
    with pytest.raises(vp.VerdictError, match="cross-vendor"):
        _prepare(reviewer="claude")


def test_reviewer_with_any_commit_on_the_pr_is_refused(github):
    github.commits = [CLAUDE_COMMIT, CODEX_COMMIT]
    with pytest.raises(vp.VerdictError, match="cross-vendor"):
        _prepare(author="claude")


def test_moved_head_is_refused(github):
    github.head = "d" * 40
    with pytest.raises(vp.VerdictError, match="differs from the reviewed head"):
        _prepare()


@pytest.mark.parametrize("attribute,value,message", [
    ("fork", True, "fork"), ("state", "closed", "not open"),
])
def test_unsupported_pull_requests_are_refused(github, attribute, value, message):
    setattr(github, attribute, value)
    with pytest.raises(vp.VerdictError, match=message):
        _prepare()


def test_carrier_with_prose_binds_nothing(github):
    """Why prepare emits the bare line: the PR #13 draft had prose after it."""
    _intent, body = _prepare()
    assert body.count("\n") == 1
    github.publish(body + "\nIndependent review: tests cover the change.\n")
    verdict = cp._verdict_fields(cp._verdict_lines(body)[0])
    verdict.update(durable_ref=COMMENT_URL, durable_ts=CREATED)
    with pytest.raises(cp.ProtocolError, match="exactly one canonical VERDICT line"):
        cp.verify_durable_verdict(verdict)
    with pytest.raises(vp.VerdictError, match="not 1"):
        vp.check(COMMENT_URL)


def test_human_commits_do_not_count_as_agent_authors(github):
    github.commits = [HUMAN_COMMIT, CLAUDE_COMMIT]
    _intent, body = _prepare()
    assert body.splitlines()[0].endswith("reviewer=codex author=claude")


@pytest.mark.parametrize("author", [None, "claude"])
def test_no_agent_evidence_is_refused_even_with_an_explicit_author(github, author):
    """An author who omits attribution cannot be checked; never trust --author."""
    github.commits = [HUMAN_COMMIT]
    with pytest.raises(vp.VerdictError, match="independence cannot be checked"):
        _prepare(author=author)


def test_commit_list_beyond_the_api_limit_is_refused(github):
    github.count = 251
    with pytest.raises(vp.VerdictError, match="250"):
        _prepare()


def test_moved_base_is_reported_by_check(github):
    _intent, body = _prepare()
    github.publish(body)
    github.live_base = "e" * 40
    result = vp.check(COMMENT_URL)
    assert result["base_current"] is False and result["head_current"] is True


@pytest.mark.parametrize("email", ["a@evilanthropic.com", "x@evil.com@anthropic.com"])
def test_lookalike_domains_are_not_vendors(email):
    assert vp.commit_runtimes([_commit(email)]) == set()


def test_trailer_domain_identifies_the_vendor():
    commit = _commit("human@example.org", "x\n\nCo-Authored-By: Codex GPT-6 <noreply@openai.com>")
    assert vp.commit_runtimes([commit]) == {"codex"}


def test_cli_prepare_writes_digest_bound_inputs(github, tmp_path):
    out = tmp_path / "verdict"
    result = CliRunner().invoke(app, [
        "verdict", "prepare", REPO, "7", "--decision", "PASS", "--reviewer", "codex",
        "--head", HEAD, "--installation-id", "55", "--out-dir", str(out),
    ])
    assert result.exit_code == 0, result.output
    receipt = json.loads(result.output)
    intent_bytes = (out / "intent.json").read_bytes()
    assert receipt["intent_sha256"] == hashlib.sha256(intent_bytes).hexdigest()
    intent = json.loads(intent_bytes)
    assert intent["body_sha256"] == hashlib.sha256((out / "body.md").read_bytes()).hexdigest()
    assert "agentic-coordinator-comment publish" in receipt["publish"]


def test_cli_prepare_refusal_writes_nothing(github, tmp_path):
    out = tmp_path / "verdict"
    result = CliRunner().invoke(app, [
        "verdict", "prepare", REPO, "7", "--decision", "PASS", "--reviewer", "claude",
        "--head", HEAD, "--installation-id", "55", "--out-dir", str(out),
    ])
    assert result.exit_code == 1 and json.loads(result.output)["prepared"] is False
    assert not out.exists()


def test_retargeted_pr_is_not_reported_base_current(github):
    """Codex PR198 finding 1: same head, same old-branch tip, different base."""
    _intent, body = _prepare()
    github.publish(body)
    github.base_ref = "release"
    result = vp.check(COMMENT_URL)
    assert result["head_current"] is True and result["base_current"] is False


@pytest.mark.parametrize("name", ["relative-verdict", "verdict output"])
def test_cli_prepare_emits_absolute_paths_and_a_quoted_command(github, tmp_path, monkeypatch, name):
    """Codex PR198 finding 2: relative and space-containing output directories."""
    import shlex

    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(app, [
        "verdict", "prepare", REPO, "7", "--decision", "PASS", "--reviewer", "codex",
        "--head", HEAD, "--installation-id", "55", "--out-dir", name,
    ])
    assert result.exit_code == 0, result.output
    receipt = json.loads(result.output)
    for key in ("intent_file", "body_file"):
        assert receipt[key].startswith("/") and receipt[key] == str(tmp_path / name / receipt[key].rsplit("/", 1)[1])
    argv = shlex.split(receipt["publish"])
    assert argv[argv.index("--intent-file") + 1] == receipt["intent_file"]
    assert argv[argv.index("--body-file") + 1] == receipt["body_file"]
