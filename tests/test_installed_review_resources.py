from __future__ import annotations

import base64
import errno
import hashlib
import importlib.util
import json
import os
import platform
import pwd
import re
import shlex
import shutil
import stat
import subprocess
import sys
import sysconfig
import tomllib
import zipfile
from copy import deepcopy
from concurrent.futures import ThreadPoolExecutor
from importlib.resources import files
from importlib import metadata
from pathlib import Path
from types import SimpleNamespace

import pytest
import typer

from agentic_task import cli, installer
from agentic_task import verified_context
from agentic_task import verified_toolchain as toolchain
from agentic_task.verified_context import (
    VerifiedContextError,
    open_verified_active_binding_output_root,
    open_verified_governance_credential_root,
    require_verified_repo,
)

RESOURCE_ROOT = files("agentic_task.resources")
REPO_ROOT = Path(__file__).resolve().parents[1]
# The historical installer-v4 template exactly as the authenticated operator
# package carries it. verify() always supplies these bytes, so the tests do too.
LEGACY_V4_LOCK = RESOURCE_ROOT.joinpath("toolchain-lock-installer-v4.json").read_bytes()
PROMPTS = (
    "docs-reviewer.md",
    "pragmatic-reviewer.md",
    "reviewer-system-contract.md",
    "security-reviewer.md",
)


def _materialize_review_resources(root: Path) -> None:
    prompts = root / ".agents/prompts"
    prompts.mkdir(parents=True)
    for name in PROMPTS:
        (prompts / name).write_bytes(RESOURCE_ROOT.joinpath(name).read_bytes())
    for name in ("review-resource-check.py", "review-resources.json"):
        (root / ".agents" / name).write_bytes(RESOURCE_ROOT.joinpath(name).read_bytes())


def _run_review_check(root: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-I", "-S", str(root / ".agents/review-resource-check.py")],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )


def test_non_gating_review_resource_check_is_exact_and_fail_closed(tmp_path: Path) -> None:
    _materialize_review_resources(tmp_path)
    valid = _run_review_check(tmp_path)
    assert valid.returncode == 0, valid.stderr
    assert "no reviewer ran" in valid.stdout

    prompt = tmp_path / ".agents/prompts/security-reviewer.md"
    prompt.write_text("tampered\n")
    tampered = _run_review_check(tmp_path)
    assert tampered.returncode == 1
    assert "digest mismatch" in tampered.stderr

    manifest_path = tmp_path / ".agents/review-resources.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["files"][".agents/prompts/security-reviewer.md"] = hashlib.sha256(
        prompt.read_bytes()
    ).hexdigest()
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n")
    rehashed_tamper = _run_review_check(tmp_path)
    assert rehashed_tamper.returncode == 1
    assert "manifest digest mismatch" in rehashed_tamper.stderr


def test_review_resource_check_rejects_symlink_without_reading_target(tmp_path: Path) -> None:
    _materialize_review_resources(tmp_path)
    target = tmp_path / "secret.txt"
    secret = "do-not-disclose"
    target.write_text(secret)
    prompt = tmp_path / ".agents/prompts/docs-reviewer.md"
    prompt.unlink()
    prompt.symlink_to(target)

    result = _run_review_check(tmp_path)

    assert result.returncode == 1
    assert secret not in result.stderr


def test_packaged_review_workflow_is_explicitly_non_gating_and_pinned() -> None:
    workflow = RESOURCE_ROOT.joinpath("agent-review.yml").read_text()
    checker = RESOURCE_ROOT.joinpath("review-resource-check.py").read_bytes()
    manifest_bytes = RESOURCE_ROOT.joinpath("review-resources.json").read_bytes()
    assert "Review resource setup (non-gating)" in workflow
    assert "Validate resources only (no reviewer)" in workflow
    assert "No reviewer ran" in workflow
    assert "timeout-minutes: 5" in workflow
    assert "persist-credentials: false" in workflow
    assert "actions/checkout@11bd71901bbe5b1630ceea73d27597364c9af683" in workflow
    assert "ref: ${{ github.event.pull_request.head.sha }}" in workflow
    assert "actions/checkout@v" not in workflow
    assert f"VERIFIER_SHA256: {hashlib.sha256(checker).hexdigest()}" in workflow
    assert hashlib.sha256(manifest_bytes).hexdigest().encode() in checker
    manifest = json.loads(manifest_bytes)
    assert set(manifest["files"]) == {f".agents/prompts/{name}" for name in PROMPTS}


def _git(repo: Path, *arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["/usr/bin/git", "-C", str(repo), *arguments],
        capture_output=True,
        text=True,
        check=True,
    )


def _repository(path: Path) -> Path:
    path.mkdir()
    _git(path, "init", "-q")
    _git(path, "config", "user.name", "Toolchain Test")
    _git(path, "config", "user.email", "toolchain@example.invalid")
    (path / "README.md").write_text("fixture\n")
    _git(path, "add", "README.md")
    _git(path, "commit", "-qm", "fixture")
    return path


def _verified_environment(repo: Path) -> dict[str, str]:
    git = Path("/usr/bin/git")
    environment = toolchain._trusted_environment(
        repo,
        git,
        "Toolchain Test",
        "toolchain@example.invalid",
    )
    environment["AGENTIC_VERIFIED_GIT_EXECUTABLE_IDENTITY"] = toolchain._regular_identity(git)
    # Resolve first: on Linux /usr/bin/python3 is a symlink, and the trusted
    # identity check correctly accepts only the regular file it points to.
    system_python = Path("/usr/bin/python3").resolve()
    environment["AGENTIC_VERIFIED_PYTHON"] = str(system_python)
    environment["AGENTIC_VERIFIED_PYTHON_IDENTITY"] = toolchain._regular_identity(system_python)
    environment["AGENTIC_VERIFIED_BASE_PREFIX"] = "/usr"
    environment["AGENTIC_VERIFIED_BASE_PREFIX_IDENTITY"] = toolchain._directory_marker(Path("/usr"))
    environment["AGENTIC_VERIFIED_STDLIB"] = "/usr/lib"
    environment["AGENTIC_VERIFIED_STDLIB_IDENTITY"] = toolchain._directory_marker(Path("/usr/lib"))
    runtime_root = repo.parent / f"{repo.name}-runtime-root"
    operator_prefix = repo.parent / f"{repo.name}-operator-prefix"
    site_root = operator_prefix / "lib/python-test/site-packages"
    runtime_root.mkdir(mode=0o700, exist_ok=True)
    site_root.mkdir(parents=True, exist_ok=True)
    runtime_library = runtime_root / "runtime-library"
    runtime_library.write_bytes(b"runtime library fixture\n")
    environment["AGENTIC_VERIFIED_RUNTIME_ROOT"] = str(runtime_root)
    environment["AGENTIC_VERIFIED_RUNTIME_ROOT_IDENTITY"] = toolchain._directory_marker(
        runtime_root
    )
    environment["AGENTIC_VERIFIED_OPERATOR_PREFIX"] = str(operator_prefix)
    environment["AGENTIC_VERIFIED_OPERATOR_PREFIX_IDENTITY"] = toolchain._directory_marker(
        operator_prefix
    )
    environment["AGENTIC_VERIFIED_SITE_ROOT"] = str(site_root)
    environment["AGENTIC_VERIFIED_SITE_ROOT_IDENTITY"] = toolchain._directory_marker(site_root)
    readme_snapshot = toolchain._config_snapshot(repo, "README.md", optional=False)
    toolchain._store_config_binding(
        environment,
        "AGENTIC_VERIFIED_PYVENV",
        repo / "README.md",
        readme_snapshot,
    )
    toolchain._store_config_binding(
        environment,
        "AGENTIC_VERIFIED_STDLIB_ZIP",
        Path("/usr/lib/agentic-nonexistent-python.zip"),
        None,
    )
    toolchain._store_config_binding(
        environment,
        "AGENTIC_VERIFIED_RUNTIME_LIBRARY",
        runtime_library,
        toolchain._config_snapshot(
            runtime_root,
            runtime_library.name,
            optional=False,
            max_bytes=toolchain._MAX_RUNTIME_FILE_BYTES,
        ),
        max_bytes=toolchain._MAX_RUNTIME_FILE_BYTES,
    )
    release_root = repo.parent / f"{repo.name}-operator-trust"
    release_root.mkdir(mode=0o700, exist_ok=True)
    release_lock = release_root / "toolchain-lock.json"
    release_lock.write_text("fixture release receipt\n")
    environment["AGENTIC_VERIFIED_RELEASE_ROOT"] = str(release_root)
    environment["AGENTIC_VERIFIED_RELEASE_ROOT_IDENTITY"] = toolchain._directory_marker(
        release_root
    )
    toolchain._store_config_binding(
        environment,
        "AGENTIC_VERIFIED_RELEASE_LOCK",
        release_lock,
        toolchain._config_snapshot(release_root, release_lock.name, optional=False),
    )
    environment["AGENTIC_VERIFIED_REPO_LOCK_PATH"] = str(repo / ".agents/toolchain-lock.json")
    environment["AGENTIC_VERIFIED_REPO_LOCK_SHA256"] = "0" * 64
    environment["AGENTIC_VERIFIED_REPO_LOCK_STATE"] = "bootstrap-absent"
    environment["AGENTIC_VERIFIED_REPO_AGENTS_STATE"] = "absent"
    toolchain._bind_repository_git_state(repo, git, environment)
    toolchain._audit_local_git_config(repo, git, environment)
    return environment


def _activate_verified_environment(monkeypatch: pytest.MonkeyPatch, values: dict[str, str]) -> None:
    for name in tuple(os.environ):
        if name.startswith("AGENTIC_VERIFIED_") or name == "AGENTIC_GIT_EXECUTABLE":
            monkeypatch.delenv(name, raising=False)
    for name, value in values.items():
        monkeypatch.setenv(name, value)


def test_repository_never_installs_an_executable_verifier() -> None:
    assert not RESOURCE_ROOT.joinpath("verified-toolchain.py").is_file()
    assert RESOURCE_ROOT.joinpath("toolchain-lock.json").is_file()


def test_installed_operator_instructions_match_verified_service_contract() -> None:
    instructions = RESOURCE_ROOT.joinpath("agents-readme.md").read_text()
    for required in (
        '"$OPERATOR_PYTHON" -I -S -B',
        '"$OPERATOR_RELEASE_ROOT/verified_toolchain.py" preflight',
        '--operator-prefix "$OPERATOR_PREFIX"',
        '--runtime-root "$OPERATOR_RUNTIME_ROOT"',
        "Darwin-arm64-cpython-314)",
        "Linux-aarch64-cpython-312)",
        'OPERATOR_RUNTIME_LIBRARY="$OPERATOR_BASE_PREFIX/',
        'OPERATOR_VENV_RUNTIME_LIBRARY="$OPERATOR_PREFIX/',
        'OPERATOR_WHEEL_SHA256="$(',
        'OPERATOR_WHEEL_REQUIREMENT="multi-agentic @ file://',
        '--hash-tool "$OPERATOR_HASH"',
        '--governance-credential-root "$GOVERNANCE_CREDENTIAL_ROOT"',
        '--governance-origin-file "$GOVERNANCE_ORIGIN_FILE"',
        '--governance-token-file "$GOVERNANCE_TOKEN_FILE"',
        'agentic-task -- governance session-start "$REPOSITORY"',
        "agentic-active-binding --",
        '--operator-data-root "$OPERATOR_DATA_ROOT"',
        'os.mkdir("active-bindings", 0o700, dir_fd=root_fd)',
        "follow_symlinks=False",
        "agentic-policy-verify --",
        "Never source or retain activation helpers",
    ):
        assert required in instructions
    for stale in (
        "--credential-helper",
        '"$OPERATOR_PREFIX/bin/python" -I',
        '"$OPERATOR_VENV/bin/python"',
        "/absolute/operator-venv/bin/python",
        "agentic-task -- authority",
        "agentic-task -- claim",
        "agentic-task -- complete",
        "agentic-create-active-binding",
        "source bin/activate",
        " shasum ",
        " cut ",
    ):
        assert stale not in instructions

    lock = toolchain._load_lock(RESOURCE_ROOT.joinpath("toolchain-lock.json").read_bytes())
    for profile in lock["runtime_profiles"].values():
        assert profile["python"]["base_executable_relative_path"] in instructions
        assert profile["python"]["runtime_library_relative_path"] in instructions
        for specification in profile["tools"].values():
            assert specification["relative_path"] in instructions
    assert instructions.count('"$RELEASE_OUTPUT_PARENT/Darwin-arm64-cpython-314-') == len(
        toolchain._INSTALL_PROFILE_EXTRAS
    )
    assert instructions.count('"$RELEASE_OUTPUT_PARENT/Linux-aarch64-cpython-312-') == len(
        toolchain._INSTALL_PROFILE_EXTRAS
    )
    assert '--install-profile "$INSTALL_PROFILE"' in instructions
    assert "Only the coordination profile performs repository" in instructions

    shell_blocks = re.findall(r"~~~bash\n(.*?)\n\s*~~~", instructions, re.DOTALL)
    assert shell_blocks
    shells = [shell for shell in ("/bin/bash", "/bin/zsh") if Path(shell).exists()]
    assert "/bin/bash" in shells
    for shell in shells:
        for block in shell_blocks:
            checked = subprocess.run(
                [shell, "-n"],
                input=block,
                text=True,
                capture_output=True,
                check=False,
                timeout=5,
            )
            assert checked.returncode == 0, checked.stderr


def test_installed_active_binding_preflight_creates_and_checks_private_root(
    tmp_path: Path,
) -> None:
    instructions = RESOURCE_ROOT.joinpath("agents-readme.md").read_text()
    active_binding_section = instructions[instructions.index("ACTIVE_BINDING_OUTPUT=") :]
    match = re.search(
        r'"\$OPERATOR_PYTHON" -I -S -B -c \'(?P<program>.*?)'
        r"\n\s*' \"\$OPERATOR_DATA_ROOT\" \"\$ACTIVE_BINDING_OUTPUT\"",
        active_binding_section,
        re.DOTALL,
    )
    assert match is not None

    data_root = tmp_path / "operator-data"
    data_root.mkdir(mode=0o700)
    output = data_root / "active-bindings/example-consumer.json"
    command = [
        sys.executable,
        "-I",
        "-S",
        "-B",
        "-c",
        match.group("program"),
        str(data_root),
        str(output),
    ]

    created = subprocess.run(command, capture_output=True, text=True, check=False, timeout=5)
    assert created.returncode == 0, created.stderr
    output_root = data_root / "active-bindings"
    assert stat.S_IMODE(output_root.stat().st_mode) == 0o700

    output.write_text("occupied\n")
    occupied = subprocess.run(command, capture_output=True, text=True, check=False, timeout=5)
    assert occupied.returncode != 0
    assert "must not already exist" in occupied.stderr


def test_lock_binds_reproducible_source_wheel_and_dependency_trees() -> None:
    lock = toolchain._load_lock(RESOURCE_ROOT.joinpath("toolchain-lock.json").read_bytes())
    source = lock["package"]["reviewed_source"]
    wheel = lock["package"]["wheel"]
    assert source["repository"].startswith("https://github.com/")
    assert len(source["commit"]) == 40
    assert len(source["uv_lock_sha256"]) == 64
    assert wheel["filename"] == "multi_agentic-0.7.8-py3-none-any.whl"
    assert len(wheel["sha256"]) == 64
    assert set(lock["runtime_profiles"]) == {
        "Darwin-arm64-cpython-314",
        "Linux-aarch64-cpython-312",
    }
    for profile in lock["runtime_profiles"].values():
        assert "multi-agentic" in profile["distributions"]
        assert set(profile["install_profiles"]) == {
            "coordination",
            "operator",
            "service",
            "worker",
        }
        all_specs = list(profile["distributions"].values())
        for install_profile in profile["install_profiles"].values():
            all_specs.extend(install_profile["additional_distributions"].values())
        for spec in all_specs:
            assert len(spec["tree_sha256"]) == 64
            assert len(spec["artifact"]["sha256"]) == 64


def test_console_inventory_and_install_profile_matrix_match_project_metadata() -> None:
    project = tomllib.loads(Path(__file__).parents[1].joinpath("pyproject.toml").read_text())
    assert project["project"]["scripts"] == toolchain._EXPECTED_CONSOLE_SCRIPTS
    for profile in toolchain._load_lock(RESOURCE_ROOT.joinpath("toolchain-lock.json").read_bytes())[
        "runtime_profiles"
    ].values():
        for name, expected in toolchain._INSTALL_PROFILE_ENTRYPOINTS.items():
            assert profile["install_profiles"][name]["entrypoints"] == list(expected)
            assert profile["install_profiles"][name]["extras"] == list(
                toolchain._INSTALL_PROFILE_EXTRAS[name]
            )


@pytest.mark.parametrize(
    ("version", "cache_tag", "names"),
    [
        ("3.14.3", "cpython-314", ["python", "python3", "python3.14", "𝜋thon"]),
        ("3.14.3", "cpython-314", ["python", "python3"]),
        ("3.14.3", "cpython-313", ["python", "python3", "python3.14"]),
        ("3.14", "cpython-314", ["python", "python3", "python3.14"]),
    ],
)
def test_lock_requires_exact_profile_interpreter_inventory(
    version: str, cache_tag: str, names: list[str]
) -> None:
    lock = json.loads(RESOURCE_ROOT.joinpath("toolchain-lock.json").read_text())
    profile = lock["runtime_profiles"]["Darwin-arm64-cpython-314"]
    profile["python"]["version"] = version
    profile["platform"]["python_cache_tag"] = cache_tag
    profile["python"]["venv_python_names"] = names

    with pytest.raises(toolchain.VerificationError, match="runtime profile"):
        toolchain._load_lock((json.dumps(lock) + "\n").encode())


