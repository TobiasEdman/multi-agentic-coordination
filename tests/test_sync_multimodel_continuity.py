from __future__ import annotations

import importlib.util
import json
import os
import shlex
import subprocess
import tomllib
from pathlib import Path

import pytest


ROOT = Path(__file__).parents[1]
SPEC = importlib.util.spec_from_file_location(
    "sync_multimodel_continuity", ROOT / "scripts" / "sync_multimodel_continuity.py"
)
assert SPEC is not None and SPEC.loader is not None
sync = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(sync)


def _seed(home: Path) -> None:
    (home / ".claude" / "skills" / "checkpoint").mkdir(parents=True)
    (home / ".claude" / "skills" / "checkpoint" / "SKILL.md").write_text("legacy\n")
    (home / ".claude" / "hooks").mkdir(parents=True)
    (home / ".codex").mkdir(parents=True)
    (home / ".claude" / "CLAUDE.md").write_text("# Claude rules\n")
    (home / ".codex" / "AGENTS.md").write_text("# Codex rules\n")
    (home / ".codex" / "config.toml").write_text(
        "# keep this comment\n[sandbox_workspace_write]\nnetwork_access = false\n"
        f'writable_roots = ["/already/writable", "{home / ".codex" / "checkpoints"}"]\n'
    )
    (home / ".claude" / "settings.json").write_text(
        json.dumps(
            {
                "permissions": {"additionalDirectories": [str(home / ".claude" / "checkpoints")]},
                "hooks": {
                    "SessionEnd": [
                        {
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": "bash $HOME/.claude/hooks/session-snapshot.sh",
                                },
                                {
                                    "type": "command",
                                    "command": "bash /custom/claude-hook.sh",
                                },
                            ]
                        }
                    ]
                },
            }
        )
    )
    (home / ".codex" / "hooks.json").write_text(
        json.dumps(
            {
                "hooks": {
                    "SessionEnd": [
                        {
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": "bash ~/.codex/hooks/session-snapshot.sh",
                                },
                                {
                                    "type": "command",
                                    "command": "bash /custom/codex-hook.sh",
                                },
                            ]
                        }
                    ]
                }
            }
        )
    )
    legacy = home / ".claude" / "checkpoints" / "demo"
    legacy.mkdir(parents=True)
    (legacy / "old.md").write_text("old checkpoint\n")


def test_plan_does_not_mutate_and_apply_is_idempotent(tmp_path: Path) -> None:
    home = tmp_path / "home"
    _seed(home)
    legacy_skill = home / ".claude" / "skills" / "checkpoint" / "SKILL.md"

    preview = sync.plan(home)

    assert preview["mode"] == "dry-run"
    assert legacy_skill.read_text() == "legacy\n"
    assert not (home / ".agents" / "bin" / "agentic-continuity").exists()

    first = sync.apply(home)
    second = sync.apply(home)

    assert first["verification"]["ok"] is True
    assert second["status"] == "unchanged"
    for skill in ("checkpoint", "recall", "tell", "handoff"):
        adapter = home / ".claude" / "skills" / skill
        assert adapter.is_symlink()
        assert adapter.resolve() == (home / ".agents" / "skills" / skill).resolve()
    claude_settings = json.loads((home / ".claude" / "settings.json").read_text())
    assert str(home / ".agents") not in claude_settings["permissions"]["additionalDirectories"]
    assert (
        str(home / ".agents" / "continuity")
        in claude_settings["permissions"]["additionalDirectories"]
    )
    assert (
        str(home / ".agents" / "skills") in claude_settings["permissions"]["additionalDirectories"]
    )
    assert (
        str(home / ".claude" / "checkpoints")
        not in claude_settings["permissions"]["additionalDirectories"]
    )
    claude_commands = claude_settings["hooks"]["SessionEnd"][0]["hooks"]
    claude_command = next(
        entry["command"]
        for entry in claude_commands
        if "--runtime claude snapshot" in entry["command"]
    )
    codex_hooks = json.loads((home / ".codex" / "hooks.json").read_text())
    codex_commands = codex_hooks["hooks"]["SessionEnd"][0]["hooks"]
    codex_command = next(
        entry["command"]
        for entry in codex_commands
        if "--runtime codex snapshot" in entry["command"]
    )
    assert ".agents/bin/agentic-continuity" in claude_command
    assert "--runtime claude snapshot" in claude_command
    assert "--runtime codex snapshot" in codex_command
    assert claude_settings["hooks"]["SessionEnd"][0]["hooks"][0]["command"] == (
        "bash /custom/claude-hook.sh"
    )
    assert codex_hooks["hooks"]["SessionEnd"][0]["hooks"][0]["command"] == (
        "bash /custom/codex-hook.sh"
    )
    assert sync.BLOCK_START in (home / ".claude" / "CLAUDE.md").read_text()
    assert sync.BLOCK_START in (home / ".codex" / "AGENTS.md").read_text()
    codex_config_text = (home / ".codex" / "config.toml").read_text()
    codex_config = tomllib.loads(codex_config_text)
    assert "# keep this comment" in codex_config_text
    assert codex_config["sandbox_workspace_write"]["network_access"] is False
    assert codex_config["sandbox_workspace_write"]["writable_roots"] == [
        "/already/writable",
        str(home / ".agents" / "continuity"),
    ]
    assert first["verification"]["codex_continuity_writable"] is True
    assert (home / ".agents" / "continuity" / "checkpoints" / "demo" / "claude--old.md").is_file()
    backups = list((home / ".agents" / "continuity" / "migration" / "backups").glob("**/SKILL.md"))
    assert any(path.read_text() == "legacy\n" for path in backups)
    assert (home / ".claude" / "scripts" / "lock-job.sh").stat().st_mode & 0o111
    migration_manifests = list(
        (home / ".agents" / "continuity" / "migration" / "manifests").glob("*.json")
    )
    install_manifests = list(
        (home / ".agents" / "continuity" / "migration" / "install-manifests").glob("*.json")
    )
    transactions = list(
        (home / ".agents" / "continuity" / "migration" / "transactions").glob("*.json")
    )
    assert len(migration_manifests) == 1
    assert len(install_manifests) == 1
    assert len(transactions) == 1


