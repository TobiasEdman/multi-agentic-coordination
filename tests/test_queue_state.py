from __future__ import annotations

import pytest

from agentic_task import queue_state as qs

HEAD = "a" * 40
BASE = "b" * 40
OTHER = "c" * 40


def _pull(**extra):
    pull = {
        "number": 41,
        "headRefName": "agent/te/codex/some-area-slug",
        "headRefOid": HEAD,
        "baseRefName": "main",
        "isDraft": False,
        "files": [{"path": "src/agentic_task/thing.py"}, {"path": "tests/test_thing.py"}],
    }
    pull.update(extra)
    return pull


def _verdict(**extra):
    fields = {
        "decision": "PASS",
        "work_object": "owner/repo#41",
        "head_sha": HEAD,
        "base_ref_name": "main",
        "base_sha": BASE,
        "reviewer_runtime": "claude",
        "author_runtime": "codex",
        "durable_ref": "https://github.com/owner/repo/pull/41#issuecomment-100",
        "durable_ts": "2026-10-05T00:00:00Z",
    }
    fields.update(extra)
    return [(100, qs.Verdict(**fields))]


def _row(**extra):
    kwargs = {
        "default_branch": "main",
        "base_protected": True,
        "base_tip": BASE,
        "verdicts": _verdict(),
        "verdict_verified": True,
        "gate_failures": [],
        "head_contains_base": True,
        "base_paths_changed": None,
    }
    pull = extra.pop("pull", _pull())
    kwargs.update(extra)
    return qs.derive_row(pull, **kwargs)


# --- the ready case, which every other test is a departure from ----------


def test_a_verified_current_pass_with_an_allowing_gate_is_ready():
    row = _row()
    assert row["blockers"] == [] and row["blocker"] is None
    assert row["next_action"] == "integrate"
    # The reviewer is the one the VERDICT names, never one derived from the
    # author: a same-runtime verdict must not be attributed to anybody else.
    assert row["next_owner"] == "claude" and row["author_runtime"] == "codex"


# --- finding 1: live target ref, and unknown ancestry --------------------


def test_unreadable_ancestry_does_not_report_ready():
    """The reviewer's probe. A missing object answers nothing.

    The first revision only appended a blocker when ancestry was definitely
    `False`, so `None` vanished and could reach `integrate`.
    """
    row = _row(head_contains_base=None)
    assert row["next_action"] != "integrate"
    assert row["blocker"] == "ancestry_unreadable"
    assert row["next_owner"] is None


def test_an_unreadable_base_tip_is_its_own_blocker_not_a_stale_base():
    row = _row(base_tip=None)
    assert row["blocker"] == "base_tip_unreadable"
    assert "verdict_base_stale" not in row["blockers"]
    assert row["verdict"]["base_current"] is None


def test_a_branch_that_does_not_contain_the_base_tip_is_behind():
    row = _row(head_contains_base=False)
    assert row["blocker"] == "behind_base"
    assert "bring main into the branch" in row["next_action"]


# --- finding 3: the base BRANCH is part of currency ---------------------


def test_a_verdict_for_another_base_branch_is_not_current():
    """The reviewer's probe. Same SHA, different branch, not the same review.

    A verdict issued against `release` must not read as current on a pull
    request targeting `main` merely because both point at one commit.
    """
    row = _row(verdicts=_verdict(base_ref_name="release"))
    assert row["next_action"] != "integrate"
    assert row["blocker"] == "verdict_base_branch_mismatch"
    assert row["verdict"]["base_branch_matches"] is False


def test_carry_forward_candidacy_also_requires_the_base_branch_to_agree():
    row = _row(
        verdicts=_verdict(base_ref_name="release", base_sha=OTHER),
        base_paths_changed=frozenset({".agents/tasks/0042.json"}),
    )
    assert row["carry_forward_candidate"] is False


# --- finding 4: carrier and role validation -----------------------------


