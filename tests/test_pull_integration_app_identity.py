"""The Coordinator App identity ``integrate`` reads from a comment the App wrote.

The fake answers both read shapes the way GitHub does: ``--paginate
--slurp`` returns every page, a plain read returns the first hundred only.
Mutants these tests kill are named in the test docstrings.
"""

from __future__ import annotations

import subprocess

import pytest

from agentic_task import comms_protocol as cp
from agentic_task import pull_integration as command
from agentic_task.verdict_publication import github_id_remedy

SLUG, PULL, APP_ID = "owner/repo", 41, 17
APP = {"id": APP_ID, "node_id": "APP_017", "slug": "multi-agentic-coordinator"}
HUMAN = {"body": "looks fine", "performed_via_github_app": None}


def _comment(app: object) -> dict:
    return {"body": "intake", "performed_via_github_app": app}


@pytest.fixture
def listing(monkeypatch):
    state = {"comments": [], "error": None}

    def pages():
        if state["error"] is not None:
            raise state["error"]
        comments = state["comments"]
        return [comments[i:i + 100] for i in range(0, len(comments), 100)] or [[]]

    def gh_json(args):
        assert args[-1].startswith(f"repos/{SLUG}/issues/{PULL}/comments"), args
        return pages() if "--paginate" in args else pages()[0]

    def gh_read(args, *, timeout=30):
        # The pre-fix read: one page, projected to the App entries by --jq.
        assert args[1].startswith(f"repos/{SLUG}/issues/{PULL}/comments"), args
        return [c["performed_via_github_app"] for c in pages()[0]
                if isinstance(c, dict) and c.get("performed_via_github_app") is not None]

    monkeypatch.setattr(cp, "_gh_json", gh_json)
    monkeypatch.setattr(command, "_gh_read", gh_read)
    return state


def test_the_app_comment_after_the_first_hundred_is_found(listing):
    """Mutants: reading only the first page (``?per_page=100``) refuses this PR;
    dropping the non-object guard crashes on the junk item."""
    listing["comments"] = ["junk"] + [HUMAN] * 148 + [_comment({**APP, "owner": {"login": "o"}})]
    assert command._app_from_comments(SLUG, PULL, APP_ID) == APP


def test_a_disagreeing_app_comment_on_a_later_page_is_refused(listing):
    """Mutant: reading only the first page misses the disagreement."""
    listing["comments"] = [_comment(APP)] + [HUMAN] * 120 + [
        _comment({**APP, "node_id": "DIFFERENT"})
    ]
    with pytest.raises(command.IntegrationRefused, match="disagree about the App node id"):
        command._app_from_comments(SLUG, PULL, APP_ID)


@pytest.mark.parametrize("app", [
    pytest.param({**APP, "id": 99}, id="another-id"),
    pytest.param({**APP, "id": "17"}, id="string-id"),
    pytest.param({**APP, "slug": "multi-agentic-reviewer-codex"}, id="another-slug"),
    pytest.param({**APP, "node_id": ""}, id="empty-node-id"),
    pytest.param({**APP, "node_id": None}, id="null-node-id"),
    pytest.param({**APP, "node_id": " \t"}, id="whitespace-node-id"),
    pytest.param({**APP, "slug": "  "}, id="whitespace-slug"),
    pytest.param("multi-agentic-coordinator", id="not-an-object"),
    pytest.param({}, id="empty-object"),
])
def test_a_comment_by_another_app_is_refused(listing, app):
    """Mutants: an unstripped node id check takes a whitespace-only one; ``if app`` instead
    of ``is not None`` drops the ``{}`` entry and gives the "no App-authored" message."""
    listing["comments"] = [HUMAN, _comment(app)]
    with pytest.raises(command.IntegrationRefused,
                       match="no comment authored by the configured Coordinator App"):
        command._app_from_comments(SLUG, PULL, APP_ID)


def test_a_boolean_id_is_never_app_1(listing):
    """Mutant: ``entry.get("id") == app_id`` takes True for App 1."""
    listing["comments"] = [_comment({**APP, "id": True})]
    with pytest.raises(command.IntegrationRefused, match="configured Coordinator App"):
        command._app_from_comments(SLUG, PULL, 1)


def test_no_app_comment_at_all_names_the_pull_request(listing):
    listing["comments"] = [HUMAN] * 3
    with pytest.raises(command.IntegrationRefused,
                       match="no App-authored comment on owner/repo#41"):
        command._app_from_comments(SLUG, PULL, APP_ID)


