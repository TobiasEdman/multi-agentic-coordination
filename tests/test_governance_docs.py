import json
from pathlib import Path


ROOT = Path(__file__).parents[1]


def test_runtime_addenda_route_to_one_policy_without_copying_controls():
    policy = (ROOT / "docs/governance/session-governance.md").read_text()
    agents = (ROOT / "AGENTS.md").read_text()
    claude = (ROOT / "CLAUDE.md").read_text()
    codex = (ROOT / "CODEX.md").read_text()

    assert "Do not hand-edit" in policy
    assert "docs/governance/session-governance.md" in agents
    for addendum in (claude, codex):
        assert "docs/governance/session-governance.md" in addendum
        assert "wins on conflict" in addendum
        assert "## 1. Intent before action" not in addendum


def test_agents_template_uses_same_governance_route():
    template = (ROOT / "templates/AGENTS.md.tmpl").read_text()

    assert "docs/governance/session-governance.md" in template
    assert "may not" in template


def test_default_installed_skills_exist_in_operational_snapshot():
    catalog = json.loads(
        (ROOT / "docs/governance/control-catalog.json").read_text()
    )

    defaults = {
        skill["name"] for skill in catalog["skills"] if skill["default_install"]
    }
    assert defaults == {
        "goal",
        "checkpoint",
        "recall",
        "fold",
        "brief",
        "spec",
        "review",
        "worktree",
        "tell",
        "handoff",
        "team-loop",
    }

    missing = [
        skill["name"]
        for skill in catalog["skills"]
        if skill["default_install"]
        and not (ROOT / "skills" / skill["name"] / "SKILL.md").is_file()
    ]

    assert missing == []
