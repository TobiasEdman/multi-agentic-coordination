from pathlib import Path
import re

import pytest

from scripts.check_runtime_parity import check_repo


ROOT = Path(__file__).parents[1]


def test_repository_runtime_docs_share_one_policy():
    assert check_repo(ROOT) == []


def test_copied_control_is_rejected(tmp_path):
    for relative in (
        "AGENTS.md",
        "CLAUDE.md",
        "CODEX.md",
        "docs/governance/session-governance.md",
        "docs/governance/control-catalog.json",
    ):
        source = ROOT / relative
        target = tmp_path / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(source.read_text())

    with (tmp_path / "CLAUDE.md").open("a") as handle:
        handle.write("\n## 1. Intent before action\n")

    errors = check_repo(tmp_path)
    assert any("copies policy controls" in error for error in errors)


def test_missing_claude_agents_import_is_rejected(tmp_path):
    for relative in (
        "AGENTS.md",
        "CLAUDE.md",
        "CODEX.md",
        "docs/governance/session-governance.md",
        "docs/governance/control-catalog.json",
    ):
        source = ROOT / relative
        target = tmp_path / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(source.read_text())
    claude = tmp_path / "CLAUDE.md"
    claude.write_text(claude.read_text().replace("@AGENTS.md\n", ""))

    errors = check_repo(tmp_path)

    assert any("explicitly import @AGENTS.md" in error for error in errors)


@pytest.mark.parametrize(
    "workflow",
    [
        *sorted((ROOT / ".github/workflows").glob("*.yml")),
        ROOT / "src/agentic_task/resources/agent-review.yml",
    ],
)
def test_active_workflow_actions_are_pinned_to_full_commit(workflow: Path) -> None:
    references = re.findall(r"^\s*uses:\s*([^\s#]+)", workflow.read_text(), re.MULTILINE)
    assert references, f"expected at least one action reference in {workflow}"
    for reference in references:
        if reference.startswith("./"):
            continue
        assert re.fullmatch(r"[^@\s]+@[0-9a-f]{40}", reference), (
            f"mutable action reference in {workflow}: {reference}"
        )
