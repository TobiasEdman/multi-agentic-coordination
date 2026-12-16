"""Regression tests for the findings of the gate and adversarial reviews of
hc-phase1 at 4212ded. Each test names the finding it guards. The gate runs
with its real base reader over git objects wherever a roster matters."""

# ruff: noqa: F811 - pytest fixtures imported from other test modules

from __future__ import annotations

import pytest

from agentic_task import comms_protocol as cp
from tests.test_comms_protocol import (  # noqa: F401 - jit_sources is a fixture
    BASE,
    CRED,
    HEAD,
    LIVE,
    WO,
    _moved_sources,
    _verdict,
    jit_sources,
)
from tests.test_people import OWNER, SECOND, FakeGitStore, _roster
from tests.test_review_dispatch import repo  # noqa: E402,F401 - fixture

pytestmark = pytest.mark.real_base_roster
REPO = WO.split("#")[0]
_REAL_PROTECTED_BASE_ROSTER = cp.protected_base_roster


def git_backed_rosters(monkeypatch, rosters: dict, *, agents_md: bytes | dict | None = None,
                       reviews: list | None = None, head_files: list | None = None) -> FakeGitStore:
    """Serve each base SHA's roster (or none) as git objects to the gate's
    real base reader, an optional AGENTS.md (the tier) and the pull
    request's reviews; everything else goes to the surrounding fake."""
    store = FakeGitStore(REPO)
    for sha, roster in rosters.items():
        files = {"README.md": b"x"}
        tier_file = agents_md.get(sha) if isinstance(agents_md, dict) else agents_md
        if tier_file is not None:
            files["AGENTS.md"] = tier_file
        if roster is not None:
            files[".agents/people.json"] = roster
        made = store.commit(files)
        store.objects[("commits", sha)] = dict(store.objects[("commits", made)], sha=sha)
    inner = cp._gh_json

    def gh(args):
        if args and args[0] == "api":
            path = args[-1] if "--paginate" in args else args[1]
            git = f"repos/{REPO}/git/"
            if path.startswith(git):
                kind, _, sha = path[len(git):].partition("/")
                if (kind, sha) in store.objects:
                    return store.objects[(kind, sha)]
            if path.startswith(f"repos/{REPO}/pulls/47/reviews?"):
                return [list(reviews or [])]
            if path == f"repos/{REPO}/compare/{BASE}...{HEAD}":
                # The reviewed head's diff; by default the same files the
                # pull request lists.
                if head_files is not None:
                    return {"files": list(head_files)}
                pages = inner(["api", "--paginate", "--slurp",
                               f"repos/{REPO}/pulls/47/files?per_page=100"])
                return {"files": [entry for page in pages for entry in page]}
        return inner(args)

    monkeypatch.setattr(cp, "_gh_json", gh)
    monkeypatch.setattr(cp, "protected_base_roster", _REAL_PROTECTED_BASE_ROSTER)
    return store


def _agent_route(monkeypatch):
    monkeypatch.setattr(cp, "authenticate_runtime", lambda *a, **k: None)
    monkeypatch.setattr(cp, "verify_durable_verdict", lambda verdict: None)
    monkeypatch.setattr(cp, "authenticated_gates", lambda work_object: [])
    return cp.merge_gate_reading(_verdict(), CRED, None)


# ---------------------------------------------------------- Gate H2 / Adversarial H1


@pytest.mark.parametrize("reviewed", ["one-person", "no-roster"])
def test_an_agent_pass_reviewed_under_one_person_does_not_land_after_a_second_joins(
    monkeypatch, jit_sources, reviewed,
):
    """The agent PASS was recorded on a base with one person (or none); main
    then added a second person. Carried forward, it landed with no person's
    approval. P is now the larger roster, and the change itself refuses."""
    before = _roster(OWNER) if reviewed == "one-person" else None
    git_backed_rosters(monkeypatch, {BASE: before, LIVE: _roster(OWNER, SECOND)})
    _moved_sources(jit_sources)
    allowed, failures, jit = _agent_route(monkeypatch)
    assert jit["base_sha"] == LIVE and jit["base_carry_forward"]["to"] == LIVE
    assert (jit["people"]["reviewed_size"], jit["people"]["live_size"]) == (
        1 if reviewed == "one-person" else 0, 2)
    assert not allowed and failures == ["roster-changed", "landing-approval"]


def test_a_shrinking_roster_is_refused_as_a_change(monkeypatch, jit_sources):
    git_backed_rosters(monkeypatch, {BASE: _roster(OWNER, SECOND), LIVE: _roster(OWNER)})
    _moved_sources(jit_sources)
    allowed, failures, _ = _agent_route(monkeypatch)
    assert not allowed and failures == ["roster-changed", "landing-approval"]


def test_two_people_on_both_bases_refuse_the_agent_pass_without_a_change(monkeypatch, jit_sources):
    git_backed_rosters(monkeypatch, {BASE: _roster(OWNER, SECOND), LIVE: _roster(OWNER, SECOND)})
    _moved_sources(jit_sources)
    allowed, failures, _ = _agent_route(monkeypatch)
    assert not allowed and failures == ["landing-approval"]


def test_no_roster_to_a_roster_of_one_keeps_todays_rule(monkeypatch, jit_sources):
    git_backed_rosters(monkeypatch, {BASE: None, LIVE: _roster(OWNER)})
    _moved_sources(jit_sources)
    allowed, failures, jit = _agent_route(monkeypatch)
    assert jit["people"]["unchanged"] is False and jit["people"]["size"] == 1
    assert (allowed, failures) == (True, [])


