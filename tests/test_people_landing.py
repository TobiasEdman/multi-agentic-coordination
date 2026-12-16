"""Landing with a second person (HC-D10, HC-D15) through the authenticated gate.

The fakes model GitHub: the protected base's git objects (the roster), the
pull request's reviews, comments and commits, and the readings the JIT
snapshot takes. The gate itself is the module's own code throughout.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from agentic_task import comms_protocol as cp
from tests.test_comms_protocol import (  # noqa: F401 - jit_sources is a fixture
    BASE,
    CRED,
    HEAD,
    WO,
    _verdict,
    jit_sources,
)
from tests.test_people import OWNER, SECOND, FakeGitStore, _roster

pytestmark = pytest.mark.real_base_roster

REPO = WO.split("#")[0]
REVIEW_ID = 9001
REVIEW_URL = f"https://github.com/{REPO}/pull/47#pullrequestreview-{REVIEW_ID}"
LINE = f"VERDICT PASS {WO} head={HEAD} baseRefName=main base={BASE} reviewer=human author=codex"


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


NOW = datetime.now(timezone.utc).replace(microsecond=0)
APPROVED_AT = _iso(NOW - timedelta(minutes=2))


def _comment(comment_id: int, login: str, body: str, *, at: datetime, **extra) -> dict:
    comment = {
        "id": comment_id, "body": body, "user": {"login": login, "type": "User"},
        "html_url": f"https://github.com/{REPO}/pull/47#issuecomment-{comment_id}",
        "issue_url": f"https://api.github.com/repos/{REPO}/issues/47",
        "created_at": _iso(at), "updated_at": _iso(at), "performed_via_github_app": None,
    }
    comment.update(extra)
    return comment


def _confirm(login: str, comment_id: int = 501, *, minutes_before: int = 10, head: str = HEAD,
             **extra) -> dict:
    return _comment(comment_id, login, f"CONFIRM {WO} head={head} directed-by={login}",
                    at=NOW - timedelta(minutes=minutes_before), **extra)


def _review(login: str = "highlunder", **extra) -> dict:
    review = {
        "id": REVIEW_ID, "html_url": REVIEW_URL,
        "pull_request_url": f"https://api.github.com/repos/{REPO}/pulls/47",
        "user": {"login": login, "type": "User"}, "state": "APPROVED", "commit_id": HEAD,
        "body": LINE, "submitted_at": APPROVED_AT,
    }
    review.update(extra)
    return review


def _commit(message: str) -> dict:
    return {"sha": "c" * 40, "commit": {"message": message}}


@pytest.fixture
def github(monkeypatch, jit_sources):  # noqa: F811
    """The plain-path gate's GitHub: jit_sources plus roster, reviews, commits."""
    store = FakeGitStore(REPO)
    state = {
        "store": store,
        "base_roster": _roster(OWNER, SECOND),
        "review": _review(),
        "reviews": None,  # defaults to [state["review"]]
        "commits": [_commit("Add a thing\n\nCo-Authored-By: Codex <noreply@openai.com>")],
    }
    inner = cp._gh_json

    def base_commit() -> dict:
        files = {"README.md": b"x"}
        if state.get("agents_md") is not None:
            files["AGENTS.md"] = state["agents_md"]
        if state["base_roster"] is not None:
            files[".agents/people.json"] = state["base_roster"]
        sha = store.commit(files)
        data = dict(store.objects[("commits", sha)], sha=BASE)
        store.objects[("commits", BASE)] = data
        return data

    def gh(args):
        if args and args[0] == "api":
            path = args[-1] if "--paginate" in args else args[1]
            git = f"repos/{REPO}/git/"
            if path.startswith(git) and path[len(git):].split("/")[0] in ("commits", "trees", "blobs"):
                kind, sha = path[len(git):].split("/")
                if kind == "commits" and sha == BASE:
                    return base_commit()
                if (kind, sha) in store.objects:
                    return store.objects[(kind, sha)]
            if path.startswith(f"repos/{REPO}/issues/comments/"):
                wanted = int(path.rsplit("/", 1)[1])
                found = [c for page in jit_sources["comments"] for c in page if c["id"] == wanted]
                return found[0] if found else {"message": "Not Found"}
            if path == f"repos/{REPO}/compare/{BASE}...{HEAD}":
                pages = jit_sources["pull_files"]
                return {"files": [entry for page in pages for entry in page]}
            if path == f"repos/{REPO}/pulls/47/reviews/{REVIEW_ID}":
                return state["review"]
            if path.startswith(f"repos/{REPO}/pulls/47/reviews?"):
                return [state["reviews"] if state["reviews"] is not None else [state["review"]]]
            if path.startswith(f"repos/{REPO}/pulls/47/commits?"):
                return [state["commits"]]
        return inner(args)

    monkeypatch.setattr(cp, "_gh_json", gh)
    monkeypatch.setattr(cp, "authenticate_runtime", lambda *args: None)
    state["sources"] = jit_sources

    def comments(*items: dict) -> None:
        jit_sources["comments"] = [list(items)]

    def land(ref: str = REVIEW_URL):
        verdict = cp.human_approval_verdict(WO, ref)
        return cp.merge_gate_reading(verdict, CRED, None, human_approval=True)

    state["comments"] = comments
    state["land"] = land
    return state


