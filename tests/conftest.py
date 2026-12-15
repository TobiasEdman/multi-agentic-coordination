from __future__ import annotations

import hashlib
import re
import shutil
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers",
        "real_base_roster: read the people roster through the gate's own base reader "
        "instead of the default empty protected base",
    )


@pytest.fixture(autouse=True)
def _no_roster_on_the_protected_base(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every test runs against a protected base without a people roster.

    That is the backward-compatible state (phase 1 of the human collaboration
    plan): without a roster the gate keeps the single-owner rule, so tests
    written before the roster existed see the gate they were written for and
    their GitHub fakes are not asked for git objects they never modelled.
    Tests of the roster itself opt out with ``@pytest.mark.real_base_roster``.
    """
    if request.node.get_closest_marker("real_base_roster") is not None:
        return
    from agentic_task import comms_protocol

    monkeypatch.setattr(
        comms_protocol, "protected_base_roster",
        lambda repo, base_sha=None, *, reader=None, pull=None: None,
    )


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

    system_runtime_available = all(
        path.exists() for path in (rollout.SYSTEM_PYTHON, rollout.SYSTEM_STDLIB)
    )
    production_runtime_available = (
        system_runtime_available and rollout.INSTALLER_SOURCE_ROOT.exists()
    )
    portable_v2 = rollout.PINNED_INSTALLER_VERSION == "2"
    if production_runtime_available and not portable_v2:
        return

    if not system_runtime_available:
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
    pinned_names = set(rollout.PINNED_INSTALLER_FILES)
    if portable_v2:
        portable_parent = tmp_path / "portable-installer-v2"
        portable_source = portable_parent / "agentic_task"
        shutil.copytree(source_root, portable_source)
        installer_path = portable_source / "installer.py"
        installer_text = installer_path.read_text(encoding="utf-8")
        # These operator tests exercise rollout mechanics (environment
        # scrubbing, pinning, isolation), not published resource bytes, so
        # the version constant is rewritten to the pinned v2 regardless of
        # the current live installer version. Published v2/v3 resource bytes
        # are separately locked to hardcoded hashes in test_installer.py.
        markers = re.findall(r'^INSTALLER_VERSION = "\d+"$', installer_text, flags=re.M)
        if len(markers) != 1:
            raise AssertionError("portable v2 installer version marker changed")
        installer_path.write_text(
            installer_text.replace(markers[0], 'INSTALLER_VERSION = "2"', 1),
            encoding="utf-8",
        )
        # The synthesized v2 archive runs the CURRENT installer module (with
        # a rewritten version constant), so it must carry the module's full
        # import closure and every resource the v4 code can reference.
        pinned_names.update(
            {
                "agentic_task/governance_git.py",
                "agentic_task/verified_context.py",
            }
        )
        pinned_names.update(
            f"agentic_task/resources/{path.name}"
            for path in (portable_source / "resources").iterdir()
            if path.is_file()
        )
        source_root = portable_source
    source_parent = source_root.parent
    pinned_files = {
        archive_name: hashlib.sha256((source_parent / archive_name).read_bytes()).hexdigest()
        for archive_name in pinned_names
    }
    if not system_runtime_available:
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