# ------------------------------------------------------- Gate M1 / Adversarial M1

from datetime import timedelta  # noqa: E402

from tests import test_people_landing as tpl  # noqa: E402
from tests.test_people_landing import github  # noqa: E402,F401 - fixture

THIRD = {"login": "thirdperson", "role": "member", "binding": "confirm"}
BLOCK_LINE = tpl.LINE.replace("VERDICT PASS", "VERDICT BLOCK")


def _later_review(review_id: int, login: str, state: str, body: str, minutes_after: int = 1) -> dict:
    return dict(tpl._review(login), id=review_id, state=state, body=body,
                html_url=f"https://github.com/{REPO}/pull/47#pullrequestreview-{review_id}",
                submitted_at=tpl._iso(tpl.NOW - timedelta(minutes=2) + timedelta(minutes=minutes_after)))


def test_the_approver_withdrawing_with_request_changes_refuses(github):
    github["comments"](tpl._confirm("TobiasEdman"))
    github["reviews"] = [github["review"],
                         _later_review(9002, "highlunder", "CHANGES_REQUESTED", "Wait, this is wrong.")]
    allowed, failures, snapshot = github["land"]()
    assert not allowed and failures == ["review-objection"]
    assert snapshot["people"]["objections"] == ["highlunder requests changes"]


def test_another_roster_person_requesting_changes_refuses(github):
    github["base_roster"] = _roster(OWNER, SECOND, THIRD)
    github["comments"](tpl._confirm("TobiasEdman"))
    github["reviews"] = [github["review"],
                         _later_review(9003, "thirdperson", "CHANGES_REQUESTED", "Not yet.")]
    allowed, failures, _ = github["land"]()
    assert not allowed and failures == ["review-objection"]


@pytest.mark.parametrize("state", ["CHANGES_REQUESTED", "COMMENTED"])
def test_a_block_line_in_a_roster_persons_review_body_refuses(github, state):
    github["base_roster"] = _roster(OWNER, SECOND, THIRD)
    github["comments"](tpl._confirm("TobiasEdman"))
    github["reviews"] = [github["review"], _later_review(9003, "thirdperson", state, BLOCK_LINE)]
    with pytest.raises(cp.ProtocolError, match="BLOCK"):
        github["land"]()


def test_the_directors_own_block_review_refuses(github):
    github["comments"](tpl._confirm("TobiasEdman"))
    github["reviews"] = [github["review"],
                         _later_review(9002, "TobiasEdman", "CHANGES_REQUESTED", BLOCK_LINE)]
    with pytest.raises(cp.ProtocolError, match="BLOCK"):
        github["land"]()


def test_a_request_withdrawn_by_a_later_approval_no_longer_objects(github):
    github["comments"](tpl._confirm("TobiasEdman"))
    early = _later_review(9000, "highlunder", "CHANGES_REQUESTED", "First pass: fix X.", minutes_after=-5)
    github["reviews"] = [early, github["review"]]
    allowed, failures, _ = github["land"]()
    assert (allowed, failures) == (True, [])


def test_a_dismissed_request_or_an_outsiders_request_does_not_object(github):
    github["comments"](tpl._confirm("TobiasEdman"))
    github["reviews"] = [github["review"],
                         _later_review(9004, "TobiasEdman", "DISMISSED", "old request"),
                         _later_review(9005, "outsider", "CHANGES_REQUESTED", BLOCK_LINE)]
    allowed, failures, _ = github["land"]()
    assert (allowed, failures) == (True, [])


def test_the_cited_approval_must_be_the_approvers_latest_decision(github):
    github["comments"](tpl._confirm("TobiasEdman"))
    github["reviews"] = [github["review"],
                         _later_review(9006, "highlunder", "APPROVED", tpl.LINE)]
    allowed, failures, snapshot = github["land"]()
    assert not allowed and failures == ["review-objection"]
    assert snapshot["people"]["objections"] == [
        "highlunder approved again after the cited approval"]


# -------------------------------------------------- Adversarial M2 / gate L2


def _gate_comment(comment_id: int, login: str, body: str) -> dict:
    at = tpl._iso(tpl.NOW - timedelta(minutes=30 - comment_id))
    return {"id": comment_id, "user": {"login": login, "type": "User"}, "body": body,
            "created_at": at, "updated_at": at, "performed_via_github_app": None}


@pytest.fixture
def two_people(monkeypatch):
    monkeypatch.setattr(cp, "principals_for",
                        lambda repo, base_sha=None, **kw: ("TobiasEdman", "highlunder"))


def test_only_the_person_who_set_a_hold_can_clear_it(monkeypatch, two_people):
    comments = [_gate_comment(1, "highlunder", f"GATE declared hold-1 {WO} by human"),
                _gate_comment(2, "TobiasEdman", f"GATE cleared hold-1 {WO} by human")]
    monkeypatch.setattr(cp, "_gh_json_all", lambda path: comments)
    with pytest.raises(cp.ProtocolError, match="only its declarer"):
        cp.authenticated_gates(WO)  # the other person's clear does not count; it refuses
    comments[1] = _gate_comment(2, "highlunder", f"GATE cleared hold-1 {WO} by human")
    assert cp.authenticated_gates(WO) == []
    monkeypatch.setattr(cp, "_gh_json_all", lambda path: comments[:1])
    assert cp.authenticated_gates(WO) == ["hold-1"]