@pytest.mark.parametrize("verified", [False, None])
def test_a_verdict_whose_carrier_did_not_authenticate_is_not_readiness(verified):
    """Syntax is not provenance.

    A canonical line can be typed by anyone. Until the carrier it names is
    fetched and bound, the line establishes nothing about who published it.
    """
    row = _row(verdict_verified=verified)
    assert row["blocker"] == "verdict_unverified"
    assert row["next_action"].startswith("the verdict's carrier did not authenticate")
    assert row["verdict"]["verified"] is verified


def test_a_same_runtime_verdict_is_refused_and_attributed_to_nobody_else():
    """`reviewer=codex author=codex` is not a review, and not Claude's.

    Real `validate_verdict` REJECTS this line, so `verdict_verified` can only
    be False here. An earlier version of this test passed True, which no live
    validation can produce, and therefore never exercised the route that
    actually runs.
    """
    row = _row(
        verdict_verified=False,
        verdicts=_verdict(reviewer_runtime="codex", author_runtime="codex"),
    )
    assert row["blocker"] == "verdict_unverified"
    assert "verdict_not_independent" in row["blockers"]
    # Roles from a rejected line are diagnostic only: the owner comes from the
    # branch, which is evidence independent of the line.
    assert row["verdict"]["roles_trusted"] is False
    assert row["author_runtime"] == "codex" and row["next_owner"] == "claude"


def test_a_rejected_line_cannot_name_the_next_owner():
    """The reviewer's finding: an invalid line must not assign ownership.

    A rejected `reviewer=codex author=codex` line on a branch that declares no
    runtime leaves the owner unassigned rather than taken from the line.
    """
    row = _row(
        pull=_pull(headRefName="some/other/branch"),
        verdict_verified=False,
        verdicts=_verdict(reviewer_runtime="codex", author_runtime="codex"),
    )
    assert row["blocker"] == "verdict_unverified"
    assert row["verdict"]["roles_trusted"] is False
    assert row["author_runtime"] is None and row["next_owner"] is None


@pytest.mark.parametrize("protected", [False, None])
def test_the_default_branch_must_report_live_protection(protected):
    """The reviewer's finding: equality with the default branch is not protection.

    `pull_integration` requires a positive `protected: true` reading and
    refuses without one, so reporting `integrate` here would describe a command
    that would refuse. False and unreadable both block, and both stay distinct
    from targeting a different branch.
    """
    row = _row(base_protected=protected)
    assert row["blocker"] == "protection_unverified"
    assert row["next_action"].startswith("the target branch does not report live protection")
    assert row["next_owner"] is None
    assert row["base_protected"] is protected
    assert "base_not_protected" not in row["blockers"]


def test_a_same_runtime_verdict_is_never_a_carry_forward_candidate():
    row = _row(
        verdicts=_verdict(reviewer_runtime="codex", author_runtime="codex", base_sha=OTHER),
        base_paths_changed=frozenset({".agents/tasks/0042.json"}),
    )
    assert row["carry_forward_candidate"] is False


def test_an_unverified_pass_is_never_a_carry_forward_candidate():
    row = _row(
        verdict_verified=False,
        verdicts=_verdict(base_sha=OTHER),
        base_paths_changed=frozenset({".agents/tasks/0042.json"}),
    )
    assert row["carry_forward_candidate"] is False


# --- finding 5: the gate's own scoring ----------------------------------


def test_the_gate_s_own_failures_are_reported_rather_than_rescored():
    row = _row(gate_failures=["ci-terminal-green", "review-decision"])
    assert row["blocker"] == "gate_refuses"
    assert row["gate_failures"] == ["ci-terminal-green", "review-decision"]
    assert row["next_owner"] == "codex"


def test_a_gate_that_could_not_be_evaluated_is_not_an_allowing_gate():
    """`None` is not an empty failure list.

    This is the hole the rewrite itself opened: `if gate_failures:` treats an
    unreadable evaluation as falsy, which would have reported `ready`.
    """
    row = _row(gate_failures=None)
    assert row["blocker"] == "gate_unreadable"
    assert row["next_action"].startswith("the gate could not be evaluated")
    assert row["next_owner"] is None