def test_another_persons_formal_review_lands_after_the_director_confirmed(github) -> None:
    github["comments"](_confirm("TobiasEdman"))
    allowed, failures, snapshot = github["land"]()
    assert (allowed, failures) == (True, [])
    landing = snapshot["people"]["landing"]
    assert (landing["approver"], landing["director"]) == ("highlunder", "TobiasEdman")


def test_the_directing_person_cannot_approve_their_own_change(github) -> None:
    github["review"] = _review(login="TobiasEdman")
    github["comments"](_confirm("TobiasEdman"))
    allowed, failures, _ = github["land"]()
    assert not allowed and failures == ["landing-approval"]


def test_the_person_who_confirmed_cannot_also_approve(github) -> None:
    github["base_roster"] = _roster(OWNER, SECOND)
    github["comments"](_confirm("highlunder"))  # highlunder directed; highlunder approves
    allowed, failures, _ = github["land"]()
    assert not allowed and failures == ["landing-approval"]


@pytest.mark.parametrize("history", [
    pytest.param(lambda: [], id="nobody-confirmed"),
    pytest.param(lambda: [_confirm("TobiasEdman", minutes_before=-1)], id="confirmed-after-approval"),
    pytest.param(lambda: [_confirm("TobiasEdman"), _confirm("highlunder", 502)], id="two-confirm"),
    pytest.param(lambda: [_confirm("outsider")], id="off-roster-confirms"),
    pytest.param(lambda: [_confirm("TobiasEdman", performed_via_github_app={"id": 1})], id="via-app"),
    pytest.param(lambda: [_confirm("TobiasEdman", user={"login": "TobiasEdman", "type": "Bot"})],
                 id="not-a-user"),
])
def test_without_one_bound_directing_person_nothing_lands(github, history) -> None:
    github["comments"](*history())
    allowed, failures, snapshot = github["land"]()
    assert not allowed and failures == ["landing-approval"]
    assert snapshot["people"]["landing"]["director"] is None


def test_a_claim_bound_person_is_not_bound_by_a_confirmation(github) -> None:
    github["base_roster"] = _roster(dict(OWNER, binding="claim"), SECOND)
    github["comments"](_confirm("TobiasEdman"))
    allowed, failures, _ = github["land"]()
    assert not allowed and failures == ["landing-approval"]


@pytest.mark.parametrize("body", [
    f"CONFIRM {WO} head={HEAD} directed-by=highlunder",  # names someone else than its author
    f"CONFIRM {REPO}#48 head={HEAD} directed-by=TobiasEdman",  # another pull request
    f"CONFIRM {WO} head={HEAD} directed-by=TobiasEdman extra",  # malformed announcement
    f"CONFIRM {WO} directed-by=TobiasEdman",  # the pre-head form is malformed now
])
def test_a_confirmation_that_names_another_person_or_object_fails_closed(github, body) -> None:
    github["comments"](_comment(501, "TobiasEdman", body, at=NOW - timedelta(minutes=10)))
    with pytest.raises(cp.ProtocolError):
        github["land"]()


@pytest.mark.parametrize("body", [
    f"CONFIRM {WO}  head={HEAD} directed-by=TobiasEdman",  # not the canonical spelling
    f"Mine.\nCONFIRM {WO} head={HEAD} directed-by=TobiasEdman",  # not a single-line carrier
    f"`CONFIRM {WO} head={HEAD} directed-by=TobiasEdman`",
])
def test_a_non_canonical_confirmation_binds_no_one(github, body) -> None:
    github["comments"](_comment(501, "TobiasEdman", body, at=NOW - timedelta(minutes=10)))
    try:
        allowed, failures, _ = github["land"]()
    except cp.ProtocolError:
        return  # refusing outright is as closed as binding no one
    assert not allowed and failures == ["landing-approval"]


def test_an_edited_confirmation_fails_closed(github) -> None:
    github["comments"](_confirm("TobiasEdman", updated_at=_iso(NOW - timedelta(minutes=1))))
    with pytest.raises(cp.ProtocolError, match="edited"):
        github["land"]()


