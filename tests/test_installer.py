"""Contract tests for transactional init/uninit."""

from __future__ import annotations

import base64
import errno
import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import zlib
from importlib.resources import files
from pathlib import Path
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from agentic_task import installer
from agentic_task.cli import app
from agentic_task.installer import InstallerError, apply_plan, plan_init, plan_uninit
from agentic_task.schema import TASK_SCHEMA, validate_task
from tests import test_published_lock_upgrade as published_lock

runner = CliRunner()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    subprocess.run(["git", "init", "-q", "-b", "main", str(tmp_path)], check=True)
    _configure(tmp_path)
    (tmp_path / "README.md").write_text("# demo\n")
    _commit_all(tmp_path, "init")
    return tmp_path


def test_init_defaults_to_dry_run_without_writes(repo: Path) -> None:
    before = _snapshot(repo)

    result = runner.invoke(app, ["init", str(repo)])

    assert result.exit_code == 0, result.output
    assert "DRY-RUN" in result.output
    assert "AGENTS.md" in result.output
    assert _snapshot(repo) == before
    assert _status(repo) == ""
    payload = plan_init(repo).result(applied=False)
    actions = payload["actions"]
    assert any(action["action"] == "create directory" for action in actions)
    receipt = next(action for action in actions if action["action"] == "create trusted receipt")
    assert receipt["scope"] == "trusted"
    assert receipt["path"].startswith(str(repo / ".git"))
    assert "manifest_sha256" in receipt["diff"]


def test_init_apply_is_idempotent_and_uninit_round_trips(repo: Path) -> None:
    before = _snapshot(repo)

    first = runner.invoke(app, ["init", str(repo), "--apply"])
    assert first.exit_code == 0, first.output
    manifest = json.loads((repo / ".agents/install-manifest.json").read_text())
    assert manifest["profile"] == "coordination"
    assert "agentic-task:coordination:start" in (repo / "AGENTS.md").read_text()
    assert "@AGENTS.md" in (repo / "CLAUDE.md").read_text().splitlines()

    installed = _snapshot(repo)
    second = runner.invoke(app, ["init", str(repo), "--apply"])
    assert second.exit_code == 0, second.output
    assert "unchanged" in second.output
    assert _snapshot(repo) == installed

    preview = runner.invoke(app, ["uninit", str(repo)])
    assert preview.exit_code == 0, preview.output
    assert "DRY-RUN" in preview.output
    assert _snapshot(repo) == installed

    removed = runner.invoke(app, ["uninit", str(repo), "--apply"])
    assert removed.exit_code == 0, removed.output
    assert _snapshot(repo) == before
    assert not (repo / ".git/agentic-task").exists()


def test_uninit_keeps_shared_trusted_namespace_when_another_receipt_exists(
    repo: Path,
) -> None:
    applied = runner.invoke(app, ["init", str(repo), "--apply"])
    assert applied.exit_code == 0, applied.output
    other_receipt = repo / ".git/agentic-task/receipts/other-worktree.json"
    other_receipt.write_text("{}\n")

    removed = runner.invoke(app, ["uninit", str(repo), "--apply"])

    assert removed.exit_code == 0, removed.output
    assert other_receipt.read_text() == "{}\n"
    assert other_receipt.parent.is_dir()


def test_uninit_keeps_committed_task_and_its_nonempty_directories(repo: Path) -> None:
    applied = runner.invoke(app, ["init", str(repo), "--apply"])
    assert applied.exit_code == 0, applied.output
    task = repo / ".agents/tasks/0001.json"
    task.write_text('{"id": "0001"}\n')
    _commit_all(repo, "install coordination and add task")

    removed = runner.invoke(app, ["uninit", str(repo), "--apply"])

    assert removed.exit_code == 0, removed.output
    assert task.read_text() == '{"id": "0001"}\n'
    assert task.parent.is_dir()
    assert (repo / ".agents").is_dir()
    assert not (repo / ".agents/README.md").exists()
    assert not (repo / ".agents/install-manifest.json").exists()


def test_existing_instruction_files_are_preserved_by_managed_blocks(repo: Path) -> None:
    agents = "# Local agents\n\nKeep this rule.\n"
    claude = "# Local Claude\n\nKeep this mechanic.\n"
    (repo / "AGENTS.md").write_text(agents)
    (repo / "CLAUDE.md").write_text(claude)
    _commit_all(repo, "instructions")

    result = runner.invoke(app, ["init", str(repo), "--apply"])

    assert result.exit_code == 0, result.output
    assert (repo / "AGENTS.md").read_text().startswith(agents)
    assert (repo / "CLAUDE.md").read_text().startswith(claude)
    manifest = json.loads((repo / ".agents/install-manifest.json").read_text())
    artifacts = {item["path"]: item for item in manifest["artifacts"]}
    assert artifacts["AGENTS.md"]["kind"] == "block"
    assert artifacts["AGENTS.md"]["owned"] is False

    removed = runner.invoke(app, ["uninit", str(repo), "--apply"])
    assert removed.exit_code == 0, removed.output
    assert (repo / "AGENTS.md").read_text() == agents
    assert (repo / "CLAUDE.md").read_text() == claude


@pytest.mark.parametrize("relative", [Path("AGENTS.md"), Path("CLAUDE.md")])
def test_init_rejects_oversized_sparse_instruction_without_mutation(
    repo: Path, relative: Path
) -> None:
    target = repo / relative
    with target.open("wb") as handle:
        handle.truncate(installer.MAX_MANAGED_ARTIFACT_BYTES + 1)
    _commit_all(repo, f"seed oversized {relative.name}")

    with pytest.raises(InstallerError, match="managed artifact exceeds"):
        plan_init(repo)

    assert target.stat().st_size == installer.MAX_MANAGED_ARTIFACT_BYTES + 1
    assert not (repo / ".agents").exists()
    other = repo / ("CLAUDE.md" if relative.name == "AGENTS.md" else "AGENTS.md")
    assert not other.exists()


@pytest.mark.parametrize("legacy_version", [None, "3"])
def test_init_and_upgrade_kill_unbounded_git_status_before_mutation(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    legacy_version: str | None,
) -> None:
    if legacy_version is not None:
        _install_version_fixture(repo, legacy_version)
    before = _snapshot(repo)
    real_git = Path(shutil.which("git") or "/usr/bin/git").resolve()
    fake_git = repo.parent / f"bounded-git-{repo.name}"
    fake_git.write_text(
        "#!/bin/sh\n"
        'case " $* " in\n'
        "  *\" status \"*) while :; do printf '?? output-flood-xxxxxxxxxxxxxxxx\\000'; done ;;\n"
        f'  *) exec {real_git} "$@" ;;\n'
        "esac\n",
        encoding="utf-8",
    )
    fake_git.chmod(0o755)
    monkeypatch.setenv("AGENTIC_GIT_EXECUTABLE", str(fake_git))
    monkeypatch.setattr(installer, "MAX_INSTALLER_GIT_OUTPUT_BYTES", 4096)

    with pytest.raises(InstallerError, match="bounded installer Git query failed"):
        plan_init(repo)

    assert _snapshot(repo) == before


def test_installed_artifact_sparse_growth_is_rejected_without_mutation(repo: Path) -> None:
    installed = runner.invoke(app, ["init", str(repo), "--apply"])
    assert installed.exit_code == 0, installed.output
    _commit_all(repo, "install coordination")
    managed = repo / ".agents/README.md"
    with managed.open("wb") as handle:
        handle.truncate(installer.MAX_MANAGED_ARTIFACT_BYTES + 1)
    _commit_all(repo, "seed oversized managed artifact")
    manifest_before = (repo / installer.MANIFEST_PATH).read_bytes()

    with pytest.raises(InstallerError, match="managed artifact exceeds"):
        plan_init(repo)

    assert managed.stat().st_size == installer.MAX_MANAGED_ARTIFACT_BYTES + 1
    assert (repo / installer.MANIFEST_PATH).read_bytes() == manifest_before
    assert _status(repo) == ""