def test_the_owners_hold_counts_even_if_a_roster_omits_the_owner(monkeypatch):
    monkeypatch.setattr(cp, "principals_for",
                        lambda repo, base_sha=None, **kw: ("highlunder", "thirdperson"))
    comments = [_gate_comment(1, "TobiasEdman", f"GATE declared hold-2 {WO} by human")]
    monkeypatch.setattr(cp, "_gh_json_all", lambda path: comments)
    assert cp.authenticated_gates(WO) == ["hold-2"]


def test_with_one_person_a_hold_is_set_and_cleared_as_before(monkeypatch):
    monkeypatch.setattr(cp, "principals_for",
                        lambda repo, base_sha=None, **kw: ("TobiasEdman",))
    comments = [_gate_comment(1, "TobiasEdman", f"GATE declared hold-3 {WO} by human"),
                _gate_comment(2, "TobiasEdman", f"GATE cleared hold-3 {WO} by human")]
    monkeypatch.setattr(cp, "_gh_json_all", lambda path: comments)
    assert cp.authenticated_gates(WO) == []


# ------------------------------------------------------------ Gate M3 and M4


def test_snapshot_without_a_roster_records_the_owner_only(monkeypatch, jit_sources):
    """Moved here from test_people_rule.py, where the autouse stand-in made it
    say nothing about the read: this runs the real base reader."""
    git_backed_rosters(monkeypatch, {BASE: None})
    reads: list[str] = []
    inner = cp._gh_json
    monkeypatch.setattr(cp, "_gh_json", lambda args: reads.append(args[-1]) or inner(args))
    people = cp.gh_jit_snapshot(_verdict(), "codex", [])["people"]
    assert (people["size"], people["logins"], people["unchanged"]) == (0, ["TobiasEdman"], True)
    assert f"repos/{REPO}/git/commits/{BASE}" in reads  # the absence was read, not assumed


@pytest.mark.parametrize("roster", [None, _roster(OWNER)], ids=["no-roster", "roster-of-one"])
def test_the_agent_route_lands_as_before_through_the_real_reader(monkeypatch, jit_sources, roster):
    reads: list[str] = []
    git_backed_rosters(monkeypatch, {BASE: roster})
    inner = cp._gh_json
    monkeypatch.setattr(cp, "_gh_json", lambda args: reads.append(args[-1]) or inner(args))
    allowed, failures, jit = _agent_route(monkeypatch)
    assert (allowed, failures) == (True, [])
    assert jit["people"]["size"] == (0 if roster is None else 1)
    assert f"repos/{REPO}/git/commits/{BASE}" in reads  # the roster was really read


def test_the_agent_route_refuses_through_the_real_reader_with_two_people(monkeypatch, jit_sources):
    git_backed_rosters(monkeypatch, {BASE: _roster(OWNER, SECOND)})
    allowed, failures, _ = _agent_route(monkeypatch)
    assert not allowed and failures == ["landing-approval"]


def test_a_second_persons_block_before_the_approval_still_refuses(github):
    """Gate M4: the BLOCK comment's id is far below the approval review's id.
    Review and comment ids are different sequences, so neither scan may skip
    it by id."""
    github["comments"](
        tpl._confirm("TobiasEdman", 501, minutes_before=10),
        tpl._comment(100, "highlunder", BLOCK_LINE, at=tpl.NOW - timedelta(minutes=5)),
    )
    with pytest.raises(cp.ProtocolError, match="BLOCK"):
        github["land"]()


def test_a_coordinator_block_before_a_review_carrier_counts_in_the_snapshot(github):
    """The JIT scan itself counts a canonical BLOCK whose comment id is below
    the review carrier's id (it compared the two sequences before)."""
    block = dict(tpl._comment(100, "multi-agentic-coordinator[bot]",
                              BLOCK_LINE.replace("reviewer=human", "reviewer=claude"),
                              at=tpl.NOW - timedelta(minutes=5)),
                 user={"login": "multi-agentic-coordinator[bot]", "type": "Bot"})
    github["comments"](tpl._confirm("TobiasEdman"), block)
    verdict = cp.human_approval_verdict(WO, tpl.REVIEW_URL)
    assert int(tpl.REVIEW_URL.rsplit("-", 1)[1]) > 100
    assert cp.gh_jit_snapshot(verdict, "codex", [])["later_blocks"] == 1


def test_a_second_persons_block_seen_only_by_the_history_read_still_refuses(github, monkeypatch):
    """The human route reads the comment history again after the snapshot; a
    BLOCK only that read sees (posted between the reads) must still refuse,
    which needs the roster's objectors in that scan too (gate mutant OM2)."""
    confirm = tpl._confirm("TobiasEdman", 501, minutes_before=10)
    block = tpl._comment(100, "highlunder", BLOCK_LINE, at=tpl.NOW - timedelta(minutes=5))
    github["comments"](confirm)
    reads = {"comments": 0}
    inner = cp._gh_json

    def gh(args):
        if args and args[0] == "api" and args[-1].startswith(f"repos/{REPO}/issues/47/comments"):
            reads["comments"] += 1
            if reads["comments"] >= 3:  # gates, snapshot, then the history scan
                github["sources"]["comments"] = [[confirm, block]]
        return inner(args)

    monkeypatch.setattr(cp, "_gh_json", gh)
    with pytest.raises(cp.ProtocolError, match="BLOCK"):
        github["land"]()
    assert reads["comments"] == 3


