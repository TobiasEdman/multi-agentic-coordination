"""The review and landing rule of plan section 3 (HC-D13), row by row.

P is the number of people on the protected base roster (0 without one), V
the number of available vendors it declares. With P <= 1 the rule must be
exactly the rule enforced before the roster existed.

Tier: the plan's T3 modifiers coincide with the table (with one person the
most independent review the setup allows is the row itself; with two or
more, another person's approval for every change, docs-only included), and
no T2 relaxation is defined. Every row is therefore asserted at T2 and T3
with the same expectation: T2 is never weaker than T3.
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from agentic_task import comms_protocol as cp
from agentic_task.approval import ApprovalEngine, Role, _independent
from tests.test_approval import identity, worker
from tests.test_comms_protocol import (  # noqa: F401 - jit_sources is a fixture
    BASE,
    LIVE,
    NOW,
    _jit,
    _moved_sources,
    _verdict,
    jit_sources,
)
from tests.test_people import OWNER, SECOND, _roster

TIERS = (2, 3)

# Who reviewed, relative to the writing agent. (other_runtime is the
# pre-roster runtime-level check; an agent of another vendor is also another
# runtime and another model.)
SCENARIOS = {
    "same person, same vendor, same model": dict(
        other_runtime=False, other_person=False, other_vendor=False, other_model=False),
    "same person, fresh session with another model": dict(
        other_runtime=False, other_person=False, other_vendor=False, other_model=True),
    "same person, another vendor's agent": dict(
        other_runtime=True, other_person=False, other_vendor=True, other_model=True),
    "another person's agent, same vendor and model": dict(
        other_runtime=False, other_person=True, other_vendor=False, other_model=False),
    "another person's agent of another vendor": dict(
        other_runtime=True, other_person=True, other_vendor=True, other_model=True),
}

# (P, V) -> scenarios that count as an independent review.
COUNTS = {
    # One person: the runtime-level rule, unchanged. The table's "fresh
    # session with another model" for V=1 stays a convention, as before.
    (1, 1): {"same person, another vendor's agent", "another person's agent of another vendor"},
    (1, 2): {"same person, another vendor's agent", "another person's agent of another vendor"},
    # Two or more people.
    (2, 1): {
        "same person, fresh session with another model",
        "same person, another vendor's agent",
        "another person's agent, same vendor and model",
        "another person's agent of another vendor",
    },
    (2, 2): {
        "same person, another vendor's agent",
        "another person's agent, same vendor and model",
        "another person's agent of another vendor",
    },
}
COUNTS[(0, 1)] = COUNTS[(0, 2)] = COUNTS[(1, 1)]  # no roster is the one-owner rule
COUNTS[(3, 1)], COUNTS[(3, 3)] = COUNTS[(2, 1)], COUNTS[(2, 2)]
COUNTS[(2, 0)] = COUNTS[(2, 1)]  # no declaration: no second vendor to count


@pytest.mark.parametrize("tier", TIERS)
@pytest.mark.parametrize("people, vendors", sorted(COUNTS))
@pytest.mark.parametrize("scenario", sorted(SCENARIOS))
def test_review_counts_row_by_row(tier, people, vendors, scenario) -> None:
    rule = cp.PeopleRule(people=people, vendors=vendors)
    expected = scenario in COUNTS[(people, vendors)]
    assert cp.review_counts(rule, **SCENARIOS[scenario]) is expected, (tier, people, vendors)


ROSTER = ["TobiasEdman", "highlunder"]
LANDING = {
    "another person approves": ("highlunder", "User", "TobiasEdman", True),
    "the directing person approves": ("TobiasEdman", "User", "TobiasEdman", False),
    "the directing person under another case": ("tobiasedman", "User", "TobiasEdman", False),
    "an agent's review (App) approves": ("multi-agentic-coordinator[bot]", "Bot", "TobiasEdman", False),
    "a roster login as a non-user account": ("highlunder", "Bot", "TobiasEdman", False),
    "someone off the roster approves": ("outsider", "User", "TobiasEdman", False),
    "no directing person is bound": ("highlunder", "User", None, False),
    "the directing person is off the roster": ("highlunder", "User", "outsider", False),
}


@pytest.mark.parametrize("tier", TIERS)
@pytest.mark.parametrize("people, vendors", [(2, 1), (2, 2), (3, 1), (3, 3)])
@pytest.mark.parametrize("case", sorted(LANDING))
def test_landing_needs_another_person_with_two_or_more(tier, people, vendors, case) -> None:
    approver, kind, director, expected = LANDING[case]
    rule = cp.PeopleRule(people=people, vendors=vendors)
    assert cp.landing_approval_counts(
        rule, roster_logins=ROSTER, approver=approver, approver_type=kind, director=director,
    ) is expected


@pytest.mark.parametrize("tier", TIERS)
@pytest.mark.parametrize("people, vendors", [(0, 0), (0, 2), (1, 1), (1, 2)])
def test_with_one_person_the_other_person_route_never_applies(tier, people, vendors) -> None:
    rule = cp.PeopleRule(people=people, vendors=vendors)
    assert not cp.landing_approval_counts(
        rule, roster_logins=ROSTER, approver="highlunder", approver_type="User", director="TobiasEdman",
    )


def test_rule_counts_are_checked() -> None:
    for people, vendors in ((-1, 0), (0, -1), (True, 1), (1.0, 1)):
        with pytest.raises(cp.ProtocolError):
            cp.PeopleRule(people=people, vendors=vendors)


# ------------------------------------------------------------------ the gate


def _people(size: int, **extra) -> dict:
    reading = {
        "size": size, "vendors": 0, "logins": ROSTER[:max(size, 1)],
        "roster_sha256": None if size == 0 else "a" * 64,
        "live_roster_sha256": None if size == 0 else "a" * 64,
        "unchanged": True, "objectors": ROSTER[:max(size, 1)], "objections": [],
    }
    reading.update(extra)
    return reading


HUMAN = _verdict(reviewer_runtime="human", author_runtime="codex")
LANDED = {"approver": "highlunder", "approver_type": "User", "director": "TobiasEdman",
          "objections": []}


@pytest.mark.parametrize("size", [0, 1])
@pytest.mark.parametrize("human", [False, True])
def test_one_person_or_none_scores_exactly_as_before(size, human) -> None:
    verdict = HUMAN if human else _verdict()
    jit = _jit(merger_runtime="codex")
    before = cp.evaluate_gate_readings(verdict, jit, NOW, human_approval=human)
    after = cp.evaluate_gate_readings(verdict, dict(jit, people=_people(size)), NOW, human_approval=human)
    assert after == before
    assert before[0] is True


@pytest.mark.parametrize("size", [2, 3])
def test_an_agent_pass_never_lands_with_two_or_more_people(size) -> None:
    ok, failures = cp.evaluate_gate_readings(
        _verdict(), _jit(merger_runtime="codex", people=_people(size, landing=LANDED)), NOW,
    )
    assert not ok and failures == ["landing-approval"]


def test_another_persons_approval_lands_with_two_people() -> None:
    jit = _jit(merger_runtime="codex", people=_people(2, landing=LANDED))
    assert cp.evaluate_gate_readings(HUMAN, jit, NOW, human_approval=True) == (True, [])


@pytest.mark.parametrize("landing", [
    None,
    dict(LANDED, approver="TobiasEdman"),
    dict(LANDED, approver_type="Bot"),
    dict(LANDED, director=None),
    dict(LANDED, approver="outsider"),
])
def test_the_human_route_needs_a_bound_other_person(landing) -> None:
    jit = _jit(merger_runtime="codex", people=_people(2, landing=landing))
    ok, failures = cp.evaluate_gate_readings(HUMAN, jit, NOW, human_approval=True)
    assert not ok and failures == ["landing-approval"]


def test_a_roster_change_between_review_and_landing_refuses() -> None:
    jit = _jit(merger_runtime="codex", people=_people(2, landing=LANDED, unchanged=False))
    ok, failures = cp.evaluate_gate_readings(HUMAN, jit, NOW, human_approval=True)
    assert not ok and failures == ["roster-changed"]


@pytest.mark.parametrize("reading", [None, [], {"size": "2"}, {"size": -1}, {"size": True}])
def test_a_malformed_people_reading_fails_closed(reading) -> None:
    ok, failures = cp.evaluate_gate_readings(_verdict(), _jit(people=reading), NOW)
    assert not ok and "people" in failures


def test_the_refusal_names_a_next_step_for_people() -> None:
    text = cp.format_gate_refusal(["landing-approval"])
    assert "formal review" in text and "--human-approval" in text


# -------------------------------------------------------------- the engine

ALICE, BOB = "person-alice", "person-bob"


def _pair(*, same_person: bool, vendor_b: str = "anthropic", family_b: str = "family-a"):
    a = identity("writer", vendor="anthropic")
    b = identity("reviewer", vendor=vendor_b, family=family_b)
    people_of = {"writer": ALICE, "reviewer": ALICE if same_person else BOB}
    return a, b, people_of


@pytest.mark.parametrize("people, vendors, same_person, vendor_b, family_b, expected", [
    # No rule or one person: structural independence alone, as before.
    (1, 1, True, "anthropic", "family-a", True),
    (1, 2, True, "anthropic", "family-a", True),
    # Two people, one vendor: another person, or another model family.
    (2, 1, False, "anthropic", "family-a", True),
    (2, 1, True, "anthropic", "family-b", True),
    (2, 1, True, "anthropic", "family-a", False),
    # Two people, two vendors: another person or another vendor.
    (2, 2, False, "anthropic", "family-a", True),
    (2, 2, True, "openai", "family-b", True),
    (2, 2, True, "anthropic", "family-b", False),
    (2, 2, True, "anthropic", "family-a", False),
])
def test_engine_independence_follows_the_rule(people, vendors, same_person, vendor_b, family_b, expected):
    a, b, people_of = _pair(same_person=same_person, vendor_b=vendor_b, family_b=family_b)
    assert _independent(a, b) is True  # structurally independent in every case
    rule = cp.PeopleRule(people=people, vendors=vendors)
    assert _independent(a, b, people_rule=rule, people_of=people_of) is expected


def test_engine_rule_never_rescues_a_structurally_dependent_pair() -> None:
    a = identity("writer", vendor="anthropic")
    b = identity("reviewer", root="root-writer", vendor="openai", family="family-b")
    rule = cp.PeopleRule(people=2, vendors=2)
    assert not _independent(a, b, people_rule=rule, people_of={"writer": ALICE, "reviewer": BOB})


def test_an_agent_without_a_person_is_never_another_person() -> None:
    a, b, _ = _pair(same_person=False)
    rule = cp.PeopleRule(people=2, vendors=1)
    assert not _independent(a, b, people_rule=rule, people_of={"writer": ALICE})


def test_engine_state_carries_the_rule_and_stays_identical_without_one() -> None:
    workers = (worker("w", Role.CORRECTNESS), worker("r", Role.SECURITY))
    secret = b"s" * 32
    plain = ApprovalEngine(workers, selection_secret=secret).export_state()
    assert "people_rule" not in plain and "people_of" not in plain
    rule = cp.PeopleRule(people=2, vendors=1)
    engine = ApprovalEngine(workers, selection_secret=secret, people_rule=rule, people_of={"w": ALICE})
    state = engine.export_state()
    assert state["people_rule"] == {"people": 2, "vendors": 1, "tier": 3}
    restored = ApprovalEngine.from_state(state, selection_secret=secret)
    assert restored.export_state() == state
    broken = {key: value for key, value in state.items() if key != "people_of"}
    with pytest.raises(Exception, match="travel together"):
        ApprovalEngine.from_state(broken, selection_secret=secret)


# ---------------------------------------------------------- base readings

def test_snapshot_reads_the_people_on_the_reviewed_and_the_live_base(
    jit_sources, monkeypatch,  # noqa: F811
) -> None:
    rosters = {BASE: cp.parse_roster(_roster(OWNER)), LIVE: cp.parse_roster(_roster(OWNER, SECOND))}
    seen: list[str | None] = []

    def roster(repo, base_sha=None, *, reader=None):
        seen.append(base_sha)
        return rosters[base_sha]

    monkeypatch.setattr(cp, "protected_base_roster", roster)
    jit = cp.gh_jit_snapshot(_verdict(), "codex", [])
    assert seen == [BASE] and jit["people"]["size"] == 1 and jit["people"]["unchanged"] is True
    seen.clear()
    _moved_sources(jit_sources)
    jit = cp.gh_jit_snapshot(_verdict(), "codex", [])
    assert seen == [BASE, LIVE]
    # P is the larger roster: the live base's two people are in force.
    assert jit["people"]["size"] == 2 and jit["people"]["unchanged"] is False
    assert jit["people"]["objectors"] == ["TobiasEdman", "highlunder"]
    ok, failures = cp.evaluate_gate_readings(_verdict(), jit, datetime.now(timezone.utc))
    assert not ok and failures == ["roster-changed", "landing-approval"]


def test_people_rule_is_loaded_from_the_base(tmp_path) -> None:
    import json
    import subprocess

    from agentic_task import people
    from tests.test_people import DISPATCH_SCHEMA, HEADLESS, SCHEMA

    repo = tmp_path / "r"
    (repo / ".agents").mkdir(parents=True)

    def commit(roster: bytes, runtimes: dict) -> str:
        (repo / ".agents/people.json").write_bytes(roster)
        (repo / ".agents/people.schema.json").write_bytes(SCHEMA)
        (repo / ".agents/review-dispatch.json").write_text(
            json.dumps({"schema_version": "1", "runtimes": runtimes}))
        (repo / ".agents/review-dispatch.schema.json").write_bytes(DISPATCH_SCHEMA)
        for args in (["add", "."], ["-c", "user.name=t", "-c", "user.email=t@e", "commit", "-qm", "x"]):
            subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)
        return subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], check=True,
                              capture_output=True, text=True).stdout.strip()

    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    base = commit(_roster(OWNER), {"claude": HEADLESS})
    head = commit(_roster(OWNER, SECOND), {"claude": HEADLESS, "codex": HEADLESS})
    from tests.test_people import stub_path

    every = stub_path(tmp_path / "bin", "claude", "codex")
    assert people.load_people_rule(repo, base, path=every) == cp.PeopleRule(people=1, vendors=1)
    assert people.load_people_rule(repo, head, path=every) == cp.PeopleRule(people=2, vendors=2)


# ------------------------------------------------------- the tier input


@pytest.mark.parametrize("people", [0, 1, 2, 3])
@pytest.mark.parametrize("tier", [0, 1, 2, 3])
@pytest.mark.parametrize("docs_only", [False, True])
def test_landing_needs_another_person_by_people_tier_and_change(people, tier, docs_only) -> None:
    rule = cp.PeopleRule(people=people, vendors=1, tier=tier)
    expected = people >= 2 and not (tier == 2 and docs_only)
    assert cp.landing_needs_other_person(rule, docs_only=docs_only) is expected


@pytest.mark.parametrize("tier", TIERS)
def test_one_person_scores_as_before_at_every_tier_and_change(tier) -> None:
    for docs_only in (False, True):
        jit = _jit(merger_runtime="codex", people=dict(_people(1), tier=tier, docs_only=docs_only))
        assert cp.evaluate_gate_readings(_verdict(), jit, NOW) == (True, [])


@pytest.mark.parametrize("tier, docs_only, expected", [
    (2, True, (True, [])),
    (2, False, (False, ["landing-approval"])),
    (3, True, (False, ["landing-approval"])),
    (3, False, (False, ["landing-approval"])),
])
def test_the_agent_route_with_two_people_by_tier(tier, docs_only, expected) -> None:
    jit = _jit(merger_runtime="codex", people=dict(_people(2), tier=tier, docs_only=docs_only))
    assert cp.evaluate_gate_readings(_verdict(), jit, NOW) == expected


@pytest.mark.parametrize("tier", TIERS)
def test_the_human_route_needs_another_person_at_every_tier(tier) -> None:
    own = dict(LANDED, approver="TobiasEdman")
    jit = _jit(merger_runtime="codex",
               people=dict(_people(2, landing=own), tier=tier, docs_only=True))
    assert cp.evaluate_gate_readings(HUMAN, jit, NOW, human_approval=True) == (
        False, ["landing-approval"])


@pytest.mark.parametrize("tier", [-1, 4, "2", None, True])
def test_a_malformed_tier_fails_closed(tier) -> None:
    jit = _jit(merger_runtime="codex", people=dict(_people(2), tier=tier, docs_only=True))
    ok, failures = cp.evaluate_gate_readings(_verdict(), jit, NOW)
    assert not ok and "people" in failures


@pytest.mark.parametrize("path, documentation", [
    ("docs/people.md", True), ("docs/images/flow.png", True), ("README.md", True),
    ("notes/plan.md", True), ("Docs/x.md", True),
    ("AGENTS.md", False), ("CLAUDE.md", False), ("CODEX.md", False), ("sub/agents.md", False),
    (".agents/README.md", False), ("templates/AGENTS.md.tmpl", False), ("templates/x.md", False),
    ("skills/x/SKILL.md", False), ("src/agentic_task/x.md", False), ("SRC/x.md", False),
    ("tests/x.md", False), (".github/x.md", False), ("docs/governance/session-governance.md", False),
    ("src/agentic_task/people.py", False), ("pyproject.toml", False), ("../x.md", False),
    ("/x.md", False), ("docs\\x.md", False), ("", False), (None, False),
    # Round 2 (both reviews): the allow-list.
    ("CHANGELOG.rst", True), ("guide.adoc", True), ("docs/notes.txt", False),
    ("docs/requirements.txt", False), ("docs/requirements-docs.txt", False),
    ("docs/constraints.txt", False), ("docs/runtime.txt", False),
    ("docs/shot.jpeg", True), ("docs/x.markdown", True),
    (".claude/agents/security-reviewer.md", False), (".claude/rules/always.md", False),
    (".claude/rules/README.md", False), (".claude/commands/ship.md", False),
    (".claude/skills/x/SKILL.md", False), (".codex/instructions.md", False),
    (".cursor/rules/x.md", False), (".windsurf/rules/x.md", False), (".clinerules", False),
    ("docs/.hidden/x.md", False), ("GEMINI.md", False), ("CLAUDE.local.md", False),
    ("AGENTS.override.md", False), ("AGENT.md", False), ("docs/team.local.md", False),
    ("x/SKILL.md", False), ("CODEOWNERS", False), ("docs/CODEOWNERS", False),
    ("docs/conf.py", False), ("docs/hooks.py", False), ("docs/build.sh", False),
    ("docs/index.html", False), ("docs/_config.yml", False), ("docs/mkdocs.yaml", False),
    ("docs/data.json", False), ("docs/pyproject.toml", False), ("docs/app.js", False),
    ("docs/flow.svg", False), ("requirements.txt", False), ("build-constraints.txt", False),
    ("notes/shot.png", False),
    # Round 3 (gate L1, adversarial L3): other runtimes' names and nested trees.
    ("WARP.md", False), ("QWEN.md", False), ("CRUSH.md", False), ("CONVENTIONS.md", False),
    ("docs/JULES.md", False), ("OPENCODE.md", False), ("docs/copilot-instructions.md", False),
    ("docs/x.instructions.md", False), ("docs/ship.prompt.md", False),
    ("docs/plan.chatmode.md", False), ("docs/reviewer.agent.md", False),
    ("packages/app/src/prompt.md", False), ("lib/templates/page.md", False),
    ("plugins/p/skills/x/reference.md", False), ("plugins/p/commands/land.md", False),
    ("plugins/p/agents/reviewer.md", False), ("agents/reviewer.md", False),
    ("commands/land.md", False), ("prompts/system.md", False), ("pkg/tests/notes.md", False),
    ("packages/x/docs/governance/policy.md", False), ("docs/rules/style.md", False),
    ("docs/guide/agents-and-people.md", True), ("docs/governance-history.md", True),
])
def test_what_counts_as_documentation(path, documentation) -> None:
    assert cp.is_documentation_path(path) is documentation


def test_documentation_only_needs_a_complete_non_empty_list() -> None:
    assert cp.documentation_only(["docs/a.md", "README.md"])
    assert not cp.documentation_only(["docs/a.md", "src/x.py"])
    assert not cp.documentation_only([]) and not cp.documentation_only(None)


def test_the_declared_tier_is_read_from_agents_md() -> None:
    from pathlib import Path

    ours = (Path(__file__).resolve().parents[1] / "AGENTS.md").read_bytes()
    assert cp.cooperation_tier(ours) == 3
    assert cp.cooperation_tier(b"- **Cooperation tier:** 2 \xe2\x80\x94 experiment\n") == 2
    assert cp.cooperation_tier(None) == 3
    assert cp.cooperation_tier(b"no declaration") == 3
    assert cp.cooperation_tier(b"- **Cooperation tier:** 2\n- **Cooperation tier:** 3\n") == 3
    assert cp.cooperation_tier(b"\xff\xfe") == 3