def test_launcher_tools_require_their_exact_install_profile() -> None:
    for tool, profile in toolchain._LAUNCHER_TOOL_PROFILES.items():
        toolchain._require_tool_install_profile(tool, profile)
        for wrong in set(toolchain._INSTALL_PROFILE_EXTRAS) - {profile}:
            with pytest.raises(toolchain.VerificationError, match="requires the"):
                toolchain._require_tool_install_profile(tool, wrong)
    for profile in toolchain._INSTALL_PROFILE_EXTRAS:
        toolchain._require_tool_install_profile("verify", profile)


def test_install_profile_smoke_imports_every_enabled_tool_and_lazy_dependency(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lock = _synthetic_published_lock()
    current = toolchain._runtime_profile_key()
    lock["runtime_profiles"][current] = deepcopy(
        lock["runtime_profiles"]["Darwin-arm64-cpython-314"]
    )
    site_root = tmp_path / "site-packages"
    site_root.mkdir()
    observed: list[str] = []

    def fake_import(name: str) -> object:
        observed.append(name)
        origin = site_root / Path(*name.split(".")) / "__init__.py"
        origin.parent.mkdir(parents=True, exist_ok=True)
        origin.touch(exist_ok=True)
        return type("Imported", (), {"__file__": str(origin)})()

    monkeypatch.setattr(toolchain.importlib, "import_module", fake_import)
    for profile in toolchain._INSTALL_PROFILE_EXTRAS:
        observed.clear()
        toolchain._smoke_install_profile(lock, profile, site_root)
        expected = {
            *(
                toolchain._EXPECTED_CONSOLE_SCRIPTS[entrypoint].split(":", 1)[0]
                for entrypoint in toolchain._INSTALL_PROFILE_ENTRYPOINTS[profile]
            ),
            *toolchain._INSTALL_PROFILE_IMPORT_PROBES[profile],
        }
        assert set(observed) == expected

    monkeypatch.setattr(
        toolchain.importlib,
        "import_module",
        lambda _name: type("Imported", (), {"__file__": "/tmp/ambient.py"})(),
    )
    with pytest.raises(toolchain.VerificationError, match="escaped"):
        toolchain._smoke_install_profile(lock, "coordination", site_root)


def test_generation_derives_exact_profile_extras_and_unique_artifacts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    common_names = {"click", "jsonschema", "multi-agentic", "typer"}
    extra_names = {
        "cryptography",
        "psycopg",
        "psycopg-binary",
        "pyjwt",
    }
    runtime_profile = {
        "distributions": {name: {} for name in common_names},
        "install_profiles": {
            "operator": {"additional_distributions": {}},
        },
    }

    class FakeDistribution:
        def __init__(self, name: str) -> None:
            self.metadata = {"Name": name}
            self.version = "1.0.0"

    installed = sorted(common_names | extra_names)
    monkeypatch.setattr(
        toolchain.metadata,
        "distributions",
        lambda **_kwargs: [FakeDistribution(name) for name in installed],
    )
    artifacts = {
        (name, "1.0.0"): {f"{name.replace('-', '_')}-1.0.0-py3-none-any.whl": "a" * 64}
        for name in extra_names
    }
    tags = {name: {"py3-none-any"} for name in installed}
    combined = toolchain._generation_install_profile(
        runtime_profile,
        "operator",
        tmp_path,
        artifacts,
        tags,
    )
    assert set(combined) == common_names | extra_names
    assert (
        set(runtime_profile["install_profiles"]["operator"]["additional_distributions"])
        == extra_names
    )

    artifacts[("cryptography", "1.0.0")]["cryptography_alt-1.0.0-py3-none-any.whl"] = "b" * 64
    with pytest.raises(toolchain.VerificationError, match="no unique exact wheel"):
        toolchain._generation_install_profile(
            runtime_profile,
            "operator",
            tmp_path,
            artifacts,
            tags,
        )


def _synthetic_published_lock() -> dict[str, object]:
    lock = deepcopy(
        toolchain._load_lock(RESOURCE_ROOT.joinpath("toolchain-lock.json").read_bytes())
    )
    package = lock["package"]
    package["reviewed_source"]["commit"] = "b" * 40
    package["reviewed_source"]["uv_lock_sha256"] = "b" * 64
    package["preflight"]["sha256"] = "b" * 64
    package["wheel"]["sha256"] = "b" * 64
    package["wheel"]["embedded_lock_sha256"] = "b" * 64
    lock["package_file_count"] = 10
    lock["package_tree_sha256"] = "b" * 64
    for profile in lock["runtime_profiles"].values():
        profile["python"]["base_executable_sha256"] = "b" * 64
        profile["python"]["runtime_library_sha256"] = "b" * 64
        profile["python"]["stdlib_file_count"] = 10
        profile["python"]["stdlib_tree_sha256"] = "b" * 64
        for specification in profile["tools"].values():
            specification["sha256"] = "b" * 64
        for specification in profile["distributions"].values():
            specification["tree_sha256"] = "b" * 64
            specification["artifact"]["sha256"] = "b" * 64
        common = set(profile["distributions"])
        for name, install_profile in profile["install_profiles"].items():
            additional = install_profile["additional_distributions"]
            for distribution in sorted(
                toolchain._INSTALL_PROFILE_REQUIRED_DISTRIBUTIONS[name] - common
            ):
                additional[distribution] = {
                    "artifact": {
                        "filename": (f"{distribution.replace('-', '_')}-1.0.0-py3-none-any.whl"),
                        "sha256": "b" * 64,
                    },
                    "tree_sha256": "b" * 64,
                    "version": "1.0.0",
                }
    return lock


def _published_security_fields() -> list[tuple[str, ...]]:
    lock = _synthetic_published_lock()
    fields: list[tuple[str, ...]] = [
        ("package", "reviewed_source", "commit"),
        ("package", "reviewed_source", "uv_lock_sha256"),
        ("package", "preflight", "sha256"),
        ("package", "wheel", "sha256"),
        ("package", "wheel", "embedded_lock_sha256"),
        ("package_file_count",),
        ("package_tree_sha256",),
    ]
    for profile_name, profile in lock["runtime_profiles"].items():
        fields.extend(
            [
                ("runtime_profiles", profile_name, "python", "base_executable_sha256"),
                ("runtime_profiles", profile_name, "python", "runtime_library_sha256"),
                ("runtime_profiles", profile_name, "python", "stdlib_file_count"),
                ("runtime_profiles", profile_name, "python", "stdlib_tree_sha256"),
            ]
        )
        fields.extend(
            ("runtime_profiles", profile_name, "tools", tool_name, "sha256")
            for tool_name in profile["tools"]
        )
        for distribution_name in profile["distributions"]:
            fields.append(
                (
                    "runtime_profiles",
                    profile_name,
                    "distributions",
                    distribution_name,
                    "tree_sha256",
                )
            )
            fields.append(
                (
                    "runtime_profiles",
                    profile_name,
                    "distributions",
                    distribution_name,
                    "artifact",
                    "sha256",
                )
            )
        for install_name, install_profile in profile["install_profiles"].items():
            for distribution_name in install_profile["additional_distributions"]:
                fields.append(
                    (
                        "runtime_profiles",
                        profile_name,
                        "install_profiles",
                        install_name,
                        "additional_distributions",
                        distribution_name,
                        "tree_sha256",
                    )
                )
                fields.append(
                    (
                        "runtime_profiles",
                        profile_name,
                        "install_profiles",
                        install_name,
                        "additional_distributions",
                        distribution_name,
                        "artifact",
                        "sha256",
                    )
                )
    return fields


def test_synthetic_complete_profile_matrix_is_publishable() -> None:
    toolchain._require_published_lock(_synthetic_published_lock())


@pytest.mark.parametrize(
    ("filename", "runtime_platform", "expected"),
    [
        (
            "cryptography-50.0.0-cp311-abi3-macosx_11_0_arm64.whl",
            {
                "compatibility_tag": "macosx_11_0_arm64",
                "python_cache_tag": "cpython-314",
                "machine": "arm64",
                "system": "Darwin",
            },
            True,
        ),
        (
            "cryptography-50.0.0-cp311-abi3-manylinux_2_34_aarch64.whl",
            {
                "compatibility_tag": "manylinux_2_36_aarch64",
                "python_cache_tag": "cpython-312",
                "machine": "aarch64",
                "system": "Linux",
            },
            True,
        ),
        (
            "future-1.0.0-cp314-abi3-manylinux_2_34_aarch64.whl",
            {
                "compatibility_tag": "manylinux_2_36_aarch64",
                "python_cache_tag": "cpython-312",
                "machine": "aarch64",
                "system": "Linux",
            },
            False,
        ),
        (
            "exact-1.0.0-cp311-cp311-manylinux_2_34_aarch64.whl",
            {
                "compatibility_tag": "manylinux_2_36_aarch64",
                "python_cache_tag": "cpython-312",
                "machine": "aarch64",
                "system": "Linux",
            },
            False,
        ),
        (
            "legacy-1.0.0-cp312-cp312-manylinux2014_aarch64.whl",
            {
                "compatibility_tag": "manylinux_2_36_aarch64",
                "python_cache_tag": "cpython-312",
                "machine": "aarch64",
                "system": "Linux",
            },
            True,
        ),
        (
            "python2_only-1.0.0-py2-none-any.whl",
            {
                "compatibility_tag": "manylinux_2_36_aarch64",
                "python_cache_tag": "cpython-312",
                "machine": "aarch64",
                "system": "Linux",
            },
            False,
        ),
        (
            "cross_major-1.0.0-cp27-abi3-manylinux_2_17_aarch64.whl",
            {
                "compatibility_tag": "manylinux_2_36_aarch64",
                "python_cache_tag": "cpython-312",
                "machine": "aarch64",
                "system": "Linux",
            },
            False,
        ),
        (
            "future_glibc-1.0.0-cp312-cp312-manylinux_2_99_aarch64.whl",
            {
                "compatibility_tag": "manylinux_2_36_aarch64",
                "python_cache_tag": "cpython-312",
                "machine": "aarch64",
                "system": "Linux",
            },
            False,
        ),
        (
            "future_macos-1.0.0-cp314-cp314-macosx_99_0_arm64.whl",
            {
                "compatibility_tag": "macosx_11_0_arm64",
                "python_cache_tag": "cpython-314",
                "machine": "arm64",
                "system": "Darwin",
            },
            False,
        ),
        (
            "substring-1.0.0-cp312-cp312-manylinux_2_17_fakeaarch64.whl",
            {
                "compatibility_tag": "manylinux_2_36_aarch64",
                "python_cache_tag": "cpython-312",
                "machine": "aarch64",
                "system": "Linux",
            },
            False,
        ),
        (
            "generic-1.0.0-cp312-cp312-linux_aarch64.whl",
            {
                "compatibility_tag": "manylinux_2_36_aarch64",
                "python_cache_tag": "cpython-312",
                "machine": "aarch64",
                "system": "Linux",
            },
            False,
        ),
    ],
)
def test_artifact_profile_accepts_only_compatible_abi(
    filename: str, runtime_platform: dict[str, str], expected: bool
) -> None:
    assert toolchain._artifact_matches_profile(filename, runtime_platform) is expected


@pytest.mark.parametrize(
    "compatibility_tag",
    ["macosx_11_0_fakearm64", "linux_arm64", "macosx_11_arm64"],
)
def test_lock_schema_rejects_noncanonical_runtime_compatibility_tag(
    compatibility_tag: str,
) -> None:
    lock = json.loads(RESOURCE_ROOT.joinpath("toolchain-lock.json").read_bytes())
    profile = next(
        candidate
        for candidate in lock["runtime_profiles"].values()
        if candidate["platform"]["system"] == "Darwin"
    )
    profile["platform"]["compatibility_tag"] = compatibility_tag

    with pytest.raises(toolchain.VerificationError, match="runtime profile is invalid"):
        toolchain._load_lock(json.dumps(lock).encode())


def test_release_build_command_is_offline_hash_constrained_and_config_free() -> None:
    arguments = toolchain._release_build_arguments(
        Path("/runtime/uv"),
        Path("/source/build-constraints.txt"),
        Path("/output"),
        Path("/source"),
    )

    assert arguments == [
        "/runtime/uv",
        "build",
        "--offline",
        "--no-config",
        "--require-hashes",
        "--build-constraints",
        "/source/build-constraints.txt",
        "--no-create-gitignore",
        "--wheel",
        "--out-dir",
        "/output",
        "/source",
    ]


@pytest.mark.parametrize(
    "script_name",
    ["prepare-and-generate-darwin.sh", "prepare-and-generate.sh"],
)
@pytest.mark.parametrize("ambient_home", [None, "/untrusted-ambient-home"])
def test_release_generator_has_private_home_without_passwd_entry(
    tmp_path: Path, script_name: str, ambient_home: str | None
) -> None:
    script = REPO_ROOT.joinpath("deploy/release-runtime", script_name).read_text()
    # Execute the actual generator command, with only its absolute Python
    # path adapted to the test host. The probe models the CLI's Path.home()
    # import under a container UID that has no passwd entry.
    commands = [block for block in script.split("\n\n") if '"$verifier" generate-lock' in block]
    assert len(commands) == 1
    command = commands[0].replace("/usr/local/bin/python3.12", shlex.quote(sys.executable))
    private_home = tmp_path / "private stage" / "home"
    private_home.mkdir(parents=True, mode=0o700)
    probe = tmp_path / "probe.py"
    probe.write_text(
        "import pwd\n"
        "from pathlib import Path\n"
        "def missing_user(uid):\n"
        "    raise KeyError(uid)\n"
        "pwd.getpwuid = missing_user\n"
        "print(Path.home())\n"
    )
    environment = {
        "PATH": "/usr/bin:/bin",
        "temporary_root": str(private_home.parent),
        "base_python": sys.executable,
        "verifier": str(probe),
    }
    if ambient_home is not None:
        environment["HOME"] = ambient_home
    result = subprocess.run(
        ["/bin/sh", "-c", command],
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == str(private_home)


def test_release_preparation_scripts_validate_before_writing_and_clean_partial_state() -> None:
    scripts = {
        "deploy/release-runtime/prepare-and-generate-darwin.sh": (".D", ".DI"),
        "deploy/release-runtime/prepare-and-generate.sh": (".L", ".LI"),
    }
    for relative, (stage_prefix, input_prefix) in scripts.items():
        script = REPO_ROOT.joinpath(relative).read_text()
        assert "exec /usr/bin/env -i PATH=/usr/bin:/bin LC_ALL=C LANG=C" in script
        assert "temporary_root=$(/usr/bin/mktemp -d" in script
        assert "input_parent=$(/usr/bin/mktemp -d" in script
        assert (
            f'temporary_root=$(/usr/bin/mktemp -d "$stage_root/{stage_prefix}.XXXXXXXX")'
            in script
        )
        assert (
            f'input_parent=$(/usr/bin/mktemp -d "$stage_root/{input_prefix}.XXXXXXXX")'
            in script
        )
        assert ".staging.XXXXXXXX" not in script
        assert script.index("temporary_root=$(/usr/bin/mktemp -d") < script.index(
            "trap cleanup 0 1 2 15"
        )
        assert script.index("trap cleanup 0 1 2 15") < script.index(
            "input_parent=$(/usr/bin/mktemp -d"
        )
        assert script.index("input_parent=$(/usr/bin/mktemp -d") < script.index(
            "validate-release-inputs"
        )
        assert script.index("validate-release-inputs") < script.index("-m venv")
        assert '--snapshot-root "$input_root"' in script
        assert 'wheel="$input_root/multi_agentic-0.7.8-py3-none-any.whl"' in script
        assert 'template="$input_root/template.json"' in script
        assert 'uv_lock="$input_root/uv.lock"' in script
        assert 'verifier="$input_root/verified_toolchain.py"' in script
        assert 'requirements_root="$input_root"' in script
        assert '"$verifier" generate-lock' in script
        assert '--uv-lock "$uv_lock"' in script
        assert '"$verifier" publish-profile-output' in script
        assert '--staging-root "$temporary_root"' in script
        assert '--output-root "$output_root"' in script
        assert "trap cleanup 0 1 2 15" in script
        assert 'rm -rf "$temporary_root"' in script
        assert 'if [ -n "$input_parent" ]; then' in script
        assert 'rm -rf "$input_parent"' in script
        assert ".inputs-$$" not in script
        assert script.index("publish-profile-output") < script.index('rmdir "$input_root"')
        assert script.index('rmdir "$input_root"') < script.index('rmdir "$input_parent"')
        assert 'mv "$temporary_root" "$output_root"' not in script
        assert "--no-config" in script
        assert script.count("UV_LINK_MODE=copy") == 2
        for reviewed_input in toolchain._RELEASE_REQUIREMENT_INPUTS:
            assert f"--reviewed-input {reviewed_input}" in script


def test_private_release_snapshot_survives_source_path_tampering(tmp_path: Path) -> None:
    private = tmp_path / "private"
    private.mkdir(mode=0o700)
    private.chmod(0o700)
    source = tmp_path / "coordination.txt"
    source.write_bytes(b"reviewed\n")
    snapshot = private / "inputs"

    toolchain._write_private_release_snapshot(
        snapshot,
        {
            "coordination.txt": source.read_bytes(),
            "multi_agentic-0.7.8-py3-none-any.whl": b"reviewed-wheel",
        },
    )
    source.write_bytes(b"tampered after validation\n")

    assert stat.S_IMODE(snapshot.stat().st_mode) == 0o700
    assert snapshot.joinpath("coordination.txt").read_bytes() == b"reviewed\n"
    assert stat.S_IMODE(snapshot.joinpath("coordination.txt").stat().st_mode) == 0o600
    with pytest.raises(toolchain.VerificationError, match="must not already exist"):
        toolchain._write_private_release_snapshot(snapshot, {"coordination.txt": b"other"})


@pytest.mark.parametrize("name", ["", ".", "..", "nested/input.txt"])
def test_private_release_snapshot_rejects_unsafe_names(tmp_path: Path, name: str) -> None:
    private = tmp_path / "private"
    private.mkdir(mode=0o700)
    private.chmod(0o700)

    with pytest.raises(toolchain.VerificationError, match="unsafe entry"):
        toolchain._write_private_release_snapshot(private / "inputs", {name: b"content"})


def test_profile_publication_is_atomic_and_never_replaces(tmp_path: Path) -> None:
    parent = tmp_path / "private"
    parent.mkdir(mode=0o700)
    parent.chmod(0o700)
    source = parent / "staging"
    source.mkdir(mode=0o700)
    source.chmod(0o700)
    source.joinpath("template.json").write_text("reviewed\n")
    before = source.stat()
    output = parent / "published"

    toolchain._publish_directory_noreplace(source, output)

    assert not source.exists()
    assert output.joinpath("template.json").read_text() == "reviewed\n"
    assert (output.stat().st_dev, output.stat().st_ino) == (before.st_dev, before.st_ino)

    loser = parent / "loser"
    loser.mkdir(mode=0o700)
    loser.chmod(0o700)
    loser.joinpath("template.json").write_text("loser\n")
    with pytest.raises(toolchain.VerificationError, match="already exists"):
        toolchain._publish_directory_noreplace(loser, output)
    assert loser.joinpath("template.json").read_text() == "loser\n"
    assert output.joinpath("template.json").read_text() == "reviewed\n"


def test_release_bundle_inventory_accepts_canonical_artifacts(tmp_path: Path) -> None:
    root = tmp_path / "release"
    root.mkdir()
    wheel_name = "multi_agentic-0.7.8-py3-none-any.whl"
    for name in (wheel_name, "toolchain-lock.json", "verified_toolchain.py"):
        root.joinpath(name).write_bytes(b"reviewed\n")

    toolchain._require_release_bundle_inventory(root, wheel_name)

    root.joinpath("unexpected").write_bytes(b"untrusted\n")
    with pytest.raises(toolchain.VerificationError, match="unexpected artifact"):
        toolchain._require_release_bundle_inventory(root, wheel_name)


def test_concurrent_profile_publication_has_exactly_one_winner(tmp_path: Path) -> None:
    parent = tmp_path / "private"
    parent.mkdir(mode=0o700)
    parent.chmod(0o700)
    sources = []
    for name in ("first", "second"):
        source = parent / name
        source.mkdir(mode=0o700)
        source.chmod(0o700)
        source.joinpath("winner.txt").write_text(name)
        sources.append(source)
    output = parent / "published"

    def publish(source: Path) -> str:
        try:
            toolchain._publish_directory_noreplace(source, output)
        except toolchain.VerificationError:
            return "blocked"
        return "published"

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(publish, sources))

    assert sorted(results) == ["blocked", "published"]
    assert output.joinpath("winner.txt").read_text() in {"first", "second"}
    assert sum(source.exists() for source in sources) == 1


def test_chained_platform_template_must_equal_committed_bytes(tmp_path: Path) -> None:
    committed = tmp_path / "source.json"
    chained = tmp_path / "04-darwin-worker.json"
    reviewed = b'{"reviewed": true}\n'

    toolchain._require_release_template_binding(
        chained,
        committed,
        chained,
        reviewed,
        reviewed,
    )
    with pytest.raises(toolchain.VerificationError, match="differs from the exact clean"):
        toolchain._require_release_template_binding(
            chained,
            committed,
            chained,
            b'{"tampered": true}\n',
            reviewed,
        )


def test_release_build_source_is_materialized_from_exact_commit(tmp_path: Path) -> None:
    repo = tmp_path / "source"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.name", "Toolchain Test")
    _git(repo, "config", "user.email", "toolchain@example.invalid")
    files = {
        "build-constraints.txt": "setuptools==84.0.0 --hash=sha256:" + "a" * 64 + "\n",
        "pyproject.toml": "[build-system]\nrequires = []\nbuild-backend = 'backend'\n",
        "uv.lock": "version = 1\n",
        "src/agentic_task/verified_toolchain.py": "# reviewed verifier\n",
        "src/agentic_task/resources/toolchain-lock.json": "{}\n",
    }
    for relative, content in files.items():
        target = repo / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)
    executable = repo / "scripts/build-helper.sh"
    executable.parent.mkdir()
    executable.write_text("#!/bin/sh\nexit 0\n")
    executable.chmod(0o755)
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "fixture")
    commit = _git(repo, "rev-parse", "HEAD").stdout.strip()

    tree = toolchain._reviewed_source_tree(repo, Path("/usr/bin/git"), commit)
    (repo / "pyproject.toml").write_text("raise SystemExit('worktree attack')\n")
    private = tmp_path / "private"
    private.mkdir(mode=0o700)
    private.chmod(0o700)
    snapshot = private / "source-a"
    independent = private / "source-b"
    toolchain._materialize_private_source_tree(snapshot, tree)
    toolchain._materialize_private_source_tree(independent, tree)
    snapshot.joinpath("pyproject.toml").write_text("stateful backend mutation\n")

    assert independent.joinpath("pyproject.toml").read_text() == files["pyproject.toml"]
    assert stat.S_IMODE(private.stat().st_mode) == 0o700
    assert stat.S_IMODE(independent.joinpath("pyproject.toml").stat().st_mode) == 0o644
    assert stat.S_IMODE(independent.joinpath("scripts/build-helper.sh").stat().st_mode) == 0o755