# --------------------------------------------- Owner's answer: T2 relief


def _tier(n: int) -> bytes:
    return f"# AGENTS.md\n\n- **Cooperation tier:** {n} — name\n".encode()


DOCS = [[{"filename": "docs/people.md"}, {"filename": "README.md", "previous_filename": "OLD.md"}]]
CODE = [[{"filename": "docs/people.md"}, {"filename": "src/agentic_task/people.py"}]]


@pytest.mark.parametrize("tier, files, expected", [
    (2, DOCS, (True, [])),
    (3, DOCS, (False, ["landing-approval"])),
    (2, CODE, (False, ["landing-approval"])),
    (1, DOCS, (False, ["landing-approval"])),
    (None, DOCS, (False, ["landing-approval"])),  # an undeclared tier gets no relief
], ids=["t2-docs", "t3-docs", "t2-code", "t1-docs", "undeclared-docs"])
def test_t2_documentation_lands_on_an_independent_review(monkeypatch, jit_sources, tier, files, expected):
    git_backed_rosters(monkeypatch, {BASE: _roster(OWNER, SECOND)},
                       agents_md=None if tier is None else _tier(tier))
    jit_sources["pull_files"] = files
    allowed, failures, jit = _agent_route(monkeypatch)
    assert (allowed, failures) == expected
    assert jit["people"]["tier"] == (3 if tier is None else tier)


def test_t2_relief_still_honours_a_persons_request_for_changes(monkeypatch, jit_sources):
    request = dict(tpl._review("highlunder"), state="CHANGES_REQUESTED", body="No.")
    git_backed_rosters(monkeypatch, {BASE: _roster(OWNER, SECOND)}, agents_md=_tier(2),
                       reviews=[request])
    jit_sources["pull_files"] = DOCS
    allowed, failures, _ = _agent_route(monkeypatch)
    assert not allowed and failures == ["review-objection"]


def test_the_tier_comes_from_the_protected_base_not_the_pull_request(monkeypatch, jit_sources):
    """The pull request's own AGENTS.md says tier 2; the base and live base
    say 3. A tier read anywhere but the bases would grant the relief."""
    from tests.test_comms_protocol import HEAD

    git_backed_rosters(monkeypatch, {BASE: _roster(OWNER, SECOND), LIVE: _roster(OWNER, SECOND),
                                     HEAD: _roster(OWNER, SECOND)},
                       agents_md={BASE: _tier(3), LIVE: _tier(3), HEAD: _tier(2)})
    jit_sources["pull_files"] = [[{"filename": "AGENTS.md"}, {"filename": "docs/x.md"}]]
    allowed, failures, _ = _agent_route(monkeypatch)
    assert not allowed and failures == ["landing-approval"]
    jit_sources["pull_files"] = DOCS
    allowed, failures, jit = _agent_route(monkeypatch)
    assert jit["people"]["tier"] == 3 and not allowed and failures == ["landing-approval"]


def test_a_tier_lowered_on_one_base_only_gives_no_relief(monkeypatch, jit_sources):
    git_backed_rosters(monkeypatch, {BASE: _roster(OWNER, SECOND), LIVE: _roster(OWNER, SECOND)},
                       agents_md={BASE: _tier(2), LIVE: _tier(3)})
    _moved_sources(jit_sources)
    jit_sources["pull_files"] = DOCS
    allowed, failures, jit = _agent_route(monkeypatch)
    assert jit["people"]["tier"] == 3 and failures == ["landing-approval"]


def test_t2_relief_is_not_a_route_for_the_directing_persons_own_approval(github):
    github["agents_md"] = _tier(2)
    github["sources"]["pull_files"] = DOCS
    github["review"] = tpl._review(login="TobiasEdman")
    github["comments"](tpl._confirm("TobiasEdman"))
    allowed, failures, snapshot = github["land"]()
    assert snapshot["people"]["tier"] == 2 and snapshot["people"]["docs_only"] is True
    assert not allowed and failures == ["landing-approval"]


# ------------------------------- Owner's answer: V is probed for each session


def test_the_dispatch_record_shows_the_vendor_probe_it_used(tmp_path, request):
    """A headless run records which declared vendors' commands its session's
    PATH holds, and the V that gives; none of them is run by the probe."""
    import json
    from pathlib import Path

    from agentic_task import review_dispatch as rd
    from tests.test_people import stub_path
    from tests.test_review_dispatch import PASS_TEXT, FakeGitHub, FakeRunner, _context, _row

    repo = request.getfixturevalue("repo")
    path = stub_path(tmp_path / "session-bin", "claude")
    github = FakeGitHub(repo)
    context = _context(repo, FakeRunner(PASS_TEXT), github,
                       environment={"HOME": str(repo.home), "PATH": path})
    rows = rd.dispatch(context, rows=[_row(repo)])
    assert rows[0]["state"] == "posted", rows
    attempt = json.loads(Path(rows[0]["journal"]).read_text())["attempts"][0]
    assert attempt["vendor_probe"] == {
        "runtimes": {"claude": "on-path", "codex": "not-on-path"},
        "vendors": ["anthropic"], "V": 1,
    }
    assert not (tmp_path / "session-bin" / "RAN").exists()


# ------------------------------------------------------------- Lows (fix 8)