def test_a_block_does_not_need_the_gate_consulted_to_be_reported():
    """Only a verified PASS can reach `integrate`, so only it needs the gate."""
    row = _row(verdicts=_verdict(decision="BLOCK"), gate_failures=None)
    assert row["blocker"] == "verdict_blocks"
    assert "gate_unreadable" not in row["blockers"]
    assert row["next_owner"] == "codex"


# --- scope, drafts and standing blocks ----------------------------------


def test_a_base_that_is_not_the_protected_branch_outranks_everything_else():
    row = _row(
        pull=_pull(baseRefName="agent/te/codex/parent"),
        base_tip=OTHER,
        verdicts=_verdict(base_ref_name="agent/te/codex/parent", base_sha=OTHER),
    )
    assert row["blocker"] == "base_not_protected"
    assert "land the parent first" in row["next_action"]
    assert row["next_owner"] == "codex"


def test_a_draft_is_reported_rather_than_scored_as_reviewable():
    row = _row(pull=_pull(isDraft=True))
    assert row["blocker"] == "draft" and row["next_owner"] == "codex"


def test_no_verdict_asks_the_other_runtime_to_review():
    row = _row(verdicts=[], verdict_verified=None, gate_failures=None)
    assert row["blocker"] == "no_verdict"
    assert row["next_action"] == "review" and row["next_owner"] == "claude"
    assert row["author_declared_by_branch"] == "codex"


def test_a_standing_block_outranks_a_stale_base_and_stays_with_the_author():
    row = _row(base_tip=OTHER, verdicts=_verdict(decision="BLOCK"),
               base_paths_changed=frozenset(), gate_failures=None)
    assert row["blocker"] == "verdict_blocks"
    assert "verdict_base_stale" in row["blockers"]
    assert row["next_action"] == "address the block" and row["next_owner"] == "codex"


def test_a_verdict_bound_to_another_head_is_not_a_verdict_on_this_one():
    row = _row(verdicts=_verdict(head_sha=OTHER, decision="BLOCK"))
    assert row["blocker"] == "verdict_head_stale"
    assert "verdict_blocks" not in row["blockers"]
    assert row["next_owner"] == "claude"


# --- carry-forward candidacy, which a path-scoped rule would act on -----


def test_a_pass_whose_base_moved_without_touching_its_paths_is_a_candidate():
    """The gate has not yet allowed it (no merge-ref evidence): the stale base
    stays the blocker, the row names the candidacy and the remedy, and the
    move is the reviewer's."""
    row = _row(base_tip=OTHER, verdicts=_verdict(base_sha=BASE),
               base_paths_changed=frozenset({".agents/tasks/0042.json"}),
               gate_failures=["tuple-unchanged"])
    assert row["blocker"] == "verdict_base_stale"
    assert row["carry_forward_candidate"] is True
    assert row["base_path_overlap"] == []
    assert "merge ref" in row["next_action"]
    assert row["next_owner"] == "claude"


def test_a_candidate_the_gate_allows_is_ready_despite_the_stale_base_sha():
    """Phase 2c: an allowing gate on a candidate means the live base is ahead,
    no path overlaps and the merge ref carries the required checks. The base
    SHA alone is then not an obstacle and the next action is to integrate."""
    row = _row(base_tip=OTHER, verdicts=_verdict(base_sha=BASE),
               base_paths_changed=frozenset({".agents/tasks/0042.json"}),
               gate_failures=[])
    assert row["carry_forward_candidate"] is True
    assert "verdict_base_stale" not in row["blockers"]
    assert row["blockers"] == [] and row["next_action"] == "integrate"
    assert row["next_owner"] == "claude"


def test_gate_allowed_carry_forward_does_not_require_refresh():
    """Codex's P1 on #123. In the normal carry-forward graph the reviewed head
    does NOT contain the live base — that is what moved. `behind_base` is
    therefore the ordinary state of an allowed carry-forward, not an obstacle;
    telling the author to bring main in would defeat the carry-forward."""
    row = _row(
        base_tip=OTHER, verdicts=_verdict(base_sha=BASE),
        base_paths_changed=frozenset({"docs/unrelated.md"}),
        head_contains_base=False, gate_failures=[],
    )
    assert row["carry_forward_candidate"] is True
    assert row["blockers"] == []
    assert row["next_action"] == "integrate"
    assert row["next_owner"] == "claude"