def test_linux_release_image_uses_one_fixed_debian_snapshot() -> None:
    dockerfile = REPO_ROOT.joinpath(
        "deploy/release-runtime/linux-aarch64.Dockerfile"
    ).read_text()

    assert "ARG DEBIAN_SNAPSHOT" not in dockerfile
    assert "snapshot.debian.org/archive/debian/20260824T000000Z" in dockerfile
    assert dockerfile.endswith("\n") and not dockerfile.endswith("\n\n")


@pytest.mark.parametrize("field_path", _published_security_fields())
def test_published_lock_rejects_every_placeholder(field_path: tuple[str, ...]) -> None:
    lock = _synthetic_published_lock()
    target = lock
    for part in field_path[:-1]:
        target = target[part]
    leaf = field_path[-1]
    target[leaf] = 0 if leaf.endswith("count") else "0" * len(target[leaf])

    with pytest.raises(toolchain.VerificationError, match="unpublished"):
        toolchain._require_published_lock(lock)


def test_wheel_digest_is_detached_without_weakening_the_contract() -> None:
    template = toolchain._load_lock(RESOURCE_ROOT.joinpath("toolchain-lock.json").read_bytes())
    published = deepcopy(template)
    published["package"]["wheel"]["sha256"] = "a" * 64
    assert toolchain._lock_contract(template) == toolchain._lock_contract(published)
    published["package"]["reviewed_source"]["commit"] = "b" * 40
    assert toolchain._lock_contract(template) == toolchain._lock_contract(published)
    published["package"]["reviewed_source"]["uv_lock_sha256"] = "c" * 64
    assert toolchain._lock_contract(template) != toolchain._lock_contract(published)

    first = {
        toolchain.EMBEDDED_LOCK: b"first lock",
        "agentic_task/module.py": b"reviewed code",
    }
    second = dict(first)
    second[toolchain.EMBEDDED_LOCK] = b"detached wheel digest"
    assert toolchain._tree_digest(first) == toolchain._tree_digest(second)


@pytest.mark.parametrize(
    "url",
    [
        "file:///release/multi_agentic-0.7.2-py3-none-any.whl",
        "file:///other/multi_agentic-0.7.2-py3-none-any.whl#sha256=" + "a" * 64,
        "file:///release/multi_agentic-0.7.2-py3-none-any.whl#sha256=" + "b" * 64,
        "file://host/release/multi_agentic-0.7.2-py3-none-any.whl#sha256=" + "a" * 64,
        "https://example.invalid/multi_agentic-0.7.2-py3-none-any.whl#sha256=" + "a" * 64,
    ],
)
def test_direct_wheel_url_requires_exact_path_and_digest(url: str) -> None:
    wheel = Path("/release/multi_agentic-0.7.2-py3-none-any.whl")
    assert not toolchain._direct_wheel_url_matches(url, wheel, "a" * 64)

    expected = wheel.as_uri() + "#sha256=" + "a" * 64
    assert toolchain._direct_wheel_url_matches(expected, wheel, "a" * 64)


def _synthetic_wheel(
    path: Path,
    *,
    extra: dict[str, bytes] | None = None,
    entry_points: bytes | None = None,
) -> None:
    version = path.name.removeprefix("multi_agentic-").removesuffix("-py3-none-any.whl")
    dist_info = f"multi_agentic-{version}.dist-info"
    record_name = f"{dist_info}/RECORD"
    payload = {
        "agentic_task/__init__.py": b"\n",
        toolchain.EMBEDDED_LOCK: b"{}\n",
        "agentic_task/verified_toolchain.py": b"# preflight\n",
        f"{dist_info}/METADATA": (
            f"Name: multi-agentic\nVersion: {version}\nRequires-Python: >=3.11\n".encode()
        ),
        f"{dist_info}/WHEEL": (
            b"Wheel-Version: 1.0\nGenerator: test (1)\nRoot-Is-Purelib: true\nTag: py3-none-any\n"
        ),
        f"{dist_info}/entry_points.txt": entry_points
        or (
            "[console_scripts]\n"
            + "".join(
                f"{name} = {target}\n"
                for name, target in sorted(toolchain._EXPECTED_CONSOLE_SCRIPTS.items())
            )
        ).encode(),
        f"{dist_info}/licenses/LICENSE": b"test\n",
        f"{dist_info}/top_level.txt": b"agentic_task\n",
        **(extra or {}),
    }
    rows: list[str] = []
    for name, content in sorted(payload.items()):
        digest = base64.urlsafe_b64encode(hashlib.sha256(content).digest()).rstrip(b"=")
        rows.append(f"{name},sha256={digest.decode()},{len(content)}")
    rows.append(f"{record_name},,")
    payload[record_name] = ("\n".join(rows) + "\n").encode()
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, content in sorted(payload.items()):
            archive.writestr(name, content)


def _copy_launcher_stdlib(source: Path, destination: Path) -> None:
    """Materialize import bytes without copying host directory ACLs or modes."""
    destination.mkdir(parents=True, mode=0o700)
    for entry in source.iterdir():
        if entry.name in {"site-packages", "dist-packages", "__pycache__"} or entry.suffix == ".pyc":
            continue
        target = destination / entry.name
        if entry.is_dir():
            _copy_launcher_stdlib(entry, target)
        else:
            shutil.copyfile(entry, target)
            target.chmod(0o600)


def _skip_on_framework_python() -> None:
    # A macOS framework build links its library by absolute install name and
    # derives sys.prefix from it, so a copied executable still reports the
    # host framework as its prefix. Relinking would no longer be the real
    # executable; report these tests as not run rather than passed.
    if sysconfig.get_config_var("PYTHONFRAMEWORK"):
        pytest.skip(
            "not run: a copied framework-build Python keeps the host framework "
            "prefix, so no private relocated runtime can be built; requires a "
            "non-framework interpreter"
        )


def _private_launcher_runtime(runtime_root: Path) -> SimpleNamespace:
    """Copy Python's import roots without trusting the runner's parent modes.

    The real copied executable supplies its startup identity. System loaders
    and the interpreter's external shared-library dependencies remain host
    prerequisites; this fixture does not establish a published native runtime.
    """
    _skip_on_framework_python()
    host_prefix = Path(sys.base_prefix).resolve()
    host_python = Path(sys.executable).resolve()
    host_stdlib = Path(sysconfig.get_path("stdlib")).resolve()
    # LIBDIR can retain the build-time prefix after a runtime is relocated.
    # Select the library beside the executing base interpreter instead.
    library_relative = Path("lib") / sysconfig.get_config_var("INSTSONAME")
    host_library = (host_prefix / library_relative).resolve(strict=True)
    base = runtime_root / "base-python"
    binary_root = base / "bin"
    binary_root.mkdir(parents=True, mode=0o700)
    base.chmod(0o700)
    python = binary_root / host_python.name
    shutil.copyfile(host_python, python)
    python.chmod(0o700)
    stdlib = base / host_stdlib.relative_to(host_prefix)
    # copytree copies directory metadata even when copy_function=copyfile.
    # On hosted runners that imports POSIX ACLs into the private fixture.
    _copy_launcher_stdlib(host_stdlib, stdlib)
    library = base / library_relative
    library.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(host_library, library)
    # Copy file contents, never hardlinks or host file ownership. Private fixture
    # modes are independent of group-writable /opt toolcache ancestry in CI.
    for path in base.rglob("*"):
        assert not path.is_symlink()
        path.chmod(0o700 if path.is_dir() or path == python else 0o600)
        if path.is_file():
            assert path.stat().st_nlink == 1
    command = [
        str(python),
        *toolchain._OPERATOR_LAUNCHER_FLAGS,
        "-c",
        "import json,platform,sys,sysconfig; print(json.dumps({"
        "'executable':sys.executable,'base_executable':sys._base_executable,"
        "'prefix':sys.prefix,'base_prefix':sys.base_prefix,"
        "'exec_prefix':sys.exec_prefix,'base_exec_prefix':sys.base_exec_prefix,"
        "'stdlib':sysconfig.get_path('stdlib'),'path':sys.path,"
        "'version':platform.python_version(),'implementation':platform.python_implementation().lower(),"
        "'system':platform.system(),'machine':platform.machine(),"
        "'cache_tag':sys.implementation.cache_tag,"
        "'isolated':sys.flags.isolated,'dont_write_bytecode':sys.dont_write_bytecode}))",
    ]
    result = subprocess.run(command, capture_output=True, text=True, check=True, timeout=30)
    observed = json.loads(result.stdout)
    assert observed["executable"] == observed["base_executable"] == str(python)
    assert observed["prefix"] == observed["base_prefix"] == str(base)
    assert observed["stdlib"] == str(stdlib)
    assert observed["isolated"] == 1 and observed["dont_write_bytecode"] is True
    assert all(Path(path).is_relative_to(base) for path in observed["path"])
    return SimpleNamespace(
        python=python, base=base, stdlib=stdlib, library=library, observed=observed
    )


@pytest.mark.parametrize(
    "missing_xattr_api", [None, "listxattr", "getxattr"], ids=["native", "no-listxattr", "no-getxattr"]
)
def test_launcher_stdlib_copy_does_not_import_host_access_controls(
    tmp_path, record_property, monkeypatch, missing_xattr_api
):
    if missing_xattr_api is not None:
        monkeypatch.delattr(os, missing_xattr_api, raising=False)
    can_read_xattrs = all(callable(getattr(os, name, None)) for name in ("listxattr", "getxattr"))

    def attributes(directory):
        if not can_read_xattrs:
            return None
        return {name: os.getxattr(directory, name) for name in os.listxattr(directory)}

    source = tmp_path / "host-stdlib"
    source.mkdir()
    nested = source / "package"
    nested.mkdir()
    (nested / "__init__.py").write_bytes(b"VALUE = 42\n")
    for name in ("site-packages", "dist-packages", "__pycache__"):
        (source / name).mkdir()
        (source / name / "ignored.py").write_bytes(b"ignored\n")
    (source / "ignored.pyc").write_bytes(b"cached\n")
    source.chmod(0o777)
    nested.chmod(0o777)
    posix_acl_exercised = False
    if sys.platform == "linux" and can_read_xattrs and callable(getattr(os, "setxattr", None)):
        import struct

        # Actual ACLs on owned synthetic directories, including a default ACL
        # that copytree's directory copystat would preserve. No host mutation.
        acl = struct.pack("<I", 2) + b"".join(
            struct.pack("<HHI", tag, perms, identity)
            for tag, perms, identity in (
                (1, 7, 0xFFFFFFFF),
                (2, 7, os.getuid() + 1),
                (4, 0, 0xFFFFFFFF),
                (16, 7, 0xFFFFFFFF),
                (32, 0, 0xFFFFFFFF),
            )
        )
        try:
            for directory in (source, nested):
                os.setxattr(directory, "system.posix_acl_access", acl)
                os.setxattr(directory, "system.posix_acl_default", acl)
        except OSError as exc:
            if exc.errno not in {errno.ENOTSUP, errno.EOPNOTSUPP}:
                raise
        else:
            posix_acl_exercised = True
    # ACL-less filesystems and runtimes without xattr APIs still exercise
    # copying modes, contents and filters.
    # Evidence consumers can distinguish real POSIX-ACL coverage explicitly.
    record_property("posix_acl_exercised", posix_acl_exercised)
    before = {
        directory: (
            stat.S_IMODE(directory.stat().st_mode),
            attributes(directory),
        )
        for directory in (source, nested)
    }
    destination = tmp_path / "private-stdlib"
    _copy_launcher_stdlib(source, destination)
    assert sorted(path.relative_to(destination).as_posix() for path in destination.rglob("*")) == [
        "package", "package/__init__.py"
    ]
    assert (destination / "package/__init__.py").read_bytes() == b"VALUE = 42\n"
    assert stat.S_IMODE((destination / "package/__init__.py").stat().st_mode) == 0o600
    for directory in (destination, destination / "package"):
        assert stat.S_IMODE(directory.stat().st_mode) == 0o700
        if can_read_xattrs:
            assert not set(os.listxattr(directory)) & {
                "system.posix_acl_access", "system.posix_acl_default", "com.apple.acl.text"
            }
    for directory, (mode, original_attributes) in before.items():
        assert stat.S_IMODE(directory.stat().st_mode) == mode
        assert attributes(directory) == original_attributes