def test_the_plain_gate_reads_the_people_of_the_pull_requests_base_branch(monkeypatch):
    """Gate L3: a pull request to a release branch is judged by that branch's
    roster, not the default branch's."""
    store = FakeGitStore(REPO)
    release_tip = store.commit({".agents/people.json": _roster(OWNER, SECOND)})
    store.tip = store.commit({".agents/people.json": _roster(OWNER)})  # main
    reads: list[str] = []

    def gh(args):
        path = args[1]
        reads.append(path)
        if path == f"repos/{REPO}/pulls/47":
            return {"base": {"ref": "release/1", "repo": {"full_name": REPO}}}
        if path == f"repos/{REPO}/git/ref/heads/release%2F1":
            return {"ref": "refs/heads/release/1", "object": {"type": "commit", "sha": release_tip}}
        return store.gh_json(args)

    monkeypatch.setattr(cp, "_gh_json", gh)
    monkeypatch.setattr(cp, "protected_base_roster", _REAL_PROTECTED_BASE_ROSTER)
    hold = _gate_comment(1, "highlunder", f"GATE declared hold-4 {WO} by human")
    monkeypatch.setattr(cp, "_gh_json_all", lambda path: [hold])
    assert cp.authenticated_gates(WO) == ["hold-4"]  # highlunder is on release/1's roster
    assert f"repos/{REPO}" not in reads  # the default branch was never consulted


def test_an_unscoped_grant_trusts_only_the_fixed_owner(monkeypatch):
    """Gate L1 / adversarial L2: an unscoped grant whose evidence lives in a
    repository the grantor controls no longer verifies against that
    repository's roster."""
    from tests.test_comms_protocol import NOW as CP_NOW
    from tests.test_comms_protocol import _authority

    store = FakeGitStore("evil/x")
    store.tip = store.commit({".agents/people.json": _roster(
        {"login": "evil", "role": "owner", "binding": "confirm"})})
    evidence = "https://github.com/evil/x/issues/1#issuecomment-5"
    grant = _authority("principal-direct")
    grant["channel_evidence"] = {"channel": "github", "ref": evidence, "principal": "evil"}
    comment = {"id": 5, "body": "GRANT allow merge to claude", "html_url": evidence,
               "issue_url": "https://api.github.com/repos/evil/x/issues/1",
               "user": {"login": "evil"}, "created_at": grant["granted_at"],
               "updated_at": grant["granted_at"]}
    monkeypatch.setattr(cp, "_gh_json", lambda args: comment if args[1].endswith(
        "/issues/comments/5") else store.gh_json(args))
    monkeypatch.setattr(cp, "_gh_json_all", lambda path: [])
    monkeypatch.setattr(cp, "protected_base_roster", _REAL_PROTECTED_BASE_ROSTER)
    with pytest.raises(cp.ProtocolError, match="not a trusted principal"):
        cp._verify_principal_grant(grant)
    allowed, _ = cp.evaluate_authority([grant], "merge", "claude", CP_NOW)
    assert not allowed


@pytest.mark.parametrize("trailer", [
    "Requested‐by: highlunder",   # U+2010 hyphen
    "Requested by: highlunder",
    "Requested-by： highlunder",   # fullwidth colon
    "requested_by: highlunder",
    "Requested-by: highlunder",
])
def test_a_trailer_naming_the_approver_refuses_however_it_is_spelled(github, trailer):
    """Adversarial L1: the contradiction could be dodged by spelling."""
    github["comments"](tpl._confirm("TobiasEdman"))
    github["commits"] = [tpl._commit(f"Do a thing\n\n{trailer}\n")]
    allowed, failures, _ = github["land"]()
    assert not allowed and failures == ["landing-approval"]


def test_a_principal_mapped_to_no_person_is_not_another_person():
    """Gate L9: people_of None used to become the pseudo-person 'None'."""
    from agentic_task.approval import ApprovalEngine, Role
    from tests.test_approval import identity, worker

    engine = ApprovalEngine((worker("w", Role.CORRECTNESS),), selection_secret=b"s" * 32,
                            people_rule=cp.PeopleRule(people=2, vendors=1),
                            people_of={"writer": "alice", "reviewer": None, "other": " "})
    assert engine._people_of == {"writer": "alice"}
    a, b = identity("writer"), identity("reviewer")
    assert not engine._independent_of(a, b)


def test_a_tree_listing_a_name_twice_refuses(monkeypatch):
    store = FakeGitStore(REPO)
    base = store.commit({".agents/people.json": _roster(OWNER)})
    tree = store.objects[("trees", store.objects[("commits", base)]["tree"]["sha"])]
    tree["tree"].append(dict(tree["tree"][0]))
    monkeypatch.setattr(cp, "_gh_json", store.gh_json)
    with pytest.raises(cp.ProtocolError, match="more than once"):
        cp.read_base_file(REPO, base, cp.PEOPLE_PATH)


def test_a_directory_entry_with_a_file_mode_refuses(monkeypatch):
    store = FakeGitStore(REPO)
    base = store.commit({".agents/people.json": _roster(OWNER)})
    tree = store.objects[("trees", store.objects[("commits", base)]["tree"]["sha"])]
    [agents] = [entry for entry in tree["tree"] if entry["path"] == ".agents"]
    agents["mode"] = "100644"
    monkeypatch.setattr(cp, "_gh_json", store.gh_json)
    with pytest.raises(cp.ProtocolError, match="not a directory"):
        cp.read_base_file(REPO, base, cp.PEOPLE_PATH)



# ------------------------------------------------------------- Fix round 2


