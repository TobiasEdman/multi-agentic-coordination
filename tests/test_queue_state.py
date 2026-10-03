from __future__ import annotations

import pytest

from agentic_task import queue_state as qs

HEAD = "a" * 40
BASE = "b" * 40
OTHER = "c" * 40
REQUIRED = frozenset({"test (3.11)", "classify"})
GREEN = {"test (3.11)": "SUCCESS", "classify": "SUCCESS"}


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
    }
    fields.update(extra)
    return [(100, qs.Verdict(**fields))]


def _row(**extra):
    kwargs = {
        "default_branch": "main",
        "base_tip": BASE,
        "verdicts": _verdict(),
        "checks": GREEN,
        "required_contexts": REQUIRED,
        "head_contains_base": True,
        "base_paths_changed": None,
    }
    pull = extra.pop("pull", _pull())
    kwargs.update(extra)
    return qs.derive_row(pull, **kwargs)


# --- the ready case, which every other test is a departure from ----------


def test_a_current_pass_with_green_checks_is_ready_to_integrate():
    row = _row()
    assert row["blockers"] == [] and row["blocker"] is None
    assert row["next_action"] == "integrate"
    # The reviewer integrates, never the author: independence is runtime-level.
    assert row["next_owner"] == "claude" and row["author_runtime"] == "codex"


# --- scope ---------------------------------------------------------------


def test_a_base_that_is_not_the_protected_branch_outranks_everything_else():
    """A pull request pointed somewhere else cannot land where it is pointed.

    It is reported even on an otherwise perfect pull request, because every
    later blocker is about landing on a target this one does not have.
    """
    row = _row(pull=_pull(baseRefName="agent/te/codex/parent"), base_tip=OTHER,
               verdicts=_verdict(base_ref_name="agent/te/codex/parent", base_sha=OTHER))
    assert row["blocker"] == "base_not_protected"
    assert "land the parent first" in row["next_action"]
    assert row["next_owner"] == "codex"


def test_a_draft_is_reported_rather_than_scored_as_reviewable():
    row = _row(pull=_pull(isDraft=True))
    assert "draft" in row["blockers"] and row["blocker"] == "draft"
    assert row["next_owner"] == "codex"


# --- verdict readings ----------------------------------------------------


def test_no_verdict_asks_the_other_runtime_to_review():
    row = _row(verdicts=[])
    assert row["blocker"] == "no_verdict"
    assert row["next_action"] == "review" and row["next_owner"] == "claude"
    # With no verdict the author is read from the branch, which declares it.
    assert row["author_declared_by_branch"] == "codex"


def test_a_standing_block_outranks_a_stale_base_and_stays_with_the_author():
    """A content objection does not lapse because the base moved.

    Reporting base staleness as the driving blocker would hand the next step
    to the reviewer, when what is owed is the author's fix.
    """
    row = _row(base_tip=OTHER, verdicts=_verdict(decision="BLOCK"),
               base_paths_changed=frozenset())
    assert row["blocker"] == "verdict_blocks"
    assert row["blockers"] == ["verdict_blocks", "verdict_base_stale"]
    assert row["next_action"] == "address the block" and row["next_owner"] == "codex"


def test_a_verdict_bound_to_another_head_is_not_a_verdict_on_this_one():
    row = _row(verdicts=_verdict(head_sha=OTHER, decision="BLOCK"))
    assert row["blocker"] == "verdict_head_stale"
    # A BLOCK on a head that moved must not be reported as a standing block.
    assert "verdict_blocks" not in row["blockers"]
    assert row["next_owner"] == "claude"


# --- unreadable is not false --------------------------------------------


def test_an_unreadable_base_tip_is_not_reported_as_a_stale_base():
    """Unreadable and stale are different claims and must not be conflated."""
    row = _row(base_tip=None)
    assert row["blocker"] == "base_tip_unreadable"
    assert "verdict_base_stale" not in row["blockers"]
    assert row["verdict"]["base_current"] is None
    assert row["next_owner"] is None