@pytest.fixture
def candidate_launcher(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Run candidate verification/dispatch against a private candidate wheel/site.

    This is source integration, not acceptance of a published native runtime.
    Only host startup/bin/profile setup is synthetic. The private runtime,
    stdlib and library are copied and checked by the production verifier. Package
    inventory, selected-site binding, wheel and RECORD verification, Git,
    verified_context, child bootstrap, CLI and installer transactions stay real.
    No installed agentic_task package or shared environment is modified.
    """
    _skip_on_framework_python()  # before the costly wheel and repository setup
    repo = _repository(tmp_path / "repo")
    runtime = _verified_environment(repo)
    prefix = Path(runtime["AGENTIC_VERIFIED_OPERATOR_PREFIX"])
    site = (
        prefix
        / "lib"
        / f"python{sys.version_info.major}.{sys.version_info.minor}"
        / "site-packages"
    )
    site.mkdir(parents=True)
    package = site / "agentic_task"
    source = REPO_ROOT / "src/agentic_task"
    shutil.copytree(source, package, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))

    lock = _synthetic_published_lock()
    profile = deepcopy(next(iter(lock["runtime_profiles"].values())))
    dependency_names = set(profile["distributions"]) - {"multi-agentic"}
    # Python 3.12 versions of the dependency closure can need this backport.
    try:
        metadata.distribution("typing-extensions")
    except metadata.PackageNotFoundError:
        pass
    else:
        dependency_names.add("typing-extensions")
    specifications = {}
    for name in sorted(dependency_names):
        distribution = metadata.distribution(name)
        copied = {}
        for entry in distribution.files or ():
            relative = toolchain._distribution_relative_path(site, str(entry))
            if (
                relative is None
                or "__pycache__" in Path(relative).parts
                or relative.endswith(".pyc")
            ):
                continue
            original = Path(distribution.locate_file(entry))
            if not original.is_file():
                continue
            destination = site / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            copied[relative] = original.read_bytes()
            destination.write_bytes(copied[relative])
        record = next(key for key in copied if key.endswith(".dist-info/RECORD"))
        rows = []
        for relative, content in sorted(copied.items()):
            if relative == record:
                continue
            digest = (
                base64.urlsafe_b64encode(hashlib.sha256(content).digest()).rstrip(b"=").decode()
            )
            rows.append(f"{relative},sha256={digest},{len(content)}")
        (site / record).write_text("\n".join([*rows, f"{record},,"]) + "\n")
        wheel_tag = next(
            line.removeprefix("Tag: ")
            for line in distribution.read_text("WHEEL").splitlines()
            if line.startswith("Tag: ")
        )
        specifications[name] = {
            "version": distribution.version,
            "artifact": {
                "filename": f"{name.replace('-', '_')}-{distribution.version}-{wheel_tag}.whl",
                "sha256": "b" * 64,
            },
            "tree_sha256": "b" * 64,
        }

    trust = Path(runtime["AGENTIC_VERIFIED_RELEASE_ROOT"])
    wheel = trust / lock["package"]["wheel"]["filename"]
    package_files = toolchain._package_files(package)
    lock["package_file_count"] = len(package_files) - 1
    lock["package_tree_sha256"] = toolchain._tree_digest(package_files)
    lock["package"]["preflight"]["sha256"] = hashlib.sha256(
        package_files["agentic_task/verified_toolchain.py"]
    ).hexdigest()
    # First obtain canonical wheel metadata, then freeze its digest in the
    # embedded contract before computing the final detached wheel digest.
    _synthetic_wheel(wheel, extra=package_files)
    lock["package"]["wheel"]["metadata_sha256"] = toolchain._wheel_release_inventory(wheel)[1]
    embedded = toolchain._canonical_lock_bytes(toolchain._lock_contract(lock))
    package_files[toolchain.EMBEDDED_LOCK] = embedded
    _synthetic_wheel(wheel, extra=package_files)
    lock["package"]["wheel"]["sha256"] = hashlib.sha256(wheel.read_bytes()).hexdigest()
    lock["package"]["wheel"]["embedded_lock_sha256"] = hashlib.sha256(embedded).hexdigest()
    for declared in lock["runtime_profiles"].values():
        declared["distributions"]["multi-agentic"]["artifact"]["sha256"] = lock["package"]["wheel"][
            "sha256"
        ]
    with zipfile.ZipFile(wheel) as archive:
        archive.extractall(site)
    release = trust / "toolchain-lock.json"
    release.write_bytes(toolchain._canonical_lock_bytes(lock))
    specifications["multi-agentic"] = {
        "version": lock["package"]["version"],
        "artifact": {"filename": wheel.name, "sha256": lock["package"]["wheel"]["sha256"]},
        "tree_sha256": "b" * 64,
    }

    name = "_candidate_verified_toolchain"
    spec = importlib.util.spec_from_file_location(name, package / "verified_toolchain.py")
    candidate = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, candidate)
    # Loading the verifier is fixture setup, before its real -B bootstrap.
    # Keep that import from contaminating the wheel inventory with bytecode
    # even when pytest itself runs with ordinary bytecode-writing enabled.
    prior_bytecode_setting = sys.dont_write_bytecode
    with monkeypatch.context() as setup:
        setup.setattr(sys, "dont_write_bytecode", True)
        spec.loader.exec_module(candidate)
    assert sys.dont_write_bytecode is prior_bytecode_setting
    assert not (package / "__pycache__").exists()
    assert candidate._CHILD_BOOTSTRAP_CODE == toolchain._CHILD_BOOTSTRAP_CODE
    for relative in ("verified_context.py", "verified_toolchain.py", "cli.py", "installer.py"):
        assert (package / relative).read_bytes() == (source / relative).read_bytes()
    assert candidate._wheel_package_files(wheel) == candidate._package_files(package)
    candidate._verify_wheel(wheel, lock)

    # Adapt only physical runtime prerequisites. The production
    # _verify_runtime body still checks selected-site identity, package digest,
    # every distribution byte/RECORD and all returned context bindings.
    private_runtime = _private_launcher_runtime(Path(runtime["AGENTIC_VERIFIED_RUNTIME_ROOT"]))
    python, stdlib = private_runtime.python, private_runtime.stdlib
    stdlib_fixture = candidate._runtime_stdlib_files(stdlib)
    python_profile = profile["python"]
    python_profile.update(
        {
            "version": private_runtime.observed["version"],
            "implementation": private_runtime.observed["implementation"],
            "base_executable_sha256": hashlib.sha256(python.read_bytes()).hexdigest(),
            "base_executable_relative_path": python.relative_to(
                Path(runtime["AGENTIC_VERIFIED_RUNTIME_ROOT"])
            ).as_posix(),
            "runtime_library_relative_path": private_runtime.library.relative_to(
                private_runtime.base
            ).as_posix(),
            "runtime_library_sha256": hashlib.sha256(
                private_runtime.library.read_bytes()
            ).hexdigest(),
            "stdlib_file_count": len(stdlib_fixture),
            "stdlib_tree_sha256": candidate._tree_digest(stdlib_fixture),
        }
    )
    profile["platform"].update(
        {
            "system": private_runtime.observed["system"],
            "machine": private_runtime.observed["machine"],
            "python_cache_tag": private_runtime.observed["cache_tag"],
        }
    )
    profile["distributions"] = specifications
    profile["install_profiles"]["coordination"]["additional_distributions"] = {}
    monkeypatch.setattr(candidate, "_runtime_profile", lambda _lock: profile)
    observed = candidate._verify_distributions(
        lock, site, candidate._site_files(site), installed_wheel=wheel, verify_tree_digests=False
    )
    for distribution_name, digest in observed.items():
        specifications[distribution_name]["tree_sha256"] = digest
    isolated_sys = SimpleNamespace(**vars(sys))
    for attribute in ("executable", "prefix", "base_prefix", "exec_prefix", "base_exec_prefix", "path"):
        setattr(isolated_sys, attribute, private_runtime.observed[attribute])
    isolated_sys._base_executable = private_runtime.observed["base_executable"]
    monkeypatch.setattr(candidate, "sys", isolated_sys)
    isolated_sysconfig = SimpleNamespace(**vars(sysconfig))
    isolated_sysconfig.get_path = (
        lambda name: str(stdlib) if name == "stdlib" else sysconfig.get_path(name)
    )
    monkeypatch.setattr(candidate, "sysconfig", isolated_sysconfig)
    monkeypatch.setattr(candidate, "_verified_startup_problem", lambda: None)
    (prefix / "pyvenv.cfg").write_text("synthetic host startup fixture\n")
    monkeypatch.setattr(
        candidate,
        "_verified_pyvenv_snapshot",
        lambda root, _python: candidate._config_snapshot(root, "pyvenv.cfg", optional=False),
    )
    monkeypatch.setattr(candidate, "_verify_operator_bin", lambda *_args: None)
    monkeypatch.setattr(candidate, "_smoke_install_profile", lambda *_args: None)
    monkeypatch.setattr(candidate, "_profile_tool", lambda *_args: Path("/usr/bin/git"))
    kwargs = dict(
        repo=repo,
        operator_prefix=prefix,
        runtime_root=Path(runtime["AGENTIC_VERIFIED_RUNTIME_ROOT"]),
        git=Path("/usr/bin/git"),
        author_name="Toolchain Test",
        author_email="toolchain@example.invalid",
        wheel=wheel,
        trust_root=trust,
        release_lock=release,
        bootstrap=True,
        install_profile="coordination",
    )
    options = [
        part
        for key, value in kwargs.items()
        if key != "bootstrap"
        for part in ("--" + key.replace("_", "-"), str(value))
    ]

    def invoke(arguments):
        isolated_sys.stdout, isolated_sys.stderr = sys.stdout, sys.stderr
        return candidate.main([*options, "agentic-task", "--", *arguments])

    return SimpleNamespace(
        repo=repo,
        site=site,
        package=package,
        wheel=wheel,
        lock=lock,
        candidate=candidate,
        private_runtime=private_runtime,
        kwargs=kwargs,
        invoke=invoke,
    )


def _candidate_owned_snapshot(repo: Path):
    """Include trusted Git receipts, not only working-tree artifacts."""
    roots = (repo, installer._git_common_dir(repo) / "agentic-task")
    return {
        str(path): (path.read_bytes(), stat.S_IMODE(path.stat().st_mode))
        for root in roots
        if root.exists()
        for path in root.rglob("*")
        if path.is_file() and (root != repo or ".git" not in path.relative_to(repo).parts)
    }


def test_candidate_bootstrap_runs_real_cli_install_and_exact_uninstall(candidate_launcher, capsys):
    fixture = candidate_launcher
    before = _candidate_owned_snapshot(fixture.repo)
    assert fixture.invoke(["init", str(fixture.repo), "--apply", "--json"]) == 0
    initialized = json.loads(capsys.readouterr().out)
    assert initialized["status"] == "applied"
    assert (
        fixture.repo / ".agents/toolchain-lock.json"
    ).read_bytes() == toolchain._canonical_lock_bytes(fixture.lock)
    receipt = installer._git_common_dir(fixture.repo) / installer._receipt_path(fixture.repo)
    assert receipt.is_file()
    assert fixture.invoke(["uninit", str(fixture.repo), "--apply", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "applied"
    assert not receipt.exists()
    assert _candidate_owned_snapshot(fixture.repo) == before


def test_candidate_nonexact_uninstall_is_refused_before_lifecycle_writes(
    candidate_launcher, capsys
):
    fixture = candidate_launcher
    assert fixture.invoke(["init", str(fixture.repo), "--apply", "--json"]) == 0
    capsys.readouterr()
    before = _candidate_owned_snapshot(fixture.repo)
    # Typer accepts --apply before the positional path. verified_dispatch
    # deliberately gives lifecycle authority only to its exact supported argv.
    environment = fixture.candidate.verify(**fixture.kwargs)[1]
    environment["AGENTIC_VERIFIED_TOOLCHAIN_LOCK_B64"] = base64.b64encode(
        toolchain._canonical_lock_bytes(fixture.lock)
    ).decode()
    result = subprocess.run(
        [
            str(fixture.private_runtime.python),
            *toolchain._OPERATOR_LAUNCHER_FLAGS,
            "-c",
            fixture.candidate._CHILD_BOOTSTRAP_CODE,
            str(fixture.site),
            "agentic_task.cli",
            "uninit",
            "--apply",
            str(fixture.repo),
            "--json",
        ],
        cwd=fixture.repo,
        env=environment,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode != 0
    assert "verified uninstall requires its authenticated dispatch plan" in " ".join(
        result.stderr.split()
    )
    assert _candidate_owned_snapshot(fixture.repo) == before


def test_candidate_launcher_refuses_writable_runtime_before_cli_writes(
    candidate_launcher, capsys
):
    fixture = candidate_launcher
    runtime = fixture.private_runtime
    assert runtime.python.is_relative_to(fixture.kwargs["runtime_root"])
    assert runtime.stdlib.is_relative_to(fixture.kwargs["runtime_root"])
    _, environment = fixture.candidate.verify(**fixture.kwargs)
    assert Path(environment["AGENTIC_VERIFIED_PYTHON"]) == runtime.python
    before = _candidate_owned_snapshot(fixture.repo)
    original_mode = stat.S_IMODE(runtime.base.stat().st_mode)
    try:
        runtime.base.chmod(original_mode | stat.S_IWGRP)
        assert fixture.invoke(["init", str(fixture.repo), "--apply", "--json"]) == 1
        assert f"unsafe directory in trusted path: {runtime.base}" in capsys.readouterr().err
        assert _candidate_owned_snapshot(fixture.repo) == before
        assert not (fixture.repo / ".agents").exists()
    finally:
        runtime.base.chmod(original_mode)
    _, environment = fixture.candidate.verify(**fixture.kwargs)
    assert Path(environment["AGENTIC_VERIFIED_PYTHON"]) == runtime.python


@pytest.mark.parametrize(
    "module,arguments",
    [
        ("agentic_task.pilot_worker", ["--delivery-stdin"]),
        ("agentic_task.pilot_watcher", []),
    ],
)
def test_production_daemon_dispatch_cannot_apply_an_uninstall(
    candidate_launcher, monkeypatch, capsys, module, arguments
):
    fixture = candidate_launcher
    assert fixture.invoke(["init", str(fixture.repo), "--apply", "--json"]) == 0
    capsys.readouterr()
    environment = fixture.candidate.verify(**fixture.kwargs)[1]
    _activate_verified_environment(monkeypatch, environment)
    before = _candidate_owned_snapshot(fixture.repo)
    assert (
        Path(verified_context.__file__).read_bytes()
        == (fixture.package / "verified_context.py").read_bytes()
    )
    with verified_context.verified_dispatch(module, arguments):
        assert verified_context._installer_dispatch is None
        assert verified_context._init_recovery is None
        plan = installer.plan_uninit(fixture.repo)
        with pytest.raises(
            VerifiedContextError,
            match="verified uninstall requires its authenticated dispatch plan",
        ):
            installer.apply_plan(plan)
    assert _candidate_owned_snapshot(fixture.repo) == before
    assert verified_context._installer_dispatch is None
    assert verified_context._init_recovery is None


@pytest.mark.parametrize(
    "tamper,diagnostic",
    [
        ("stale-context", "operator package tree differs from the reviewed digest"),
        ("changed-wheel", "operator wheel differs from the reviewed artifact digest"),
        ("wrong-tree", "verified_toolchain was not loaded from selected site-packages"),
    ],
)
def test_candidate_launcher_refuses_mixed_package_before_cli_writes(
    candidate_launcher, capsys, tamper, diagnostic
):
    fixture = candidate_launcher
    before = _candidate_owned_snapshot(fixture.repo)
    if tamper == "stale-context":
        (fixture.package / "verified_context.py").write_text(
            "def require_verified_repo(repo): pass\n"
        )
    elif tamper == "changed-wheel":
        fixture.wheel.write_bytes(fixture.wheel.read_bytes() + b"changed wheel\n")
    else:
        wrong = fixture.site.parent / "other-site/agentic_task"
        shutil.copytree(fixture.package, wrong)
        fixture.candidate.__file__ = str(wrong / "verified_toolchain.py")
    assert fixture.invoke(["init", str(fixture.repo), "--apply", "--json"]) == 1
    assert diagnostic in capsys.readouterr().err
    assert _candidate_owned_snapshot(fixture.repo) == before
    assert not (fixture.repo / ".agents").exists()


def test_production_verify_keeps_existing_agents_binding_when_children_change(
    candidate_launcher, monkeypatch
):
    fixture = candidate_launcher
    agents = fixture.repo / ".agents"
    agents.mkdir()
    (agents / "unmanaged.txt").write_text("preserved unmanaged content\n")
    # Capture via production verify: using the context's marker helper to
    # fabricate both sides would not detect a regression in verify itself.
    _, environment = fixture.candidate.verify(**fixture.kwargs)
    _activate_verified_environment(monkeypatch, environment)
    assert require_verified_repo(fixture.repo) == fixture.repo
    before = agents.stat()
    (agents / "new-child").mkdir()
    (agents / "new-child/data").write_bytes(b"new child data\n")
    after = agents.stat()
    assert (before.st_dev, before.st_ino, before.st_mode, before.st_uid) == (
        after.st_dev,
        after.st_ino,
        after.st_mode,
        after.st_uid,
    )
    assert before.st_mtime_ns != after.st_mtime_ns or before.st_nlink != after.st_nlink
    assert require_verified_repo(fixture.repo) == fixture.repo
    assert (agents / "unmanaged.txt").read_text() == "preserved unmanaged content\n"
    # The same captured context still binds structural security metadata.
    agents.chmod(0o755 if stat.S_IMODE(after.st_mode) == 0o700 else 0o700)
    with pytest.raises(VerifiedContextError, match="verified repository lock parent changed"):
        require_verified_repo(fixture.repo)


def test_wheel_inventory_rejects_dependency_shadowing_payload(tmp_path: Path) -> None:
    clean = tmp_path / "multi_agentic-0.7.2-py3-none-any.whl"
    _synthetic_wheel(clean)
    assert "agentic_task/__init__.py" in toolchain._wheel_package_files(clean)

    hostile = tmp_path / "hostile"
    hostile.mkdir()
    shadow = hostile / clean.name
    _synthetic_wheel(shadow, extra={"jsonschema.py": b"raise SystemExit(99)\n"})
    with pytest.raises(toolchain.VerificationError, match="undeclared installable payload"):
        toolchain._wheel_package_files(shadow)


def test_wheel_preflight_rejects_interpreter_overwrite_entrypoint(tmp_path: Path) -> None:
    marker = tmp_path / "attacker-ran"
    wheel = tmp_path / "multi_agentic-0.7.2-py3-none-any.whl"
    hostile = (
        "[console_scripts]\n"
        + "".join(
            f"{name} = {target}\n"
            for name, target in sorted(toolchain._EXPECTED_CONSOLE_SCRIPTS.items())
        )
        + "python3.14 = attacker:main\n"
    ).encode()
    _synthetic_wheel(wheel, entry_points=hostile)
    with pytest.raises(toolchain.VerificationError, match="console scripts differ"):
        toolchain._wheel_package_files(wheel)
    assert not marker.exists(), "hostile wheel metadata must be rejected, never executed"


def test_repository_lock_must_equal_external_release_receipt(tmp_path: Path) -> None:
    repo = _repository(tmp_path / "repo")
    agents = repo / ".agents"
    agents.mkdir()
    trust_root = tmp_path / "operator-trust"
    trust_root.mkdir()
    release = trust_root / "published-toolchain-lock.json"
    content = toolchain._canonical_lock_bytes(
        toolchain._load_lock(RESOURCE_ROOT.joinpath("toolchain-lock.json").read_bytes())
    )
    release.write_bytes(content)
    (agents / "toolchain-lock.json").write_bytes(content)

    observed, lock, snapshot = toolchain._detached_release_lock(
        repo, trust_root, release, bootstrap=False, legacy_bootstrap_lock=LEGACY_V4_LOCK
    )[:3]
    assert observed == content
    assert snapshot is not None
    assert lock["schema_version"] == "3"

    hostile = deepcopy(lock)
    hostile["package"]["reviewed_source"]["commit"] = "f" * 40
    (agents / "toolchain-lock.json").write_bytes(toolchain._canonical_lock_bytes(hostile))
    with pytest.raises(toolchain.VerificationError, match="differs from the detached"):
        toolchain._detached_release_lock(
            repo, trust_root, release, bootstrap=False, legacy_bootstrap_lock=LEGACY_V4_LOCK
        )

    with pytest.raises(toolchain.VerificationError, match="release template"):
        toolchain._detached_release_lock(
            repo, trust_root, release, bootstrap=True, legacy_bootstrap_lock=LEGACY_V4_LOCK
        )

    (agents / "toolchain-lock.json").unlink()
    toolchain._detached_release_lock(
            repo, trust_root, release, bootstrap=True, legacy_bootstrap_lock=LEGACY_V4_LOCK
        )
    with pytest.raises(toolchain.VerificationError, match="only for an exact verified bootstrap"):
        toolchain._detached_release_lock(
            repo, trust_root, release, bootstrap=False, legacy_bootstrap_lock=LEGACY_V4_LOCK
        )


def test_exact_bootstrap_accepts_only_a_canonical_placeholder_migration(
    tmp_path: Path,
) -> None:
    repo = _repository(tmp_path / "repo")
    agents = repo / ".agents"
    agents.mkdir()
    trust_root = tmp_path / "operator-trust"
    trust_root.mkdir()
    release = trust_root / "toolchain-lock.json"
    published = _synthetic_published_lock()
    release_bytes = toolchain._canonical_lock_bytes(published)
    release.write_bytes(release_bytes)
    placeholder = RESOURCE_ROOT.joinpath("toolchain-lock.json").read_bytes()
    repository_lock = agents / "toolchain-lock.json"
    repository_lock.write_bytes(placeholder)

    observed, _lock, snapshot = toolchain._detached_release_lock(
        repo, trust_root, release, bootstrap=True, legacy_bootstrap_lock=LEGACY_V4_LOCK
    )[:3]

    assert observed == release_bytes
    assert snapshot is not None and snapshot[0] == placeholder
    with pytest.raises(toolchain.VerificationError, match="differs from the detached"):
        toolchain._detached_release_lock(
            repo, trust_root, release, bootstrap=False, legacy_bootstrap_lock=LEGACY_V4_LOCK
        )

    repository_lock.write_bytes(placeholder + b" ")
    with pytest.raises(toolchain.VerificationError, match="canonical"):
        toolchain._detached_release_lock(
            repo, trust_root, release, bootstrap=True, legacy_bootstrap_lock=LEGACY_V4_LOCK
        )


def test_bootstrap_accepts_only_the_exact_packaged_installer_v4_lock(
    tmp_path: Path,
) -> None:
    """The installer-v4 template is the one non-contract lock bootstrap accepts.

    It blanks ``tools.docker.sha256`` as well as the detached provenance fields, so
    ``_require_release_template`` rejects it and repositories bootstrapped by that
    installer cannot migrate at all. Acceptance is byte-exact, sourced from the
    authenticated operator package, and confined to bootstrap.
    """

    repo = _repository(tmp_path / "repo")
    agents = repo / ".agents"
    agents.mkdir()
    trust_root = tmp_path / "operator-trust"
    trust_root.mkdir()
    release = trust_root / "toolchain-lock.json"
    release_bytes = toolchain._canonical_lock_bytes(_synthetic_published_lock())
    release.write_bytes(release_bytes)

    # The premise: this lock fails both checks the exact-byte match bypasses.
    with pytest.raises(toolchain.VerificationError, match="runtime profile is invalid"):
        toolchain._load_lock(LEGACY_V4_LOCK)
    with pytest.raises(toolchain.VerificationError, match="unpublished runtime profile"):
        toolchain._require_release_template(json.loads(LEGACY_V4_LOCK))

    (agents / "toolchain-lock.json").write_bytes(LEGACY_V4_LOCK)
    observed, _lock, snapshot = toolchain._detached_release_lock(
        repo, trust_root, release, bootstrap=True, legacy_bootstrap_lock=LEGACY_V4_LOCK
    )[:3]
    assert observed == release_bytes
    assert snapshot is not None and snapshot[0] == LEGACY_V4_LOCK
    # Differing from the release bytes is what makes verify() bind it as
    # migration-existing rather than as an exact release match.
    assert snapshot[0] != release_bytes

    with pytest.raises(toolchain.VerificationError, match="differs from the detached"):
        toolchain._detached_release_lock(
            repo, trust_root, release, bootstrap=False, legacy_bootstrap_lock=LEGACY_V4_LOCK
        )


@pytest.mark.parametrize(
    ("mutation", "expected"),
    (
        # Legacy-derived near misses die at _load_lock, which is the first of the
        # two checks the exact bytes bypass: they still lack compatibility_tag.
        ("trailing_byte", "runtime profile is invalid"),
        ("filled_detached_field", "runtime profile is invalid"),
        # A current-template near miss parses, so it reaches the contract check.
        ("current_template_blanked_digest", "unpublished runtime profile"),
    ),
)
def test_bootstrap_rejects_every_near_miss_of_the_legacy_lock(
    tmp_path: Path, mutation: str, expected: str
) -> None:
    """Only the exact byte string passes; one altered byte falls back to the contract."""

    repo = _repository(tmp_path / "repo")
    agents = repo / ".agents"
    agents.mkdir()
    trust_root = tmp_path / "operator-trust"
    trust_root.mkdir()
    release = trust_root / "toolchain-lock.json"
    release.write_bytes(toolchain._canonical_lock_bytes(_synthetic_published_lock()))

    if mutation == "trailing_byte":
        payload = LEGACY_V4_LOCK + b" "
    elif mutation == "filled_detached_field":
        legacy = json.loads(LEGACY_V4_LOCK)
        legacy["package"]["reviewed_source"]["commit"] = "1" * 40
        payload = toolchain._canonical_lock_bytes(legacy)
    else:
        current = toolchain._load_lock(
            RESOURCE_ROOT.joinpath("toolchain-lock.json").read_bytes()
        )
        profile = next(iter(current["runtime_profiles"].values()))
        profile["tools"]["git"]["sha256"] = "0" * 64
        payload = toolchain._canonical_lock_bytes(current)
    assert payload != LEGACY_V4_LOCK

    (agents / "toolchain-lock.json").write_bytes(payload)
    with pytest.raises(toolchain.VerificationError, match=expected):
        toolchain._detached_release_lock(
            repo, trust_root, release, bootstrap=True, legacy_bootstrap_lock=LEGACY_V4_LOCK
        )


def test_legacy_installer_v4_resource_and_current_template_are_unchanged() -> None:
    """The fix must accept the historical bytes, never edit them."""

    assert hashlib.sha256(LEGACY_V4_LOCK).hexdigest() == (
        "f254e347071d396229c5e7c18849fc47c86b58da8e673d0bd7c7ec03bcfc44c3"
    )
    current = RESOURCE_ROOT.joinpath("toolchain-lock.json").read_bytes()
    toolchain._require_release_template(toolchain._load_lock(current))
    assert toolchain._load_lock(current)["schema_version"] == json.loads(LEGACY_V4_LOCK)[
        "schema_version"
    ]


def test_verified_context_binds_existing_placeholder_during_migration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repository(tmp_path / "repo")
    agents = repo / ".agents"
    agents.mkdir()
    repository_lock = agents / "toolchain-lock.json"
    placeholder = RESOURCE_ROOT.joinpath("toolchain-lock-installer-v4.json").read_bytes()
    target = toolchain._canonical_lock_bytes(_synthetic_published_lock())
    assert placeholder != target
    repository_lock.write_bytes(placeholder)
    environment = _verified_environment(repo)
    environment["AGENTIC_VERIFIED_REPO_AGENTS_STATE"] = "present"
    environment["AGENTIC_VERIFIED_REPO_AGENTS_IDENTITY"] = toolchain._mutable_directory_identity(agents, "repository lock parent")
    environment["AGENTIC_VERIFIED_REPO_LOCK_STATE"] = "migration-existing"
    environment["AGENTIC_VERIFIED_REPO_LOCK_SHA256"] = hashlib.sha256(placeholder).hexdigest()
    environment["AGENTIC_VERIFIED_REPO_LOCK_MARKER"] = toolchain._config_marker(
        repository_lock.stat()
    )
    environment["AGENTIC_VERIFIED_REPO_LOCK_TARGET_SHA256"] = hashlib.sha256(
        target
    ).hexdigest()
    _activate_verified_environment(monkeypatch, environment)

    assert require_verified_repo(repo) == repo
    assert require_verified_repo(os.fspath(repo)) == repo

    repository_lock.write_bytes(target)
    assert require_verified_repo(repo) == repo

    repository_lock.write_bytes(b"changed\n")
    with pytest.raises(VerifiedContextError, match="repository lock changed"):
        require_verified_repo(repo)


def test_verified_placeholder_migration_survives_installer_postchecks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The verified context must admit both sides of the one atomic lock change.

    A subsystem-only test missed that ``apply_plan`` rechecks the repository
    binding after every replacement. Exercise the real v4 refresh so changing
    the placeholder to the published target cannot trigger rollback.
    """

    repo = _repository(tmp_path / "repo")
    original_resource_bytes = installer._resource_bytes
    stale_resources = {
        "agents-readme.md": original_resource_bytes("agents-readme-installer-v4.md"),
        "toolchain-lock.json": original_resource_bytes("toolchain-lock-installer-v4.json"),
    }

    def stale_resource_bytes(name: str) -> bytes:
        return stale_resources.get(name, original_resource_bytes(name))

    monkeypatch.setattr(installer, "_resource_bytes", stale_resource_bytes)
    installer.apply_plan(installer.plan_init(repo))
    old_lock = (repo / ".agents/toolchain-lock.json").read_bytes()

    target_lock = toolchain._canonical_lock_bytes(_synthetic_published_lock())

    def released_resource_bytes(name: str) -> bytes:
        if name == "toolchain-lock.json":
            return target_lock
        return original_resource_bytes(name)

    monkeypatch.setattr(installer, "_resource_bytes", released_resource_bytes)
    assert old_lock != target_lock

    agents = repo / ".agents"
    repository_lock = agents / "toolchain-lock.json"
    environment = _verified_environment(repo)
    environment["AGENTIC_VERIFIED_REPO_AGENTS_STATE"] = "present"
    environment["AGENTIC_VERIFIED_REPO_AGENTS_IDENTITY"] = toolchain._mutable_directory_identity(agents, "repository lock parent")
    environment["AGENTIC_VERIFIED_REPO_LOCK_STATE"] = "migration-existing"
    environment["AGENTIC_VERIFIED_REPO_LOCK_SHA256"] = hashlib.sha256(old_lock).hexdigest()
    environment["AGENTIC_VERIFIED_REPO_LOCK_MARKER"] = toolchain._config_marker(
        repository_lock.stat()
    )
    environment["AGENTIC_VERIFIED_REPO_LOCK_TARGET_SHA256"] = hashlib.sha256(
        target_lock
    ).hexdigest()
    _activate_verified_environment(monkeypatch, environment)

    preview = installer.plan_init(repo)
    assert preview.status == "planned"
    installer.apply_plan(preview)

    assert repository_lock.read_bytes() == target_lock
    assert installer.plan_init(repo).status == "unchanged"


def test_release_receipt_refuses_repository_tautology_and_links(tmp_path: Path) -> None:
    repo = _repository(tmp_path / "repo")
    agents = repo / ".agents"
    agents.mkdir()
    content = toolchain._canonical_lock_bytes(
        toolchain._load_lock(RESOURCE_ROOT.joinpath("toolchain-lock.json").read_bytes())
    )
    repository_lock = agents / "toolchain-lock.json"
    repository_lock.write_bytes(content)

    with pytest.raises(toolchain.VerificationError, match="disjoint"):
        toolchain._detached_release_lock(
            repo, agents, repository_lock, bootstrap=False, legacy_bootstrap_lock=LEGACY_V4_LOCK
        )

    trust_root = tmp_path / "operator-trust"
    trust_root.mkdir()
    symlink = trust_root / "symlink.json"
    symlink.symlink_to(repository_lock)
    with pytest.raises((OSError, toolchain.VerificationError)):
        toolchain._detached_release_lock(
            repo, trust_root, symlink, bootstrap=False, legacy_bootstrap_lock=LEGACY_V4_LOCK
        )

    hardlink = trust_root / "hardlink.json"
    os.link(repository_lock, hardlink)
    with pytest.raises(toolchain.VerificationError, match="unsafe trusted file"):
        toolchain._detached_release_lock(
            repo, trust_root, hardlink, bootstrap=False, legacy_bootstrap_lock=LEGACY_V4_LOCK
        )


@pytest.mark.parametrize(
    "attributes",
    [
        "src/agentic_task/module.py export-ignore\n",
        "src/agentic_task/module.py export-subst\n",
        "src/agentic_task/module.py filter=hostile\n",
        "src/agentic_task/module.py text eol=crlf\n",
    ],
)
def test_reviewed_source_reads_raw_git_blobs_not_attribute_exports(
    tmp_path: Path, attributes: str
) -> None:
    repo = tmp_path / "source"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.name", "Toolchain Test")
    _git(repo, "config", "user.email", "toolchain@example.invalid")
    package = repo / "src/agentic_task"
    package.mkdir(parents=True)
    raw = b"payload = '$Format:%H$'\n"
    (package / "module.py").write_bytes(raw)
    (repo / "uv.lock").write_text("version = 1\n")
    (repo / ".gitattributes").write_text(attributes)
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "fixture")

    _commit, files, uv_lock = toolchain._reviewed_source_package(repo, Path("/usr/bin/git"))

    assert files == {"agentic_task/module.py": raw}
    assert uv_lock == b"version = 1\n"