def test_unreadable_ancestry_still_blocks_an_allowed_carry_forward():
    row = _row(
        base_tip=OTHER, verdicts=_verdict(base_sha=BASE),
        base_paths_changed=frozenset({"docs/unrelated.md"}),
        head_contains_base=None, gate_failures=[],
    )
    assert row["carry_forward_candidate"] is True
    assert row["blocker"] == "ancestry_unreadable" and row["next_action"] != "integrate"


def test_behind_base_stays_when_the_gate_refuses_a_candidate():
    row = _row(
        base_tip=OTHER, verdicts=_verdict(base_sha=BASE),
        base_paths_changed=frozenset({"docs/unrelated.md"}),
        head_contains_base=False, gate_failures=["tuple-unchanged"],
    )
    assert row["carry_forward_candidate"] is True
    assert "behind_base" in row["blockers"] and "verdict_base_stale" in row["blockers"]
    assert row["next_action"] != "integrate"


@pytest.mark.parametrize(
    "extra",
    [
        pytest.param({"base_paths_changed": frozenset({"src/agentic_task/thing.py"})}, id="overlap"),
        pytest.param({"base_paths_changed": None}, id="unreadable-base-diff"),
        pytest.param({"verdict_verified": False}, id="unverified-carrier"),
        pytest.param({"gate_failures": None}, id="gate-unreadable"),
    ],
)
def test_an_allowing_gate_does_not_clear_the_stale_base_for_a_non_candidate(extra):
    """Only a candidate the gate allowed loses the stale-base blocker. A gate
    reading of [] with any other candidacy condition missing is not enough:
    candidacy is derived here, the gate is consulted elsewhere, and both must
    agree before the row says integrate."""
    kwargs = {"base_tip": OTHER, "verdicts": _verdict(base_sha=BASE),
              "base_paths_changed": frozenset({".agents/tasks/0042.json"}), "gate_failures": []}
    kwargs.update(extra)
    row = _row(**kwargs)
    assert row["carry_forward_candidate"] is False or row["gate_failures"] is None
    assert "verdict_base_stale" in row["blockers"]
    assert row["next_action"] != "integrate"


def test_a_pass_whose_base_touched_one_of_its_paths_is_not_a_candidate():
    row = _row(base_tip=OTHER, verdicts=_verdict(base_sha=BASE),
               base_paths_changed=frozenset({"src/agentic_task/thing.py"}))
    assert row["carry_forward_candidate"] is False
    assert row["base_path_overlap"] == ["src/agentic_task/thing.py"]
    assert row["next_owner"] == "codex"


def test_an_unreadable_base_diff_does_not_produce_a_candidate():
    row = _row(base_tip=OTHER, base_paths_changed=None)
    assert row["carry_forward_candidate"] is False and row["base_path_overlap"] is None


def test_a_block_is_never_a_carry_forward_candidate():
    row = _row(base_tip=OTHER, verdicts=_verdict(decision="BLOCK"),
               base_paths_changed=frozenset({".agents/tasks/0042.json"}),
               gate_failures=None)
    assert row["carry_forward_candidate"] is False


# --- the parser ----------------------------------------------------------


def _comment(cid, decision="PASS", obj="owner/repo#41", extra=""):
    return {
        "id": cid,
        "html_url": f"https://github.com/owner/repo/pull/41#issuecomment-{cid}",
        "created_at": "2026-10-05T00:00:00Z",
        "body": (
            f"reasoning\n\nVERDICT {decision} {obj} head={HEAD} baseRefName=main "
            f"base={BASE} reviewer=claude author=codex\n{extra}"
        ),
    }


