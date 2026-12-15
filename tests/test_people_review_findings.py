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
    LIVE,
    WO,
    _moved_sources,
    _verdict,
    jit_sources,
)
from tests.test_people import OWNER, SECOND, FakeGitStore, _roster

pytestmark = pytest.mark.real_base_roster
REPO = WO.split("#")[0]
_REAL_PROTECTED_BASE_ROSTER = cp.protected_base_roster


def git_backed_rosters(monkeypatch, rosters: dict) -> FakeGitStore:
    """Serve each base SHA's roster (or none) as git objects to the gate's
    real base reader; everything else goes to the surrounding fake."""
    store = FakeGitStore(REPO)
    for sha, roster in rosters.items():
        files = {"README.md": b"x"}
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