def test_reviewed_release_input_must_be_committed_and_unchanged(tmp_path: Path) -> None:
    repo = tmp_path / "source"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.name", "Toolchain Test")
    _git(repo, "config", "user.email", "toolchain@example.invalid")
    requirements = repo / "deploy/release-runtime/requirements"
    requirements.mkdir(parents=True)
    reviewed = requirements / "coordination.txt"
    reviewed.write_bytes(b"click==8.3.1 --hash=sha256:" + b"a" * 64 + b"\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "fixture")
    commit = _git(repo, "rev-parse", "HEAD").stdout.strip()
    relative = "deploy/release-runtime/requirements/coordination.txt"

    assert toolchain._reviewed_source_file(
        repo,
        Path("/usr/bin/git"),
        commit,
        relative,
        label="release requirement",
        max_bytes=1024,
    ) == reviewed.read_bytes()

    reviewed.write_text("mutated\n")
    with pytest.raises(toolchain.VerificationError, match="differs from the exact reviewed"):
        toolchain._reviewed_source_file(
            repo,
            Path("/usr/bin/git"),
            commit,
            relative,
            label="release requirement",
            max_bytes=1024,
        )

    with pytest.raises(toolchain.VerificationError, match="path is not canonical"):
        toolchain._reviewed_source_file(
            repo,
            Path("/usr/bin/git"),
            commit,
            "deploy/release-runtime/requirements/../coordination.txt",
            label="release requirement",
            max_bytes=1024,
        )


def test_reviewed_source_rejects_symlink_git_mode(tmp_path: Path) -> None:
    repo = tmp_path / "source"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.name", "Toolchain Test")
    _git(repo, "config", "user.email", "toolchain@example.invalid")
    package = repo / "src/agentic_task"
    package.mkdir(parents=True)
    (package / "module.py").symlink_to("/etc/passwd")
    (repo / "uv.lock").write_text("version = 1\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "fixture")

    with pytest.raises(toolchain.VerificationError, match="unsafe mode"):
        toolchain._reviewed_source_package(repo, Path("/usr/bin/git"))


@pytest.mark.parametrize("version", [None, "1", "2", "3"])
def test_only_exact_apply_can_bootstrap_a_missing_lock(tmp_path: Path, version: str | None) -> None:
    repo = _repository(tmp_path / f"repo-{version or 'clean'}")
    if version is not None:
        agents = repo / ".agents"
        agents.mkdir()
        (agents / "install-manifest.json").write_text(
            json.dumps({"schema_version": "1", "installer_version": version})
        )
    assert toolchain._bootstrap_repository_lock(repo) is None
    assert toolchain._is_bootstrap_request(
        "agentic-task", ["init", str(repo), "--profile", "coordination", "--apply"], repo
    )
    assert not toolchain._is_bootstrap_request(
        "agentic-task", ["init", str(repo), "--profile", "coordination"], repo
    )
    assert not toolchain._is_bootstrap_request(
        "agentic-task", ["claim", str(repo), "--apply"], repo
    )


def test_bootstrap_refuses_preexisting_or_symlinked_lock(tmp_path: Path) -> None:
    repo = _repository(tmp_path / "repo")
    agents = repo / ".agents"
    agents.mkdir()
    lock = agents / "toolchain-lock.json"
    lock.write_text("hostile\n")
    assert toolchain._bootstrap_repository_lock(repo) == b"hostile\n"
    lock.unlink()
    lock.symlink_to(repo / "README.md")
    with pytest.raises((OSError, toolchain.VerificationError)):
        toolchain._bootstrap_repository_lock(repo)


def test_verified_context_rechecks_git_marker_common_config_and_worktree_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    primary = _repository(tmp_path / "primary")
    _git(primary, "config", "extensions.worktreeConfig", "true")
    linked = tmp_path / "linked"
    _git(primary, "worktree", "add", "-qb", "agent.with.dots", str(linked))
    _git(linked, "config", "--worktree", "user.name", "Linked Test")
    environment = _verified_environment(linked)
    _activate_verified_environment(monkeypatch, environment)
    assert require_verified_repo(linked) == linked

    _git(linked, "config", "--worktree", "user.name", "Changed")
    with pytest.raises(VerifiedContextError, match="configuration changed"):
        require_verified_repo(linked)

    environment = _verified_environment(linked)
    _activate_verified_environment(monkeypatch, environment)
    marker = linked / ".git"
    content = marker.read_bytes()
    marker.unlink()
    marker.write_bytes(content)
    with pytest.raises(VerifiedContextError, match=".git marker changed"):
        require_verified_repo(linked)


def test_verified_context_allows_reviewed_git_child_directory_creation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repository(tmp_path / "repo")
    environment = _verified_environment(repo)
    (repo / ".git/agentic-locks").mkdir()
    _activate_verified_environment(monkeypatch, environment)

    assert require_verified_repo(repo) == repo

    (repo / ".git").chmod(0o775)
    with pytest.raises(VerifiedContextError, match="path metadata changed"):
        require_verified_repo(repo)


def test_verified_context_rechecks_prewrite_active_binding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repository(tmp_path / "repo")
    binding_root = tmp_path / "active-bindings"
    binding_root.mkdir(mode=0o700)
    binding = binding_root / "example-consumer.json"
    binding.write_text(json.dumps({"repository_root": str(repo)}) + "\n")
    binding.chmod(0o600)
    snapshot = toolchain._config_snapshot(
        binding_root, binding.name, optional=False, max_bytes=1024 * 1024
    )
    assert snapshot is not None
    environment = _verified_environment(repo)
    toolchain._store_config_binding(
        environment,
        "AGENTIC_VERIFIED_ACTIVE_BINDING",
        binding,
        snapshot,
        max_bytes=1024 * 1024,
    )
    environment["AGENTIC_GOVERNANCE_ACTIVE_BINDING_FILE"] = str(binding)
    _activate_verified_environment(monkeypatch, environment)
    assert require_verified_repo(repo) == repo

    binding.write_text(json.dumps({"repository_root": str(repo), "changed": True}) + "\n")
    with pytest.raises(VerifiedContextError, match="configuration changed"):
        require_verified_repo(repo)


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("filter.hostile.clean", "/tmp/execute"),
        ("http.sslCAInfo", "/tmp/hostile-ca"),
        ("core.attributesFile", "/tmp/hostile-attributes"),
        ("credential.helper", "! /tmp/steal"),
        ("commit.gpgSign", "true"),
        ("url.https://evil.invalid/.insteadOf", "https://github.com/"),
    ],
)
def test_git_config_execution_tls_credential_and_rewrite_inputs_fail_closed(
    tmp_path: Path, key: str, value: str
) -> None:
    repo = _repository(tmp_path / "repo")
    _git(repo, "config", key, value)
    environment = toolchain._trusted_environment(
        repo, Path("/usr/bin/git"), "Test", "test@example.invalid"
    )
    toolchain._bind_repository_git_state(repo, Path("/usr/bin/git"), environment)
    with pytest.raises(toolchain.VerificationError, match="unsupported repository-local"):
        toolchain._audit_local_git_config(repo, Path("/usr/bin/git"), environment)


