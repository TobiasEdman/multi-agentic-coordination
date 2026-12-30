"""Reviewer VERDICT preparation must produce exactly what the merge gate reads."""

from __future__ import annotations

import hashlib
import json
import subprocess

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
APP_ID = 1001
COORDINATOR_APP = {"id": APP_ID, "node_id": "A_kwHOAAAA", "slug": vp.COORDINATOR_APP_SLUG}


def _comment(app: dict | None) -> dict:
    return {"body": "intake", "performed_via_github_app": app}


class FakeGitHub:
    def __init__(self, commits=None, *, head=HEAD, fork=False, state="open", base_ref="main"):
        self.commits = [CLAUDE_COMMIT] if commits is None else commits
        self.head, self.fork, self.state = head, fork, state
        self.count, self.live_base, self.base_ref = len(self.commits), BASE, base_ref
        self.comment: dict | None = None
        # The App's own findings or intake comment, as dispatch leaves it.
        self.comments = [_comment(None), _comment(COORDINATOR_APP.copy())]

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
            # The Coordinator App is private: a user token cannot see it here.
            raise cp.ProtocolError(
                f"primary-source command failed (gh api {path}…): gh: Not Found (HTTP 404)"
            )
        if path == f"users/{vp.COORDINATOR_APP_SLUG}[bot]":
            return {"id": 2002, "node_id": "BOT_kgDOAAAA"}
        if path == f"repos/{REPO}/issues/comments/99":
            return self.comment
        raise AssertionError(f"unexpected read {path}")

    def json_all(self, path):
        if path == f"repos/{REPO}/issues/7/comments":
            return self.comments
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
    monkeypatch.setenv("AGENTIC_GITHUB_APP_ID", str(APP_ID))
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


def test_private_app_identity_is_read_from_its_own_comment(github):
    """GET /apps/{slug} is 404 for the private App: every dispatch carrier failed on it."""
    intent, _body = _prepare()
    assert (intent["app_id"], intent["app_node_id"], intent["app_slug"]) == (
        APP_ID, "A_kwHOAAAA", vp.COORDINATOR_APP_SLUG
    )


def test_dispatch_carrier_builds_with_the_real_prepare(github):
    """The dispatch tests inject a fake prepare; this runs the default one, as dispatch does,
    with the identity of its confirmed findings post."""
    from agentic_task import review_dispatch as rd

    request = rd.Request(
        owner="acme", repository="widget", number=7, head_sha=HEAD, base_ref="main",
        base_sha=BASE, runtime="codex", author_runtime="claude", lenses=("quality",),
    )
    body = rd.canonical_body(request, "PASS", installation_id=55, prepare=vp.prepare,
                             posted_apps=[COORDINATOR_APP.copy()])
    assert body == (
        f"VERDICT PASS {REPO}#7 head={HEAD} baseRefName=main base={BASE} "
        "reviewer=codex author=claude\n"
    )


def test_a_dispatch_carrier_without_identities_is_refused_by_prepare(github):
    """The second fail-closed layer behind dispatch's own refusal. Mutant: canonical_body
    dropping an empty set sends the real prepare to the listing, which shows the App."""
    from agentic_task import review_dispatch as rd

    request = rd.Request(
        owner="acme", repository="widget", number=7, head_sha=HEAD, base_ref="main",
        base_sha=BASE, runtime="codex", author_runtime="claude", lenses=("quality",),
    )
    with pytest.raises(vp.VerdictError) as raised:
        rd.canonical_body(request, "PASS", installation_id=55, prepare=vp.prepare, posted_apps=())
    assert str(raised.value) == (
        "no confirmed App post identity was given for acme/widget#7; refusing"
    )


def test_app_comment_after_the_first_hundred_is_found(github):
    github.comments = [None, "text"] + [_comment(None)] * 148 + [_comment(COORDINATOR_APP.copy())]
    intent, _body = _prepare()
    assert intent["app_node_id"] == "A_kwHOAAAA"