def test_an_unreadable_required_check_contract_is_not_treated_as_an_empty_one():
    """Narrowing an unread contract is the fail-open direction."""
    row = _row(required_contexts=None, checks={})
    assert row["blocker"] == "checks_unreadable"
    assert row["next_owner"] is None


def test_an_unreadable_base_diff_does_not_produce_a_carry_forward_candidate():
    row = _row(base_tip=OTHER, base_paths_changed=None)
    assert row["carry_forward_candidate"] is False
    assert row["base_path_overlap"] is None


# --- checks and currency -------------------------------------------------


def test_a_failing_required_check_is_named():
    row = _row(checks={"test (3.11)": "FAILURE", "classify": "SUCCESS"})
    assert row["blocker"] == "checks_failing"
    assert row["required_checks_failing"] == ["test (3.11)"]
    assert row["next_owner"] == "codex"


def test_a_check_that_is_present_but_not_required_does_not_make_it_ready():
    row = _row(checks={"test (3.11)": "SUCCESS"})
    assert row["blocker"] == "checks_failing"
    assert row["required_checks_failing"] == ["classify"]


def test_a_branch_that_does_not_contain_the_base_tip_is_behind():
    row = _row(head_contains_base=False)
    assert row["blocker"] == "behind_base"
    assert "bring main into the branch" in row["next_action"]


# --- carry-forward candidacy, which phase 2 acts on ----------------------


def test_a_pass_whose_base_moved_without_touching_its_paths_is_a_candidate():
    row = _row(base_tip=OTHER, base_paths_changed=frozenset({".agents/tasks/0042.json"}))
    assert row["blocker"] == "verdict_base_stale"
    assert row["carry_forward_candidate"] is True
    assert row["base_path_overlap"] == []
    # The reviewer owns the decision to carry forward, not the author.
    assert row["next_owner"] == "claude"


def test_a_pass_whose_base_touched_one_of_its_paths_is_not_a_candidate():
    row = _row(base_tip=OTHER,
               base_paths_changed=frozenset({"src/agentic_task/thing.py"}))
    assert row["carry_forward_candidate"] is False
    assert row["base_path_overlap"] == ["src/agentic_task/thing.py"]
    assert row["next_owner"] == "codex"


def test_a_block_is_never_a_carry_forward_candidate():
    """Carrying a block forward unblocks nothing, and the flag drives landing."""
    row = _row(base_tip=OTHER, verdicts=_verdict(decision="BLOCK"),
               base_paths_changed=frozenset({".agents/tasks/0042.json"}))
    assert row["carry_forward_candidate"] is False


# --- the parser ----------------------------------------------------------


def _comment(cid, decision="PASS", obj="owner/repo#41", reviewer="claude", extra=""):
    return {
        "id": cid,
        "body": (
            f"reasoning\n\nVERDICT {decision} {obj} head={HEAD} baseRefName=main "
            f"base={BASE} reviewer={reviewer} author=codex\n{extra}"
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


def test_a_comment_carrying_two_canonical_lines_is_skipped_not_resolved():
    """Ambiguity is not resolved by picking one, matching latest_pass_verdict."""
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
    """A second parser could accept a line the gate rejects, or the reverse."""
    assert qs.cp.VERDICT_LINE_RE is not None
    line = _comment(1)["body"]
    assert len(qs.cp.VERDICT_LINE_RE.findall(line)) == 1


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
    ],
)
def test_a_branch_declares_its_runtime_or_declares_nothing(branch, expected):
    assert qs.author_from_branch(branch) == expected


def test_a_branch_declaring_nothing_leaves_the_owner_unassigned_rather_than_guessed():
    row = _row(pull=_pull(headRefName="some/other/branch"), verdicts=[])
    assert row["author_runtime"] is None and row["next_owner"] is None