def test_dismissing_the_approvers_withdrawal_does_not_revive_the_approval(github):
    """Adversarial round 2, M1: the approver withdraws with Request changes,
    the directing person dismisses that review, and the earlier approval
    landed again."""
    github["comments"](tpl._confirm("TobiasEdman"))
    github["reviews"] = [github["review"],
                         _later_review(9002, "highlunder", "DISMISSED", "Wait, this is wrong.")]
    allowed, failures, snapshot = github["land"]()
    assert not allowed and failures == ["review-objection"]
    assert snapshot["people"]["objections"] == [
        "highlunder withdrew after the cited approval (dismissed)"]


def test_another_persons_dismissed_request_still_decides_nothing(github):
    github["base_roster"] = _roster(OWNER, SECOND, THIRD)
    github["comments"](tpl._confirm("TobiasEdman"))
    github["reviews"] = [github["review"],
                         _later_review(9003, "thirdperson", "DISMISSED", "stale request")]
    assert github["land"]()[:2] == (True, [])


def test_a_request_for_changes_on_an_earlier_head_still_blocks(github):
    """Gate round 2, L3: a request for changes stands across pushes."""
    earlier = dict(_later_review(9000, "TobiasEdman", "CHANGES_REQUESTED", "Fix X first.",
                                 minutes_after=-10), commit_id="9" * 40)
    github["comments"](tpl._confirm("TobiasEdman"))
    github["reviews"] = [earlier, github["review"]]
    allowed, failures, _ = github["land"]()
    assert not allowed and failures == ["review-objection"]


PERSON_BLOCK = BLOCK_LINE.replace("author=codex", "author=claude")


def _agent_route_with_carrier(monkeypatch, carrier_id: int):
    monkeypatch.setattr(cp, "authenticate_runtime", lambda *a, **k: None)
    monkeypatch.setattr(cp, "verify_durable_verdict", lambda verdict: None)
    monkeypatch.setattr(cp, "authenticated_gates", lambda work_object: [])
    verdict = _verdict(durable_ref=f"https://github.com/{REPO}/pull/47#issuecomment-{carrier_id}")
    return cp.merge_gate_reading(verdict, CRED, None)


@pytest.mark.parametrize("block_id", [100, 600], ids=["before-the-pass", "after-the-pass"])
def test_a_persons_block_refuses_the_t2_relief_whenever_it_was_posted(monkeypatch, jit_sources,
                                                                       block_id):
    """Gate round 2, M1: under the T2 relief an agent PASS stands in for the
    second person; a BLOCK that person posted before the PASS (id 100 below
    the carrier's 500) was skipped by id."""
    git_backed_rosters(monkeypatch, {BASE: _roster(OWNER, SECOND)}, agents_md=_tier(2))
    jit_sources["pull_files"] = DOCS
    jit_sources["comments"] = [[tpl._comment(block_id, "highlunder", PERSON_BLOCK,
                                             at=tpl.NOW - timedelta(minutes=10))]]
    with pytest.raises(cp.ProtocolError, match="BLOCK"):
        _agent_route_with_carrier(monkeypatch, 500)


def test_an_older_coordinator_block_keeps_its_ordering_on_the_relief_route(monkeypatch, jit_sources):
    """Only people's BLOCKs are scanned from the first comment: an earlier
    Coordinator BLOCK on the tuple is outranked by the later PASS, as before."""
    git_backed_rosters(monkeypatch, {BASE: _roster(OWNER, SECOND)}, agents_md=_tier(2))
    jit_sources["pull_files"] = DOCS
    coordinator = dict(tpl._comment(100, "multi-agentic-coordinator[bot]",
                                    BLOCK_LINE.replace("reviewer=human", "reviewer=codex")
                                    .replace("author=codex", "author=claude"),
                                    at=tpl.NOW - timedelta(minutes=10)),
                       user={"login": "multi-agentic-coordinator[bot]", "type": "Bot"})
    jit_sources["comments"] = [[coordinator]]
    assert _agent_route_with_carrier(monkeypatch, 500)[:2] == (True, [])



@pytest.mark.parametrize("files", [
    [[{"filename": ".claude/agents/security-reviewer.md"}, {"filename": "docs/conf.py"}]],
    [[{"filename": ".claude/commands/land.md"}, {"filename": ".claude/rules/everywhere.md"}]],
    [[{"filename": "docs/x.py", "previous_filename": "src/x.py"}]],
    [[{"filename": "docs/guide.md", "previous_filename": ".github/guide.md"}]],
], ids=["persona-and-sphinx-conf", "claude-commands-and-rules", "code-renamed-into-docs",
        "renamed-out-of-a-dot-directory"])
def test_t2_relief_never_lands_instructions_or_code_on_an_agent_pass(monkeypatch, jit_sources, files):
    """Both reviews of 30143ec, M2: these counted as documentation and landed
    at T2 with two people on the agent PASS alone."""
    git_backed_rosters(monkeypatch, {BASE: _roster(OWNER, SECOND)}, agents_md=_tier(2))
    jit_sources["pull_files"] = files
    allowed, failures, jit = _agent_route(monkeypatch)
    assert jit["people"]["docs_only"] is False
    assert not allowed and failures == ["landing-approval"]