@pytest.mark.parametrize("error,cause", [
    pytest.param(cp.ProtocolError("primary-source command failed (gh api --paginate…): HTTP 502\n"),
                 "ProtocolError: primary-source command failed (gh api --paginate…): HTTP 502",
                 id="failed-read"),
    pytest.param(ValueError("Expecting value: line 1 column 1 (char 0)"), "ValueError",
                 id="unreadable-json"),
    pytest.param(subprocess.TimeoutExpired(["gh"], 60), "TimeoutExpired", id="gh-timeout"),
    pytest.param(FileNotFoundError(2, "No such file or directory", "gh"), "FileNotFoundError",
                 id="no-gh"),
])
def test_an_unreadable_listing_is_a_refusal(listing, error, cause):
    """Mutants: letting the read error through reports it as a gate error, or not as a
    refusal; catching only ValueError lets cp._run's 60 s bound and a missing gh escape;
    a refusal that names the query without its cause, or the cause without the query, or
    that drops the gh error a ProtocolError carries."""
    listing["error"] = error
    with pytest.raises(command.IntegrationRefused) as raised:
        command._app_from_comments(SLUG, PULL, APP_ID)
    assert str(raised.value) == (
        "read-only GitHub query failed: api --paginate --slurp "
        f"repos/{SLUG}/issues/{PULL}/comments?per_page=100 ({cause})"
    )


@pytest.mark.parametrize("error", [
    pytest.param(subprocess.TimeoutExpired(["gh"], 30), id="gh-timeout"),
    pytest.param(FileNotFoundError(2, "No such file or directory", "gh"), id="no-gh"),
    pytest.param(UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte"),
                 id="output-not-text"),
])
def test_a_failed_gh_run_is_a_refusal_for_every_identity_read(monkeypatch, error):
    """Mutant: _gh_read lets the error escape. Before, integrate reported a hung or missing
    gh as "integration did not confirm"; update-branch already refused a missing gh as
    "target binding failed" but crashed with a traceback on the timeout, and text=True
    output that does not decode raised UnicodeDecodeError from both."""

    def run(*_args, **_kwargs):
        raise error

    monkeypatch.setattr(command.subprocess, "run", run)
    with pytest.raises(command.IntegrationRefused) as raised:
        command._gh_read(["api", "repos/owner/repo"])
    assert str(raised.value) == (
        f"read-only GitHub query failed: api repos/owner/repo ({type(error).__name__})"
    )


@pytest.mark.parametrize("returncode,stdout,cause", [
    pytest.param(1, "", "exit 1", id="gh-exit"),
    pytest.param(0, "not json", "JSONDecodeError", id="unreadable-json"),
])
def test_a_failed_gh_read_names_the_query_and_the_cause(monkeypatch, returncode, stdout, cause):
    """Mutant: the old forms named the query without the cause, or neither."""

    def run(argv, **_kwargs):
        return subprocess.CompletedProcess(argv, returncode, stdout=stdout, stderr="")

    monkeypatch.setattr(command.subprocess, "run", run)
    with pytest.raises(command.IntegrationRefused) as raised:
        command._gh_read(["api", "repos/owner/repo"])
    assert str(raised.value) == f"read-only GitHub query failed: api repos/owner/repo ({cause})"


@pytest.fixture
def app_env(tmp_path, monkeypatch):
    """Integrate's App configuration from the environment, with a dummy key file."""
    key = tmp_path / "dummy-key.pem"
    key.write_bytes(b"not a key\n")
    monkeypatch.setenv("AGENTIC_GITHUB_APP_ID", "17")
    monkeypatch.setenv("AGENTIC_GITHUB_INSTALLATION_ID", "23")
    monkeypatch.setenv("AGENTIC_GITHUB_APP_PRIVATE_KEY_FILE", str(key))
    return tmp_path / "home"  # no app-ids.env there


def test_integrate_reads_well_formed_app_ids(app_env):
    assert command._app_identity(app_env) == (17, 23, b"not a key\n")


@pytest.mark.parametrize("name", ["AGENTIC_GITHUB_APP_ID", "AGENTIC_GITHUB_INSTALLATION_ID"])
@pytest.mark.parametrize("value", [" 17", "1_001", "١٧", "0", "1" * 11])
def test_integrate_refuses_an_id_the_publisher_would_not_take(app_env, monkeypatch, name, value):
    """Mutant: int() takes " 17", "1_001" and non-ASCII digits as ids."""
    monkeypatch.setenv(name, value)
    with pytest.raises(command.IntegrationRefused) as raised:
        command._app_identity(app_env)
    assert str(raised.value) == github_id_remedy(name)
