from __future__ import annotations

import hashlib
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest


@pytest.fixture
def portable_rollout_runtime(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Give operator tests isolated paths and a sealed Linux runtime."""
    rollout = _rollout_module(request.module)
    developer_root = tmp_path / "portable-developer-root"
    codex_state = tmp_path / "portable-codex-state"
    private_temp = tmp_path / "portable-private-tmp"
    developer_root.mkdir(mode=0o700)
    codex_state.mkdir(mode=0o700)
    private_temp.mkdir(mode=0o700)
    monkeypatch.setattr(rollout, "DEVELOPER_ROOT", developer_root)
    monkeypatch.setattr(rollout, "CODEX_STATE", codex_state)
    monkeypatch.setattr(rollout, "PRIVATE_TEMP_ROOT", private_temp)

    production_runtime_available = all(
        path.exists()
        for path in (
            rollout.SYSTEM_PYTHON,
            rollout.SYSTEM_STDLIB,
            rollout.INSTALLER_SOURCE_ROOT,
        )
    )
    if production_runtime_available:
        return

    system_python = next(
        candidate.resolve(strict=True)
        for candidate in (Path("/usr/bin/python3"), Path(sys.executable))
        if candidate.exists()
    )
    system_stdlib = Path(
        subprocess.run(
            [
                system_python,
                "-I",
                "-S",
                "-c",
                "import sysconfig; print(sysconfig.get_path('stdlib'))",
            ],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
    )
    source_root = Path(__file__).resolve().parents[1] / "src/agentic_task"
    source_parent = source_root.parent
    pinned_files = {
        archive_name: hashlib.sha256((source_parent / archive_name).read_bytes()).hexdigest()
        for archive_name in rollout.PINNED_INSTALLER_FILES
    }
    monkeypatch.setattr(rollout, "SYSTEM_PYTHON", system_python)
    monkeypatch.setattr(rollout, "SYSTEM_STDLIB", system_stdlib)
    monkeypatch.setattr(rollout, "INSTALLER_SOURCE_ROOT", source_root)
    monkeypatch.setattr(rollout, "PINNED_INSTALLER_FILES", pinned_files)


def _rollout_module(test_module: ModuleType) -> ModuleType:
    direct = getattr(test_module, "rollout", None)
    if isinstance(direct, ModuleType):
        return direct
    upgrade = getattr(test_module, "upgrade", None)
    nested = getattr(upgrade, "rollout", None)
    if isinstance(nested, ModuleType):
        return nested
    raise AssertionError("portable_rollout_runtime requires a rollout operator module")