def test_malformed_global_markers_fail_before_mutation(tmp_path: Path) -> None:
    home = tmp_path / "home"
    _seed(home)
    (home / ".claude" / "CLAUDE.md").write_text(sync.BLOCK_START + "\nmissing end\n")

    try:
        sync.plan(home)
    except sync.SyncError as exc:
        assert "malformed" in str(exc)
    else:  # pragma: no cover - assertion branch
        raise AssertionError("malformed marker was accepted")

    assert not (home / ".agents" / "bin" / "agentic-continuity").exists()


def _hook_locations(value: dict) -> dict[tuple[str, str | None], list[str]]:
    locations = {}
    for event, groups in value["hooks"].items():
        for group in groups:
            locations[(event, group.get("matcher"))] = [
                hook["command"] for hook in group.get("hooks", [])
            ]
    return locations


def test_clean_home_installs_complete_hooks_for_both_runtimes(tmp_path: Path) -> None:
    home = tmp_path / "clean-home"

    result = sync.apply(home)

    assert result["verification"]["ok"] is True
    for runtime, path in (
        ("claude", home / ".claude" / "settings.json"),
        ("codex", home / ".codex" / "hooks.json"),
    ):
        locations = _hook_locations(json.loads(path.read_text()))
        for event, matcher, hook_name in sync.HOOK_REGISTRATIONS:
            expected = sync._hook_command(home, runtime, hook_name)
            assert locations[(event, matcher)].count(expected) == 1
        commands = [command for commands in locations.values() for command in commands]
        assert not any(name in command for name in sync.HOOK_COMMANDS for command in commands)


def test_hook_commands_quote_spaces_and_apostrophes(tmp_path: Path) -> None:
    home = tmp_path / "home with ' quote"
    sync.apply(home)

    settings = json.loads((home / ".claude" / "settings.json").read_text())
    command = _hook_locations(settings)[("PreToolUse", "Bash")][0]

    assert shlex.split(command)[0] == str(home / ".agents" / "bin" / "agentic-continuity")
    assert os.system(f"printf '{{}}' | {command} >/dev/null 2>&1") == 0


def test_legacy_lock_job_adapter_accepts_add_without_note(tmp_path: Path) -> None:
    home = tmp_path / "home"
    sync.apply(home)
    adapter = home / ".claude" / "scripts" / "lock-job.sh"

    result = subprocess.run(
        [str(adapter), "add", "legacy-job", str(tmp_path / "running.py")],
        env={**os.environ, "HOME": str(home)},
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr
    lock = home / ".agents" / "continuity" / "active-jobs" / "legacy-job.json"
    assert json.loads(lock.read_text())["note"] == "(no note provided)"


@pytest.mark.parametrize("leaf", [False, True])
def test_preflight_rejects_symlink_escape_before_mutation(tmp_path: Path, leaf: bool) -> None:
    home = tmp_path / "home"
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "marker").write_text("preserve\n")
    if leaf:
        (home / ".codex").mkdir(parents=True)
        (home / ".codex" / "hooks.json").symlink_to(outside / "marker")
    else:
        (home / ".claude").mkdir(parents=True)
        (home / ".claude" / "skills").symlink_to(outside, target_is_directory=True)

    with pytest.raises(sync.SyncError, match="symlink"):
        sync.apply(home)

    assert (outside / "marker").read_text() == "preserve\n"
    assert not (home / ".agents" / "bin" / "agentic-continuity").exists()


def test_preflight_rejects_symlinked_migration_destination(tmp_path: Path) -> None:
    home = tmp_path / "home"
    outside = tmp_path / "outside"
    outside.mkdir()
    continuity = home / ".agents" / "continuity"
    continuity.mkdir(parents=True)
    (continuity / "checkpoints").symlink_to(outside, target_is_directory=True)

    with pytest.raises(sync.SyncError, match="symlinked parent"):
        sync.apply(home)

    assert list(outside.iterdir()) == []
    assert not (home / ".agents" / "bin" / "agentic-continuity").exists()


