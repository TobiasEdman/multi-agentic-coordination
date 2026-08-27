"""Contract tests for transactional init/uninit."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import subprocess
import sys
from importlib.resources import files
from pathlib import Path

import pytest
from typer.testing import CliRunner

from agentic_task import installer
from agentic_task.cli import app
from agentic_task.installer import InstallerError, apply_plan, plan_init
from agentic_task.schema import TASK_SCHEMA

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
    assert manifest["installer_version"] == "3"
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
    assert manifest["installer_version"] == "3"
    assert (repo / ".agents/handoff-schema.json").is_file()
    assert (repo / ".agents/handoffs/.gitkeep").is_file()

    apply_plan(installer.plan_uninit(repo))
    assert _snapshot(repo) == before


def test_v1_upgrade_stale_unchanged_artifact_causes_zero_installer_writes(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_v1_fixture(repo)
    plan = plan_init(repo)
    unchanged = repo / ".agents/tasks/.gitkeep"
    unchanged.write_text("concurrent change\n")
    before_apply = _snapshot(repo)
    writes = 0
    original = installer._replace

    def count_writes(
        target: Path,
        content: bytes | None,
        metadata: installer.FileMetadata | None,
        *,
        create_only: bool = False,
    ) -> None:
        nonlocal writes
        writes += 1
        original(target, content, metadata, create_only=create_only)

    monkeypatch.setattr(installer, "_replace", count_writes)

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
    original = installer._replace

    def fail_on_receipt(
        target: Path,
        content: bytes | None,
        metadata: installer.FileMetadata | None,
        *,
        create_only: bool = False,
    ) -> None:
        if target == trusted_root / receipt_relative and content != before_receipt[0]:
            raise OSError("injected trusted-receipt failure")
        original(target, content, metadata, create_only=create_only)

    monkeypatch.setattr(installer, "_replace", fail_on_receipt)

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
    original = installer._replace
    calls = 0

    def fail_once(
        target: Path,
        content: bytes | None,
        metadata: installer.FileMetadata | None,
        *,
        create_only: bool = False,
    ) -> None:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("injected write failure")
        original(target, content, metadata, create_only=create_only)

    monkeypatch.setattr(installer, "_replace", fail_once)

    with pytest.raises(InstallerError, match="rolled back"):
        apply_plan(plan)

    assert _snapshot(repo) == before
    assert not (repo / ".agents/install-manifest.json").exists()


def test_failure_after_atomic_replace_still_rolls_back_changed_target(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan = plan_init(repo)
    before = _snapshot(repo)
    original = installer._fsync_directory
    calls = 0

    def fail_after_replace(directory: Path) -> None:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("injected post-replace failure")
        original(directory)

    monkeypatch.setattr(installer, "_fsync_directory", fail_after_replace)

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
        target: Path,
        content: bytes | None,
        metadata: installer.FileMetadata | None,
        *,
        create_only: bool = False,
    ) -> None:
        del target, content, metadata, create_only
        nonlocal writes
        writes += 1

    monkeypatch.setattr(installer, "_replace", count_write)

    with pytest.raises(InstallerError, match="changed after planning"):
        apply_plan(plan)

    assert writes == 0
    assert _snapshot(repo) == before_apply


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
        ".github/workflows/agent-review.yml",
    } <= review_paths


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
        "claude-block.md",
        "claude-block-installer-v1.md",
        "claude-block-installer-v2.md",
        "agents-readme.md",
        "agents-readme-installer-v1.md",
        "agents-readme-installer-v2.md",
        "agents-readme-legacy-v1.md",
        "agents-readme-legacy-v2.md",
        "agents-readme-legacy-v3.md",
        "schema.json",
        "schema-installer-v1.json",
        "tasks.gitkeep",
        "handoff-schema.json",
        "handoffs.gitkeep",
        "pragmatic-reviewer.md",
        "security-reviewer.md",
        "docs-reviewer.md",
        "agent-review.yml",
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