@pytest.mark.parametrize("trailer, lands", [
    ("Requested-by: TobiasEdman", True),
    ("Requested-by: Tobias Edman (TobiasEdman)", True),
    ("Requested-by: highlunder", False),
    ("Requested-by: TobiasEdman, highlunder", False),
    ("Requested-by: Tobias Edman <tobias.edman@example.org>", False),
])
def test_a_pull_request_attributed_to_another_person_cannot_land(github, trailer, lands) -> None:
    github["commits"] = [_commit(f"Do it\n\n{trailer}\nCo-Authored-By: Codex <noreply@openai.com>")]
    github["comments"](_confirm("TobiasEdman"))
    allowed, failures, snapshot = github["land"]()
    assert allowed is lands
    if not lands:
        assert failures == ["landing-approval"]
        assert snapshot["people"]["landing"]["director"] is None


def test_a_trailer_alone_never_binds_the_directing_person(github) -> None:
    github["commits"] = [_commit("Do it\n\nRequested-by: TobiasEdman")]
    allowed, failures, _ = github["land"]()
    assert not allowed and failures == ["landing-approval"]


def test_a_long_commit_list_is_not_read_as_complete(github) -> None:
    github["commits"] = [_commit("x")] * 250
    github["comments"](_confirm("TobiasEdman"))
    allowed, failures, _ = github["land"]()
    assert not allowed and failures == ["landing-approval"]


@pytest.mark.parametrize("change, match", [
    ({"state": "COMMENTED"}, "not an approval"),
    ({"commit_id": "d" * 40}, "reviewed head"),
    ({"user": {"login": "highlunder", "type": "Bot"}}, "person on the roster"),
    ({"user": {"login": "outsider", "type": "User"}}, "person on the roster"),
    ({"html_url": REVIEW_URL + "0"}, "html_url"),
    ({"pull_request_url": f"https://api.github.com/repos/{REPO}/pulls/48"}, "work object"),
    ({"body": LINE + "\nLooks good"}, "VERDICT"),
    ({"body": LINE.replace("reviewer=human", "reviewer=claude")}, "directly by a person"),
])
def test_the_approval_record_is_an_exact_formal_review(github, change, match) -> None:
    github["review"] = _review(**change)
    github["comments"](_confirm("TobiasEdman"))
    with pytest.raises(cp.ProtocolError, match=match):
        github["land"]()


def test_a_dismissed_approval_no_longer_lands(github) -> None:
    github["comments"](_confirm("TobiasEdman"))
    github["reviews"] = [_review(state="DISMISSED")]
    allowed, failures, _ = github["land"]()
    assert not allowed and failures == ["landing-approval"]


def test_a_comment_approval_is_not_the_record_with_two_people(github) -> None:
    approval = _comment(77, "highlunder", LINE, at=NOW - timedelta(minutes=2))
    github["comments"](_confirm("TobiasEdman"), approval)
    with pytest.raises(cp.ProtocolError, match="formal review"):
        github["land"](approval["html_url"])


def test_an_agent_pass_never_lands_with_two_people(github, monkeypatch) -> None:
    monkeypatch.setattr(cp, "verify_durable_verdict", lambda verdict, **kw: None)
    github["comments"](_confirm("TobiasEdman"))
    agent = _verdict(durable_ts=_iso(NOW - timedelta(minutes=3)))
    allowed, failures, _ = cp.merge_gate_reading(agent, CRED, None)
    assert not allowed and "landing-approval" in failures


# ------------------------------------------------- the roster is the base's


def test_a_pull_request_adding_its_approver_to_the_roster_cannot_approve_itself(github) -> None:
    # The head adds highlunder; the protected base lists only the owner.
    github["base_roster"] = _roster(OWNER)
    github["store"].commit({".agents/people.json": _roster(OWNER, SECOND)})
    github["comments"](_confirm("TobiasEdman"))
    with pytest.raises(cp.ProtocolError, match="comment URL"):
        github["land"]()  # a formal review is not the one-person record
    approval = _comment(77, "highlunder", LINE, at=NOW - timedelta(minutes=2))
    github["comments"](approval)
    with pytest.raises(cp.ProtocolError, match="trusted principal"):
        github["land"](approval["html_url"])


def test_with_a_roster_of_one_the_owners_comment_approval_lands_as_before(github) -> None:
    github["base_roster"] = _roster(OWNER)
    approval = _comment(77, "TobiasEdman", LINE, at=NOW - timedelta(minutes=2))
    github["comments"](approval)
    allowed, failures, snapshot = github["land"](approval["html_url"])
    assert (allowed, failures) == (True, [])
    assert snapshot["people"]["size"] == 1 and "landing" not in snapshot["people"]