def test_the_parser_keeps_only_lines_for_this_work_object_in_comment_order():
    comments = [
        _comment(300, decision="BLOCK"),
        _comment(100),
        _comment(200, obj="owner/repo#99"),
        {"id": 400, "body": "no canonical line here"},
    ]
    found = qs.parse_verdicts(comments, "owner/repo#41")
    assert [cid for cid, _ in found] == [100, 300]
    assert found[-1][1].decision == "BLOCK"


def test_the_parser_retains_the_carrier_so_the_verdict_can_be_authenticated():
    """A line without its carrier cannot be handed to verify_durable_verdict."""
    (_cid, verdict), = qs.parse_verdicts([_comment(100)], "owner/repo#41")
    assert verdict.durable_ref.endswith("#issuecomment-100")
    assert verdict.durable_ts == "2026-10-05T00:00:00Z"
    shaped = verdict.as_protocol_dict()
    assert shaped["durable_ref"] == verdict.durable_ref
    assert shaped["schema_version"] == qs.cp.SCHEMA_VERSION


def test_a_comment_carrying_two_canonical_lines_is_skipped_not_resolved():
    doubled = _comment(
        100,
        extra=(
            f"VERDICT BLOCK owner/repo#41 head={HEAD} baseRefName=main "
            f"base={BASE} reviewer=claude author=codex"
        ),
    )
    assert qs.parse_verdicts([doubled], "owner/repo#41") == []


def test_a_comment_without_an_integer_id_is_skipped():
    body = _comment(1)["body"]
    assert qs.parse_verdicts([{"id": "not-an-int", "body": body}], "owner/repo#41") == []


def test_the_parser_is_the_gate_s_own_parser():
    assert len(qs.cp.VERDICT_LINE_RE.findall(_comment(1)["body"])) == 1


# --- runtime derivation --------------------------------------------------


@pytest.mark.parametrize("runtime,expected", [("claude", "codex"), ("codex", "claude")])
def test_the_reviewer_is_the_runtime_that_did_not_author(runtime, expected):
    assert qs.other_runtime(runtime) == expected


@pytest.mark.parametrize("runtime", ["", "mistral", "Claude", None])
def test_an_unknown_runtime_has_no_derivable_reviewer(runtime):
    with pytest.raises(qs.QueueReadError, match="cannot derive its reviewer"):
        qs.other_runtime(runtime)


@pytest.mark.parametrize(
    "branch,expected",
    [
        ("agent/te/codex/area-slug", "codex"),
        ("agent/te/claude/area-slug", "claude"),
        ("agent/te/codex/deeper/path", "codex"),
        ("codex/credential-isolation-plan", None),
        ("agent/te/mistral/area", None),
        ("main", None),
        ("agent/te/codex", None),
        # The short form of the workshop template (issue #2): the runtime is
        # the segment after the initials, with or without the agent/ namespace.
        ("te/claude/measure", "claude"),
        ("jh/codex/check-rules", "codex"),
        ("te/claude/deeper/path", "claude"),
        ("te/claude", None),
        ("te/mistral/area", None),
        ("some/other/branch", None),
        ("feature/add-thing", None),
        # Reserved autonomous prefixes declare nothing whatever the slug holds:
        # read as the short form, these would declare codex, claude, claude.
        ("claude/codex/fix", None),
        ("codex/claude/fix", None),
        ("copilot/claude/x", None),
        ("claude/recall-42aa5d", None),
    ],
)
def test_a_branch_declares_its_runtime_or_declares_nothing(branch, expected):
    """Mutants: requiring the ``agent/`` prefix (the short form declares nothing);
    reading the runtime from a fixed index (``agent/te/claude/x`` and
    ``te/claude/x`` put it at different depths); accepting a runtime at any
    depth (``codex/credential-isolation-plan`` would declare codex); reading a
    reserved prefix's multi-segment slug as the short form."""
    assert qs.author_from_branch(branch) == expected