@pytest.mark.parametrize("comments", [
    pytest.param([], id="no-comments"),
    pytest.param([_comment(None)], id="human-only"),
    pytest.param([_comment({**COORDINATOR_APP, "id": 77})], id="another-app"),
    pytest.param([_comment({**COORDINATOR_APP, "node_id": None})], id="null-node-id"),
    pytest.param([_comment({**COORDINATOR_APP, "node_id": ""})], id="empty-node-id"),
    pytest.param([_comment({**COORDINATOR_APP, "node_id": ["A_kwHOAAAA"]})], id="list-node-id"),
    pytest.param([_comment({**COORDINATOR_APP, "slug": {"slug": "x"}})], id="dict-slug"),
    pytest.param([_comment({**COORDINATOR_APP, "slug": ""})], id="empty-slug"),
    pytest.param([_comment({k: v for k, v in COORDINATOR_APP.items() if k != "slug"})],
                 id="missing-slug"),
    pytest.param([_comment({**COORDINATOR_APP, "node_id": "  "})], id="whitespace-node-id"),
    pytest.param([_comment({**COORDINATOR_APP, "slug": " \t"})], id="whitespace-slug"),
])
def test_no_comment_by_the_configured_app_is_refused(github, comments):
    """Mutant: an unstripped check takes a whitespace-only node id or slug as an identity."""
    github.comments = comments
    with pytest.raises(vp.VerdictError, match="AGENTIC_GITHUB_APP_ID must be.*author comment"):
        _prepare()


def test_an_empty_slug_beside_the_app_comment_is_not_a_disagreement(github):
    """Mutant: counting an empty slug refused this PR as 'disagree'."""
    github.comments.append(_comment({**COORDINATOR_APP, "slug": ""}))
    intent, _body = _prepare()
    assert intent["app_slug"] == vp.COORDINATOR_APP_SLUG


def test_the_largest_app_id_is_accepted(github, monkeypatch):
    """Mutant: a narrower id bound ({0,8}) refuses a real ten-digit App id."""
    monkeypatch.setenv("AGENTIC_GITHUB_APP_ID", "9999999999")
    github.comments = [_comment({**COORDINATOR_APP, "id": 9999999999})]
    intent, _body = _prepare()
    assert intent["app_id"] == 9999999999


def test_boolean_app_id_is_not_app_1(github, monkeypatch):
    monkeypatch.setenv("AGENTIC_GITHUB_APP_ID", "1")
    github.comments = [_comment({**COORDINATOR_APP, "id": True})]
    with pytest.raises(vp.VerdictError, match="author comment"):
        _prepare()


def test_configured_id_of_another_app_is_refused(github):
    github.comments = [_comment({**COORDINATOR_APP, "slug": "multi-agentic-reviewer-codex"})]
    with pytest.raises(
        vp.VerdictError, match="not 'multi-agentic-coordinator'; AGENTIC_GITHUB_APP_ID"
    ):
        _prepare()


def test_comments_disagreeing_about_the_app_are_refused(github):
    github.comments.append(_comment({**COORDINATOR_APP, "node_id": "A_kwHOBBBB"}))
    with pytest.raises(vp.VerdictError, match="disagree.*check the App's comments"):
        _prepare()


def _listing_must_not_be_read(github, monkeypatch):
    def json_all(path):
        assert path != f"repos/{REPO}/issues/7/comments", "listing read despite a confirmed post"
        return github.json_all(path)

    monkeypatch.setattr(cp, "_gh_json_all", json_all)


def test_identity_from_confirmed_posts_needs_no_listing(github, monkeypatch):
    """Dispatch's findings POST responses name the App; the listing may not show them yet."""
    _listing_must_not_be_read(github, monkeypatch)
    intent, _body = _prepare(posted_apps=[COORDINATOR_APP.copy(), COORDINATOR_APP.copy()])
    assert (intent["app_id"], intent["app_node_id"], intent["app_slug"]) == (
        APP_ID, "A_kwHOAAAA", vp.COORDINATOR_APP_SLUG
    )


def test_identities_given_as_an_iterator_are_all_checked(github, monkeypatch):
    """Mutant: without materialising posted_apps, the scan for an unusable identity uses up
    an iterator and the valid identity is then refused as "no confirmed App post"."""
    _listing_must_not_be_read(github, monkeypatch)
    intent, _body = _prepare(posted_apps=iter([COORDINATOR_APP.copy(), COORDINATOR_APP.copy()]))
    assert intent["app_node_id"] == "A_kwHOAAAA"


POST_BY_ANOTHER_APP = (
    "a confirmed App post on acme/widget#7 was written by App 77, not App 1001; refusing, "
    "AGENTIC_GITHUB_APP_ID must be the Coordinator App's id"
)
NO_USABLE_IDENTITY = (
    "a confirmed App post on acme/widget#7 names no usable identity for App 1001; refusing"
)


def _refusal(**overrides) -> str:
    with pytest.raises(vp.VerdictError) as raised:
        _prepare(**overrides)
    return str(raised.value)


