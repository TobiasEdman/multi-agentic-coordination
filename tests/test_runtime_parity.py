from pathlib import Path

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
