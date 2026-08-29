"""Contract tests for explicit trusted-receipt materialization.

These tests deliberately exercise real linked Git worktrees.  A receipt is a
trust anchor outside the repository worktree, so mocking Git or the filesystem
would hide the path-binding and metadata failures this command must prevent.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import pytest
from typer.testing import CliRunner

from agentic_task import installer
from agentic_task.cli import app
from agentic_task.installer import InstallerError, apply_plan, plan_init, plan_uninit


runner = CliRunner()


@dataclass(frozen=True)
class LinkedInstall:
    target: Path
    source: Path
    common_dir: Path
    source_receipt: Path
    target_receipt: Path


@pytest.fixture
def linked_install(tmp_path: Path) -> LinkedInstall:
    """Install in a linked worktree, commit it, and fast-forward the primary."""
    target = tmp_path / "primary"
    source = tmp_path / "rollout"
    _git_init(target)
    (target / "README.md").write_text("# receipt materialization\n")
    _commit_all(target, "initial repository")

    _git(target, "worktree", "add", "-q", "-b", "rollout", str(source))
    apply_plan(plan_init(source))
    _commit_all(source, "install coordination protection")
    _git(target, "merge", "--ff-only", "rollout")

    target = target.resolve()
    source = source.resolve()
    common_dir = installer._git_common_dir(target)
    source_receipt = common_dir / installer._receipt_path(source)
    target_receipt = common_dir / installer._receipt_path(target)

    assert source_receipt.is_file()
    assert stat.S_IMODE(source_receipt.stat().st_mode) == 0o600
    assert not target_receipt.exists()
    assert _status(target) == ""
    assert _head(target) == _head(source)
    return LinkedInstall(target, source, common_dir, source_receipt, target_receipt)


def test_plan_authenticates_linked_worktree_receipt_and_rebinds_only_repository(
    linked_install: LinkedInstall,
) -> None:
    source_bytes = linked_install.source_receipt.read_bytes()
    source_document = json.loads(source_bytes)

    plan = installer.plan_materialize_receipt(
        linked_install.target,
        linked_install.source_receipt,
    )

    assert plan.command == "receipt materialize"
    assert plan.status == "planned"
    assert plan.repo == linked_install.target
    assert plan.trusted_root == linked_install.common_dir
    assert len(plan.changes) == 1
    change = plan.changes[0]
    assert change.path == installer._receipt_path(linked_install.target)
    assert change.scope == "trusted"
    assert change.before is None
    assert change.after_metadata is not None
    assert change.after_metadata.mode == 0o600
    target_document = json.loads(change.after)
    assert target_document["repository"] == str(linked_install.target)
    assert source_document["repository"] == str(linked_install.source)
    assert _without_repository(target_document) == _without_repository(source_document)
    assert linked_install.source_receipt.read_bytes() == source_bytes
    assert not linked_install.target_receipt.exists()


def test_cli_dry_run_json_reports_plan_without_writing(linked_install: LinkedInstall) -> None:
    before_tree = _snapshot(linked_install.target)
    before_receipts = _receipt_snapshot(linked_install.common_dir)
    before_topology = _git_topology(linked_install.target)

    result = runner.invoke(
        app,
        [
            "receipt",
            "materialize",
            str(linked_install.target),
            "--from-receipt",
            str(linked_install.source_receipt),
            "--json",
        ],
    )

    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["schema_version"] == "1"
    assert payload["command"] == "receipt materialize"
    assert payload["mode"] == "dry-run"
    assert payload["status"] == "planned"
    assert payload["repository"] == str(linked_install.target)
    assert result.stderr == ""
    assert _snapshot(linked_install.target) == before_tree
    assert _receipt_snapshot(linked_install.common_dir) == before_receipts
    assert _git_topology(linked_install.target) == before_topology
    assert linked_install.source.is_dir()
    assert _status(linked_install.target) == ""


def test_cli_apply_materializes_receipt_and_keeps_source(linked_install: LinkedInstall) -> None:
    source_before = _file_identity(linked_install.source_receipt)
    target_tree_before = _snapshot(linked_install.target)
    target_head_before = _head(linked_install.target)
    topology_before = _git_topology(linked_install.target)

    result = runner.invoke(
        app,
        [
            "receipt",
            "materialize",
            str(linked_install.target),
            "--from-receipt",
            str(linked_install.source_receipt),
            "--apply",
            "--json",
        ],
    )

    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["command"] == "receipt materialize"
    assert payload["mode"] == "apply"
    assert payload["status"] == "applied"
    assert result.stderr == ""
    assert linked_install.target_receipt.is_file()
    assert stat.S_IMODE(linked_install.target_receipt.stat().st_mode) == 0o600
    assert _file_identity(linked_install.source_receipt) == source_before
    assert _snapshot(linked_install.target) == target_tree_before
    assert _head(linked_install.target) == target_head_before
    assert _git_topology(linked_install.target) == topology_before
    assert linked_install.source.is_dir()
    assert _status(linked_install.target) == ""


def test_materialized_target_is_init_unchanged_and_uninit_planned(
    linked_install: LinkedInstall,
) -> None:
    apply_plan(
        installer.plan_materialize_receipt(
            linked_install.target,
            linked_install.source_receipt,
        )
    )

    init_result = runner.invoke(app, ["init", str(linked_install.target), "--json"])
    uninit_result = runner.invoke(app, ["uninit", str(linked_install.target), "--json"])

    assert init_result.exit_code == 0, init_result.output
    assert uninit_result.exit_code == 0, uninit_result.output
    init_payload = json.loads(init_result.stdout)
    uninit_payload = json.loads(uninit_result.stdout)
    assert init_payload["status"] == "unchanged"
    assert init_payload["actions"] == []
    assert uninit_payload["status"] == "planned"
    assert any(action["action"] == "remove trusted receipt" for action in uninit_payload["actions"])
    assert linked_install.source_receipt.is_file()


def test_uninit_after_materialization_rolls_back_target_but_keeps_source_receipt(
    linked_install: LinkedInstall,
) -> None:
    source_before = _file_identity(linked_install.source_receipt)
    apply_plan(
        installer.plan_materialize_receipt(
            linked_install.target,
            linked_install.source_receipt,
        )
    )
    before_uninit = _snapshot(linked_install.target)
    expected_tree = {"README.md": before_uninit["README.md"]}

    apply_plan(plan_uninit(linked_install.target))

    assert _snapshot(linked_install.target) == expected_tree
    assert not linked_install.target_receipt.exists()
    assert not (linked_install.target / installer.MANIFEST_PATH).exists()
    assert _file_identity(linked_install.source_receipt) == source_before


def test_repeat_materialization_is_idempotent_without_rewriting_destination(
    linked_install: LinkedInstall,
) -> None:
    first = installer.plan_materialize_receipt(
        linked_install.target,
        linked_install.source_receipt,
    )
    apply_plan(first)
    destination_before = _file_identity(linked_install.target_receipt)
    source_before = _file_identity(linked_install.source_receipt)

    second = installer.plan_materialize_receipt(
        linked_install.target,
        linked_install.source_receipt,
    )
    result = apply_plan(second)

    assert second.status == "unchanged"
    assert second.changes == ()
    assert result["status"] == "unchanged"
    assert _file_identity(linked_install.target_receipt) == destination_before
    assert _file_identity(linked_install.source_receipt) == source_before


def test_repeat_plan_rejects_deleted_destination_and_leaves_it_deleted(
    linked_install: LinkedInstall,
) -> None:
    repeat = _materialize_and_plan_repeat(linked_install)
    source_before = _file_identity(linked_install.source_receipt)
    linked_install.target_receipt.unlink()

    with pytest.raises(InstallerError):
        apply_plan(repeat)

    assert not linked_install.target_receipt.exists()
    assert _file_identity(linked_install.source_receipt) == source_before
    assert _status(linked_install.target) == ""


def test_repeat_plan_rejects_corrupted_destination_without_overwriting_it(
    linked_install: LinkedInstall,
) -> None:
    repeat = _materialize_and_plan_repeat(linked_install)
    source_before = _file_identity(linked_install.source_receipt)
    linked_install.target_receipt.write_bytes(b"externally corrupted destination\n")
    linked_install.target_receipt.chmod(0o600)
    corrupted = _file_identity(linked_install.target_receipt)

    with pytest.raises(InstallerError, match="changed after planning"):
        apply_plan(repeat)

    assert _file_identity(linked_install.target_receipt) == corrupted
    assert _file_identity(linked_install.source_receipt) == source_before
    assert _status(linked_install.target) == ""


def test_repeat_plan_rejects_head_advance_without_reverting_it(
    linked_install: LinkedInstall,
) -> None:
    repeat = _materialize_and_plan_repeat(linked_install)
    source_before = _file_identity(linked_install.source_receipt)
    destination_before = _file_identity(linked_install.target_receipt)
    _git(linked_install.target, "commit", "--allow-empty", "-q", "-m", "advance HEAD")
    changed_head = _head(linked_install.target)

    with pytest.raises(InstallerError, match="HEAD changed after planning"):
        apply_plan(repeat)

    assert _head(linked_install.target) == changed_head
    assert _file_identity(linked_install.target_receipt) == destination_before
    assert _file_identity(linked_install.source_receipt) == source_before
    assert _status(linked_install.target) == ""


def test_repeat_plan_rejects_new_untracked_work_without_removing_it(
    linked_install: LinkedInstall,
) -> None:
    repeat = _materialize_and_plan_repeat(linked_install)
    source_before = _file_identity(linked_install.source_receipt)
    destination_before = _file_identity(linked_install.target_receipt)
    untracked = linked_install.target / "repeat-plan-race.txt"
    untracked.write_text("external work\n")

    with pytest.raises(InstallerError, match="working tree has unmanaged changes"):
        apply_plan(repeat)

    assert untracked.read_text() == "external work\n"
    assert _file_identity(linked_install.target_receipt) == destination_before
    assert _file_identity(linked_install.source_receipt) == source_before


def test_materialization_works_after_original_source_worktree_is_removed(
    linked_install: LinkedInstall,
) -> None:
    source_before = _file_identity(linked_install.source_receipt)
    _git(linked_install.target, "worktree", "remove", str(linked_install.source))
    assert not linked_install.source.exists()

    apply_plan(
        installer.plan_materialize_receipt(
            linked_install.target,
            linked_install.source_receipt,
        )
    )

    assert linked_install.target_receipt.is_file()
    assert _file_identity(linked_install.source_receipt) == source_before
    assert plan_init(linked_install.target).status == "unchanged"


def test_ordinary_init_apply_remains_fail_closed_for_integrated_manifest(
    linked_install: LinkedInstall,
) -> None:
    source_before = _file_identity(linked_install.source_receipt)

    result = runner.invoke(
        app,
        ["init", str(linked_install.target), "--apply", "--json"],
    )

    assert result.exit_code == 1
    payload = json.loads(result.stdout)
    assert payload["status"] == "error"
    assert "trusted installer receipt is missing" in payload["error"]
    assert not linked_install.target_receipt.exists()
    assert _file_identity(linked_install.source_receipt) == source_before


def test_rejects_receipt_outside_target_git_common_receipts_directory(
    linked_install: LinkedInstall,
    tmp_path: Path,
) -> None:
    external = tmp_path / "external-receipt.json"
    external.write_bytes(linked_install.source_receipt.read_bytes())
    external.chmod(0o600)

    with pytest.raises(InstallerError, match="receipt.*directory|trusted.*directory"):
        installer.plan_materialize_receipt(linked_install.target, external)

    assert not linked_install.target_receipt.exists()
    assert linked_install.source_receipt.is_file()
    assert external.is_file()


def test_rejects_source_receipt_with_wrong_filename(linked_install: LinkedInstall) -> None:
    wrong_name = linked_install.source_receipt.with_name("wrong-repository.json")
    wrong_name.write_bytes(linked_install.source_receipt.read_bytes())
    wrong_name.chmod(0o600)

    with pytest.raises(InstallerError, match="filename|repository"):
        installer.plan_materialize_receipt(linked_install.target, wrong_name)

    assert wrong_name.is_file()
    assert linked_install.source_receipt.is_file()
    assert not linked_install.target_receipt.exists()


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("manifest_sha256", "0" * 64),
        ("installer_version", "2"),
        ("created_directories", []),
        ("artifacts", []),
    ],
)
def test_rejects_wrong_canonical_receipt_payload(
    linked_install: LinkedInstall,
    field: str,
    value: object,
) -> None:
    document = json.loads(linked_install.source_receipt.read_bytes())
    document[field] = value
    linked_install.source_receipt.write_bytes(installer._canonical_json(document))
    linked_install.source_receipt.chmod(0o600)
    mutated = linked_install.source_receipt.read_bytes()

    with pytest.raises(InstallerError, match="receipt"):
        installer.plan_materialize_receipt(
            linked_install.target,
            linked_install.source_receipt,
        )

    assert linked_install.source_receipt.read_bytes() == mutated
    assert not linked_install.target_receipt.exists()


@pytest.mark.parametrize("mode", [0o400, 0o644, 0o660])
def test_rejects_source_receipt_unless_mode_is_exactly_0600(
    linked_install: LinkedInstall,
    mode: int,
) -> None:
    linked_install.source_receipt.chmod(mode)

    with pytest.raises(InstallerError, match="mode|0600|permissions"):
        installer.plan_materialize_receipt(
            linked_install.target,
            linked_install.source_receipt,
        )

    assert stat.S_IMODE(linked_install.source_receipt.stat().st_mode) == mode
    assert not linked_install.target_receipt.exists()


@pytest.mark.parametrize("alias_kind", ["symlink", "hardlink"])
def test_rejects_aliased_source_receipt(
    linked_install: LinkedInstall,
    tmp_path: Path,
    alias_kind: str,
) -> None:
    original = linked_install.source_receipt.read_bytes()
    backing = tmp_path / f"{alias_kind}-backing.json"
    backing.write_bytes(original)
    backing.chmod(0o600)
    linked_install.source_receipt.unlink()
    if alias_kind == "symlink":
        linked_install.source_receipt.symlink_to(backing)
    else:
        os.link(backing, linked_install.source_receipt)

    with pytest.raises(InstallerError, match="symlink|hard-linked|regular file|aliased"):
        installer.plan_materialize_receipt(
            linked_install.target,
            linked_install.source_receipt,
        )

    assert backing.read_bytes() == original
    assert not linked_install.target_receipt.exists()


@pytest.mark.parametrize("encoding", ["malformed", "noncanonical"])
def test_rejects_malformed_or_noncanonical_source_receipt(
    linked_install: LinkedInstall,
    encoding: str,
) -> None:
    if encoding == "malformed":
        replacement = b'{"schema_version": '
    else:
        document = json.loads(linked_install.source_receipt.read_bytes())
        replacement = json.dumps(document, sort_keys=True, separators=(",", ":")).encode()
    linked_install.source_receipt.write_bytes(replacement)
    linked_install.source_receipt.chmod(0o600)

    with pytest.raises(InstallerError, match="invalid|canonical|authenticate|receipt"):
        installer.plan_materialize_receipt(
            linked_install.target,
            linked_install.source_receipt,
        )

    assert linked_install.source_receipt.read_bytes() == replacement
    assert not linked_install.target_receipt.exists()


def test_rejects_committed_manifest_drift(linked_install: LinkedInstall) -> None:
    manifest = linked_install.target / installer.MANIFEST_PATH
    manifest.write_bytes(manifest.read_bytes() + b"\n")
    _commit_all(linked_install.target, "drift manifest bytes")
    source_before = _file_identity(linked_install.source_receipt)

    with pytest.raises(InstallerError, match="manifest|authenticate|receipt"):
        installer.plan_materialize_receipt(
            linked_install.target,
            linked_install.source_receipt,
        )

    assert _status(linked_install.target) == ""
    assert _file_identity(linked_install.source_receipt) == source_before
    assert not linked_install.target_receipt.exists()


def test_rejects_committed_managed_artifact_drift(linked_install: LinkedInstall) -> None:
    agents = linked_install.target / "AGENTS.md"
    agents.write_bytes(agents.read_bytes() + b"user drift\n")
    _commit_all(linked_install.target, "drift managed artifact")
    source_before = _file_identity(linked_install.source_receipt)

    with pytest.raises(InstallerError, match="managed artifact drifted: AGENTS.md"):
        installer.plan_materialize_receipt(
            linked_install.target,
            linked_install.source_receipt,
        )

    assert _status(linked_install.target) == ""
    assert _file_identity(linked_install.source_receipt) == source_before
    assert not linked_install.target_receipt.exists()


@pytest.mark.parametrize("relative", [installer.MANIFEST_PATH, Path("AGENTS.md")])
def test_rejects_clean_installation_file_that_is_not_tracked_at_head(
    linked_install: LinkedInstall,
    relative: Path,
) -> None:
    _git(linked_install.target, "rm", "--cached", "--", relative.as_posix())
    exclude = linked_install.common_dir / "info/exclude"
    with exclude.open("a", encoding="utf-8") as stream:
        stream.write(f"/{relative.as_posix()}\n")
    _git(linked_install.target, "commit", "-q", "-m", f"untrack {relative.as_posix()}")
    assert (linked_install.target / relative).is_file()
    assert _status(linked_install.target) == ""
    source_before = _file_identity(linked_install.source_receipt)

    with pytest.raises(InstallerError, match="not tracked at HEAD"):
        installer.plan_materialize_receipt(
            linked_install.target,
            linked_install.source_receipt,
        )

    assert _file_identity(linked_install.source_receipt) == source_before
    assert not linked_install.target_receipt.exists()


@pytest.mark.parametrize("dirty_kind", ["untracked", "tracked", "staged"])
def test_rejects_dirty_target(linked_install: LinkedInstall, dirty_kind: str) -> None:
    if dirty_kind == "untracked":
        (linked_install.target / "dirty.txt").write_text("untracked\n")
    else:
        readme = linked_install.target / "README.md"
        readme.write_text("dirty\n")
        if dirty_kind == "staged":
            _git(linked_install.target, "add", "README.md")
    before = _snapshot(linked_install.target)
    source_before = _file_identity(linked_install.source_receipt)

    with pytest.raises(InstallerError, match="working tree.*changes"):
        installer.plan_materialize_receipt(
            linked_install.target,
            linked_install.source_receipt,
        )

    assert _snapshot(linked_install.target) == before
    assert _file_identity(linked_install.source_receipt) == source_before
    assert not linked_install.target_receipt.exists()


def test_rejects_conflicting_existing_destination_without_overwriting_it(
    linked_install: LinkedInstall,
) -> None:
    target_bound = json.loads(linked_install.source_receipt.read_bytes())
    target_bound["repository"] = str(linked_install.target)
    target_bound["manifest_sha256"] = "f" * 64
    conflict = _canonical_json(target_bound)
    linked_install.target_receipt.write_bytes(conflict)
    linked_install.target_receipt.chmod(0o600)
    source_before = _file_identity(linked_install.source_receipt)
    destination_before = _file_identity(linked_install.target_receipt)

    with pytest.raises(InstallerError, match="receipt|conflict|target"):
        installer.plan_materialize_receipt(
            linked_install.target,
            linked_install.source_receipt,
        )

    assert _file_identity(linked_install.target_receipt) == destination_before
    assert _file_identity(linked_install.source_receipt) == source_before


def test_apply_rejects_head_change_after_planning_with_zero_installer_writes(
    linked_install: LinkedInstall,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plan = installer.plan_materialize_receipt(
        linked_install.target,
        linked_install.source_receipt,
    )
    source_before = _file_identity(linked_install.source_receipt)
    writes = 0
    original_replace = installer._replace

    def advance_head() -> None:
        _git(linked_install.target, "commit", "--allow-empty", "-q", "-m", "advance HEAD")

    def count_writes(
        target: Path,
        content: bytes | None,
        metadata: installer.FileMetadata | None,
        *,
        create_only: bool = False,
    ) -> None:
        nonlocal writes
        writes += 1
        original_replace(target, content, metadata, create_only=create_only)

    _race_after_initial_preflight(monkeypatch, advance_head)
    monkeypatch.setattr(installer, "_replace", count_writes)

    with pytest.raises(InstallerError, match="HEAD changed after planning"):
        apply_plan(plan)

    assert writes == 0
    assert _head(linked_install.target) != plan.repository_preconditions[0].head
    assert _status(linked_install.target) == ""
    assert _file_identity(linked_install.source_receipt) == source_before
    assert not linked_install.target_receipt.exists()


def test_apply_rejects_new_untracked_file_after_planning_with_zero_installer_writes(
    linked_install: LinkedInstall,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plan = installer.plan_materialize_receipt(
        linked_install.target,
        linked_install.source_receipt,
    )
    source_before = _file_identity(linked_install.source_receipt)
    untracked = linked_install.target / "appeared-after-planning.txt"
    writes = 0
    original_replace = installer._replace

    def create_untracked_file() -> None:
        untracked.write_text("concurrent work\n")

    def count_writes(
        target: Path,
        content: bytes | None,
        metadata: installer.FileMetadata | None,
        *,
        create_only: bool = False,
    ) -> None:
        nonlocal writes
        writes += 1
        original_replace(target, content, metadata, create_only=create_only)

    _race_after_initial_preflight(monkeypatch, create_untracked_file)
    monkeypatch.setattr(installer, "_replace", count_writes)

    with pytest.raises(InstallerError, match="working tree has unmanaged changes"):
        apply_plan(plan)

    assert writes == 0
    assert untracked.read_text() == "concurrent work\n"
    assert _file_identity(linked_install.source_receipt) == source_before
    assert not linked_install.target_receipt.exists()


def test_apply_rejects_source_receipt_race_before_writing_destination(
    linked_install: LinkedInstall,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plan = installer.plan_materialize_receipt(
        linked_install.target,
        linked_install.source_receipt,
    )
    raced = linked_install.source_receipt.read_bytes() + b"\n"

    def mutate_source() -> None:
        linked_install.source_receipt.write_bytes(raced)
        linked_install.source_receipt.chmod(0o600)

    _race_after_initial_preflight(monkeypatch, mutate_source)

    with pytest.raises(InstallerError, match="changed after planning"):
        apply_plan(plan)

    assert linked_install.source_receipt.read_bytes() == raced
    assert not linked_install.target_receipt.exists()


def test_apply_rejects_destination_race_without_overwriting_raced_file(
    linked_install: LinkedInstall,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plan = installer.plan_materialize_receipt(
        linked_install.target,
        linked_install.source_receipt,
    )
    planned_bytes = plan.changes[0].after
    assert planned_bytes is not None
    source_before = _file_identity(linked_install.source_receipt)

    def create_destination() -> None:
        linked_install.target_receipt.write_bytes(planned_bytes)
        linked_install.target_receipt.chmod(0o600)

    _race_after_initial_preflight(monkeypatch, create_destination)

    with pytest.raises(InstallerError, match="target changed after planning"):
        apply_plan(plan)

    assert linked_install.target_receipt.read_bytes() == planned_bytes
    assert stat.S_IMODE(linked_install.target_receipt.stat().st_mode) == 0o600
    assert _file_identity(linked_install.source_receipt) == source_before


@pytest.mark.parametrize("relative", [installer.MANIFEST_PATH, Path("AGENTS.md")])
def test_apply_rejects_managed_file_race_before_writing_destination(
    linked_install: LinkedInstall,
    relative: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plan = installer.plan_materialize_receipt(
        linked_install.target,
        linked_install.source_receipt,
    )
    raced_file = linked_install.target / relative
    raced = raced_file.read_bytes() + b"\n"
    source_before = _file_identity(linked_install.source_receipt)

    def mutate_managed_file() -> None:
        raced_file.write_bytes(raced)

    _race_after_initial_preflight(monkeypatch, mutate_managed_file)

    with pytest.raises(
        InstallerError,
        match="changed after planning|working tree has unmanaged changes",
    ):
        apply_plan(plan)

    assert raced_file.read_bytes() == raced
    assert _file_identity(linked_install.source_receipt) == source_before
    assert not linked_install.target_receipt.exists()


def test_apply_rejects_metadata_only_managed_file_race_after_initial_preflight(
    linked_install: LinkedInstall,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plan = installer.plan_materialize_receipt(
        linked_install.target,
        linked_install.source_receipt,
    )
    raced_file = linked_install.target / "AGENTS.md"
    content_before = raced_file.read_bytes()
    metadata_before = raced_file.stat()
    changed_mtime = metadata_before.st_mtime_ns + 1_000_000_000
    source_before = _file_identity(linked_install.source_receipt)

    def mutate_metadata_only() -> None:
        os.utime(
            raced_file,
            ns=(metadata_before.st_atime_ns, changed_mtime),
        )

    _race_after_initial_preflight(monkeypatch, mutate_metadata_only)

    with pytest.raises(InstallerError, match="unchanged managed artifact changed"):
        apply_plan(plan)

    assert raced_file.read_bytes() == content_before
    assert raced_file.stat().st_mtime_ns == changed_mtime
    assert _status(linked_install.target) == ""
    assert _file_identity(linked_install.source_receipt) == source_before
    assert not linked_install.target_receipt.exists()


def test_exclusive_create_preserves_destination_raced_at_final_link(
    linked_install: LinkedInstall,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plan = installer.plan_materialize_receipt(
        linked_install.target,
        linked_install.source_receipt,
    )
    source_before = _file_identity(linked_install.source_receipt)
    raced_bytes = b"concurrent destination must survive\n"
    original_link = installer.os.link
    reached_final_link = False

    def race_at_link(
        source: str | Path,
        destination: str | Path,
        **kwargs: object,
    ) -> None:
        nonlocal reached_final_link
        # The atomic writer links via dir_fd with a bare name; match on the
        # unique receipt filename rather than a resolved path.
        if Path(destination).name == linked_install.target_receipt.name:
            reached_final_link = True
            linked_install.target_receipt.write_bytes(raced_bytes)
            linked_install.target_receipt.chmod(0o600)
        original_link(source, destination, **kwargs)

    monkeypatch.setattr(installer.os, "link", race_at_link)

    with pytest.raises(InstallerError, match="target changed after planning"):
        apply_plan(plan)

    assert reached_final_link is True
    assert linked_install.target_receipt.read_bytes() == raced_bytes
    assert stat.S_IMODE(linked_install.target_receipt.stat().st_mode) == 0o600
    assert _file_identity(linked_install.source_receipt) == source_before


def test_failure_after_atomic_destination_commit_rolls_back_only_new_binding(
    linked_install: LinkedInstall,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plan = installer.plan_materialize_receipt(
        linked_install.target,
        linked_install.source_receipt,
    )
    source_before = _file_identity(linked_install.source_receipt)
    original_fsync_directory_fd = installer._fsync_directory_fd
    parent_identity = linked_install.target_receipt.parent.stat()
    observed_atomic_commit = False

    def fail_durability_after_commit(descriptor: int) -> None:
        nonlocal observed_atomic_commit
        current = os.fstat(descriptor)
        if (
            (current.st_dev, current.st_ino)
            == (parent_identity.st_dev, parent_identity.st_ino)
            and linked_install.target_receipt.exists()
        ):
            observed_atomic_commit = True
            raise OSError("injected directory fsync failure")
        original_fsync_directory_fd(descriptor)

    monkeypatch.setattr(installer, "_fsync_directory_fd", fail_durability_after_commit)

    with pytest.raises(InstallerError, match="could not write managed artifact"):
        apply_plan(plan)

    assert observed_atomic_commit is True
    assert _file_identity(linked_install.source_receipt) == source_before
    assert not linked_install.target_receipt.exists()


def test_cli_rejects_relative_from_receipt_path(linked_install: LinkedInstall) -> None:
    relative = Path(os.path.relpath(linked_install.source_receipt, Path.cwd()))
    assert not relative.is_absolute()

    result = runner.invoke(
        app,
        [
            "receipt",
            "materialize",
            str(linked_install.target),
            "--from-receipt",
            str(relative),
            "--json",
        ],
    )

    assert result.exit_code != 0
    assert "absolute" in result.output.lower()
    assert linked_install.source_receipt.is_file()
    assert not linked_install.target_receipt.exists()


def _without_repository(document: dict[str, object]) -> dict[str, object]:
    result = dict(document)
    result.pop("repository")
    return result


def _materialize_and_plan_repeat(linked_install: LinkedInstall) -> installer.InstallPlan:
    apply_plan(
        installer.plan_materialize_receipt(
            linked_install.target,
            linked_install.source_receipt,
        )
    )
    repeat = installer.plan_materialize_receipt(
        linked_install.target,
        linked_install.source_receipt,
    )
    assert repeat.status == "unchanged"
    assert repeat.changes == ()
    return repeat


def _canonical_json(document: dict[str, object]) -> bytes:
    return (json.dumps(document, indent=2, sort_keys=True) + "\n").encode()


def _race_after_initial_preflight(
    monkeypatch: pytest.MonkeyPatch,
    mutation: Callable[[], None],
) -> None:
    """Inject a race after apply's full preflight but before its final rechecks."""
    original_preflight = installer._preflight_plan

    def preflight_then_mutate(plan: installer.InstallPlan) -> None:
        original_preflight(plan)
        mutation()

    monkeypatch.setattr(installer, "_preflight_plan", preflight_then_mutate)