@pytest.mark.parametrize("reviewed, live", [(1, 2), (2, 1), (0, 2), (2, 0), (2, 3), (3, 2), (2, 2)])
def test_the_relief_needs_both_bases_to_declare_t2(monkeypatch, jit_sources, reviewed, live):
    """Both reviews of 30143ec, L1: "the higher tier counts" granted the
    relief when one base declared T0 or T1 beside T2."""
    git_backed_rosters(monkeypatch, {BASE: _roster(OWNER, SECOND), LIVE: _roster(OWNER, SECOND)},
                       agents_md={BASE: _tier(reviewed), LIVE: _tier(live)})
    _moved_sources(jit_sources)
    jit_sources["pull_files"] = DOCS
    allowed, failures, jit = _agent_route(monkeypatch)
    if (reviewed, live) == (2, 2):
        assert (allowed, failures, jit["people"]["tier"]) == (True, [], 2)
    else:
        assert jit["people"]["tier"] == 3 and failures == ["landing-approval"]



# -------------------------------- Round 2, low (b): logins ignore case


CASED = dict(SECOND, login="HighLunder")  # the roster's spelling; GitHub says "highlunder"


def test_a_case_variant_roster_login_keeps_that_persons_request_for_changes(monkeypatch, jit_sources):
    """Gate round 2, L4 / adversarial L3: the request was silently dropped."""
    request = dict(tpl._review("highlunder"), state="CHANGES_REQUESTED", body="No.")
    git_backed_rosters(monkeypatch, {BASE: _roster(OWNER, CASED)}, agents_md=_tier(2), reviews=[request])
    jit_sources["pull_files"] = DOCS
    allowed, failures, jit = _agent_route(monkeypatch)
    assert jit["people"]["objections"] == ["highlunder requests changes"]
    assert not allowed and failures == ["review-objection"]


def test_a_case_variant_roster_login_keeps_that_persons_block(monkeypatch, jit_sources):
    git_backed_rosters(monkeypatch, {BASE: _roster(OWNER, CASED)}, agents_md=_tier(2))
    jit_sources["pull_files"] = DOCS
    jit_sources["comments"] = [[tpl._comment(100, "highlunder", PERSON_BLOCK,
                                             at=tpl.NOW - timedelta(minutes=10))]]
    with pytest.raises(cp.ProtocolError, match="BLOCK"):
        _agent_route_with_carrier(monkeypatch, 500)


def test_a_case_variant_roster_login_approves_as_that_person(github):
    github["base_roster"] = _roster(OWNER, CASED)
    github["comments"](tpl._confirm("TobiasEdman"))
    assert github["land"]()[:2] == (True, [])


def test_one_account_under_two_spellings_is_one_person(github):
    github["review"] = tpl._review(login="tobiasedman")  # approves under another case
    github["comments"](tpl._confirm("TobiasEdman"))
    allowed, failures, _ = github["land"]()
    assert not allowed and failures == ["landing-approval"]


def test_login_membership_ignores_case():
    assert "HIGHLUNDER" in cp.Logins(("highlunder",)) and None not in cp.Logins(("x",))
    assert cp.Logins(("a",)) == ("a",)



# ------------------------- Round 2, low (d): the reviewed head's file list


def test_documentation_only_is_decided_on_the_reviewed_heads_diff(monkeypatch, jit_sources):
    """Gate round 2, L6: the pull request's live list can show a docs-only head
    pushed between reads; the reviewed head's diff, read by SHA, decides."""
    git_backed_rosters(monkeypatch, {BASE: _roster(OWNER, SECOND)}, agents_md=_tier(2),
                       head_files=[{"filename": "docs/a.md"}, {"filename": "src/agentic_task/x.py"}])
    jit_sources["pull_files"] = DOCS  # what the live listing says
    allowed, failures, jit = _agent_route(monkeypatch)
    assert jit["people"]["docs_only"] is False and failures == ["landing-approval"]


def test_a_truncated_reviewed_diff_is_not_documentation_only(monkeypatch, jit_sources):
    git_backed_rosters(monkeypatch, {BASE: _roster(OWNER, SECOND)}, agents_md=_tier(2),
                       head_files=[{"filename": f"docs/{n}.md"} for n in range(300)])
    allowed, failures, jit = _agent_route(monkeypatch)
    assert jit["people"]["docs_only"] is False and failures == ["landing-approval"]



def test_a_pending_review_by_the_person_running_the_gate_is_ignored(github):
    """Gate round 2, L5: GitHub lists the reading user's own PENDING review
    without submitted_at, which refused with "timestamp missing"."""
    pending = dict(tpl._review("TobiasEdman"), id=999, state="PENDING", body="draft")
    pending.pop("submitted_at")
    github["reviews"] = [github["review"], pending]
    github["comments"](tpl._confirm("TobiasEdman"))
    assert github["land"]()[:2] == (True, [])



# ------------------------------------------------------------- Fix round 3


def test_t2_relief_never_lands_a_docs_dependency_manifest(monkeypatch, jit_sources):
    """Both reviews of 91582ab, M1: docs/requirements.txt counted as
    documentation and landed beside a prose edit on an agent PASS alone."""
    git_backed_rosters(monkeypatch, {BASE: _roster(OWNER, SECOND)}, agents_md=_tier(2))
    jit_sources["pull_files"] = [[{"filename": "docs/people.md"},
                                  {"filename": "docs/requirements.txt"}]]
    allowed, failures, jit = _agent_route(monkeypatch)
    assert jit["people"]["docs_only"] is False and failures == ["landing-approval"]


OLD_BASE = "a" * 40