def test_a_misleading_short_name_is_read_as_the_declaration_it_is():
    """``fix/claude/thing`` declares claude, exactly as ``agent/fix/claude/thing``
    would. Neither form is checked against who wrote the commits; the branch
    is a declaration, and the attribution trailers are the evidence. The docs
    say so rather than the parser guessing at which initials are plausible."""
    assert qs.author_from_branch("fix/claude/thing") == "claude"
    assert qs.author_from_branch("agent/fix/claude/thing") == "claude"


def test_a_short_form_branch_without_a_verdict_asks_the_other_runtime_to_review():
    """Issue #2, cause 1: ``te/claude/measure`` yielded no author, so no reviewer,
    so no request. The row now names the runtime and the head branch."""
    row = _row(pull=_pull(headRefName="te/claude/measure"), verdicts=[],
               verdict_verified=None, gate_failures=None)
    assert row["head_ref"] == "te/claude/measure"
    assert row["author_declared_by_branch"] == "claude"
    assert row["blocker"] == "no_verdict"
    assert row["next_action"] == "review" and row["next_owner"] == "codex"


def test_every_row_carries_its_head_branch_name():
    """Mutant: dropping ``head_ref`` leaves the dispatcher's explanation of a
    non-request naming a pull request by number only."""
    assert _row()["head_ref"] == "agent/te/codex/some-area-slug"


def test_a_branch_declaring_nothing_leaves_the_owner_unassigned_rather_than_guessed():
    row = _row(pull=_pull(headRefName="some/other/branch"), verdicts=[],
               verdict_verified=None, gate_failures=None)
    assert row["author_runtime"] is None and row["next_owner"] is None


# --- findings 1 and 2 at the read_queue level ---------------------------
#
# The reviewer's probes for these two patch `_gh_json`, `_git` and
# `subprocess.run`. The rewrite moved the seams -- comments now come through
# the protocol's own paginated collector -- so these keep the reviewer's test
# names and assertions against the seams that exist.

NEW_BASE = "e" * 40


def _install(monkeypatch, comments, *, live_tip=NEW_BASE):
    """Local cache is stale; the authenticated live ref has advanced."""
    pull = _pull()
    seen: list[list[str]] = []

    def gh(args, **kwargs):
        seen.append(list(args))
        endpoint = args[1] if len(args) > 1 else ""
        if args[:2] == ["pr", "list"]:
            return [pull]
        if endpoint == "repos/owner/repo":
            return {"default_branch": "main"}
        if "/git/ref/heads/" in endpoint:
            return {"ref": "refs/heads/main", "object": {"sha": live_tip, "type": "commit"}}
        if "/branches/" in endpoint:
            return {"protected": True}
        raise AssertionError(f"unexpected read: {args}")

    def git(root, *args):
        # The protected tip must not come from a local cache this command
        # neither refreshes nor verifies.
        assert args[0] != "rev-parse", "the base tip was read from the local cache"
        return []

    monkeypatch.setattr(qs, "_gh_json", gh)
    monkeypatch.setattr(qs, "_git", git)
    monkeypatch.setattr(qs, "_ancestry", lambda root, tip, head: True)
    monkeypatch.setattr(qs.cp, "_gh_json_all", lambda path: comments)
    monkeypatch.setattr(qs.cp, "verify_durable_verdict", lambda verdict: None)
    monkeypatch.setattr(qs, "_gate_failures", lambda verdict: [])
    return seen


def test_live_queue_does_not_treat_cached_origin_as_current_main(monkeypatch):
    """The reviewer's probe. `origin/main` is a cache, not an authority.

    The gate fake answers what the real gate answers for a moved base with no
    merge-ref evidence: tuple-unchanged. A candidate the gate refuses keeps
    its stale-base blocker.
    """
    seen = _install(monkeypatch, [_comment(100)])
    monkeypatch.setattr(qs, "_gate_failures", lambda verdict: ["tuple-unchanged"])

    rows = qs.read_queue("owner", "repo", repo_root="/nonexistent")

    assert rows[0]["base_tip"] == NEW_BASE
    assert rows[0]["next_action"] != "integrate"
    assert rows[0]["blocker"] == "verdict_base_stale"
    assert rows[0]["carry_forward_candidate"] is True
    assert any("/git/ref/heads/main" in " ".join(call) for call in seen)