def _git_init(repo: Path) -> None:
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    for key, value in (
        ("user.name", "test"),
        ("user.email", "test@example.invalid"),
        ("commit.gpgsign", "false"),
    ):
        _git(repo, "config", key, value)


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    )


def _commit_all(repo: Path, message: str) -> None:
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", message)


def _head(repo: Path) -> str:
    return _git(repo, "rev-parse", "HEAD").stdout.strip()


def _status(repo: Path) -> str:
    return _git(repo, "status", "--porcelain=v1", "--untracked-files=all").stdout


def _git_topology(repo: Path) -> tuple[str, str]:
    return (
        _git(repo, "show-ref").stdout,
        _git(repo, "worktree", "list", "--porcelain").stdout,
    )


def _file_identity(path: Path) -> tuple[bytes, int, int, int, int]:
    metadata = path.stat()
    return (
        path.read_bytes(),
        stat.S_IMODE(metadata.st_mode),
        metadata.st_ino,
        metadata.st_nlink,
        metadata.st_mtime_ns,
    )


def _receipt_snapshot(common_dir: Path) -> dict[str, tuple[bytes, int, int]]:
    receipt_dir = common_dir / "agentic-task/receipts"
    if not receipt_dir.exists():
        return {}
    return {
        path.name: (
            path.read_bytes(),
            stat.S_IMODE(path.stat().st_mode),
            path.stat().st_mtime_ns,
        )
        for path in sorted(receipt_dir.iterdir())
    }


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