@pytest.mark.parametrize("good_first", [False, True])
def test_a_confirmed_post_by_another_app_names_the_app_id_remedy(github, good_first):
    """Mutants: falling back to the listing, which holds a valid App comment, accepts it;
    checking only the first or the last post misses it."""
    other = {**COORDINATOR_APP, "id": 77}
    posts = [COORDINATOR_APP.copy(), other] if good_first else [other, COORDINATOR_APP.copy()]
    assert _refusal(posted_apps=posts) == POST_BY_ANOTHER_APP


@pytest.mark.parametrize("posted", [
    pytest.param({**COORDINATOR_APP, "node_id": ""}, id="empty-node-id"),
    pytest.param({**COORDINATOR_APP, "node_id": None}, id="null-node-id"),
    pytest.param({**COORDINATOR_APP, "node_id": "  "}, id="whitespace-node-id"),
    pytest.param({**COORDINATOR_APP, "slug": ""}, id="empty-slug"),
    pytest.param({**COORDINATOR_APP, "slug": " \t"}, id="whitespace-slug"),
    pytest.param(vp.COORDINATOR_APP_SLUG, id="not-an-object"),
    pytest.param([], id="falsy-empty-list"),
    pytest.param(None, id="explicit-null"),
    pytest.param({**COORDINATOR_APP, "id": str(APP_ID)}, id="string-id"),
    pytest.param({**COORDINATOR_APP, "id": True}, id="boolean-id"),
])
@pytest.mark.parametrize("good_first", [False, True])
def test_a_confirmed_post_without_a_usable_identity_is_refused(github, posted, good_first):
    """Mutants: falling back to the listing accepts it; checking one post misses it; the
    App id remedy, which does not apply to a post that names the configured id, is named;
    an id that is not an int is read as another App ("written by App 1001, not App 1001")."""
    posts = [COORDINATOR_APP.copy(), posted] if good_first else [posted, COORDINATOR_APP.copy()]
    assert _refusal(posted_apps=posts) == NO_USABLE_IDENTITY


def test_no_confirmed_posts_is_refused_not_read_from_the_listing(github):
    """Mutant: ``if posted:`` treats an empty list as absent and accepts the listing's App."""
    assert _refusal(posted_apps=[]) == (
        "no confirmed App post identity was given for acme/widget#7; refusing"
    )


def test_confirmed_posts_disagreeing_about_the_app_are_refused(github, monkeypatch):
    """Mutant: keeping one identity of several hides a disagreement between lenses' posts."""
    _listing_must_not_be_read(github, monkeypatch)
    posts = [COORDINATOR_APP.copy(), {**COORDINATOR_APP, "node_id": "A_kwHOBBBB"}]
    assert _refusal(posted_apps=posts) == (
        "confirmed App posts on acme/widget#7 disagree about App 1001's identity; refusing"
    )


def test_a_confirmed_post_with_a_boolean_id_is_not_app_1(github, monkeypatch):
    monkeypatch.setenv("AGENTIC_GITHUB_APP_ID", "1")
    assert _refusal(posted_apps=[{**COORDINATOR_APP, "id": True}]) == (
        "a confirmed App post on acme/widget#7 names no usable identity for App 1; refusing"
    )


def test_a_confirmed_post_by_an_app_with_another_slug_is_refused(github, monkeypatch):
    _listing_must_not_be_read(github, monkeypatch)
    with pytest.raises(
        vp.VerdictError, match="not 'multi-agentic-coordinator'; AGENTIC_GITHUB_APP_ID"
    ):
        _prepare(posted_apps=[{**COORDINATOR_APP, "slug": "multi-agentic-reviewer-codex"}])


def test_without_confirmed_posts_the_listing_is_read(github, monkeypatch):
    read = []

    def json_all(path):
        read.append(path)
        return github.json_all(path)

    monkeypatch.setattr(cp, "_gh_json_all", json_all)
    intent, _body = _prepare(posted_apps=None)
    assert f"repos/{REPO}/issues/7/comments" in read and intent["app_node_id"] == "A_kwHOAAAA"


def test_dispatch_carrier_takes_the_app_from_its_confirmed_posts(github, monkeypatch):
    """Mutant: canonical_body dropping posted_apps sends the real prepare to a lagging listing."""
    from agentic_task import review_dispatch as rd

    _listing_must_not_be_read(github, monkeypatch)
    request = rd.Request(
        owner="acme", repository="widget", number=7, head_sha=HEAD, base_ref="main",
        base_sha=BASE, runtime="codex", author_runtime="claude", lenses=("quality",),
    )
    body = rd.canonical_body(request, "PASS", installation_id=55, prepare=vp.prepare,
                             posted_apps=[COORDINATOR_APP.copy()])
    assert body.startswith(f"VERDICT PASS {REPO}#7 head={HEAD}")