def test_worktree_config_is_audited_and_dotted_names_remain_valid(tmp_path: Path) -> None:
    primary = _repository(tmp_path / "primary")
    _git(primary, "config", "extensions.worktreeConfig", "true")
    linked = tmp_path / "linked"
    _git(primary, "worktree", "add", "-qb", "agent.with.dots", str(linked))
    _git(linked, "remote", "add", "review.origin", "https://github.com/example/repo.git")
    environment = toolchain._trusted_environment(
        linked, Path("/usr/bin/git"), "Test", "test@example.invalid"
    )
    toolchain._bind_repository_git_state(linked, Path("/usr/bin/git"), environment)
    toolchain._audit_local_git_config(linked, Path("/usr/bin/git"), environment)
    _git(linked, "config", "--worktree", "filter.hostile.clean", "/tmp/execute")
    with pytest.raises(toolchain.VerificationError, match="unsupported repository-local"):
        toolchain._audit_local_git_config(linked, Path("/usr/bin/git"), environment)


def test_verified_transport_is_https_only(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENTIC_VERIFIED_MODE", "1")
    monkeypatch.setenv("AGENTIC_VERIFIED_HTTPS_ONLY", "1")
    assert cli._normalize_remote_url("https://github.com/example/repo.git") == (
        "https://github.com/example/repo.git"
    )
    for value in (
        "git@github.com:example/repo.git",
        "ssh://git@github.com/example/repo.git",
        "file:///tmp/repo.git",
        "/tmp/repo.git",
        "ext::/tmp/execute",
    ):
        with pytest.raises(typer.Exit):
            cli._normalize_remote_url(value)


def test_import_root_rejects_symlink_hardlink_and_cached_bytecode(tmp_path: Path) -> None:
    site = tmp_path / "site"
    site.mkdir()
    target = site / "target.py"
    target.write_text("safe = True\n")
    link = site / "link.py"
    link.symlink_to(target)
    with pytest.raises(toolchain.VerificationError, match="symlinked operator runtime"):
        toolchain._site_files(site)
    link.unlink()

    hardlink = site / "hardlink.py"
    os.link(target, hardlink)
    with pytest.raises(toolchain.VerificationError, match="unsafe trusted file"):
        toolchain._site_files(site)
    hardlink.unlink()
    target.unlink()

    cache = site / "payload.pyc"
    cache.write_bytes(b"hostile")
    with pytest.raises(toolchain.VerificationError, match="cached bytecode"):
        toolchain._site_files(site)


def test_coordination_lock_rejects_symlink(tmp_path: Path) -> None:
    repo = _repository(tmp_path / "repo")
    target = tmp_path / "lock-target"
    target.write_text("do not touch\n")
    (repo / ".git/agentic-task.lock").symlink_to(target)
    with pytest.raises(OSError):
        with cli._coordination_lock(repo):
            pass
    assert target.read_text() == "do not touch\n"


def test_coordination_lock_repairs_exact_legacy_mode(tmp_path: Path) -> None:
    repo = _repository(tmp_path / "repo")
    lock = repo / ".git/agentic-task.lock"
    lock.touch(mode=0o644)
    lock.chmod(0o644)

    with cli._coordination_lock(repo):
        assert stat.S_IMODE(lock.stat().st_mode) == 0o600

    assert stat.S_IMODE(lock.stat().st_mode) == 0o600
    assert lock.read_bytes() == b""


@pytest.mark.parametrize("mode", [0o400, 0o604, 0o640, 0o660, 0o666])
def test_coordination_lock_rejects_other_legacy_modes(tmp_path: Path, mode: int) -> None:
    repo = _repository(tmp_path / "repo")
    lock = repo / ".git/agentic-task.lock"
    lock.touch(mode=mode)
    lock.chmod(mode)

    with pytest.raises((OSError, cli.TaskPathError)):
        with cli._coordination_lock(repo):
            pass

    assert stat.S_IMODE(lock.stat().st_mode) == mode


def test_coordination_lock_rejects_nonempty_legacy_file(tmp_path: Path) -> None:
    repo = _repository(tmp_path / "repo")
    lock = repo / ".git/agentic-task.lock"
    lock.write_text("not a lock sentinel\n")
    lock.chmod(0o644)

    with pytest.raises(cli.TaskPathError, match="unsafe coordination lock"):
        with cli._coordination_lock(repo):
            pass

    assert lock.read_text() == "not a lock sentinel\n"
    assert stat.S_IMODE(lock.stat().st_mode) == 0o644


def test_coordination_lock_rejects_hardlinked_legacy_file(tmp_path: Path) -> None:
    repo = _repository(tmp_path / "repo")
    lock = repo / ".git/agentic-task.lock"
    lock.touch(mode=0o644)
    lock.chmod(0o644)
    alias = tmp_path / "lock-alias"
    os.link(lock, alias)

    with pytest.raises(cli.TaskPathError, match="unsafe coordination lock"):
        with cli._coordination_lock(repo):
            pass

    assert stat.S_IMODE(lock.stat().st_mode) == 0o644
    assert lock.stat().st_nlink == 2


def test_task_directory_recheck_rejects_ancestor_replacement(tmp_path: Path) -> None:
    repo = _repository(tmp_path / "repo")
    (repo / ".agents/tasks").mkdir(parents=True)
    moved = tmp_path / "moved"
    replacement = tmp_path / "replacement"
    (replacement / ".agents/tasks").mkdir(parents=True)

    with cli._task_directory(repo) as directory:
        repo.rename(moved)
        repo.symlink_to(replacement, target_is_directory=True)
        with pytest.raises(cli.TaskPathError, match="changed during operation"):
            cli._require_task_directory_bound(directory)


@pytest.mark.skipif(platform.system() != "Darwin", reason="Darwin extended ACL syntax")
def test_descriptor_acl_policy_rejects_single_allow_write_entry(tmp_path: Path) -> None:
    trusted = tmp_path / "trusted"
    trusted.mkdir()
    identity = pwd.getpwuid(os.getuid()).pw_name
    subprocess.run(
        ["/bin/chmod", "+a", f"user:{identity} allow write", str(trusted)],
        check=True,
    )
    descriptor = os.open(trusted, os.O_RDONLY | os.O_DIRECTORY)
    try:
        with pytest.raises(toolchain.VerificationError, match="unsupported access controls"):
            toolchain._reject_fd_access_controls(descriptor, trusted)
        with pytest.raises(VerifiedContextError, match="unsupported access controls"):
            __import__(
                "agentic_task.verified_context", fromlist=["_reject_fd_access_controls"]
            )._reject_fd_access_controls(descriptor, trusted)
    finally:
        os.close(descriptor)


def test_bound_dispatch_refuses_cross_repo_dryrun_and_prewrite(tmp_path: Path) -> None:
    repo = _repository(tmp_path / "repo")
    other = _repository(tmp_path / "other")
    # A local claim is now inside verified dispatch, so a cross-repo claim fails
    # on the repository binding rather than on the grammar.
    with pytest.raises(toolchain.VerificationError, match="must equal"):
        toolchain._require_bound_repo("agentic-task", ["claim", str(other)], repo)
    with pytest.raises(toolchain.VerificationError, match="outside verified dispatch"):
        toolchain._require_bound_repo("agentic-task", ["dryrun", str(repo)], repo)
    assert toolchain._require_bound_repo("agentic-task", ["governance", "pre-write-hook"], repo)
    with pytest.raises(toolchain.VerificationError, match="outside verified dispatch"):
        toolchain._require_bound_repo(
            "agentic-task", ["governance", "pre-write-hook", str(repo)], repo
        )


def test_verified_dispatch_allows_only_repo_bound_service_commands(tmp_path: Path) -> None:
    repo = _repository(tmp_path / "repo")
    other = _repository(tmp_path / "other")
    assert toolchain._require_bound_repo(
        "agentic-task",
        ["governance", "claim", str(repo), "--task-id", "0001"],
        repo,
    )
    assert toolchain._require_bound_repo(
        "agentic-task", ["submit", str(repo), "--task-id", "0001"], repo
    )
    with pytest.raises(toolchain.VerificationError, match="must equal"):
        toolchain._require_bound_repo("agentic-task", ["governance", "claim", str(other)], repo)


def test_verified_dispatch_allows_repo_bound_local_coordination_commands(
    tmp_path: Path,
) -> None:
    """The local task-claim protocol is admitted by the verified dispatch grammar.

    Added 2026-09-16 [user-stated]: with the pilot service parked, `authority`,
    `claim`, `complete` and `doctor` are the intended claim path. They are
    non-service commands (the launcher must not configure service bindings for
    them), they bind to the verified repository exactly like `init` and `list`,
    and the grammar still refuses every other local command. Grammar admission
    is not an operational claim: a private remote still needs the separately
    specified App-backed authority transport.
    """
    repo = _repository(tmp_path / "repo")
    other = _repository(tmp_path / "other")
    # complete takes its task id positionally; without it the CLI cannot act,
    # so the exact grammar refuses it before verify (task 0093).
    for local, required in (
        ("authority", ()),
        ("claim", ()),
        ("complete", ("0001",)),
        ("doctor", ()),
    ):
        assert (
            toolchain._require_bound_repo("agentic-task", [local, str(repo), *required], repo)
            is False
        )
        assert (
            toolchain._require_bound_repo(
                "agentic-task", [local, str(repo), *required, "--remote", "origin"], repo
            )
            is False
        )
        with pytest.raises(toolchain.VerificationError, match="must equal"):
            toolchain._require_bound_repo("agentic-task", [local, str(other)], repo)
        with pytest.raises(toolchain.VerificationError, match="outside verified dispatch"):
            toolchain._require_bound_repo("agentic-task", [local], repo)
    with pytest.raises(toolchain.VerificationError, match="four-digit task id"):
        toolchain._require_bound_repo("agentic-task", ["complete", str(repo)], repo)
    with pytest.raises(toolchain.VerificationError, match="outside verified dispatch"):
        toolchain._require_bound_repo("agentic-task", ["dryrun", str(repo)], repo)


def test_trusted_environment_carries_validated_agent_model(tmp_path: Path, monkeypatch) -> None:
    """A forwarded claim needs AGENT_MODEL in the child exactly as the CLI validates it.

    Review finding on #92: the child environment preserved AGENT_ID and
    AGENT_RUNTIME but dropped AGENT_MODEL, so `claim` and `complete` exited 2 in
    `_require_agent_model` before any remote read. The launcher now carries the
    variable and applies the CLI's own rule (pattern and vendor family) at the
    reviewed boundary; absence is still rejected by the CLI, never invented.
    """
    from agentic_task import cli

    repo = _repository(tmp_path / "repo")
    git = Path("/usr/bin/git")

    def parent(**identity: str) -> None:
        for key in ("AGENT_ID", "AGENT_RUNTIME", "AGENT_MODEL"):
            monkeypatch.delenv(key, raising=False)
        for key, value in identity.items():
            monkeypatch.setenv(key, value)

    parent(AGENT_ID="te-codex", AGENT_RUNTIME="codex", AGENT_MODEL=" GPT-6 ")
    child = toolchain._trusted_environment(repo, git, "codex-agent", "noreply@openai.com")
    assert child["AGENT_MODEL"] == "GPT-6"
    assert child["AGENT_RUNTIME"] == "codex"
    monkeypatch.setattr(cli.os, "environ", dict(child))
    assert cli._require_agent_model("codex") == "GPT-6"

    parent(AGENT_ID="te-codex", AGENT_RUNTIME="codex", AGENT_MODEL="Claude Fable 5.1")
    with pytest.raises(toolchain.VerificationError, match="claude model family"):
        toolchain._trusted_environment(repo, git, "codex-agent", "noreply@openai.com")

    parent(AGENT_ID="te-codex", AGENT_RUNTIME="codex", AGENT_MODEL="GPT-6\nextra")
    with pytest.raises(toolchain.VerificationError, match="exact running model"):
        toolchain._trusted_environment(repo, git, "codex-agent", "noreply@openai.com")

    parent(AGENT_ID="te-codex", AGENT_RUNTIME="codex")
    child = toolchain._trusted_environment(repo, git, "codex-agent", "noreply@openai.com")
    assert "AGENT_MODEL" not in child
    monkeypatch.setattr(cli.os, "environ", dict(child))
    with pytest.raises(typer.Exit) as absent:
        cli._require_agent_model("codex")
    assert absent.value.exit_code == 2


def _active_binding_arguments(root: Path) -> list[str]:
    return [
        "--target-branch",
        "main",
        "--request-id",
        "active-binding-request-1",
        "--allowed-read-tool",
        "Read",
        "--allowed-read-tool",
        "Grep",
        "--output",
        str(root / "active-bindings/example-consumer.json"),
    ]


def test_active_binding_is_operator_profile_service_with_external_new_output(
    tmp_path: Path,
) -> None:
    repo = _repository(tmp_path / "repo")
    runtime_root = tmp_path / "runtime"
    operator_prefix = tmp_path / "operator"
    trust_root = tmp_path / "release"
    credential_root = tmp_path / "governance-credentials"
    data_root = tmp_path / "operator-data"
    output_root = data_root / "active-bindings"
    for path in (
        runtime_root,
        operator_prefix,
        trust_root,
        credential_root,
        data_root,
        output_root,
    ):
        path.mkdir(mode=0o700)
    environment = {
        "AGENTIC_VERIFIED_GIT_DIR": str(repo / ".git"),
        "AGENTIC_VERIFIED_GIT_COMMON_DIR": str(repo / ".git"),
        "AGENTIC_VERIFIED_GOVERNANCE_CREDENTIAL_ROOT": str(credential_root),
    }
    arguments = _active_binding_arguments(data_root)

    assert toolchain._require_bound_repo("agentic-active-binding", arguments, repo)
    toolchain._require_tool_install_profile("agentic-active-binding", "operator")
    toolchain._verify_active_binding_paths(
        arguments,
        operator_data_root=data_root,
        trust_root=trust_root,
        repo=repo,
        runtime_root=runtime_root,
        operator_prefix=operator_prefix,
        environment=environment,
    )
    assert environment["AGENTIC_VERIFIED_ACTIVE_BINDING_OUTPUT_ROOT"] == str(output_root)
    reopened, descriptor = open_verified_active_binding_output_root(environment)
    try:
        assert reopened == output_root
        assert os.path.samestat(os.fstat(descriptor), output_root.stat())
    finally:
        os.close(descriptor)

    output = output_root / "example-consumer.json"
    output.write_text("occupied\n")
    with pytest.raises(toolchain.VerificationError, match="must not already exist"):
        toolchain._verify_active_binding_paths(
            arguments,
            operator_data_root=data_root,
            trust_root=trust_root,
            repo=repo,
            runtime_root=runtime_root,
            operator_prefix=operator_prefix,
            environment=environment,
        )


@pytest.mark.parametrize(
    "mutation",
    [
        ["--allowed-read-tool", "Bash"],
        ["--allowed-read-tool", "Read"],
        ["--target-branch", "../main"],
        ["--request-id", " request"],
    ],
)
def test_active_binding_grammar_rejects_unsupported_or_repeated_values(
    tmp_path: Path, mutation: list[str]
) -> None:
    repo = _repository(tmp_path / "repo")
    arguments = _active_binding_arguments(tmp_path / "operator-data")
    arguments.extend(mutation)
    with pytest.raises(toolchain.VerificationError, match="active binding"):
        toolchain._require_bound_repo("agentic-active-binding", arguments, repo)


def _operator_signer_arguments(root: Path) -> list[str]:
    return [
        "--manifest",
        str(root / "config/provisioning.json"),
        "--private-key-file",
        str(root / "secrets/operator-signing.pem"),
        "--output",
        str(root / "operator-authorizations/authorization.json"),
        "--operation",
        "pilot.identity.provision",
        "--human-principal-id",
        "human:tobias",
        "--device-id",
        "device:tobias-workstation",
        "--ttl-seconds",
        "300",
    ]


def test_operator_signer_uses_dedicated_external_data_root(tmp_path: Path) -> None:
    repo = _repository(tmp_path / "repo")
    runtime_root = tmp_path / "runtime"
    operator_prefix = tmp_path / "operator"
    trust_root = tmp_path / "release"
    data_root = tmp_path / "operator-data"
    for path in (runtime_root, operator_prefix, trust_root, data_root):
        path.mkdir(mode=0o700)
    for name in ("config", "secrets", "operator-authorizations"):
        (data_root / name).mkdir(mode=0o700)
    (data_root / "config/provisioning.json").write_text("{}\n")
    private_key = data_root / "secrets/operator-signing.pem"
    private_key.write_text("private fixture\n")
    private_key.chmod(0o600)
    environment = {
        "AGENTIC_VERIFIED_GIT_DIR": str(repo / ".git"),
        "AGENTIC_VERIFIED_GIT_COMMON_DIR": str(repo / ".git"),
    }
    arguments = _operator_signer_arguments(data_root)

    assert not toolchain._require_bound_repo("agentic-operator-sign", arguments, repo)
    toolchain._verify_operator_signer_paths(
        arguments,
        operator_data_root=data_root,
        trust_root=trust_root,
        repo=repo,
        runtime_root=runtime_root,
        operator_prefix=operator_prefix,
        environment=environment,
    )

    (data_root / "operator-authorizations/authorization.json").write_text("occupied\n")
    with pytest.raises(toolchain.VerificationError, match="must not already exist"):
        toolchain._verify_operator_signer_paths(
            arguments,
            operator_data_root=data_root,
            trust_root=trust_root,
            repo=repo,
            runtime_root=runtime_root,
            operator_prefix=operator_prefix,
            environment=environment,
        )


def test_operator_signer_rejects_unreviewed_principal_and_overlapping_root(
    tmp_path: Path,
) -> None:
    repo = _repository(tmp_path / "repo")
    arguments = _operator_signer_arguments(tmp_path / "operator-data")
    arguments[arguments.index("human:tobias")] = "human:attacker"
    with pytest.raises(toolchain.VerificationError, match="reviewed operator"):
        toolchain._require_bound_repo("agentic-operator-sign", arguments, repo)

    release_root = tmp_path / "deploy/release"
    runtime_root = tmp_path / "deploy/runtime"
    operator_prefix = tmp_path / "deploy/operator"
    for path in (release_root, runtime_root, operator_prefix):
        path.mkdir(mode=0o700, parents=True)
    deploy_root = tmp_path / "deploy"
    deploy_root.chmod(0o700)
    with pytest.raises(toolchain.VerificationError, match="must be disjoint"):
        toolchain._verify_operator_signer_paths(
            _operator_signer_arguments(deploy_root),
            operator_data_root=deploy_root,
            trust_root=release_root,
            repo=repo,
            runtime_root=runtime_root,
            operator_prefix=operator_prefix,
            environment={
                "AGENTIC_VERIFIED_GIT_DIR": str(repo / ".git"),
                "AGENTIC_VERIFIED_GIT_COMMON_DIR": str(repo / ".git"),
            },
        )


def test_pilot_worker_environment_binds_profile_docker_and_governance(
    tmp_path: Path,
) -> None:
    repo = _repository(tmp_path / "repo")
    runtime_root = tmp_path / "runtime"
    docker = runtime_root / "tools/docker"
    docker.parent.mkdir(parents=True)
    docker.write_bytes(b"reviewed docker fixture\n")
    docker.chmod(0o755)
    operator_prefix = tmp_path / "operator"
    trust_root = tmp_path / "release"
    credential_root = tmp_path / "governance-credentials"
    worker_data = tmp_path / "worker-data"
    temporary_root = tmp_path / "worker-tmp"
    for path in (
        operator_prefix,
        trust_root,
        credential_root,
        worker_data,
        temporary_root,
    ):
        path.mkdir(mode=0o700)
    token_file = credential_root / "governance.token"
    token_file.write_text("agv1.fixture.signature\n")
    token_file.chmod(0o600)

    lock = _synthetic_published_lock()
    current_profile = toolchain._runtime_profile_key()
    lock["runtime_profiles"][current_profile] = deepcopy(
        lock["runtime_profiles"]["Darwin-arm64-cpython-314"]
    )
    profile = toolchain._runtime_profile(lock)
    profile["tools"]["docker"] = {
        "relative_path": "tools/docker",
        "sha256": hashlib.sha256(docker.read_bytes()).hexdigest(),
    }
    environment = {
        "AGENTIC_GIT_EXECUTABLE": "/usr/bin/git",
        "GIT_AUTHOR_EMAIL": "correctness-a@example.invalid",
        "GIT_AUTHOR_NAME": "Correctness A",
        "AGENTIC_GOVERNANCE_TOKEN_FILE": str(token_file),
        "AGENTIC_GOVERNANCE_URL": "https://governance.example.invalid",
        "AGENTIC_VERIFIED_GIT_DIR": str(repo / ".git"),
        "AGENTIC_VERIFIED_GIT_COMMON_DIR": str(repo / ".git"),
        "AGENTIC_VERIFIED_GOVERNANCE_CREDENTIAL_ROOT": str(credential_root),
        "TMPDIR": str(temporary_root),
    }
    values = {
        "AGENTIC_DOCKER_EXECUTABLE": str(docker),
        "AGENTIC_DOCKER_SHA256": profile["tools"]["docker"]["sha256"],
        "AGENTIC_GIT_EXECUTABLE": environment["AGENTIC_GIT_EXECUTABLE"],
        "AGENTIC_GIT_READ_TOKEN_FILE": str(worker_data / "git-read.token"),
        "AGENTIC_GIT_SHA256": profile["tools"]["git"]["sha256"],
        "AGENTIC_GOVERNANCE_TOKEN_FILE": str(token_file),
        "AGENTIC_GOVERNANCE_URL": environment["AGENTIC_GOVERNANCE_URL"],
        "AGENTIC_MODEL_API_KEY_FILE": str(worker_data / "model-api.key"),
        "AGENTIC_MODEL_USAGE_LEDGER_FILE": str(worker_data / "usage.jsonl"),
        "AGENTIC_POLICY_BUNDLE_FILE": str(worker_data / "policy.json"),
        "AGENTIC_POLICY_EVIDENCE_KEY_FILE": str(worker_data / "policy.key"),
        "AGENTIC_WORKER_ATTESTATION_KEY_FILE": str(worker_data / "attestation.key"),
        "AGENTIC_WORKER_AUTHOR_EMAIL": environment["GIT_AUTHOR_EMAIL"],
        "AGENTIC_WORKER_AUTHOR_NAME": environment["GIT_AUTHOR_NAME"],
        "AGENTIC_WORKER_CATALOG_FILE": str(worker_data / "catalog.json"),
        "AGENTIC_WORKER_LOCK_FILE": str(worker_data / "worker.lock"),
        "AGENTIC_WORKER_PRINCIPAL_ID": "principal:correctness-a",
        "AGENTIC_WORKER_REPOSITORY": str(repo),
        "AGENTIC_WORKER_ROLE": "correctness",
        "AGENTIC_WORKER_VERIFICATION_COMMAND_JSON": '["pytest","-q"]',
        "AGENTIC_WORKER_VERIFICATION_IMAGE": "python@sha256:" + "a" * 64,
    }
    worker_file = credential_root / "worker.env"
    worker_file.write_text(
        "# comments and blank lines are accepted deterministically\n\n"
        + "".join(f"{key}={value}\n" for key, value in sorted(values.items()))
    )
    worker_file.chmod(0o600)
    arguments = ["--environment-file", str(worker_file)]

    assert toolchain._require_bound_repo("agentic-pilot-worker", arguments, repo)
    toolchain._configure_worker_environment(
        arguments,
        repo=repo,
        runtime_root=runtime_root,
        operator_prefix=operator_prefix,
        trust_root=trust_root,
        lock=lock,
        environment=environment,
    )
    assert environment["AGENTIC_DOCKER_EXECUTABLE"] == str(docker)
    assert environment["AGENTIC_DOCKER_SHA256"] == values["AGENTIC_DOCKER_SHA256"]

    worker_file.write_text(
        worker_file.read_text().replace(values["AGENTIC_DOCKER_SHA256"], "f" * 64)
    )
    worker_file.chmod(0o600)
    with pytest.raises(toolchain.VerificationError, match="differs from launcher bindings"):
        toolchain._configure_worker_environment(
            arguments,
            repo=repo,
            runtime_root=runtime_root,
            operator_prefix=operator_prefix,
            trust_root=trust_root,
            lock=lock,
            environment=environment,
        )


def test_checked_in_worker_environment_is_the_descriptor_parsed_startup_source(
    tmp_path: Path,
) -> None:
    credential_root = tmp_path / "worker-credentials"
    credential_root.mkdir(mode=0o700)
    worker_file = credential_root / "worker.env"
    worker_file.write_bytes(
        Path(__file__).parents[1].joinpath("deploy/worker.env.example").read_bytes()
    )
    worker_file.chmod(0o600)

    values = toolchain._read_worker_environment(worker_file, credential_root)

    assert set(values) == (
        toolchain._WORKER_ENVIRONMENT_KEYS - toolchain._OPTIONAL_WORKER_ENVIRONMENT_KEYS
    )
    assert values["AGENTIC_WORKER_AUTHOR_NAME"].startswith("replace-")
    assert values["AGENTIC_WORKER_AUTHOR_EMAIL"].startswith("replace-")


def test_governance_service_uses_external_locked_origin_and_owner_token(
    tmp_path: Path,
) -> None:
    trust_root = tmp_path / "operator-trust"
    trust_root.mkdir(mode=0o700)
    credential_root = tmp_path / "governance-credentials"
    credential_root.mkdir(mode=0o700)
    runtime_root = tmp_path / "runtime-root"
    runtime_root.mkdir()
    operator_prefix = tmp_path / "operator-prefix"
    operator_prefix.mkdir()
    repo = _repository(tmp_path / "repo")
    origin_file = credential_root / "governance-origin.txt"
    origin_file.write_text("https://governance.example.invalid\n")
    token_file = credential_root / "governance.token"
    token_file.write_text("agv1.fixture.signature\n")
    token_file.chmod(0o600)
    base_environment: dict[str, str] = {
        "AGENTIC_VERIFIED_GIT_DIR": str(repo / ".git"),
        "AGENTIC_VERIFIED_GIT_COMMON_DIR": str(repo / ".git"),
    }
    environment = dict(base_environment)
    toolchain._configure_governance_service(
        environment,
        service_command=True,
        trust_root=trust_root,
        runtime_root=runtime_root,
        operator_prefix=operator_prefix,
        repo=repo,
        governance_url="https://governance.example.invalid",
        credential_root=credential_root,
        origin_file=origin_file,
        token_file=token_file,
    )
    assert environment["AGENTIC_GOVERNANCE_URL"] == "https://governance.example.invalid"
    assert environment["AGENTIC_GOVERNANCE_TOKEN_FILE"] == str(token_file)
    assert environment["AGENTIC_VERIFIED_GOVERNANCE_TOKEN_STATE"] == "present"

    token_file.chmod(0o644)
    with pytest.raises(toolchain.VerificationError, match="owner-only"):
        toolchain._configure_governance_service(
            dict(base_environment),
            service_command=True,
            trust_root=trust_root,
            runtime_root=runtime_root,
            operator_prefix=operator_prefix,
            repo=repo,
            governance_url="https://governance.example.invalid",
            credential_root=credential_root,
            origin_file=origin_file,
            token_file=token_file,
        )
    with pytest.raises(toolchain.VerificationError, match="only for service commands"):
        toolchain._configure_governance_service(
            dict(base_environment),
            service_command=False,
            trust_root=trust_root,
            runtime_root=runtime_root,
            operator_prefix=operator_prefix,
            repo=repo,
            governance_url="https://governance.example.invalid",
            credential_root=credential_root,
            origin_file=origin_file,
            token_file=token_file,
        )


def test_prewrite_binding_is_external_exact_and_descriptor_bound(tmp_path: Path) -> None:
    repo = _repository(tmp_path / "repo")
    trust_root = tmp_path / "release"
    runtime_root = tmp_path / "runtime"
    operator_prefix = tmp_path / "operator"
    credential_root = tmp_path / "governance-credentials"
    binding_root = tmp_path / "active-bindings"
    for path in (
        trust_root,
        runtime_root,
        operator_prefix,
        credential_root,
        binding_root,
    ):
        path.mkdir(mode=0o700)
    binding = binding_root / "example-consumer.json"
    binding.write_text(json.dumps({"repository_root": str(repo)}) + "\n")
    binding.chmod(0o600)
    environment = {
        "AGENTIC_VERIFIED_GIT_DIR": str(repo / ".git"),
        "AGENTIC_VERIFIED_GIT_COMMON_DIR": str(repo / ".git"),
        "AGENTIC_VERIFIED_GOVERNANCE_CREDENTIAL_ROOT": str(credential_root),
    }
    toolchain._configure_prewrite_binding(
        environment,
        enabled=True,
        active_binding_file=binding,
        session_id="session-1",
        task_id="0007",
        fencing_token=9,
        repo=repo,
        trust_root=trust_root,
        runtime_root=runtime_root,
        operator_prefix=operator_prefix,
    )
    assert environment["AGENTIC_GOVERNANCE_ACTIVE_BINDING_FILE"] == str(binding)
    assert environment["AGENTIC_VERIFIED_ACTIVE_BINDING_STATE"] == "present"
    assert environment["AGENTIC_GOVERNANCE_FENCING_TOKEN"] == "9"

    binding.chmod(0o644)
    with pytest.raises(toolchain.VerificationError, match="owner-only mode 0600"):
        toolchain._configure_prewrite_binding(
            dict(environment),
            enabled=True,
            active_binding_file=binding,
            session_id="session-1",
            task_id="0007",
            fencing_token=9,
            repo=repo,
            trust_root=trust_root,
            runtime_root=runtime_root,
            operator_prefix=operator_prefix,
        )


def test_open_verified_governance_credential_root_rechecks_exact_binding(
    tmp_path: Path,
) -> None:
    credential_root = tmp_path / "governance-credentials"
    credential_root.mkdir(mode=0o700)
    environment = {
        "AGENTIC_GOVERNANCE_CREDENTIAL_ROOT": str(credential_root),
        "AGENTIC_VERIFIED_GOVERNANCE_CREDENTIAL_ROOT": str(credential_root),
        "AGENTIC_VERIFIED_GOVERNANCE_CREDENTIAL_ROOT_IDENTITY": toolchain._mutable_directory_marker(
            credential_root.stat()
        ),
    }

    path, descriptor = open_verified_governance_credential_root(environment)
    try:
        assert path == credential_root
        assert os.path.samestat(os.fstat(descriptor), credential_root.stat())
    finally:
        os.close(descriptor)

    (credential_root / "new-assignment.token").write_text("created after binding\n")
    path, descriptor = open_verified_governance_credential_root(environment)
    try:
        assert path == credential_root
    finally:
        os.close(descriptor)

    changed_public = dict(environment)
    changed_public["AGENTIC_GOVERNANCE_CREDENTIAL_ROOT"] = str(tmp_path)
    with pytest.raises(VerifiedContextError, match="binding is incomplete"):
        open_verified_governance_credential_root(changed_public)

    credential_root.chmod(0o755)
    with pytest.raises(VerifiedContextError, match="path metadata changed|root changed"):
        open_verified_governance_credential_root(environment)


def test_verified_launcher_rejects_every_credential_helper_argument() -> None:
    with pytest.raises(SystemExit):
        toolchain._parser().parse_args(
            [
                "--repo",
                "/tmp/repo",
                "--operator-prefix",
                "/tmp/operator",
                "--runtime-root",
                "/tmp/runtime",
                "--git",
                "/tmp/runtime/git",
                "--author-name",
                "Test",
                "--author-email",
                "test@example.invalid",
                "--trust-root",
                "/tmp/trust",
                "--release-lock",
                "/tmp/trust/lock",
                "--wheel",
                "/tmp/wheel",
                "--credential-helper",
                "/tmp/helper",
                "verify",
            ]
        )


def test_operator_bin_rejects_activation_and_console_script_drift(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prefix = tmp_path / "operator"
    bin_root = prefix / "bin"
    site_root = prefix / "lib/python3.14/site-packages"
    bin_root.mkdir(parents=True)
    site_root.mkdir(parents=True)
    interpreter = b"reviewed Python"
    names = ["python", "python3", "python3.14"]
    for name in names:
        path = bin_root / name
        path.write_bytes(interpreter)
        path.chmod(0o755)
    monkeypatch.setattr(
        toolchain, "_console_scripts", lambda _root: dict(toolchain._EXPECTED_CONSOLE_SCRIPTS)
    )
    for name, target in toolchain._EXPECTED_CONSOLE_SCRIPTS.items():
        path = bin_root / name
        path.write_bytes(toolchain._console_script_bytes(prefix, target))
        path.chmod(0o755)
        assert path.read_bytes().startswith(f"#!{prefix}/bin/python\n".encode())
    expected_python = {"venv_python_names": names}
    digest = hashlib.sha256(interpreter).hexdigest()
    toolchain._verify_operator_bin(prefix, site_root, expected_python, digest)

    (bin_root / "activate").write_text("echo attacker\n")
    with pytest.raises(toolchain.VerificationError, match="bin inventory differs"):
        toolchain._verify_operator_bin(prefix, site_root, expected_python, digest)
    (bin_root / "activate").unlink()
    (bin_root / "agentic-task").write_text("#!/bin/sh\necho attacker\n")
    (bin_root / "agentic-task").chmod(0o755)
    with pytest.raises(toolchain.VerificationError, match="console script differs"):
        toolchain._verify_operator_bin(prefix, site_root, expected_python, digest)

    (bin_root / "agentic-task").write_bytes(
        toolchain._console_script_bytes(
            prefix, toolchain._EXPECTED_CONSOLE_SCRIPTS["agentic-task"]
        )
    )
    published_prefix = tmp_path / "published/operator"
    toolchain._retarget_operator_bin(
        prefix,
        published_prefix,
        site_root,
        expected_python,
        digest,
    )
    toolchain._verify_operator_bin(
        prefix,
        site_root,
        expected_python,
        digest,
        script_prefix=published_prefix,
    )
    for name, target in toolchain._EXPECTED_CONSOLE_SCRIPTS.items():
        path = bin_root / name
        assert stat.S_IMODE(path.stat().st_mode) == 0o700
        assert path.read_bytes() == toolchain._console_script_bytes(published_prefix, target)
    with pytest.raises(toolchain.VerificationError, match="console script differs"):
        toolchain._verify_operator_bin(prefix, site_root, expected_python, digest)

    published_prefix.parent.mkdir()
    prefix.rename(published_prefix)
    published_site_root = published_prefix / "lib/python3.14/site-packages"
    toolchain._verify_operator_bin(
        published_prefix,
        published_site_root,
        expected_python,
        digest,
    )


def test_console_script_rejects_line_break_in_published_prefix() -> None:
    with pytest.raises(toolchain.VerificationError, match="line break"):
        toolchain._console_script_bytes(
            Path("/tmp/published\nattack"),
            toolchain._EXPECTED_CONSOLE_SCRIPTS["agentic-task"],
        )


def test_pyvenv_config_is_retargeted_before_atomic_publication(tmp_path: Path) -> None:
    parent = tmp_path / "private"
    parent.mkdir(mode=0o700)
    parent.chmod(0o700)
    prefix = parent / "staging" / "coordination"
    prefix.mkdir(parents=True, mode=0o700)
    prefix.chmod(0o700)
    published = parent / "published" / "coordination"
    base = parent / "base/bin/python"
    base.parent.mkdir(parents=True, mode=0o700)
    base.write_bytes(b"reviewed base Python")
    base.chmod(0o700)
    prefix.joinpath("pyvenv.cfg").write_text(
        "\n".join(
            (
                f"home = {base.parent}",
                "include-system-site-packages = false",
                f"version = {platform.python_version()}",
                f"executable = {base}",
                "command = "
                + shlex.join(
                    (
                        str(base),
                        "-m",
                        "venv",
                        "--copies",
                        "--without-pip",
                        str(prefix),
                    )
                ),
                "",
            )
        )
    )
    prefix.joinpath("pyvenv.cfg").chmod(0o600)

    toolchain._retarget_pyvenv_config(prefix, published, base)

    toolchain._verified_pyvenv_snapshot(
        prefix,
        base,
        command_prefix=published,
    )
    assert stat.S_IMODE(prefix.joinpath("pyvenv.cfg").stat().st_mode) == 0o600
    prefix.parent.rename(published.parent)
    toolchain._verified_pyvenv_snapshot(published, base)


def test_generated_venv_python_inventory_is_exact(tmp_path: Path) -> None:
    prefix = tmp_path / "operator"
    bin_root = prefix / "bin"
    bin_root.mkdir(parents=True)
    interpreter = b"reviewed Python"
    names = [
        "python",
        f"python{sys.version_info.major}",
        f"python{sys.version_info.major}.{sys.version_info.minor}",
    ]
    for name in [*names, "𝜋thon"]:
        path = bin_root / name
        path.write_bytes(interpreter)
        path.chmod(0o755)
    digest = hashlib.sha256(interpreter).hexdigest()

    assert toolchain._generation_venv_python_names(prefix, digest) == names

    (bin_root / names[-1]).write_bytes(b"substituted Python")
    with pytest.raises(toolchain.VerificationError, match="interpreter differs"):
        toolchain._generation_venv_python_names(prefix, digest)


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("agentic-continuity", ["recall", "--all"]),
        ("agentic-continuity", ["active-job", "add", "name"]),
        ("agentic-continuity", ["migrate", "--apply", "--home", "/tmp/other"]),
        ("agentic-continuity", ["hook"]),
        ("agentic-task", ["dryrun", "/tmp/repo"]),
        ("agentic-task", ["future-command", "/tmp/repo"]),
        ("verify", ["unexpected"]),
    ],
)
def test_verified_dispatch_denies_global_and_future_commands(
    tmp_path: Path, tool: str, arguments: list[str]
) -> None:
    repo = _repository(tmp_path / "repo")
    with pytest.raises(toolchain.VerificationError):
        toolchain._require_bound_repo(tool, arguments, repo)