def test_file_failure_rolls_back_prior_install_actions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    _seed(home)
    original_settings = (home / ".claude" / "settings.json").read_bytes()
    original_write = sync._atomic_write

    def fail_codex_hooks(path, content, *, mode=0o600):
        if path == home / ".codex" / "hooks.json":
            raise OSError("injected file failure")
        return original_write(path, content, mode=mode)

    monkeypatch.setattr(sync, "_atomic_write", fail_codex_hooks)

    with pytest.raises(sync.SyncError, match="rolled back"):
        sync.apply(home)

    assert (home / ".claude" / "settings.json").read_bytes() == original_settings
    assert not (home / ".agents" / "bin" / "agentic-continuity").exists()
    assert (home / ".claude" / "skills" / "checkpoint" / "SKILL.md").read_text() == ("legacy\n")
    migrated = home / ".agents" / "continuity" / "checkpoints" / "demo" / "claude--old.md"
    assert migrated.read_text() == "old checkpoint\n"
    transactions = list(
        (home / ".agents" / "continuity" / "migration" / "transactions").glob("*.json")
    )
    assert len(transactions) == 1
    transaction = json.loads(transactions[0].read_text())
    assert transaction["status"] == "managed_actions_rolled_back_migration_retained"
    assert transaction["copy_only_migration"]["status"] == "retained"


def test_symlink_failure_rolls_back_skill_and_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    _seed(home)
    original_replace = sync.os.replace

    def fail_recall_adapter(source, destination):
        if Path(destination) == home / ".claude" / "skills" / "recall":
            raise OSError("injected symlink failure")
        return original_replace(source, destination)

    monkeypatch.setattr(sync.os, "replace", fail_recall_adapter)

    with pytest.raises(sync.SyncError, match="rolled back"):
        sync.apply(home)

    checkpoint = home / ".claude" / "skills" / "checkpoint"
    assert checkpoint.is_dir() and not checkpoint.is_symlink()
    assert (checkpoint / "SKILL.md").read_text() == "legacy\n"
    assert not (home / ".claude" / "skills" / "recall").exists()
    assert not (home / ".agents" / "bin" / "agentic-continuity").exists()


def test_manifest_failure_rolls_back_completed_actions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    _seed(home)
    original_write = sync._atomic_write

    def fail_install_manifest(path, content, *, mode=0o600):
        if path.parent.name == "install-manifests":
            raise OSError("injected manifest failure")
        return original_write(path, content, mode=mode)

    monkeypatch.setattr(sync, "_atomic_write", fail_install_manifest)

    with pytest.raises(sync.SyncError, match="finalization failed"):
        sync.apply(home)

    checkpoint = home / ".claude" / "skills" / "checkpoint"
    assert checkpoint.is_dir() and not checkpoint.is_symlink()
    assert (checkpoint / "SKILL.md").read_text() == "legacy\n"
    assert not (home / ".agents" / "bin" / "agentic-continuity").exists()


def test_verify_detects_managed_file_drift(tmp_path: Path) -> None:
    home = tmp_path / "home"
    sync.apply(home)
    skill = home / ".agents" / "skills" / "recall" / "SKILL.md"
    skill.write_text("drift\n")

    result = sync.verify(home)

    assert result["ok"] is False
    assert str(skill) in result["desired_file_mismatches"]


def test_verify_detects_migrated_copy_hash_drift(tmp_path: Path) -> None:
    home = tmp_path / "home"
    _seed(home)
    sync.apply(home)
    migrated = home / ".agents" / "continuity" / "checkpoints" / "demo" / "claude--old.md"
    migrated.write_text("tampered\n")

    result = sync.verify(home)

    assert result["ok"] is False
    assert result["migration_errors"] == [f"hash mismatch: {migrated}"]


def test_verify_detects_deleted_migration_target_and_manifest(tmp_path: Path) -> None:
    home = tmp_path / "home"
    _seed(home)
    applied = sync.apply(home)
    migration_manifest = Path(applied["migration_manifest"])
    migration = json.loads(migration_manifest.read_text())
    migrated = Path(migration["entries"][0]["target"])

    migrated.unlink()
    migration_manifest.unlink()
    result = sync.verify(home)

    assert result["ok"] is False
    assert result["migration_errors"] == [
        f"missing referenced migration manifest: {migration_manifest}"
    ]


def test_verify_rejects_manifest_reference_escape(tmp_path: Path) -> None:
    home = tmp_path / "home"
    _seed(home)
    applied = sync.apply(home)
    migration_manifest = Path(applied["migration_manifest"])
    install_manifest = next(
        (home / ".agents" / "continuity" / "migration" / "install-manifests").glob("*.json")
    )
    install_record = json.loads(install_manifest.read_text())
    install_record["migration_manifest"] = str(
        migration_manifest.parent / ".." / "install-manifests" / install_manifest.name
    )
    install_manifest.write_text(json.dumps(install_record) + "\n")
    migration_manifest.unlink()

    result = sync.verify(home)

    assert result["ok"] is False
    assert len(result["migration_errors"]) == 1
    assert "migration manifest reference leaves its store" in result["migration_errors"][0]