def test_live_queue_reports_a_gate_allowed_candidate_as_ready(monkeypatch):
    """Phase 2c in the live path: the live tip is read, the verdict's base is
    behind it, no path overlaps, and the gate (which read the merge-ref
    evidence) allowed. Then the stale SHA is not a blocker."""
    _install(monkeypatch, [_comment(100)])

    rows = qs.read_queue("owner", "repo", repo_root="/nonexistent")

    assert rows[0]["base_tip"] == NEW_BASE
    assert rows[0]["carry_forward_candidate"] is True
    assert rows[0]["blockers"] == [] and rows[0]["next_action"] == "integrate"


def test_block_after_first_hundred_comments_is_not_lost(monkeypatch):
    """The reviewer's probe. A PASS on page one and a BLOCK on page two.

    Reading only the first page reports PASS and `integrate`; the protocol's
    paginated collector is used so the later BLOCK wins.
    """
    comments = [_comment(1)] + [
        {"id": 10 + n, "body": "ordinary comment"} for n in range(120)
    ] + [_comment(900, decision="BLOCK")]
    _install(monkeypatch, comments, live_tip=BASE)

    rows = qs.read_queue("owner", "repo", repo_root="/nonexistent")

    assert rows[0]["verdict"]["decision"] == "BLOCK"
    assert rows[0]["verdict"]["comment_id"] == 900
    assert rows[0]["blocker"] == "verdict_blocks"
    assert rows[0]["next_action"] != "integrate"


@pytest.mark.parametrize(
    "payload,expected",
    [
        ({"protected": True}, True),
        ({"protected": False}, False),
        ({}, None),
        ({"protected": "true"}, None),
        ({"protected": 1}, None),
        ([], None),
    ],
)
def test_the_protection_reading_requires_a_literal_boolean(monkeypatch, payload, expected):
    """A truthy value is not a positive reading.

    `protected` is a plain boolean on the branch object. Accepting any truthy
    value would let a malformed or proxied response establish protection, which
    is the fail-open direction; `None` keeps "could not read" distinct from
    "is not protected".
    """
    monkeypatch.setattr(qs, "_gh_json", lambda args, **kw: payload)
    assert qs._branch_protected("owner/repo", "main") is expected


def test_an_unreadable_branch_object_is_not_a_protection_reading(monkeypatch):
    def refuse(args, **kw):
        raise qs.QueueReadError("read failed")

    monkeypatch.setattr(qs, "_gh_json", refuse)
    assert qs._branch_protected("owner/repo", "main") is None


@pytest.mark.parametrize("reviewer", ["mistral", "human"])
def test_a_reviewer_the_command_cannot_execute_is_not_ready(reviewer):
    """The reviewer's finding: valid in a verdict is not the same as executable.

    `KNOWN_RUNTIMES` admits mistral and human, so such a line passes carrier
    validation and the gate can return no failures. But `reviewer_credential`
    rejects any runtime absent from `RUNTIME_APP_SLUGS` before it reads a
    credential at all, so reporting `integrate` describes a command that would
    refuse statically -- not for a missing secret.
    """
    row = _row(verdicts=_verdict(reviewer_runtime=reviewer, author_runtime="codex"))
    assert row["blocker"] == "reviewer_unsupported"
    assert row["next_action"] != "integrate"
    # The role stays visible as diagnostic data, but owns nothing.
    assert row["verdict"]["reviewer_runtime"] == reviewer
    assert row["next_owner"] is None


def test_the_supported_runtimes_come_from_the_canonical_registry():
    """Not a local tuple. A second registry is a second answer.

    The integration entrypoint gates on `RUNTIME_APP_SLUGS`; duplicating that
    set here is how the queue came to report a readiness the command rejects.
    """
    assert tuple(sorted(qs.cp.RUNTIME_APP_SLUGS)) == qs.RUNTIMES
    assert set(qs.RUNTIMES) < set(qs.cp.KNOWN_RUNTIMES)