ABSENT = object()  # a POST response, or a comment read back, without performed_via_github_app
UNREADABLE = object()  # a comment whose read by id fails


def _dispatch_request():
    from agentic_task import review_dispatch as rd

    return rd.Request(
        owner="acme", repository="widget", number=7, head_sha=HEAD, base_ref="main",
        base_sha=BASE, runtime="codex", author_runtime="claude", lenses=("quality", "security"),
    )


def _dispatch_posts(posts):
    """Each ``(lens, lost, response_app, read_app)`` through dispatch's real _post_one.

    The POST creates comment 100, 101, ...; a lost one raises after that, and the
    listing lookup finds it by body. ``read_app`` is what a read of the comment by
    id carries (``UNREADABLE`` fails it). Returns the attempt's journalled records.
    """
    from agentic_task import review_dispatch as rd

    comments, readbacks = {}, {}

    def poster(number, body):
        cid = 100 + len(comments)
        comments[cid] = body
        _lens, lost, response_app, readback_app = posts[cid - 100]
        readbacks[cid] = readback_app
        if lost:
            raise RuntimeError("connection reset after the request was sent")
        response = {"id": cid}
        if response_app is not ABSENT:
            response["performed_via_github_app"] = response_app
        return response

    def lookup(slug, number, body_sha256):
        for cid, body in comments.items():
            if rd._sha256(body.encode("utf-8")) == body_sha256:
                return "found", cid
        return "absent", None

    def comment(slug, cid):
        app = readbacks.get(cid, UNREADABLE)
        if cid not in comments or app is UNREADABLE:
            return None
        value = {"id": cid, "body": comments[cid]}
        if app is not ABSENT:
            value["performed_via_github_app"] = app
        return value

    class Journal:
        def write(self, entry):
            pass

    readers = rd.Readers(lambda *a: {}, lambda *a: "", lambda *a: False, comment, lookup)
    attempt = {"posted": []}
    for lens, *_ in posts:
        rd._post_one(_dispatch_request(), poster, readers, attempt, "findings",
                     f"findings for {lens}", Journal(), {}, lens=lens)
    return attempt["posted"]


def _dispatch_carrier(records):
    """The real canonical_body and prepare, given what dispatch builds from ``records``."""
    from agentic_task import review_dispatch as rd

    return rd.canonical_body(_dispatch_request(), "PASS", installation_id=55, prepare=vp.prepare,
                             posted_apps=rd._confirmed_findings_apps(records))


GOOD_POST = ("quality", False, COORDINATOR_APP, COORDINATOR_APP)


@pytest.mark.parametrize("lost_first", [False, True])
def test_a_lost_response_beside_a_good_one_publishes_on_its_readback(github, monkeypatch,
                                                                     lost_first):
    """The adversarial review of the first cut of this fix, through dispatch's real
    _post_one and the real prepare: a POST whose response is lost, confirmed by the listing
    lookup, beside a good one. Mutant: an identity from the response only hands prepare a
    None, and it refuses."""
    _listing_must_not_be_read(github, monkeypatch)
    lost = ("security", True, ABSENT, COORDINATOR_APP)
    posted = _dispatch_posts([lost, GOOD_POST] if lost_first else [GOOD_POST, lost])
    assert [p["status"] for p in posted] == ["confirmed", "confirmed"]
    assert [p["comment_id"] for p in posted] == [100, 101]
    assert _dispatch_carrier(posted).startswith(f"VERDICT PASS {REPO}#7 head={HEAD}")


@pytest.mark.parametrize("read_app,why", [
    pytest.param(ABSENT, "its read carried no performed_via_github_app", id="no-field"),
    pytest.param(UNREADABLE, "its read failed", id="read-failed"),
])
def test_a_lost_response_whose_read_gives_no_identity_is_refused_by_name(github, monkeypatch,
                                                                         read_app, why):
    """Mutants: dropping the post from the evidence lets the good one carry the verdict;
    one wording for a failed read and a read without the field; the old "names no usable
    identity" reason hides that the response was lost."""
    from agentic_task import review_dispatch as rd

    _listing_must_not_be_read(github, monkeypatch)
    posted = _dispatch_posts([GOOD_POST, ("security", True, ABSENT, read_app)])
    with pytest.raises(rd.DispatchError) as raised:
        _dispatch_carrier(posted)
    assert str(raised.value) == (
        "the security findings post (comment 101) has no identity recorded "
        f"(response lost; {why})"
    )


