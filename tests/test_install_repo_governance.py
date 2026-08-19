import importlib.util
from pathlib import Path


MODULE_PATH = Path(__file__).parents[1] / "scripts/install_repo_governance.py"
SPEC = importlib.util.spec_from_file_location("install_repo_governance", MODULE_PATH)
installer = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(installer)


def test_install_is_self_contained_and_has_no_runtime_files(tmp_path):
    installer.install(tmp_path)

    target = tmp_path / "docs/governance"
    assert (target / "session-governance.md").is_file()
    assert (target / "control-catalog.json").is_file()
    assert not (tmp_path / "CLAUDE.md").exists()
    assert not (tmp_path / "CODEX.md").exists()