def test_apply_rejects_oversized_total_plan_before_any_write(repo: Path) -> None:
    payload = b"x" * installer.MAX_MANAGED_ARTIFACT_BYTES
    changes = tuple(
        installer.Change(Path(f"generated-{index}.txt"), None, payload, "create")
        for index in range(installer.MAX_MANAGED_PLAN_BYTES // len(payload) + 1)
    )
    plan = installer.InstallPlan(
        "init",
        repo,
        repo / ".git",
        "coordination",
        "planned",
        changes,
        (),
    )

    with pytest.raises(InstallerError, match="managed plan exceeds"):
        apply_plan(plan)

    assert not any(repo.glob("generated-*.txt"))
    assert _status(repo) == ""


def test_planning_read_refuses_parent_swap_without_reading_external_file(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    installed = runner.invoke(app, ["init", str(repo), "--apply"])
    assert installed.exit_code == 0, installed.output
    managed_parent = repo / ".agents"
    held_parent = repo / ".agents-held"
    managed_before = (managed_parent / "README.md").read_bytes()
    external_parent = repo.parent / f"{repo.name}-external-agents"
    external_parent.mkdir()
    external_sentinel = b"external sentinel must never become installer input\n"
    (external_parent / "README.md").write_bytes(external_sentinel)
    real_stat = os.stat
    swapped = False

    def racing_stat(path: object, *args: object, **kwargs: object) -> os.stat_result:
        nonlocal swapped
        result = real_stat(path, *args, **kwargs)
        if path == ".agents" and kwargs.get("dir_fd") is not None and not swapped:
            swapped = True
            managed_parent.rename(held_parent)
            managed_parent.symlink_to(external_parent, target_is_directory=True)
        return result

    monkeypatch.setattr(installer.os, "stat", racing_stat)
    try:
        with pytest.raises(InstallerError, match="could not read managed artifact"):
            installer._read_file(repo, Path(".agents/README.md"))
    finally:
        monkeypatch.setattr(installer.os, "stat", real_stat)
        if managed_parent.is_symlink():
            managed_parent.unlink()
        if held_parent.exists():
            held_parent.rename(managed_parent)

    assert swapped is True
    assert (managed_parent / "README.md").read_bytes() == managed_before
    assert (external_parent / "README.md").read_bytes() == external_sentinel


def test_v1_install_upgrades_atomically_and_uninit_restores_originals(
    repo: Path,
) -> None:
    original_agents = "# Local agents\n\nKeep this rule.\n"
    (repo / "AGENTS.md").write_text(original_agents)
    agents_dir = repo / ".agents"
    agents_dir.mkdir()
    v1_readme = (
        files("agentic_task.resources").joinpath("agents-readme-installer-v1.md").read_bytes()
    )
    v1_schema = files("agentic_task.resources").joinpath("schema-installer-v1.json").read_bytes()
    (agents_dir / "README.md").write_bytes(v1_readme)
    (agents_dir / "schema.json").write_bytes(v1_schema)
    _commit_all(repo, "seed pre-v1 coordination files")
    before = _snapshot(repo)
    _install_v1_fixture(repo)

    preview = plan_init(repo)
    assert preview.status == "planned"
    assert any(change.action == "upgrade" for change in preview.changes)
    assert any(change.action == "upgrade trusted receipt" for change in preview.changes)

    apply_plan(preview)
    manifest = json.loads((agents_dir / "install-manifest.json").read_text())
    assert manifest["installer_version"] == "4"
    assert (agents_dir / "handoff-schema.json").is_file()
    assert (agents_dir / "handoffs/.gitkeep").is_file()
    assert (agents_dir / "README.md").read_bytes() == files("agentic_task.resources").joinpath(
        "agents-readme.md"
    ).read_bytes()
    assert (agents_dir / "schema.json").read_bytes() == files("agentic_task.resources").joinpath(
        "schema.json"
    ).read_bytes()

    second = plan_init(repo)
    assert second.status == "unchanged"
    assert second.changes == ()

    apply_plan(installer.plan_uninit(repo))
    assert _snapshot(repo) == before
    assert (repo / "AGENTS.md").read_text() == original_agents
    assert (agents_dir / "README.md").read_bytes() == v1_readme
    assert (agents_dir / "schema.json").read_bytes() == v1_schema


def test_v2_install_upgrades_to_handoff_profile_and_keeps_rollback(repo: Path) -> None:
    before = _snapshot(repo)
    _install_version_fixture(repo, "2")

    apply_plan(plan_init(repo))

    manifest = json.loads((repo / ".agents/install-manifest.json").read_text())
    assert manifest["installer_version"] == "4"
    assert (repo / ".agents/handoff-schema.json").is_file()
    assert (repo / ".agents/handoffs/.gitkeep").is_file()

    apply_plan(installer.plan_uninit(repo))
    assert _snapshot(repo) == before


def test_v3_install_upgrades_to_hardened_v4_and_keeps_rollback(repo: Path) -> None:
    before = _snapshot(repo)
    _install_version_fixture(repo, "3")

    preview = plan_init(repo)
    assert preview.status == "planned"
    apply_plan(preview)

    manifest = json.loads((repo / ".agents/install-manifest.json").read_text())
    assert manifest["installer_version"] == "4"
    assert (repo / ".agents/toolchain-lock.json").is_file()
    assert not (repo / ".agents/verified-toolchain.py").exists()
    assert "@AGENTS.md" in (repo / "CLAUDE.md").read_text()

    apply_plan(installer.plan_uninit(repo))
    assert _snapshot(repo) == before


def test_v4_install_refreshes_changed_packaged_resources(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = _snapshot(repo)
    original_resource_bytes = installer._resource_bytes
    current_lock = original_resource_bytes("toolchain-lock.json")
    stale_lock = json.loads(current_lock)
    stale_lock["package_tree_sha256"] = "a" * 64
    stale_lock_bytes = (json.dumps(stale_lock, indent=2) + "\n").encode()

    def stale_resource_bytes(name: str) -> bytes:
        if name == "toolchain-lock.json":
            return stale_lock_bytes
        return original_resource_bytes(name)

    monkeypatch.setattr(installer, "_resource_bytes", stale_resource_bytes)
    apply_plan(plan_init(repo))
    receipt = installer._git_common_dir(repo) / installer._receipt_path(repo)
    stale_receipt = receipt.read_bytes()

    monkeypatch.setattr(installer, "_resource_bytes", original_resource_bytes)
    preview = plan_init(repo)

    assert preview.status == "planned"
    assert any(
        change.path == Path(".agents/toolchain-lock.json") and change.action == "refresh"
        for change in preview.changes
    )
    assert any(change.action == "refresh manifest" for change in preview.changes)
    assert any(change.action == "refresh trusted receipt" for change in preview.changes)

    apply_plan(preview)
    assert (repo / ".agents/toolchain-lock.json").read_bytes() == current_lock
    assert receipt.read_bytes() != stale_receipt
    assert plan_init(repo).status == "unchanged"

    apply_plan(installer.plan_uninit(repo))
    assert _snapshot(repo) == before


@pytest.mark.parametrize(
    ("relative", "current_resource", "snapshot_resource"),
    [
        (
            Path(".agents/README.md"),
            "agents-readme.md",
            "agents-readme-installer-v4.md",
        ),
        (
            Path(".agents/toolchain-lock.json"),
            "toolchain-lock.json",
            "toolchain-lock-installer-v4.json",
        ),
        (
            Path(".agents/prompts/pragmatic-reviewer.md"),
            "pragmatic-reviewer.md",
            "pragmatic-reviewer-installer-v4.md",
        ),
        (
            Path(".agents/prompts/security-reviewer.md"),
            "security-reviewer.md",
            "security-reviewer-installer-v4.md",
        ),
        (
            Path(".agents/prompts/docs-reviewer.md"),
            "docs-reviewer.md",
            "docs-reviewer-installer-v4.md",
        ),
        (
            Path(".agents/review-resource-check.py"),
            "review-resource-check.py",
            "review-resource-check-installer-v4.py",
        ),
        (
            Path(".agents/review-resources.json"),
            "review-resources.json",
            "review-resources-installer-v4.json",
        ),
        (
            Path(".github/workflows/agent-review.yml"),
            "agent-review.yml",
            "agent-review-installer-v4.yml",
        ),
    ],
)
def test_v4_refresh_preserves_adopted_resource_rollback_boundary(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    relative: Path,
    current_resource: str,
    snapshot_resource: str,
) -> None:
    """An adopted v4 file must refresh without becoming installer-owned."""

    profile = "review" if relative.as_posix() in installer._REVIEW_PATHS else "coordination"
    original_resource_bytes = installer._resource_bytes
    snapshot_bytes = original_resource_bytes(snapshot_resource)
    relative_path = repo / relative
    relative_path.parent.mkdir(parents=True, exist_ok=True)
    relative_path.write_bytes(snapshot_bytes)
    _commit_all(repo, f"seed adopted {relative.name}")
    before = _snapshot(repo)

    def stale_resource_bytes(name: str) -> bytes:
        if name == current_resource:
            return snapshot_bytes
        return original_resource_bytes(name)

    monkeypatch.setattr(installer, "_resource_bytes", stale_resource_bytes)
    apply_plan(plan_init(repo, profile=profile))
    installed = json.loads((repo / ".agents/install-manifest.json").read_text())
    installed_artifact = next(
        artifact for artifact in installed["artifacts"] if artifact["path"] == relative.as_posix()
    )
    assert installed_artifact["owned"] is False
    assert installed_artifact["kind"] == "file"

    monkeypatch.setattr(installer, "_resource_bytes", original_resource_bytes)
    preview = plan_init(repo, profile=profile)
    assert preview.status == "planned"
    apply_plan(preview)

    refreshed = json.loads((repo / ".agents/install-manifest.json").read_text())
    refreshed_artifact = next(
        artifact for artifact in refreshed["artifacts"] if artifact["path"] == relative.as_posix()
    )
    assert relative_path.read_bytes() == original_resource_bytes(current_resource)
    assert refreshed_artifact["owned"] is False
    assert refreshed_artifact["kind"] == "replace"
    assert refreshed_artifact["before_resource"] == snapshot_resource
    assert plan_init(repo, profile=profile).status == "unchanged"

    apply_plan(installer.plan_uninit(repo))
    assert _snapshot(repo) == before


@pytest.mark.parametrize("version", ["1", "2", "3"])
@pytest.mark.parametrize("status", ["blocked", "abandoned"])
def test_legacy_terminal_tasks_survive_v4_upgrade(repo: Path, version: str, status: str) -> None:
    _install_version_fixture(repo, version)
    task = {
        "id": "0001",
        "subject": "legacy paused work",
        "status": status,
        "created_at": "2026-04-27T13:00:00Z",
        "updated_at": "2026-04-27T13:01:00Z",
    }
    if status == "abandoned":
        task.update(
            {
                "claimed_by": "te-claude",
                "runtime": "claude",
                "claimed_at": "2026-04-27T13:00:30Z",
            }
        )
    task_path = repo / ".agents/tasks/0001.json"
    task_path.parent.mkdir(parents=True, exist_ok=True)
    task_bytes = (json.dumps(task, indent=2) + "\n").encode()
    task_path.write_bytes(task_bytes)
    _commit_all(repo, f"seed v{version} {status} task")

    apply_plan(plan_init(repo))

    assert task_path.read_bytes() == task_bytes
    validate_task(json.loads(task_path.read_text()))
    assert json.loads((repo / ".agents/schema.json").read_text()) == TASK_SCHEMA


def test_v1_upgrade_stale_unchanged_artifact_causes_zero_installer_writes(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_v1_fixture(repo)
    plan = plan_init(repo)
    unchanged = repo / ".agents/tasks/.gitkeep"
    unchanged.write_text("concurrent change\n")
    before_apply = _snapshot(repo)
    writes = 0
    original = installer._replace_at

    def count_writes(
        root: installer._BoundRoot,
        relative: Path,
        content: bytes | None,
        metadata: installer.FileMetadata | None,
        *,
        expected: installer._FilesystemMarker | None,
        create_only: bool = False,
    ) -> installer._FilesystemMarker | None:
        nonlocal writes
        writes += 1
        return original(
            root,
            relative,
            content,
            metadata,
            expected=expected,
            create_only=create_only,
        )

    monkeypatch.setattr(installer, "_replace_at", count_writes)

    with pytest.raises(InstallerError, match="unchanged managed artifact changed"):
        apply_plan(plan)

    assert writes == 0
    assert _snapshot(repo) == before_apply


def test_access_time_change_after_plan_is_not_content_drift(repo: Path) -> None:
    agents = repo / "AGENTS.md"
    agents.write_text("# Local rules\n")
    _commit_all(repo, "local rules")
    plan = plan_init(repo)
    metadata = agents.stat()
    changed_atime = metadata.st_atime_ns + 1_000_000_000

    os.utime(agents, ns=(changed_atime, metadata.st_mtime_ns))

    apply_plan(plan)
    assert "agentic-task:coordination:start" in agents.read_text()


def test_v1_legacy_replacement_upgrade_uninit_restores_exact_legacy(
    repo: Path,
) -> None:
    legacy = files("agentic_task.resources").joinpath("agents-readme-legacy-v3.md").read_bytes()
    readme = repo / ".agents/README.md"
    readme.parent.mkdir()
    readme.write_bytes(legacy)
    _commit_all(repo, "seed legacy coordination readme")
    before = _snapshot(repo)
    _install_v1_fixture(repo)
    v1_manifest = json.loads((repo / installer.MANIFEST_PATH).read_text())
    v1_readme = next(
        item for item in v1_manifest["artifacts"] if item["path"] == ".agents/README.md"
    )
    assert v1_readme["kind"] == "replace"

    apply_plan(plan_init(repo))
    apply_plan(installer.plan_uninit(repo))

    assert _snapshot(repo) == before
    assert readme.read_bytes() == legacy


def test_v1_upgrade_receipt_failure_rolls_back_repo_and_trusted_receipt(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_v1_fixture(repo)
    before_repo = _snapshot(repo)
    trusted_root = installer._git_common_dir(repo)
    receipt_relative = installer._receipt_path(repo)
    before_receipt = installer._read_file(trusted_root, receipt_relative)
    plan = plan_init(repo)
    original = installer._replace_at

    def fail_on_receipt(
        root: installer._BoundRoot,
        relative: Path,
        content: bytes | None,
        metadata: installer.FileMetadata | None,
        *,
        expected: installer._FilesystemMarker | None,
        create_only: bool = False,
    ) -> installer._FilesystemMarker | None:
        if root.path / relative == trusted_root / receipt_relative and content != before_receipt[0]:
            raise OSError("injected trusted-receipt failure")
        return original(
            root,
            relative,
            content,
            metadata,
            expected=expected,
            create_only=create_only,
        )

    monkeypatch.setattr(installer, "_replace_at", fail_on_receipt)

    with pytest.raises(InstallerError, match="rolled back"):
        apply_plan(plan)

    assert _snapshot(repo) == before_repo
    assert installer._read_file(trusted_root, receipt_relative) == before_receipt


@pytest.mark.parametrize(
    "resource_name",
    [
        "agents-readme-legacy-v1.md",
        "agents-readme-legacy-v2.md",
        "agents-readme-legacy-v3.md",
    ],
)
def test_known_legacy_readme_migrates_and_uninit_restores_it(
    repo: Path, resource_name: str
) -> None:
    legacy = files("agentic_task.resources").joinpath(resource_name).read_bytes()
    readme = repo / ".agents/README.md"
    readme.parent.mkdir()
    readme.write_bytes(legacy)
    _commit_all(repo, "legacy coordination readme")

    preview = plan_init(repo)
    migration = next(action for action in preview.actions if action["path"] == ".agents/README.md")
    assert migration["action"] == "migrate"

    applied = runner.invoke(app, ["init", str(repo), "--apply"])
    assert applied.exit_code == 0, applied.output
    canonical = files("agentic_task.resources").joinpath("agents-readme.md").read_bytes()
    assert readme.read_bytes() == canonical

    removed = runner.invoke(app, ["uninit", str(repo), "--apply"])
    assert removed.exit_code == 0, removed.output
    assert readme.read_bytes() == legacy


def test_previous_v4_task_schema_migrates_and_uninit_restores_it(repo: Path) -> None:
    """A repository installed before task 0085 carries the earlier v4 task schema."""
    legacy = files("agentic_task.resources").joinpath("schema-installer-v4.json").read_bytes()
    canonical = files("agentic_task.resources").joinpath("schema.json").read_bytes()
    assert legacy != canonical
    schema = repo / ".agents/schema.json"
    schema.parent.mkdir()
    schema.write_bytes(legacy)
    _commit_all(repo, "earlier v4 task schema")

    preview = plan_init(repo)
    migration = next(action for action in preview.actions if action["path"] == ".agents/schema.json")
    assert migration["action"] == "migrate"

    applied = runner.invoke(app, ["init", str(repo), "--apply"])
    assert applied.exit_code == 0, applied.output
    assert schema.read_bytes() == canonical
    assert json.loads(schema.read_text()) == TASK_SCHEMA

    removed = runner.invoke(app, ["uninit", str(repo), "--apply"])
    assert removed.exit_code == 0, removed.output
    assert schema.read_bytes() == legacy


@pytest.mark.parametrize("dirty_kind", ["untracked", "tracked", "staged", "conflicted"])
def test_init_refuses_dirty_target(repo: Path, dirty_kind: str) -> None:
    _make_dirty(repo, dirty_kind)
    before = _snapshot(repo)

    result = runner.invoke(app, ["init", str(repo)])

    assert result.exit_code == 1
    expected = "unmerged changes" if dirty_kind == "conflicted" else "unmanaged changes"
    assert expected in result.output
    assert _snapshot(repo) == before


def test_existing_conflicting_artifact_aborts_atomically(repo: Path) -> None:
    target = repo / ".agents/README.md"
    target.parent.mkdir(parents=True)
    target.write_text("local coordination rules\n")
    _commit_all(repo, "local agents artifact")
    before = _snapshot(repo)

    result = runner.invoke(app, ["init", str(repo), "--apply"])

    assert result.exit_code == 1
    assert ".agents/README.md" in result.output
    assert _snapshot(repo) == before


def test_apply_failure_restores_all_original_bytes(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan = plan_init(repo)
    before = _snapshot(repo)
    original = installer._replace_at
    calls = 0

    def fail_once(
        root: installer._BoundRoot,
        relative: Path,
        content: bytes | None,
        metadata: installer.FileMetadata | None,
        *,
        expected: installer._FilesystemMarker | None,
        create_only: bool = False,
    ) -> installer._FilesystemMarker | None:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("injected write failure")
        return original(
            root,
            relative,
            content,
            metadata,
            expected=expected,
            create_only=create_only,
        )

    monkeypatch.setattr(installer, "_replace_at", fail_once)

    with pytest.raises(InstallerError, match="rolled back"):
        apply_plan(plan)

    assert _snapshot(repo) == before
    assert not (repo / ".agents/install-manifest.json").exists()


def test_failure_after_atomic_replace_still_rolls_back_changed_target(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan = plan_init(repo)
    before = _snapshot(repo)
    original = installer._fsync_directory_fd
    calls = 0
    failure_call = len(plan.create_directories) + 2

    def fail_after_replace(descriptor: int) -> None:
        nonlocal calls
        calls += 1
        if calls == failure_call:
            raise OSError("injected post-replace failure")
        original(descriptor)

    monkeypatch.setattr(installer, "_fsync_directory_fd", fail_after_replace)

    with pytest.raises(InstallerError, match="could not write managed artifact"):
        apply_plan(plan)

    assert _snapshot(repo) == before


def test_stale_late_target_causes_zero_installer_writes(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan = plan_init(repo)
    stale = repo / ".agents/tasks/.gitkeep"
    stale.parent.mkdir(parents=True)
    stale.write_text("concurrent\n")
    before_apply = _snapshot(repo)
    writes = 0

    def count_write(
        root: installer._BoundRoot,
        relative: Path,
        content: bytes | None,
        metadata: installer.FileMetadata | None,
        *,
        expected: installer._FilesystemMarker | None,
        create_only: bool = False,
    ) -> installer._FilesystemMarker | None:
        del root, relative, content, metadata, expected, create_only
        nonlocal writes
        writes += 1
        return None

    monkeypatch.setattr(installer, "_replace_at", count_write)

    with pytest.raises(InstallerError, match="changed after planning"):
        apply_plan(plan)

    assert writes == 0
    assert _snapshot(repo) == before_apply


def test_apply_rejects_managed_parent_swap_without_writing_outside_repo(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan = plan_init(repo)
    outside = tmp_path / "outside"
    outside.mkdir()
    original = installer._replace_at
    swapped = False
    held = repo / ".agents-held"

    def swap_parent_then_write(
        root: installer._BoundRoot,
        relative: Path,
        content: bytes | None,
        metadata: installer.FileMetadata | None,
        *,
        expected: installer._FilesystemMarker | None,
        create_only: bool = False,
    ) -> installer._FilesystemMarker | None:
        nonlocal swapped
        if not swapped:
            swapped = True
            (repo / ".agents").rename(held)
            (repo / ".agents").symlink_to(outside, target_is_directory=True)
        return original(
            root,
            relative,
            content,
            metadata,
            expected=expected,
            create_only=create_only,
        )

    monkeypatch.setattr(installer, "_replace_at", swap_parent_then_write)

    with pytest.raises(
        InstallerError, match="unmanaged changes.*rollback incomplete or uncertain"
    ) as error:
        apply_plan(plan)

    assert "rolled back" not in str(error.value)
    assert list(outside.iterdir()) == []
    assert (repo / ".agents").is_symlink()
    assert held.is_dir()


def test_apply_rejects_head_change_after_planning_before_any_installer_write(
    repo: Path,
) -> None:
    plan = plan_init(repo)
    (repo / "concurrent.txt").write_text("concurrent\n")
    _commit_all(repo, "concurrent head")
    before = _snapshot(repo)

    with pytest.raises(InstallerError, match="HEAD changed after planning"):
        apply_plan(plan)

    assert _snapshot(repo) == before
    assert not (repo / "AGENTS.md").exists()


def test_apply_rejects_git_config_change_after_planning(
    repo: Path,
) -> None:
    plan = plan_init(repo)
    subprocess.run(
        ["git", "-C", str(repo), "config", "installer.concurrent", "changed"],
        check=True,
    )
    before = _snapshot(repo)

    with pytest.raises(InstallerError, match="repository metadata changed"):
        apply_plan(plan)

    assert _snapshot(repo) == before
    assert not (repo / "AGENTS.md").exists()


@pytest.mark.parametrize("bind_trusted_root", [False, True])
def test_root_binding_rejects_ancestor_swap_between_stat_and_open(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    bind_trusted_root: bool,
) -> None:
    anchor = tmp_path / "anchor"
    nested_repo = anchor / "repo"
    nested_repo.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(nested_repo)], check=True)
    target = installer._git_common_dir(nested_repo) if bind_trusted_root else nested_repo
    outside = tmp_path / "outside-anchor"
    outside.mkdir()
    held = tmp_path / "anchor-held"
    original_open = installer.os.open
    swapped = False

    def racing_open(path: object, flags: int, *args: object, **kwargs: object) -> int:
        nonlocal swapped
        if path == "anchor" and kwargs.get("dir_fd") is not None and not swapped:
            swapped = True
            anchor.rename(held)
            anchor.symlink_to(outside, target_is_directory=True)
        return original_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(installer.os, "open", racing_open)
    with pytest.raises(InstallerError, match="could not bind managed root"):
        installer._bind_mutation_root(target)

    assert list(outside.iterdir()) == []


def test_uninit_refuses_drift_and_preserves_user_change(repo: Path) -> None:
    applied = runner.invoke(app, ["init", str(repo), "--apply"])
    assert applied.exit_code == 0, applied.output
    agents = repo / "AGENTS.md"
    agents.write_text(agents.read_text() + "\nUser change.\n")
    before = _snapshot(repo)

    result = runner.invoke(app, ["uninit", str(repo), "--apply"])

    assert result.exit_code == 1
    assert "drifted: AGENTS.md" in result.output
    assert _snapshot(repo) == before


# Consumer instruction files that exist before install, so both get a managed
# block, and the edits a consumer then makes outside it (#166): AGENTS.md gets
# the cooperation-tier line conventions-multi-agent.md §11 requires.
CONSUMER_FILES = {
    "AGENTS.md": "# Consumer agents\n\n## Repo identity\n\n- **Name:** demo\n",
    "CLAUDE.md": "# Consumer Claude\n\nKeep this mechanic.\n",
}
CONSUMER_EDITS = {
    "AGENTS.md": ("- **Name:** demo\n", "- **Cooperation tier:** 2 — experiment\n"),
    "CLAUDE.md": ("# Consumer Claude\n", "\nOnboarding: read docs/INSTALL.md first.\n"),
}
EDITED_CONSUMER_FILES = {
    name: CONSUMER_FILES[name].replace(anchor, anchor + addition).encode()
    for name, (anchor, addition) in CONSUMER_EDITS.items()
}


@pytest.fixture
def drifted_consumer(tmp_path: Path) -> SimpleNamespace:
    """An install whose instruction files were edited above the block afterwards.

    The edits are committed while the manifest and receipt still record the
    pre-edit hashes: the state example-consumer reached (#166). ``rollout`` owns
    the receipt; ``primary`` is the same commit in a checkout without one.
    """
    primary = (tmp_path / "primary").resolve()
    rollout = (tmp_path / "rollout").resolve()
    subprocess.run(["git", "init", "-q", "-b", "main", str(primary)], check=True)
    _configure(primary)
    _write_consumer_files(primary)
    _commit_all(primary, "consumer instructions")
    _git(primary, "worktree", "add", "-q", "-b", "rollout", str(rollout))
    apply_plan(plan_init(rollout))
    _commit_all(rollout, "install coordination")
    _edit_above_blocks(rollout)
    _commit_all(rollout, "consumer edits outside the managed block")
    _git(primary, "merge", "--ff-only", "rollout")

    manifest = json.loads((rollout / installer.MANIFEST_PATH).read_bytes())
    for artifact in manifest["artifacts"]:
        if artifact["path"] in CONSUMER_FILES:
            content = (rollout / artifact["path"]).read_bytes()
            assert artifact["kind"] == "block"
            assert artifact["after_sha256"] != hashlib.sha256(content).hexdigest()
    common_dir = installer._git_common_dir(rollout)
    return SimpleNamespace(
        primary=primary,
        rollout=rollout,
        receipt=common_dir / installer._receipt_path(rollout),
        primary_receipt=common_dir / installer._receipt_path(primary),
    )


def test_drifted_consumer_recovers_on_first_refresh(drifted_consumer: SimpleNamespace) -> None:
    repo = drifted_consumer.rollout
    installed = _consumer_bytes(repo)

    plan = plan_init(repo)

    assert plan.status == "planned"
    repo_changes = {change.path for change in plan.changes if change.scope == "repo"}
    assert repo_changes == {installer.MANIFEST_PATH}
    apply_plan(plan)
    assert _consumer_bytes(repo) == installed
    manifest = json.loads((repo / installer.MANIFEST_PATH).read_bytes())
    receipt = json.loads(drifted_consumer.receipt.read_bytes())
    recorded = {item["path"]: item for item in manifest["artifacts"]}
    received = {item["path"]: item for item in receipt["artifacts"]}
    for name, edited in EDITED_CONSUMER_FILES.items():
        assert installed[name] == edited + recorded[name]["fragment"].encode()
        assert recorded[name]["after_sha256"] == hashlib.sha256(installed[name]).hexdigest()
        assert recorded[name]["before_sha256"] == hashlib.sha256(edited).hexdigest()
        assert received[name]["after_sha256"] == recorded[name]["after_sha256"]
        assert received[name]["before_sha256"] == recorded[name]["before_sha256"]
    assert plan_init(repo).status == "unchanged"


def test_drifted_consumer_uninit_removes_only_the_managed_block(
    drifted_consumer: SimpleNamespace,
) -> None:
    repo = drifted_consumer.rollout

    apply_plan(plan_uninit(repo))

    assert _consumer_bytes(repo) == EDITED_CONSUMER_FILES
    assert not (repo / installer.MANIFEST_PATH).exists()
    assert not drifted_consumer.receipt.exists()


def test_edit_above_block_keeps_every_installer_command_working(
    drifted_consumer: SimpleNamespace,
) -> None:
    """Receipt materialize, refresh, repeat and uninit from one drifted checkout."""
    repo = drifted_consumer.primary
    installed = _consumer_bytes(repo)

    apply_plan(installer.plan_materialize_receipt(repo, drifted_consumer.receipt))
    assert drifted_consumer.primary_receipt.is_file()
    apply_plan(plan_init(repo))
    assert _consumer_bytes(repo) == installed
    assert plan_init(repo).status == "unchanged"
    apply_plan(plan_uninit(repo))

    assert _consumer_bytes(repo) == EDITED_CONSUMER_FILES
    assert not (repo / installer.MANIFEST_PATH).exists()
    assert not drifted_consumer.primary_receipt.exists()
    assert drifted_consumer.receipt.is_file()


@pytest.mark.parametrize("command", ["refresh", "receipt materialize", "uninit"])
@pytest.mark.parametrize("edit", ["inside block", "after block"])
def test_edit_inside_or_after_block_is_still_refused(
    drifted_consumer: SimpleNamespace,
    edit: str,
    command: str,
) -> None:
    agents = drifted_consumer.rollout / "AGENTS.md"
    content = agents.read_bytes()
    if edit == "inside block":
        end = b"\n" + installer.BLOCK_END.encode()
        assert content.count(end) == 1
        content = content.replace(end, b"\nUnreviewed instruction." + end)
    else:
        content += b"\nAppended after the block.\n"
    agents.write_bytes(content)
    _commit_all(drifted_consumer.rollout, edit)
    _git(drifted_consumer.primary, "merge", "--ff-only", "rollout")
    receipt = drifted_consumer.receipt.read_bytes()
    before = _snapshot(drifted_consumer.rollout)

    with pytest.raises(InstallerError) as refused:
        if command == "refresh":
            plan_init(drifted_consumer.rollout)
        elif command == "uninit":
            plan_uninit(drifted_consumer.rollout)
        else:
            installer.plan_materialize_receipt(drifted_consumer.primary, drifted_consumer.receipt)

    assert str(refused.value) == "managed block is not the expected suffix: AGENTS.md"
    assert _snapshot(drifted_consumer.rollout) == before
    assert drifted_consumer.receipt.read_bytes() == receipt
    assert not drifted_consumer.primary_receipt.exists()


@pytest.mark.parametrize("command", ["refresh", "receipt materialize", "uninit"])
@pytest.mark.parametrize("instruction", ["AGENTS.md", "CLAUDE.md"])
@pytest.mark.parametrize("injection", ["recorded block", "fake pair", "begin only", "end only"])
def test_duplicate_managed_markers_are_refused_without_mutation(
    drifted_consumer: SimpleNamespace,
    command: str,
    instruction: str,
    injection: str,
) -> None:
    repo = drifted_consumer.rollout
    path = repo / instruction
    content = path.read_bytes()
    manifest = json.loads((repo / installer.MANIFEST_PATH).read_bytes())
    artifact = next(item for item in manifest["artifacts"] if item["path"] == instruction)
    fragment = artifact["fragment"].encode()
    assert content.endswith(fragment)
    prefix = content[: -len(fragment)]
    begin, end = installer.BLOCK_START.encode(), installer.BLOCK_END.encode()
    assert content.count(begin) == content.count(end) == 1
    if injection == "recorded block":
        # A second authentic-looking block immediately precedes the real suffix.
        contaminated = prefix + fragment + fragment
    elif injection == "fake pair":
        # A fake pair at the very beginning still leaves the real suffix intact.
        contaminated = begin + b"\nUnreviewed instructions.\n" + end + b"\n" + content
    else:
        # Lone markers inside ordinary prefix text exercise each count separately.
        first_line, newline, remainder = prefix.partition(b"\n")
        marker = begin if injection == "begin only" else end
        contaminated = first_line + newline + marker + b"\n" + remainder + fragment
    assert contaminated.endswith(fragment)
    path.write_bytes(contaminated)
    _commit_all(repo, "insert duplicate managed marker")
    _git(drifted_consumer.primary, "merge", "--ff-only", "rollout")
    before_rollout = _snapshot(repo)
    before_primary = _snapshot(drifted_consumer.primary)
    receipt = drifted_consumer.receipt.read_bytes()

    with pytest.raises(InstallerError) as refused:
        if command == "refresh":
            plan_init(repo)
        elif command == "uninit":
            plan_uninit(repo)
        else:
            installer.plan_materialize_receipt(drifted_consumer.primary, drifted_consumer.receipt)

    assert str(refused.value) == (
        f"managed artifact is not a packaged rendering: {instruction}; "
        "duplicate managed block markers"
    )
    assert _snapshot(repo) == before_rollout
    assert _snapshot(drifted_consumer.primary) == before_primary
    assert drifted_consumer.receipt.read_bytes() == receipt
    assert not drifted_consumer.primary_receipt.exists()


@pytest.mark.parametrize("kind", ["file", "replace"])
def test_whole_file_verification_uses_digest_even_when_bytes_contain_markers(
    repo: Path, kind: str,
) -> None:
    path = repo / "artifact.md"
    pair = f"{installer.BLOCK_START}\nExample\n{installer.BLOCK_END}\n".encode()
    content = pair + pair
    path.write_bytes(content)
    manifest = {"artifacts": [{
        "path": path.name, "kind": kind, "after_sha256": hashlib.sha256(content).hexdigest(),
    }]}

    installer._verify_manifest(repo, manifest)
    path.write_bytes(content + b"changed\n")

    with pytest.raises(InstallerError, match="managed artifact drifted: artifact.md"):
        installer._verify_manifest(repo, manifest)


@pytest.fixture(params=sorted(published_lock.PREVIOUS_RECEIPTS))
def consumer_upgrade(
    request: pytest.FixtureRequest,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> SimpleNamespace:
    """The published-lock upgrade fixture, for a repository with its own instructions."""
    encoded, expected = published_lock.PREVIOUS_RECEIPTS[request.param]
    previous = zlib.decompress(base64.b85decode(encoded))
    assert hashlib.sha256(previous).hexdigest() == expected
    repository = published_lock._repository

    def consumer_repository(path: Path) -> Path:
        repo = repository(path)
        _write_consumer_files(repo)
        _commit_all(repo, "consumer instructions")
        return repo

    monkeypatch.setattr(published_lock, "_repository", consumer_repository)
    return published_lock.upgrade.__wrapped__(tmp_path, monkeypatch, previous)


def test_edit_above_block_survives_published_lock_upgrade(
    consumer_upgrade: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = consumer_upgrade.repo
    _commit_all(repo, "install the previous release")
    _edit_above_blocks(repo)
    _commit_all(repo, "consumer edits outside the managed block")
    installed = _consumer_bytes(repo)

    environment = published_lock._activate(consumer_upgrade, monkeypatch)
    assert environment["AGENTIC_VERIFIED_REPO_LOCK_STATE"] == "migration-existing"
    apply_plan(plan_init(repo))

    assert (repo / ".agents/toolchain-lock.json").read_bytes() == consumer_upgrade.target_bytes
    assert _consumer_bytes(repo) == installed
    published_lock._activate(consumer_upgrade, monkeypatch)
    assert plan_init(repo).status == "unchanged"
    # The activated environment binds the .agents directory for init; uninit
    # empties it, so run it outside that environment like the other uninit tests.
    monkeypatch.undo()
    apply_plan(plan_uninit(repo))
    assert _consumer_bytes(repo) == EDITED_CONSUMER_FILES


def test_manifest_cannot_target_git_metadata(repo: Path) -> None:
    applied = runner.invoke(app, ["init", str(repo), "--apply"])
    assert applied.exit_code == 0, applied.output
    manifest_file = repo / ".agents/install-manifest.json"
    manifest = json.loads(manifest_file.read_text())
    manifest["artifacts"][0]["path"] = ".git/config"
    manifest_file.write_text(json.dumps(manifest, indent=2) + "\n")
    git_config = (repo / ".git/config").read_bytes()

    result = runner.invoke(app, ["uninit", str(repo), "--apply"])

    assert result.exit_code == 1
    assert "outside profile allowlist" in result.output
    assert (repo / ".git/config").read_bytes() == git_config


def test_trusted_receipt_rejects_forged_ownership(repo: Path) -> None:
    applied = runner.invoke(app, ["init", str(repo), "--apply"])
    assert applied.exit_code == 0, applied.output
    manifest_file = repo / ".agents/install-manifest.json"
    manifest = json.loads(manifest_file.read_text())
    artifact = next(item for item in manifest["artifacts"] if item["path"] == ".agents/README.md")
    artifact["owned"] = False
    artifact["before_sha256"] = artifact["after_sha256"]
    manifest_file.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n")
    before = _snapshot(repo)

    result = runner.invoke(app, ["uninit", str(repo), "--apply"])

    assert result.exit_code == 1
    assert "trusted installer receipt does not match" in result.output
    assert _snapshot(repo) == before


def test_manifest_rejects_empty_managed_fragment(repo: Path) -> None:
    (repo / "AGENTS.md").write_text("# Local rules\n")
    _commit_all(repo, "local rules")
    applied = runner.invoke(app, ["init", str(repo), "--apply"])
    assert applied.exit_code == 0, applied.output
    manifest_file = repo / ".agents/install-manifest.json"
    manifest = json.loads(manifest_file.read_text())
    artifact = next(item for item in manifest["artifacts"] if item["path"] == "AGENTS.md")
    artifact["fragment"] = ""
    manifest_file.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n")
    before = _snapshot(repo)

    result = runner.invoke(app, ["uninit", str(repo), "--apply"])

    assert result.exit_code == 1
    assert "invalid managed instruction block" in result.output
    assert _snapshot(repo) == before


def test_leaf_symlink_is_rejected_without_touching_external_file(repo: Path) -> None:
    external = repo.parent / f"{repo.name}-external-leaf"
    external.write_text("outside\n")
    (repo / "AGENTS.md").symlink_to(external)
    _commit_all(repo, "symlinked instructions")

    result = runner.invoke(app, ["init", str(repo), "--apply"])

    assert result.exit_code == 1
    assert "must not be a symlink" in result.output
    assert external.read_text() == "outside\n"


def test_symlinked_parent_is_rejected_without_touching_external_tree(repo: Path) -> None:
    external = repo.parent / f"{repo.name}-external-parent"
    external.mkdir()
    sentinel = external / "sentinel.txt"
    sentinel.write_text("outside\n")
    (repo / ".agents").symlink_to(external, target_is_directory=True)
    _commit_all(repo, "symlinked agents directory")

    result = runner.invoke(app, ["init", str(repo), "--apply"])

    assert result.exit_code == 1
    assert "managed parent must be a real directory" in result.output
    assert sentinel.read_text() == "outside\n"
    assert sorted(path.name for path in external.iterdir()) == ["sentinel.txt"]


def test_hard_linked_managed_file_is_rejected(repo: Path) -> None:
    source = repo / "source.txt"
    source.write_text("shared\n")
    os.link(source, repo / "AGENTS.md")
    _commit_all(repo, "hard-linked instructions")

    result = runner.invoke(app, ["init", str(repo), "--apply"])

    assert result.exit_code == 1
    assert "must not be hard-linked" in result.output


def test_recognized_posix_acl_xattr_is_rejected(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agents = repo / "AGENTS.md"
    agents.write_text("# Local rules\n")
    _commit_all(repo, "local rules")
    original = installer._list_extended_attributes

    def attributes(target: Path) -> list[str]:
        if target == agents:
            return ["system.posix_acl_access"]
        return original(target)

    monkeypatch.setattr(installer, "_list_extended_attributes", attributes)

    result = runner.invoke(app, ["init", str(repo), "--apply"])

    assert result.exit_code == 1
    assert "unsupported access controls" in result.output


def test_apply_and_uninit_preserve_existing_file_mode(repo: Path) -> None:
    agents = repo / "AGENTS.md"
    agents.write_text("# Local rules\n")
    os.chmod(agents, 0o640)
    _commit_all(repo, "local rules")

    applied = runner.invoke(app, ["init", str(repo), "--apply"])
    assert applied.exit_code == 0, applied.output
    assert stat.S_IMODE(agents.stat().st_mode) == 0o640
    assert stat.S_IMODE((repo / ".agents/schema.json").stat().st_mode) == 0o644

    removed = runner.invoke(app, ["uninit", str(repo), "--apply"])
    assert removed.exit_code == 0, removed.output
    assert stat.S_IMODE(agents.stat().st_mode) == 0o640


def test_apply_and_uninit_preserve_mtime_and_extended_attributes(repo: Path) -> None:
    agents = repo / "AGENTS.md"
    agents.write_text("# Local rules\n")
    prefix = "com.openai.agentic-test" if sys.platform == "darwin" else "user.agentic_test"
    existing_attributes = installer._read_extended_attributes(agents)
    expected_attributes = existing_attributes + (
        (f"{prefix}-b", b"second"),
        (f"{prefix}-a", b"first"),
    )
    try:
        installer._write_extended_attributes(agents, expected_attributes)
    except InstallerError as exc:
        pytest.skip(f"filesystem does not support writable xattrs: {exc}")
    original_mtime = 1_700_000_000_123_456_789
    os.utime(agents, ns=(original_mtime, original_mtime))
    original_xattrs = installer._read_extended_attributes(agents)
    assert [name for name, _ in original_xattrs] == sorted(name for name, _ in original_xattrs)
    _commit_all(repo, "local metadata")

    applied = runner.invoke(app, ["init", str(repo), "--apply"])
    assert applied.exit_code == 0, applied.output
    assert agents.stat().st_mtime_ns == original_mtime
    assert installer._read_extended_attributes(agents) == original_xattrs

    removed = runner.invoke(app, ["uninit", str(repo), "--apply"])
    assert removed.exit_code == 0, removed.output
    assert agents.stat().st_mtime_ns == original_mtime
    assert installer._read_extended_attributes(agents) == original_xattrs


def test_uninit_rejects_unmerged_managed_path(repo: Path) -> None:
    applied = runner.invoke(app, ["init", str(repo), "--apply"])
    assert applied.exit_code == 0, applied.output
    _commit_all(repo, "install coordination")
    subprocess.run(["git", "-C", str(repo), "checkout", "-q", "-b", "other"], check=True)
    agents = repo / "AGENTS.md"
    agents.write_text(agents.read_text() + "other\n")
    _commit_all(repo, "other instructions")
    subprocess.run(["git", "-C", str(repo), "checkout", "-q", "main"], check=True)
    agents.write_text(agents.read_text() + "main\n")
    _commit_all(repo, "main instructions")
    merge = subprocess.run(
        ["git", "-C", str(repo), "merge", "other"], capture_output=True, check=False
    )
    assert merge.returncode != 0
    before = _snapshot(repo)

    result = runner.invoke(app, ["uninit", str(repo), "--apply"])

    assert result.exit_code == 1
    assert "unmerged changes: AGENTS.md" in result.output
    assert _snapshot(repo) == before


def test_review_profile_adds_only_explicit_review_artifacts(repo: Path) -> None:
    coordination = plan_init(repo)
    coordination_paths = {change.path.as_posix() for change in coordination.changes}
    assert ".github/workflows/agent-review.yml" not in coordination_paths

    review = plan_init(repo, "review")
    review_paths = {change.path.as_posix() for change in review.changes}
    assert {
        ".agents/prompts/pragmatic-reviewer.md",
        ".agents/prompts/security-reviewer.md",
        ".agents/prompts/docs-reviewer.md",
        ".agents/prompts/reviewer-system-contract.md",
        ".agents/review-resource-check.py",
        ".agents/review-resources.json",
        ".github/workflows/agent-review.yml",
    } <= review_paths
    assert ".agents/toolchain-lock.json" in coordination_paths
    assert ".agents/verified-toolchain.py" not in coordination_paths


def test_json_output_is_machine_parseable_and_silent_on_stderr(repo: Path) -> None:
    result = runner.invoke(app, ["init", str(repo), "--json"])

    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["schema_version"] == "1"
    assert payload["command"] == "init"
    assert payload["mode"] == "dry-run"
    assert payload["status"] == "planned"
    assert result.stderr == ""


def test_json_apply_error_and_uninit_outputs_are_stable(repo: Path) -> None:
    applied = runner.invoke(app, ["init", str(repo), "--apply", "--json"])
    assert applied.exit_code == 0, applied.output
    applied_payload = json.loads(applied.stdout)
    assert applied_payload["mode"] == "apply"
    assert applied_payload["status"] == "applied"
    assert applied.stderr == ""

    removed = runner.invoke(app, ["uninit", str(repo), "--apply", "--json"])
    assert removed.exit_code == 0, removed.output
    removed_payload = json.loads(removed.stdout)
    assert removed_payload["command"] == "uninit"
    assert removed_payload["status"] == "applied"
    receipt_action = next(
        action
        for action in removed_payload["actions"]
        if action["action"] == "remove trusted receipt"
    )
    assert "manifest_sha256" in receipt_action["diff"]
    assert removed.stderr == ""

    (repo / "dirty.txt").write_text("dirty\n")
    failed = runner.invoke(app, ["init", str(repo), "--json"])
    assert failed.exit_code == 1
    failed_payload = json.loads(failed.stdout)
    assert failed_payload["status"] == "error"
    assert "unmanaged changes" in failed_payload["error"]
    assert failed.stderr == ""


def test_invalid_profile_is_a_usage_error(repo: Path) -> None:
    result = runner.invoke(app, ["init", str(repo), "--profile", "bogus"])

    assert result.exit_code == 2


def test_human_apply_output_reports_applied(repo: Path) -> None:
    result = runner.invoke(app, ["init", str(repo), "--apply"])

    assert result.exit_code == 0, result.output
    assert "APPLY applied" in result.output


def test_review_resources_are_available_via_package_api() -> None:
    root = files("agentic_task.resources")
    for name in (
        "agents-block.md",
        "agents-block-installer-v1.md",
        "agents-block-installer-v2.md",
        "agents-block-installer-v3.md",
        "claude-block.md",
        "claude-block-installer-v1.md",
        "claude-block-installer-v2.md",
        "claude-block-installer-v3.md",
        "agents-readme.md",
        "agents-readme-installer-v1.md",
        "agents-readme-installer-v2.md",
        "agents-readme-installer-v3.md",
        "agents-readme-installer-v4.md",
        "agents-readme-legacy-v1.md",
        "agents-readme-legacy-v2.md",
        "agents-readme-legacy-v3.md",
        "schema.json",
        "schema-installer-v1.json",
        "schema-installer-v3.json",
        "schema-installer-v4.json",
        "tasks.gitkeep",
        "handoff-schema.json",
        "handoff-schema-installer-v3.json",
        "handoffs.gitkeep",
        "pragmatic-reviewer.md",
        "pragmatic-reviewer-installer-v3.md",
        "security-reviewer.md",
        "security-reviewer-installer-v3.md",
        "docs-reviewer.md",
        "docs-reviewer-installer-v3.md",
        "reviewer-system-contract.md",
        "review-resource-check.py",
        "review-resources.json",
        "toolchain-lock.json",
        "toolchain-lock-installer-v4.json",
        "agent-review.yml",
        "agent-review-installer-v3.yml",
    ):
        assert root.joinpath(name).is_file()
    assert json.loads(root.joinpath("schema.json").read_text()) == TASK_SCHEMA


def test_installer_v1_snapshots_match_published_rollout_bytes() -> None:
    root = files("agentic_task.resources")
    published = {
        "agents-block-installer-v1.md": (
            "39c3f991db927ee97924d391fed3be6596032d021c0cb889c18a18c3901d1a26"
        ),
        "claude-block-installer-v1.md": (
            "a09852ae44186ea824554a23f3707d9cbb53570ab7c6136e46e81e32d2632cc3"
        ),
        "agents-readme-installer-v1.md": (
            "a746f158a6d68672b83fb77701307b16b5746247a7b7678dd796bf9035ccacb3"
        ),
        "schema-installer-v1.json": (
            "3e0c5f42d05e87decc36fa234336f3c8d161489f09c818cb9bcd865d14f17894"
        ),
    }
    for name, expected in published.items():
        assert hashlib.sha256(root.joinpath(name).read_bytes()).hexdigest() == expected


def test_installer_v3_snapshots_match_published_rollout_bytes() -> None:
    root = files("agentic_task.resources")
    published = {
        "agents-block-installer-v3.md": "6eb06e0e96bd70d759a7985b8560351f0fe3dd4cde0edb3a80befab0b6bb8822",
        "claude-block-installer-v3.md": "d519db6287f42f19b504c1bbfdbc29dbb4c892d4306f2bbf813996470b9fa814",
        "agents-readme-installer-v3.md": "59ef92bba167614695916aa46c252194d39e6c869f250907ee01673bbc852068",
        "schema-installer-v3.json": "3979a5a7446596622ec7a8f2824b433aaee568ea8e08245c91e3a192fe06481f",
        "handoff-schema-installer-v3.json": "4b04d30517d769c67039b2ae006dc9ec16c2dc186334f6525a8ce946f115eb43",
        "agent-review-installer-v3.yml": "a3130e81fa381fb4348515e73da480349de3edd2d52b126cd8e0ebc53a6b1ee6",
        "pragmatic-reviewer-installer-v3.md": "6eb2c392a1a61d3bc02b8e9090fcf4ebed3a529231832fe76113ab55d925f968",
        "security-reviewer-installer-v3.md": "b6f14345ebf2a5c3640310b043e01be99fb95104583b6d3d0a328d1aea8fba20",
        "docs-reviewer-installer-v3.md": "030d3ad225510eeff93442f7b9f5cc2c7ee030a6ab2ebfaf503bf4e3b5d1094e",
    }
    for name, expected in published.items():
        assert hashlib.sha256(root.joinpath(name).read_bytes()).hexdigest() == expected


def test_installer_v4_snapshots_match_integrated_rollout_bytes() -> None:
    root = files("agentic_task.resources")
    published = {
        "agents-readme-installer-v4.md": (
            "a42e68e9329efb1edaae33db6ac4e86080fbc167206e316ee2f343139302a671"
        ),
        "toolchain-lock-installer-v4.json": (
            "f254e347071d396229c5e7c18849fc47c86b58da8e673d0bd7c7ec03bcfc44c3"
        ),
        "pragmatic-reviewer-installer-v4.md": "e72aac13fc7669c4f07a9b211ee42686e70af22244460b616bbc4dc7aa89101d",
        "security-reviewer-installer-v4.md": "8c942781f06dac69f1b27fdaa5a2c1f7b72aaf097144f18b722e5cb0645b20c0",
        "docs-reviewer-installer-v4.md": "a0bfbf91727d39d31ec1af42c4804390986fd0d02d43bb4ac178abee73e6ade9",
        "review-resource-check-installer-v4.py": "129b8d95ae3493b9b44a317394156cfb40ebf9aef13f49bd5cb69ecea9619ac5",
        "review-resources-installer-v4.json": "cc4fc27252530407127d32fa71f8521cfaf6ffb6c6ef0bcaec0aa55dc2ce0482",
        "agent-review-installer-v4.yml": "20c96927fc3f26f93b65b668ab2bcf1a260f897c6527dc4d56b3b6addbb3eff1",
        # First installer-v4 release (86ced2818), before the README and handoff schema changed.
        "agents-readme-installer-v4-initial.md": (
            "97e1f5782e0178d2fafd30d4d366d7968632eaa3b010d62784ac6e6e1ad15509"
        ),
        "handoff-schema-installer-v4.json": (
            "cc0bb7bafda1da5388a61563ef45b89a93f97fa1e149eecadb86d7eeece0e46c"
        ),
        # Task schema as installed by v4 before abandon/claim_history (task 0085).
        "schema-installer-v4.json": (
            "25e3e2211422a560381bf23b4364c8bdeccee46ec37e96bcf80bcd952dc809c4"
        ),
    }
    for name, expected in published.items():
        assert hashlib.sha256(root.joinpath(name).read_bytes()).hexdigest() == expected


def test_published_v2_review_install_uses_historical_bytes() -> None:
    """Do not synthesize a v2 receipt from whichever v4 resources exist today."""

    expected = {
        "AGENTS.md": "ef274e0ac0349ea70197916b06288e4685ee2965f3bc29b1e48f6337c9d1f7ef",
        "CLAUDE.md": "9c1ee5230c4aa5e9443182cf1e7e8276aaa6a6a2081379a0c48c571804c058d1",
        ".agents/README.md": ("6838c4f7586b753a9161fa880d8c87167502bdbcfa12d5db626a155c721a1d85"),
        ".agents/schema.json": ("3979a5a7446596622ec7a8f2824b433aaee568ea8e08245c91e3a192fe06481f"),
        ".agents/tasks/.gitkeep": (
            "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
        ),
        ".agents/prompts/pragmatic-reviewer.md": (
            "6eb2c392a1a61d3bc02b8e9090fcf4ebed3a529231832fe76113ab55d925f968"
        ),
        ".agents/prompts/security-reviewer.md": (
            "b6f14345ebf2a5c3640310b043e01be99fb95104583b6d3d0a328d1aea8fba20"
        ),
        ".agents/prompts/docs-reviewer.md": (
            "030d3ad225510eeff93442f7b9f5cc2c7ee030a6ab2ebfaf503bf4e3b5d1094e"
        ),
        ".github/workflows/agent-review.yml": (
            "a3130e81fa381fb4348515e73da480349de3edd2d52b126cd8e0ebc53a6b1ee6"
        ),
    }
    actual = {
        path.as_posix(): hashlib.sha256(content.encode("utf-8")).hexdigest()
        for path, content in (
            installer._instruction_blocks("2")
            | {
                path: content.decode("utf-8")
                for path, content in installer._profile_resources("review", "2").items()
            }
        ).items()
    }
    assert actual == expected


def test_published_v1_review_install_uses_historical_review_bytes() -> None:
    expected_review = {
        ".agents/prompts/pragmatic-reviewer.md": (
            "6eb2c392a1a61d3bc02b8e9090fcf4ebed3a529231832fe76113ab55d925f968"
        ),
        ".agents/prompts/security-reviewer.md": (
            "b6f14345ebf2a5c3640310b043e01be99fb95104583b6d3d0a328d1aea8fba20"
        ),
        ".agents/prompts/docs-reviewer.md": (
            "030d3ad225510eeff93442f7b9f5cc2c7ee030a6ab2ebfaf503bf4e3b5d1094e"
        ),
        ".github/workflows/agent-review.yml": (
            "a3130e81fa381fb4348515e73da480349de3edd2d52b126cd8e0ebc53a6b1ee6"
        ),
    }
    resources = installer._profile_resources("review", "1")
    actual = {
        path.as_posix(): hashlib.sha256(resources[path]).hexdigest()
        for path in map(Path, expected_review)
    }
    assert actual == expected_review


def _install_v1_fixture(repo: Path) -> None:
    _install_version_fixture(repo, "1")


def _install_version_fixture(repo: Path, version: str) -> None:
    artifacts: list[dict[str, object]] = []
    changes: list[installer.Change] = []
    for relative, block in installer._instruction_blocks(version).items():
        change, artifact = installer._plan_managed_block(repo, relative, block)
        changes.append(change)
        artifacts.append(artifact)
    for relative, content in installer._profile_resources("coordination", version).items():
        file_changes, artifact = installer._plan_file(repo, relative, content)
        changes.extend(file_changes)
        artifacts.append(artifact)

    prospective = [change.path for change in changes] + [installer.MANIFEST_PATH]
    created = installer._missing_parent_directories(repo, prospective)
    for relative in created:
        (repo / relative).mkdir()
    for change in changes:
        assert change.after is not None
        target = repo / change.path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(change.after)

    manifest = {
        "schema_version": "1",
        "installer_version": version,
        "profile": "coordination",
        "created_directories": [path.as_posix() for path in created],
        "artifacts": artifacts,
    }
    installer._validate_manifest(manifest, Path(f"<v{version} fixture>"))
    manifest_bytes = installer._canonical_json(manifest)
    (repo / installer.MANIFEST_PATH).write_bytes(manifest_bytes)

    trusted_root = installer._git_common_dir(repo)
    receipt_relative = installer._receipt_path(repo)
    trusted_created = installer._missing_parent_directories(
        trusted_root,
        [receipt_relative],
        enforce_repo_metadata=False,
    )
    for relative in trusted_created:
        (trusted_root / relative).mkdir()
    receipt = installer._receipt_document(
        repo,
        manifest,
        manifest_bytes,
        trusted_created,
    )
    receipt_path = trusted_root / receipt_relative
    receipt_path.write_bytes(installer._canonical_json(receipt))
    receipt_path.chmod(0o600)


def _make_dirty(repo: Path, kind: str) -> None:
    if kind == "untracked":
        (repo / "untracked.txt").write_text("work\n")
        return
    if kind in {"tracked", "staged"}:
        readme = repo / "README.md"
        readme.write_text("# changed\n")
        if kind == "staged":
            subprocess.run(["git", "-C", str(repo), "add", "README.md"], check=True)
        return
    subprocess.run(["git", "-C", str(repo), "checkout", "-q", "-b", "other"], check=True)
    (repo / "README.md").write_text("other\n")
    _commit_all(repo, "other")
    subprocess.run(["git", "-C", str(repo), "checkout", "-q", "main"], check=True)
    (repo / "README.md").write_text("main\n")
    _commit_all(repo, "main")
    merge = subprocess.run(
        ["git", "-C", str(repo), "merge", "other"],
        capture_output=True,
        check=False,
    )
    assert merge.returncode != 0


def _configure(repo: Path) -> None:
    for key, value in (
        ("user.name", "test"),
        ("user.email", "test@example.invalid"),
        ("commit.gpgsign", "false"),
    ):
        subprocess.run(["git", "-C", str(repo), "config", key, value], check=True)


def _commit_all(repo: Path, message: str) -> None:
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", message], check=True)


def _git(repo: Path, *arguments: str) -> None:
    subprocess.run(["git", "-C", str(repo), *arguments], check=True)


def _write_consumer_files(repo: Path) -> None:
    for name, text in CONSUMER_FILES.items():
        (repo / name).write_bytes(text.encode())


def _edit_above_blocks(repo: Path) -> None:
    for name, (anchor, addition) in CONSUMER_EDITS.items():
        path = repo / name
        content = path.read_bytes()
        assert content.count(anchor.encode()) == 1
        path.write_bytes(content.replace(anchor.encode(), (anchor + addition).encode()))


def _consumer_bytes(repo: Path) -> dict[str, bytes]:
    return {name: (repo / name).read_bytes() for name in CONSUMER_FILES}


def _status(repo: Path) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), "status", "--porcelain=v1", "--untracked-files=all"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout


def _snapshot(repo: Path) -> dict[str, tuple[object, ...]]:
    snapshot: dict[str, tuple[object, ...]] = {}
    for path in repo.rglob("*"):
        relative = path.relative_to(repo)
        if ".git" in relative.parts:
            continue
        key = relative.as_posix()
        if path.is_symlink():
            snapshot[key] = ("symlink", os.readlink(path))
        elif path.is_dir():
            snapshot[key] = ("directory", stat.S_IMODE(path.stat().st_mode))
        elif path.is_file():
            snapshot[key] = (
                "file",
                path.read_bytes(),
                stat.S_IMODE(path.stat().st_mode),
            )
    return snapshot


# --- Task 0089: macOS descriptor xattrs without /dev/fd ------------------------


def _descriptor_fixture(tmp_path: Path) -> tuple[Path, int]:
    target = tmp_path / "attributes.txt"
    target.write_bytes(b"content\n")
    return target, os.open(target, os.O_RDONLY | getattr(os, "O_CLOEXEC", 0))


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS libSystem xattr calls")
def test_macos_descriptor_xattrs_never_spawn_the_xattr_tool(tmp_path, monkeypatch):
    # The previous code ran /usr/bin/xattr on /dev/fd/N, which intermittently
    # failed with EBADF in the child under load while the parent descriptor
    # was valid. Descriptor xattrs must now go through libSystem directly.
    def spawned(*_args, **_kwargs):
        raise AssertionError("descriptor xattrs spawned the xattr tool")

    monkeypatch.setattr(installer, "_run_xattr_fd", spawned)
    target, descriptor = _descriptor_fixture(tmp_path)
    try:
        attributes = (("user.binary", b"\x00\xffvalue"), ("user.empty", b""), ("user.å", b"x"))
        installer._write_extended_attributes_fd(descriptor, target, attributes)
        assert installer._read_extended_attributes_fd(descriptor, target) == tuple(
            sorted(attributes)
        )
        installer._write_extended_attributes_fd(descriptor, target, (("user.kept", b"1"),))
        assert installer._read_extended_attributes_fd(descriptor, target) == (("user.kept", b"1"),)
    finally:
        os.close(descriptor)


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS libSystem xattr calls")
def test_macos_missing_xattr_raises_enoattr(tmp_path):
    target, descriptor = _descriptor_fixture(tmp_path)
    try:
        with pytest.raises(OSError) as raised:
            installer._native_xattr("getxattr")(descriptor, "user.absent")
        assert raised.value.errno == errno.ENOATTR
    finally:
        os.close(descriptor)


def test_native_xattr_keeps_the_linux_os_functions():
    for name in ("listxattr", "getxattr", "setxattr", "removexattr"):
        native = getattr(os, name, None)
        if native is not None:
            assert installer._native_xattr(name) is native


@pytest.mark.parametrize(
    "stage, stdout_by_call, message",
    [
        ("list", [], "could not inspect extended attributes"),
        ("read", ["user.a\n"], "could not read extended attributes"),
    ],
)
def test_xattr_tool_failure_reports_the_child_error(
    tmp_path, monkeypatch, stage, stdout_by_call, message
):
    # Where only the xattr tool is left, its exit status and stderr must
    # reach the raised error instead of a generic refusal.
    monkeypatch.setattr(installer, "_native_xattr", lambda _name: None)
    replies = [
        subprocess.CompletedProcess([], 0, stdout, "") for stdout in stdout_by_call
    ] + [
        subprocess.CompletedProcess(
            [], 1, "", "xattr: [Errno 9] Bad file descriptor: '/dev/fd/14'\n"
        )
    ]
    monkeypatch.setattr(installer, "_run_xattr_fd", lambda *_args: replies.pop(0))
    target, descriptor = _descriptor_fixture(tmp_path)
    try:
        with pytest.raises(installer.InstallerError) as raised:
            installer._read_extended_attributes_fd(descriptor, target)
    finally:
        os.close(descriptor)
    text = str(raised.value)
    assert text.startswith(f"{message}: {target}")
    assert "xattr exited 1: xattr: [Errno 9] Bad file descriptor: '/dev/fd/14'" in text



def _darwin_xattr_without_libsystem():
    # The sizing and error logic is platform-independent; bypass the dlopen.
    import ctypes

    xattr = object.__new__(installer._DarwinXattr)
    xattr._ctypes = ctypes
    return xattr, ctypes


def test_darwin_sized_read_retries_on_erange_and_returns_exact_bytes():
    xattr, ctypes = _darwin_xattr_without_libsystem()
    calls = []

    def call(buffer, size):
        calls.append(size)
        if buffer is None:
            return 4 if len(calls) == 1 else 6
        if len(calls) == 2:
            ctypes.set_errno(errno.ERANGE)  # grew between size query and read
            return -1
        ctypes.memmove(buffer, b"abcdef", 6)
        return 6

    assert xattr._sized(call) == b"abcdef"
    assert calls == [0, 4, 0, 6]


def test_darwin_sized_read_of_an_empty_value_never_reads_into_a_buffer():
    xattr, _ = _darwin_xattr_without_libsystem()
    calls = []

    def call(buffer, size):
        calls.append(buffer)
        return 0

    assert xattr._sized(call) == b""
    assert calls == [None]


def test_darwin_sized_read_refuses_oversized_data_before_allocating():
    xattr, _ = _darwin_xattr_without_libsystem()
    with pytest.raises(OSError) as raised:
        xattr._sized(lambda buffer, size: installer._DarwinXattr._MAX_BYTES + 1)
    assert raised.value.errno == errno.EFBIG


def test_darwin_sized_read_stops_after_repeated_growth():
    xattr, ctypes = _darwin_xattr_without_libsystem()

    def call(buffer, size):
        if buffer is None:
            return 4
        ctypes.set_errno(errno.ERANGE)
        return -1

    with pytest.raises(OSError) as raised:
        xattr._sized(call)
    assert raised.value.errno == errno.ERANGE


@pytest.mark.parametrize("operation", ["setxattr", "removexattr"])
def test_darwin_set_and_remove_failures_raise_with_errno(operation):
    xattr, ctypes = _darwin_xattr_without_libsystem()

    def failing(*_args):
        ctypes.set_errno(errno.EPERM)
        return -1

    xattr._fsetxattr = failing
    xattr._fremovexattr = failing
    arguments = (3, "user.name", b"v") if operation == "setxattr" else (3, "user.name")
    with pytest.raises(OSError) as raised:
        getattr(xattr, operation)(*arguments)
    assert raised.value.errno == errno.EPERM


def test_native_list_failure_names_its_cause(tmp_path, monkeypatch):
    def failing(_descriptor):
        raise OSError(errno.EBADF, "Bad file descriptor")

    monkeypatch.setattr(
        installer, "_native_xattr", lambda name: failing if name == "listxattr" else None
    )
    target, descriptor = _descriptor_fixture(tmp_path)
    try:
        with pytest.raises(installer.InstallerError, match="Bad file descriptor"):
            installer._read_extended_attributes_fd(descriptor, target)
    finally:
        os.close(descriptor)