def test_a_persons_block_on_this_head_stands_whatever_base_it_names(monkeypatch, jit_sources):
    """Adversarial review of 91582ab, L1 (attack A): highlunder BLOCKed head H
    while main was at an older base; H was re-reviewed on the current base
    and the T2 relief landed it over that BLOCK."""
    git_backed_rosters(monkeypatch, {BASE: _roster(OWNER, SECOND)}, agents_md=_tier(2))
    jit_sources["pull_files"] = DOCS
    jit_sources["comments"] = [[tpl._comment(
        100, "highlunder", PERSON_BLOCK.replace(f"base={BASE}", f"base={OLD_BASE}"),
        at=tpl.NOW - timedelta(minutes=10))]]
    with pytest.raises(cp.ProtocolError, match="BLOCK"):
        _agent_route_with_carrier(monkeypatch, 500)


@pytest.mark.parametrize("named_base", [BASE, OLD_BASE], ids=["current-base", "older-base"])
def test_a_third_persons_block_on_this_head_refuses_the_human_route(github, named_base):
    """Adversarial review of 91582ab, L1 at P=3: the BLOCK names an older base."""
    github["base_roster"] = _roster(OWNER, SECOND, THIRD)
    block = tpl._comment(100, "thirdperson", BLOCK_LINE.replace(f"base={BASE}", f"base={named_base}"),
                         at=tpl.NOW - timedelta(minutes=5))
    github["comments"](tpl._confirm("TobiasEdman"), block)
    with pytest.raises(cp.ProtocolError, match="BLOCK"):
        github["land"]()


def test_a_review_body_block_naming_the_live_base_refuses_a_carry_forward(monkeypatch, jit_sources):
    """Adversarial L2 of 30143ec, still open at 91582ab: on a T2 carry-forward
    a COMMENTED review whose body BLOCKs the live base was not seen."""
    review = dict(tpl._review("highlunder"), id=9100, state="COMMENTED",
                  body=(f"VERDICT BLOCK {WO} head={HEAD} baseRefName=main base={LIVE} "
                        "reviewer=human author=claude"),
                  html_url=f"https://github.com/{REPO}/pull/47#pullrequestreview-9100")
    git_backed_rosters(monkeypatch, {BASE: _roster(OWNER, SECOND), LIVE: _roster(OWNER, SECOND)},
                       agents_md=_tier(2), reviews=[review])
    _moved_sources(jit_sources)
    jit_sources["pull_files"] = DOCS
    with pytest.raises(cp.ProtocolError, match="BLOCK"):
        _agent_route(monkeypatch)


def test_a_persons_block_on_an_earlier_head_does_not_match_this_head(monkeypatch, jit_sources):
    git_backed_rosters(monkeypatch, {BASE: _roster(OWNER, SECOND)}, agents_md=_tier(2))
    jit_sources["pull_files"] = DOCS
    jit_sources["comments"] = [[tpl._comment(
        100, "highlunder", PERSON_BLOCK.replace(f"head={HEAD}", f"head={'9' * 40}"),
        at=tpl.NOW - timedelta(minutes=10))]]
    assert _agent_route_with_carrier(monkeypatch, 500)[:2] == (True, [])



OWNER_ELSEWHERE = {"login": "highlunder", "role": "owner", "binding": "confirm"}


@pytest.mark.parametrize("block_id", [100, 600], ids=["before-the-pass", "after-the-pass"])
def test_the_fixed_owners_block_counts_even_if_the_roster_omits_the_owner(monkeypatch, jit_sources,
                                                                         block_id):
    """Both reviews of 91582ab, L2: the roster [highlunder (owner), thirdperson]
    left TobiasEdman out of the scan from the first comment."""
    git_backed_rosters(monkeypatch, {BASE: _roster(OWNER_ELSEWHERE, THIRD)}, agents_md=_tier(2))
    jit_sources["pull_files"] = DOCS
    jit_sources["comments"] = [[tpl._comment(block_id, "TobiasEdman", PERSON_BLOCK,
                                             at=tpl.NOW - timedelta(minutes=10))]]
    with pytest.raises(cp.ProtocolError, match="BLOCK"):
        _agent_route_with_carrier(monkeypatch, 500)


# ------------------- Gate review of 91582ab, L5: mixed-case GitHub logins


def test_a_mixed_case_approvers_dismissed_withdrawal_still_refuses(github):
    """TobiasEdman (mixed case, as GitHub spells it) approves highlunder's
    directed change, then withdraws; the withdrawal is dismissed."""
    github["review"] = tpl._review(login="TobiasEdman")
    github["comments"](tpl._confirm("highlunder"))
    assert github["land"]()[:2] == (True, [])  # control: lands without the withdrawal
    github["reviews"] = [github["review"], _later_review(9002, "TobiasEdman", "DISMISSED", "wait")]
    allowed, failures, _ = github["land"]()
    assert not allowed and failures == ["review-objection"]


def test_a_mixed_case_persons_earlier_block_refuses_the_relief(monkeypatch, jit_sources):
    git_backed_rosters(monkeypatch, {BASE: _roster(OWNER, SECOND)}, agents_md=_tier(2))
    jit_sources["pull_files"] = DOCS
    jit_sources["comments"] = [[tpl._comment(100, "TobiasEdman", PERSON_BLOCK,
                                             at=tpl.NOW - timedelta(minutes=10))]]
    with pytest.raises(cp.ProtocolError, match="BLOCK"):
        _agent_route_with_carrier(monkeypatch, 500)
