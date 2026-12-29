"""The Coordinator App identity ``integrate`` reads from a comment the App wrote.

The fake answers both read shapes the way GitHub does: ``--paginate
--slurp`` returns every page, a plain read returns the first hundred only.
Mutants these tests kill are named in the test docstrings.
"""

from __future__ import annotations

import subprocess
import sys
import unicodedata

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


BLANKED_CATEGORIES = {"Cc", "Cf", "Zl", "Zp"}
# Every character of those categories, taken from the Unicode database rather than a list.
BLANKED = "".join(
    char for char in map(chr, range(sys.maxunicode + 1))
    if unicodedata.category(char) in BLANKED_CATEGORIES
)
# gh puts a flag or field error first, then its usage text ...
USAGE_FLAGS = [f"  --opt-{i:02d} string  option {i:02d}" for i in range(60)]
FLAG_ERROR_THEN_USAGE = (
    "unknown flag: --bogus-flag\n\nUsage:  gh api <endpoint> [flags]\n\nFlags:\n"
    + "\n".join(USAGE_FLAGS) + "\n"
)
# ... and an API error last, after its GH_DEBUG lines.
API_ERROR = "HTTP 404: Not Found (https://api.github.com/repos/o/r)"
DEBUG_THEN_API_ERROR = "\n".join([f"* debug {i:02d}" for i in range(40)] + [API_ERROR]) + "\n"


def _blanked_in(text: str) -> list[str]:
    return [f"U+{ord(char):04X}" for char in text
            if unicodedata.category(char) in BLANKED_CATEGORIES]


@pytest.mark.parametrize("stderr,cause", [
    pytest.param("gh: Not Found (HTTP 404)\n", "exit 1: gh: Not Found (HTTP 404)", id="one-line"),
    pytest.param("HTTP 502\n\tBad   Gateway\r\nretry later\n",
                 "exit 1: HTTP 502 Bad Gateway retry later", id="multi-line-collapsed"),
    pytest.param("h" * 100 + "t" * 100, "exit 1: " + "h" * 100 + "t" * 100, id="at-the-bound"),
    pytest.param("h" * 100 + "t" * 101, "exit 1: " + "h" * 100 + "t" * 99 + "…",
                 id="one-over-the-bound-keeps-the-start"),
    pytest.param("H" * 120 + "T" * 130, "exit 1: " + "H" * 120 + "T" * 79 + "…",
                 id="single-long-line-keeps-the-start"),
    pytest.param("warning: " + "W" * 141 + "w" * 150 + "\ngh: Not Found (HTTP 404)\n",
                 "exit 1: warning: " + "W" * 90 + "… gh: Not Found (HTTP 404)",
                 id="long-first-line-leaves-room-for-the-error"),
    pytest.param("W" * 150 + "\n" + "r" * 99, "exit 1: " + "W" * 99 + "… " + "r" * 99,
                 id="cut-first-line-then-every-later-line-at-the-bound"),
    pytest.param("W" * 150 + "\n" + "r" * 50 + "s" * 50,
                 "exit 1: " + "W" * 99 + "… … " + "r" * 47 + "s" * 50,
                 id="cut-first-line-then-one-over-the-bound"),
    pytest.param("W" * 150 + "\n" + "a" * 40 + "\n" + "b" * 58,
                 "exit 1: " + "W" * 99 + "… " + "a" * 40 + " " + "b" * 58,
                 id="cut-first-line-then-several-later-lines-at-the-bound"),
    pytest.param("W" * 160 + "\nUsage: gh api <endpoint>\ngh: Not Found (HTTP 404)\n",
                 "exit 1: " + "W" * 99 + "… Usage: gh api <endpoint> gh: Not Found (HTTP 404)",
                 id="cut-first-line-then-several-later-lines"),
    pytest.param("HEAD\n" + "x" * 100 + " " + "y" * 192, "exit 1: HEAD … " + "y" * 192,
                 id="cut-starting-on-a-space-has-no-double-space"),
    pytest.param("\n".join(["HEAD", "a" * 50, "b" * 100, "c" * 92]),
                 "exit 1: HEAD … " + "b" * 100 + " " + "c" * 92, id="tail-exactly-the-room"),
    pytest.param("F" * 100 + "\n" + "m" * 300 + "\nTAIL\n", "exit 1: " + "F" * 100 + " … TAIL",
                 id="first-line-at-the-cap-kept-whole"),
    pytest.param(FLAG_ERROR_THEN_USAGE,
                 "exit 1: unknown flag: --bogus-flag … "
                 + " ".join(f"--opt-{i:02d} string option {i:02d}" for i in range(54, 60)),
                 id="flag-error-before-usage-kept"),
    pytest.param(DEBUG_THEN_API_ERROR,
                 "exit 1: * debug 00 … "
                 + " ".join([f"* debug {i:02d}" for i in range(28, 40)] + [API_ERROR]),
                 id="api-error-after-debug-kept"),
    pytest.param("\n".join(["HEAD", "a" * 150, "b" * 50, "c" * 50, "TAIL"]),
                 "exit 1: HEAD … " + "b" * 50 + " " + "c" * 50 + " TAIL",
                 id="whole-lines-from-the-end"),
    pytest.param("HEAD\n" + "x" * 150 + "y" * 150, "exit 1: HEAD … " + "x" * 43 + "y" * 150,
                 id="long-last-line-keeps-its-end"),
    pytest.param("\x1b[31mHTTP 404\x1b[0m\x07 Not\x7fFound\x9b\x00\n",
                 "exit 1: [31mHTTP 404 [0m Not Found", id="controls-blanked"),
    pytest.param(f"Not{BLANKED}Found\n", "exit 1: Not Found",
                 id="every-control-format-and-separator-blanked"),
    pytest.param("pre\u2010fix 10\u2070", "exit 1: pre\u2010fix 10\u2070", id="neighbours-kept"),
    pytest.param(" \n\t ", "exit 1", id="whitespace-only"),
    pytest.param(BLANKED, "exit 1", id="blanked-only"),
    pytest.param(None, "exit 1", id="no-stderr"),
])
def test_a_failed_gh_read_carries_gh_stderr_without_stdout(monkeypatch, stderr, cause):
    """Mutants: dropping gh's stderr loses the diagnostic (Codex MINOR, PR #8); echoing it
    raw puts newlines in the refusal; a tail-only cut drops a flag error gh prints first,
    a head-only cut an API error it prints last; an uncapped first line crowds out that
    error; swapping a slice keeps the wrong end of a cut line; no bound lets gh flood it;
    a control or format character reaching the terminal; echoing stdout leaks it."""

    def run(argv, **_kwargs):
        return subprocess.CompletedProcess(argv, 1, stdout="STDOUT-NEVER-SHOWN", stderr=stderr)

    monkeypatch.setattr(command.subprocess, "run", run)
    with pytest.raises(command.IntegrationRefused) as raised:
        command._gh_read(["api", "repos/owner/repo"])
    message = str(raised.value)
    prefix = "read-only GitHub query failed: api repos/owner/repo ("
    assert message == f"{prefix}{cause})"
    assert "STDOUT-NEVER-SHOWN" not in message and _blanked_in(message) == []
    assert len(message[len(prefix):-1].removeprefix("exit 1").removeprefix(": ")) <= 200