@pytest.mark.parametrize(
    ("command", "arguments"),
    [
        ("checkpoint", ["--repo"]),
        ("recall", ["--repo"]),
        ("tell", ["--repo"]),
        ("handoff", ["--repo"]),
        ("validate-handoff", ["--repo"]),
    ],
)
def test_verified_continuity_grammar_requires_one_exact_repo(
    tmp_path: Path, command: str, arguments: list[str]
) -> None:
    repo = _repository(tmp_path / "repo")
    toolchain._require_bound_repo("agentic-continuity", [command, *arguments, str(repo)], repo)
    with pytest.raises(toolchain.VerificationError):
        toolchain._require_bound_repo(
            "agentic-continuity",
            [command, *arguments, str(repo), *arguments, str(repo)],
            repo,
        )


def _tell_arguments(repo: Path) -> list[str]:
    return [
        "tell",
        "--repo",
        str(repo),
        "--runtime",
        "claude",
        "--session",
        "sender-session",
        "--message",
        "hello",
        "--ttl-seconds",
        "300",
    ]


@pytest.mark.parametrize(
    "extra",
    [
        [],
        ["--to-runtime", "codex", "--to-session", "codex-0123456789abcdef"],
        ["--to-session", "codex-0123456789abcdef", "--to-runtime", "codex"],
        ["--to-runtime=codex", "--to-session=codex-0123456789abcdef"],
        ["--to-runtime", "codex", "--to-session", "codex-0123456789abcdef", "--allow-offline"],
        ["--allow-offline", "--to-runtime", "codex", "--to-session", "native-id"],
    ],
    ids=[
        "broadcast",
        "addressed",
        "addressed-reordered",
        "addressed-inline",
        "addressed-allow-offline",
        "allow-offline-first",
    ],
)
def test_verified_continuity_tell_admits_broadcast_and_addressed_form(
    tmp_path: Path, extra: list[str]
) -> None:
    repo = _repository(tmp_path / "repo")
    assert not toolchain._require_bound_repo(
        "agentic-continuity", [*_tell_arguments(repo), *extra], repo
    )


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        (["--to-runtime", "codex"], "requires --to-runtime with --to-session"),
        (["--to-session", "codex-0123456789abcdef"], "requires --to-runtime with --to-session"),
        (["--allow-offline"], "--allow-offline requires a recipient"),
        (
            ["--to-runtime", "codex", "--allow-offline"],
            "requires --to-runtime with --to-session",
        ),
        (
            [
                "--to-runtime",
                "codex",
                "--to-session",
                "codex-0123456789abcdef",
                "--to-session",
                "codex-fedcba9876543210",
            ],
            "recipient option is repeated",
        ),
        (
            [
                "--to-runtime",
                "codex",
                "--to-session=codex-0123456789abcdef",
                "--to-session",
                "codex-fedcba9876543210",
            ],
            "recipient option is repeated",
        ),
        (
            [
                "--to-runtime",
                "codex",
                "--to-session",
                "codex-0123456789abcdef",
                "--allow-offline",
                "--allow-offline",
            ],
            "recipient option is repeated",
        ),
        (["--to-runtime", "codex", "--to-session", "--allow-offline"], "option has no value"),
        (["--to-runtime", "--to-session", "codex-0123456789abcdef"], "option has no value"),
        (["--to-runtime=codex", "--to-session=--allow-offline"], "option has no value"),
        (["--to-runtime", "codex", "--to-session"], "unsupported argument"),
        (
            ["--to-runtime", "codex", "--to-session", "native-id", "--allow-offline=yes"],
            "unsupported option",
        ),
        (["--to-runtime", "codex", "--to-sessions", "native-id"], "unsupported argument"),
        (["--to-runtime", "codex", "--to-s", "native-id"], "unsupported argument"),
        (["--to-runtime=", "--to-session", "native-id"], "unsupported option"),
        (["--key-scheme", "v2"], "unsupported argument"),
    ],
    ids=[
        "to-runtime-alone",
        "to-session-alone",
        "allow-offline-alone",
        "allow-offline-half-addressed",
        "repeated-to-session",
        "repeated-to-session-inline",
        "repeated-allow-offline",
        "to-session-value-is-option",
        "to-runtime-value-is-option",
        "to-session-inline-value-is-option",
        "to-session-missing-value",
        "allow-offline-inline-value",
        "unknown-option",
        "abbreviated-option",
        "empty-inline-value",
        "key-scheme-not-admitted",
    ],
)
def test_verified_continuity_tell_refuses_malformed_addressed_form(
    tmp_path: Path, extra: list[str], message: str
) -> None:
    repo = _repository(tmp_path / "repo")
    with pytest.raises(toolchain.VerificationError, match=re.escape(message)):
        toolchain._require_bound_repo("agentic-continuity", [*_tell_arguments(repo), *extra], repo)