def test_a_readback_with_an_explicit_null_is_refused_by_prepare(github, monkeypatch):
    """Mutant: prepare skipping a None accepts the good post beside it."""
    _listing_must_not_be_read(github, monkeypatch)
    posted = _dispatch_posts([GOOD_POST, ("security", True, ABSENT, None)])
    with pytest.raises(vp.VerdictError) as raised:
        _dispatch_carrier(posted)
    assert str(raised.value) == NO_USABLE_IDENTITY


# "١٠٠١" is 1001 in Arabic-Indic digits, which str.isdecimal() and int() accept;
# "1٠٠١" starts with an ASCII 1, so only an ASCII-only tail ([0-9], not \d) refuses it.
@pytest.mark.parametrize(
    "value", [None, "", "0", "-5", "abc", " 1001", "01001", "١٠٠١", "1٠٠١", "1" * 11]
)
def test_missing_app_id_configuration_is_refused_before_any_read(github, monkeypatch, value):
    if value is None:
        monkeypatch.delenv("AGENTIC_GITHUB_APP_ID")
    else:
        monkeypatch.setenv("AGENTIC_GITHUB_APP_ID", value)

    def no_read(*_args):
        raise AssertionError("read GitHub before refusing the configuration")

    monkeypatch.setattr(cp, "_gh_json", no_read)
    monkeypatch.setattr(cp, "_gh_json_all", no_read)
    with pytest.raises(vp.VerdictError) as raised:
        _prepare()
    assert str(raised.value) == vp.github_id_remedy("AGENTIC_GITHUB_APP_ID")


@pytest.mark.parametrize("value,parsed", [
    ("1", 1), ("9999999999", 9999999999),
    ("", None), ("0", None), ("01", None), ("-1", None), ("+1", None), (" 17", None),
    ("17 ", None), ("17\n", None), ("1_001", None), ("١٧", None), ("1٧", None),
    ("1" * 11, None), (17, None),
])
def test_parse_github_id_takes_only_the_publishers_ascii_bound(value, parsed):
    """Mutants: int() takes " 17", "1_001" and "١٧"; match() instead of fullmatch() takes
    "17 "; a \\d class takes "1٧"."""
    assert vp.parse_github_id(value) == parsed


def test_both_ids_are_refused_in_the_same_form():
    assert vp.github_id_remedy("AGENTIC_GITHUB_APP_ID") == (
        "AGENTIC_GITHUB_APP_ID must be the Coordinator App's id, a positive ASCII decimal "
        "below 10**10 (set AGENTIC_GITHUB_APP_ID=<id>)"
    )
    assert vp.github_id_remedy("AGENTIC_GITHUB_INSTALLATION_ID") == (
        "AGENTIC_GITHUB_INSTALLATION_ID must be the Coordinator App's installation id, a "
        "positive ASCII decimal below 10**10 (set AGENTIC_GITHUB_INSTALLATION_ID=<id>)"
    )


GH_FAILURES = [
    pytest.param(subprocess.TimeoutExpired(["gh"], 60), id="gh-timeout"),
    pytest.param(FileNotFoundError(2, "No such file or directory", "gh"), id="no-gh"),
]


@pytest.mark.parametrize("error", GH_FAILURES)
def test_cli_prepare_refuses_a_hung_or_missing_gh_as_json(github, tmp_path, monkeypatch, error):
    """Mutant: without TimeoutExpired among the caught errors, a hung gh is a traceback."""
    def failing(_args):
        raise error

    monkeypatch.setattr(cp, "_gh_json", failing)
    out = tmp_path / "verdict"
    result = CliRunner().invoke(app, [
        "verdict", "prepare", REPO, "7", "--decision", "PASS", "--reviewer", "codex",
        "--head", HEAD, "--installation-id", "55", "--out-dir", str(out),
    ])
    assert result.exit_code == 1, result.output
    assert json.loads(result.output) == {"prepared": False, "error": str(error)}
    assert not out.exists()


@pytest.mark.parametrize("error", GH_FAILURES)
def test_cli_check_refuses_a_hung_or_missing_gh_as_json(monkeypatch, error):
    """Mutants: without TimeoutExpired or OSError among the caught errors, a traceback."""
    def failing(_args):
        raise error

    monkeypatch.setattr(cp, "_gh_json", failing)
    result = CliRunner().invoke(app, ["verdict", "check", COMMENT_URL])
    assert result.exit_code == 1, result.output
    assert json.loads(result.output) == {"carrier": "refused", "error": str(error)}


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
