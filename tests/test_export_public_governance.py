import importlib.util
from pathlib import Path


MODULE_PATH = Path(__file__).parents[1] / "scripts/export_public_governance.py"
SPEC = importlib.util.spec_from_file_location("export_public_governance", MODULE_PATH)
exporter = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(exporter)


def test_export_contains_governance_and_skills_but_no_private_analysis(tmp_path):
    exporter.export(tmp_path)

    assert (tmp_path / "docs/governance/control-catalog.json").is_file()
    assert (tmp_path / "skills/checkpoint/SKILL.md").is_file()
    assert (tmp_path / "templates/AGENTS.md.tmpl").is_file()
    assert not (tmp_path / "docs/lessons").exists()