@pytest.mark.parametrize("command", ["checkpoint", "recall", "handoff", "validate-handoff"])
@pytest.mark.parametrize(
    "extra", [["--allow-offline"], ["--to-runtime", "codex", "--to-session", "native-id"]]
)
def test_verified_continuity_addressed_options_are_tell_only(
    tmp_path: Path, command: str, extra: list[str]
) -> None:
    repo = _repository(tmp_path / "repo")
    with pytest.raises(toolchain.VerificationError, match="unsupported argument"):
        toolchain._require_bound_repo(
            "agentic-continuity", [command, "--repo", str(repo), *extra], repo
        )


def test_bounded_subprocess_rejects_timeout_and_output() -> None:
    with pytest.raises(toolchain.VerificationError, match="timed out"):
        toolchain._run_bounded(
            ["/bin/sh", "-c", "sleep 1"],
            environment={"PATH": "/usr/bin:/bin"},
            max_bytes=10,
            timeout=0.01,
        )
    with pytest.raises(toolchain.VerificationError, match="output exceeded"):
        toolchain._run_bounded(
            ["/usr/bin/printf", "12345678901"],
            environment={"PATH": "/usr/bin:/bin"},
            max_bytes=10,
            timeout=1,
        )


def test_bounded_subprocess_kills_live_output_floods() -> None:
    with pytest.raises(toolchain.VerificationError, match="output exceeded"):
        toolchain._run_bounded(
            ["/usr/bin/yes"],
            environment={"PATH": "/usr/bin:/bin"},
            max_bytes=4096,
            timeout=2,
        )
    with pytest.raises(VerifiedContextError, match="output limit"):
        verified_context._run_git_bounded(["/usr/bin/yes"])


def test_agents_readme_hardcodes_no_agent_identity() -> None:
    """The shared readme serves every runtime; a literal agent name in an
    executable command would misattribute the other vendors (task 0014
    re-review blocker: five sites hardcoded claude-agent)."""
    readme = (
        Path(__file__).resolve().parents[1]
        / "src/agentic_task/resources/agents-readme.md"
    ).read_text()
    for literal in ("claude-agent", "codex-agent", "mistral-agent"):
        for line in readme.splitlines():
            if literal in line and "--author-name" in line:
                raise AssertionError(f"hardcoded identity in command: {line.strip()}")
    author_sites = [line for line in readme.splitlines() if "--author-name" in line]
    assert len(author_sites) == 5
    for line in author_sites:
        assert "${AGENT_AUTHOR_NAME" in line, line
        assert "${AGENT_AUTHOR_EMAIL" in line, line