def test_without_a_roster_the_owners_comment_approval_lands_as_before(github) -> None:
    github["base_roster"] = None
    approval = _comment(77, "TobiasEdman", LINE, at=NOW - timedelta(minutes=2))
    github["comments"](approval)
    allowed, failures, snapshot = github["land"](approval["html_url"])
    assert (allowed, failures) == (True, [])
    assert snapshot["people"]["size"] == 0


# ------------------------------------- the confirmation is bound to the head


def test_a_confirmation_of_an_earlier_head_does_not_cover_a_later_push(github) -> None:
    """Gate review H1: TobiasEdman confirmed an earlier head; highlunder then
    pushes a commit (no trailer) and approves the new head. Without the head
    binding this landed with director TobiasEdman and approver highlunder."""
    github["comments"](_confirm("TobiasEdman", minutes_before=60, head="9" * 40))
    github["commits"] = [
        _commit("Original work\n\nRequested-by: TobiasEdman"),
        {"sha": "d" * 40, "commit": {
            "message": "Rewrite it\n\nCo-Authored-By: Claude <noreply@anthropic.com>",
            "author": {"name": "highlunder", "date": _iso(NOW - timedelta(minutes=5))},
            "committer": {"name": "highlunder", "date": _iso(NOW - timedelta(minutes=5))}}},
    ]
    allowed, failures, snapshot = github["land"]()
    assert not allowed and failures == ["landing-approval"]
    assert snapshot["people"]["landing"]["director"] is None


def test_a_fresh_confirmation_of_the_new_head_lands(github) -> None:
    github["comments"](_confirm("TobiasEdman", 501, minutes_before=60, head="9" * 40),
                       _confirm("TobiasEdman", 502, minutes_before=5))
    allowed, failures, snapshot = github["land"]()
    assert (allowed, failures) == (True, [])
    assert snapshot["people"]["landing"]["director"] == "TobiasEdman"


def _verdict_comment(comment_id: int, login: str, *, minutes_before: int, head: str = HEAD) -> dict:
    line = (f"VERDICT PASS {WO} head={head} baseRefName=main base={BASE} "
            "reviewer=claude author=codex")
    return _comment(comment_id, login, line, at=NOW - timedelta(minutes=minutes_before))


@pytest.mark.parametrize("started_by", ["agent-verdict", "roster-review"])
def test_a_confirmation_after_review_of_the_head_started_binds_no_one(github, started_by) -> None:
    """The brief: the directing person confirms before review, not merely
    before the approval."""
    if started_by == "agent-verdict":
        github["comments"](_verdict_comment(400, "multi-agentic-coordinator[bot]", minutes_before=20),
                           _confirm("TobiasEdman", minutes_before=10))
    else:
        early = _review(login="TobiasEdman", id=REVIEW_ID - 1, state="COMMENTED", body="Looking",
                        html_url=REVIEW_URL.replace(str(REVIEW_ID), str(REVIEW_ID - 1)),
                        submitted_at=_iso(NOW - timedelta(minutes=20)))
        github["reviews"] = [early, github["review"]]
        github["comments"](_confirm("TobiasEdman", minutes_before=10))
    allowed, failures, snapshot = github["land"]()
    assert not allowed and failures == ["landing-approval"]
    assert snapshot["people"]["landing"]["director"] is None


def test_review_of_another_head_or_by_an_outsider_does_not_start_review(github) -> None:
    outsider = _review(login="outsider", id=REVIEW_ID - 1, state="COMMENTED", body="drive-by",
                       html_url=REVIEW_URL.replace(str(REVIEW_ID), str(REVIEW_ID - 1)),
                       submitted_at=_iso(NOW - timedelta(minutes=30)))
    github["reviews"] = [outsider, github["review"]]
    github["comments"](_verdict_comment(400, "multi-agentic-coordinator[bot]", minutes_before=20,
                                        head="9" * 40),
                       _verdict_comment(401, "outsider", minutes_before=20),
                       _confirm("TobiasEdman", minutes_before=10))
    allowed, failures, _ = github["land"]()
    assert (allowed, failures) == (True, [])


def test_a_confirmation_in_the_approvals_second_binds_no_one(github) -> None:
    same_second = _comment(501, "TobiasEdman", f"CONFIRM {WO} head={HEAD} directed-by=TobiasEdman",
                           at=NOW - timedelta(minutes=2))
    assert same_second["created_at"] == github["review"]["submitted_at"]
    github["comments"](same_second)
    allowed, failures, _ = github["land"]()
    assert not allowed and failures == ["landing-approval"]