@pytest.mark.parametrize("error,cause", [
    pytest.param(cp.ProtocolError("primary-source command failed (gh api --paginate…): "
                                  "\x1b[31mHTTP 502\x1b[0m\x07\n"),
                 "ProtocolError: primary-source command failed (gh api --paginate…): "
                 "[31mHTTP 502 [0m", id="controls-blanked"),
    pytest.param(cp.ProtocolError("HEAD line\n" + "m" * 300 + "\nTAIL line\n"),
                 "ProtocolError: HEAD line … TAIL line", id="head-and-tail-kept"),
    pytest.param(cp.ProtocolError(""), "ProtocolError", id="empty"),
])
def test_an_unreadable_listing_cleans_gh_error_text_like_gh_read(listing, error, cause):
    """One rule for gh's text in the module. Mutant: ``str(error).strip()`` here passes ESC
    and newlines through and does not bound a long error."""
    listing["error"] = error
    with pytest.raises(command.IntegrationRefused) as raised:
        command._app_from_comments(SLUG, PULL, APP_ID)
    assert str(raised.value) == (
        "read-only GitHub query failed: api --paginate --slurp "
        f"repos/{SLUG}/issues/{PULL}/comments?per_page=100 ({cause})"
    )


def test_a_flag_error_cp_run_reports_reaches_the_refusal(monkeypatch):
    """Through the real cp._run, which keeps only the first 200 characters of gh's
    stderr: a gh without --slurp prints the flag error first, then its usage text.
    cp._run keeps the 65-character header, four 29-character flag lines and 19
    characters of the fifth. Mutant: a tail-only cut drops "unknown flag: --slurp",
    which 145abf2 still showed."""
    stderr = (
        "unknown flag: --slurp\n\nUsage:  gh api <endpoint> [flags]\n\nFlags:\n"
        + "\n".join(USAGE_FLAGS) + "\n"
    )
    calls = []

    def run(argv, **_kwargs):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 1, stdout=b"", stderr=stderr.encode())

    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(command.IntegrationRefused) as raised:
        command._app_from_comments(SLUG, PULL, APP_ID)
    query = f"api --paginate --slurp repos/{SLUG}/issues/{PULL}/comments?per_page=100"
    assert calls == [["gh", *query.split()]]
    assert str(raised.value) == (
        f"read-only GitHub query failed: {query} (ProtocolError: primary-source command "
        "failed (gh api --paginate…): unknown flag: --slurp … "
        + " ".join(f"--opt-{i:02d} string option {i:02d}" for i in range(4))
        + " --opt-04 string)"
    )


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
