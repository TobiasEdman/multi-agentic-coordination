from __future__ import annotations

import ast
import hashlib
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from agentic_task import installer as source_installer


SCRIPT = Path(__file__).resolve().parents[1] / "scripts/upgrade_multimodel_continuity.py"
SPEC = importlib.util.spec_from_file_location("multimodel_upgrade_test", SCRIPT)
assert SPEC is not None and SPEC.loader is not None
upgrade = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = upgrade
SPEC.loader.exec_module(upgrade)

pytestmark = pytest.mark.usefixtures("portable_rollout_runtime")


@pytest.fixture(autouse=True)
def _bound_rollout_attribution(monkeypatch: pytest.MonkeyPatch) -> None:
    """Bind a runtime identity; the upgrade operator refuses to commit unbound."""
    monkeypatch.setattr(
        upgrade.rollout,
        "_ROLLOUT_ATTRIBUTION",
        ("claude-agent", "noreply@anthropic.com", "Claude Opus 5"),
    )


def test_operator_is_directly_executable() -> None:
    assert os.access(SCRIPT, os.X_OK)
    result = subprocess.run(
        [os.fspath(SCRIPT), "--help"],
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr
    assert "Upgrade one preserved coordination worktree" in result.stdout


def test_v4_source_binding_matches_repository() -> None:
    source_parent = Path(__file__).resolve().parents[1] / "src"
    for relative, expected in upgrade.V4_INSTALLER_FILES.items():
        actual = hashlib.sha256((source_parent / relative).read_bytes()).hexdigest()
        assert actual == expected, relative


def test_v4_source_binding_pins_every_migration_snapshot() -> None:
    """The pinned installer archive carries every legacy snapshot it migrates from.

    A snapshot registered in _LEGACY_RESOURCE_MIGRATIONS but missing from the
    pin set (schema-installer-v4.json, task 0085) would leave the pinned
    installer unable to recognise the bytes it is meant to replace.
    """
    pinned = {
        relative.removeprefix("agentic_task/resources/")
        for relative in upgrade.V4_INSTALLER_FILES
        if relative.startswith("agentic_task/resources/")
    }
    snapshots = {
        name for names in source_installer._LEGACY_RESOURCE_MIGRATIONS.values() for name in names
    }
    assert "schema-installer-v4.json" in snapshots
    assert snapshots <= pinned, sorted(snapshots - pinned)


def test_plan_upgrade_and_repeat_preserve_primary_worktree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, worktree, primary_head, source_commit = _prepare_v2(tmp_path, monkeypatch)

    with upgrade.rollout.pinned_installer() as installer:
        preview = upgrade.plan(installer, repo)
        first = upgrade.apply(installer, repo)
        repeated = upgrade.apply(installer, repo)

    assert preview["status"] == "planned"
    assert preview["source_installer_version"] == "2"
    assert first["status"] == "upgraded-worktree-preserved"
    assert first["source_commit"] == source_commit
    assert repeated["status"] == "already-v4"
    assert _head(repo) == primary_head
    assert _status(repo) == ""
    assert _status(worktree) == ""
    manifest = json.loads((worktree / ".agents/install-manifest.json").read_text())
    assert manifest["installer_version"] == "4"
    assert (worktree / ".agents/handoff-schema.json").is_file()
    assert (worktree / ".agents/handoffs/.gitkeep").is_file()
    message = subprocess.run(
        ["git", "-C", str(worktree), "log", "-1", "--format=%B"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    assert message.rstrip() + "\n" == upgrade.commit_message()


def test_plan_finds_one_registered_legacy_worktree_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, worktree, _primary_head, _source_commit = _prepare_v2(tmp_path, monkeypatch)
    missing = worktree.with_name("new-deterministic-path-is-missing")
    monkeypatch.setattr(upgrade.rollout, "worktree_path", lambda _repo, _common: missing)

    with upgrade.rollout.pinned_installer() as installer:
        preview = upgrade.plan(installer, repo)

    assert preview["worktree"] == str(worktree)
    assert preview["status"] == "planned"


def test_unexpected_worktree_change_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, worktree, _primary_head, _source_commit = _prepare_v2(tmp_path, monkeypatch)
    (worktree / "unexpected.txt").write_text("do not include\n")

    with upgrade.rollout.pinned_installer() as installer:
        with pytest.raises(upgrade.rollout.RolloutError, match="unexpected changes"):
            upgrade.plan(installer, repo)


def test_operator_has_no_push_merge_or_cleanup_commands() -> None:
    tree = ast.parse(SCRIPT.read_text())
    prohibited = {"push", "merge", "reset", "rebase", "stash", "remove"}
    seen: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        if not isinstance(node.func, ast.Attribute) or node.func.attr not in {
            "git",
            "git_bytes",
        }:
            continue
        if len(node.args) >= 2 and isinstance(node.args[1], ast.Constant):
            value = node.args[1].value
            if isinstance(value, str):
                seen.add(value)
    assert not prohibited.intersection(seen)
    assert '"worktree", "remove"' not in SCRIPT.read_text()


def _prepare_v2(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path, str, str]:
    developer = tmp_path / "Developer"
    developer.mkdir()
    codex_state = tmp_path / ".Codex"
    codex_state.mkdir()
    monkeypatch.setattr(upgrade.rollout, "DEVELOPER_ROOT", developer)
    monkeypatch.setattr(upgrade.rollout, "CODEX_STATE", codex_state)

    repo = developer / "repo"
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    _configure(repo)
    (repo / "base.txt").write_text("base\n")
    subprocess.run(["git", "-C", str(repo), "add", "base.txt"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "base"], check=True)
    primary_head = _head(repo)
    common = repo / ".git"
    worktree = upgrade.rollout.worktree_path(repo, common)
    subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "worktree",
            "add",
            "-q",
            "-b",
            upgrade.rollout.BRANCH,
            str(worktree),
            primary_head,
        ],
        check=True,
    )
    _install_v2(worktree)
    subprocess.run(
        ["git", "-C", str(worktree), "add", "AGENTS.md", "CLAUDE.md", ".agents"], check=True
    )
    subprocess.run(["git", "-C", str(worktree), "commit", "-qm", "install v2"], check=True)
    return repo, worktree, primary_head, _head(worktree)


def _install_v2(repo: Path) -> None:
    artifacts: list[dict[str, object]] = []
    changes: list[source_installer.Change] = []
    for relative, block in source_installer._instruction_blocks("2").items():
        change, artifact = source_installer._plan_managed_block(repo, relative, block)
        changes.append(change)
        artifacts.append(artifact)
    for relative, content in source_installer._profile_resources("coordination", "2").items():
        file_changes, artifact = source_installer._plan_file(repo, relative, content)
        changes.extend(file_changes)
        artifacts.append(artifact)
    prospective = [change.path for change in changes] + [source_installer.MANIFEST_PATH]
    created = source_installer._missing_parent_directories(repo, prospective)
    for relative in created:
        (repo / relative).mkdir()
    for change in changes:
        assert change.after is not None
        target = repo / change.path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(change.after)
    manifest = {
        "schema_version": "1",
        "installer_version": "2",
        "profile": "coordination",
        "created_directories": [path.as_posix() for path in created],
        "artifacts": artifacts,
    }
    source_installer._validate_manifest(manifest, Path("<v2 fixture>"))
    manifest_bytes = source_installer._canonical_json(manifest)
    (repo / source_installer.MANIFEST_PATH).write_bytes(manifest_bytes)
    trusted_root = source_installer._git_common_dir(repo)
    receipt_relative = source_installer._receipt_path(repo)
    trusted_created = source_installer._missing_parent_directories(
        trusted_root,
        [receipt_relative],
        enforce_repo_metadata=False,
    )
    for relative in trusted_created:
        (trusted_root / relative).mkdir()
    receipt = source_installer._receipt_document(
        repo,
        manifest,
        manifest_bytes,
        trusted_created,
    )
    receipt_path = trusted_root / receipt_relative
    receipt_path.write_bytes(source_installer._canonical_json(receipt))
    receipt_path.chmod(0o600)


def _configure(repo: Path) -> None:
    for key, value in (
        ("user.name", "test"),
        ("user.email", "test@example.invalid"),
        ("commit.gpgsign", "false"),
    ):
        subprocess.run(["git", "-C", str(repo), "config", key, value], check=True)


def _head(repo: Path) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _status(repo: Path) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), "status", "--porcelain=v1", "--untracked-files=all"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
