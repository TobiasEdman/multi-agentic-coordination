from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import shlex
import stat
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


def _tamper_bytes(path: Path, content: bytes, *, final_mode: int = 0o400) -> None:
    """Model an owner tampering with a sealed record, then resealing its mode."""
    path.chmod(0o600)
    path.write_bytes(content)
    path.chmod(final_mode)


def _tamper_json(path: Path, value: object, *, final_mode: int = 0o400) -> None:
    _tamper_bytes(
        path,
        (json.dumps(value, indent=2, sort_keys=True) + "\n").encode(),
        final_mode=final_mode,
    )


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
    assert first["verification"]["operational_ready"] is False
    assert first["verification"]["codex_hook_execution"]["status"] == (
        "awaiting_fresh_session_execution"
    )
    assert first["verification"]["codex_hook_trust_attestation"]["status"] == "missing"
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


def test_forged_execution_record_cannot_prove_hook_trust(tmp_path: Path) -> None:
    home = tmp_path / "home"
    _seed(home)
    sync.apply(home)
    payload = sync._continuity_payload(home)
    active = home / ".agents" / "continuity" / "active-sessions" / "codex-proof.json"
    active.parent.mkdir(parents=True, exist_ok=True)
    active.write_text(
        json.dumps(
            {
                "runtime": "codex",
                "continuity_implementation": {
                    "path": str(payload),
                    "sha256": hashlib.sha256(payload.read_bytes()).hexdigest(),
                },
                "hook_configuration": {
                    "path": str(home / ".codex" / "hooks.json"),
                    "sha256": hashlib.sha256(
                        (home / ".codex" / "hooks.json").read_bytes()
                    ).hexdigest(),
                },
            }
        )
        + "\n"
    )

    untrusted = sync.verify(home)

    assert untrusted["ok"] is True
    assert untrusted["operational_ready"] is False
    assert untrusted["codex_hook_execution"]["status"] == "payload_execution_observed"
    assert untrusted["codex_hook_execution"]["trust_proven"] is False
    assert untrusted["codex_hook_trust_attestation"]["status"] == "missing"

    hooks_sha256 = hashlib.sha256((home / ".codex" / "hooks.json").read_bytes()).hexdigest()
    verified = sync.verify(home, trusted_codex_hooks_sha256=hooks_sha256)

    assert verified["ok"] is True
    assert verified["operational_ready"] is True
    assert verified["codex_hook_execution"]["status"] == "payload_execution_observed"
    assert verified["codex_hook_execution"]["evidence"] == [str(active)]
    assert verified["codex_hook_trust_attestation"]["status"] == "explicit_digest_match"


def test_hook_trust_attestation_is_exact_digest_bound(tmp_path: Path) -> None:
    home = tmp_path / "home"
    _seed(home)
    sync.apply(home)

    verified = sync.verify(home, trusted_codex_hooks_sha256="0" * 64)

    assert verified["operational_ready"] is False
    assert verified["codex_hook_trust_attestation"]["status"] == "mismatch"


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
            locations.setdefault((event, group.get("matcher")), []).extend([
                hook["command"] for hook in group.get("hooks", [])
            ])
    return locations


def test_wake_migrates_to_stop_preserving_unrelated_hooks(tmp_path: Path) -> None:
    home = tmp_path / "home"
    settings = home / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    custom_stop = {"type": "command", "command": "bash /custom/stop.sh"}
    custom_notification = {"type": "command", "command": "bash /custom/notify.sh"}
    settings.write_text(json.dumps({"hooks": {
        "Stop": [{"hooks": [custom_stop]}],
        "Notification": [{"matcher": "idle_prompt", "hooks": [
            custom_notification,
            {"type": "command", "command": sync._hook_command(
                home, "claude", "session-inbox-wake.sh"), "asyncRewake": True},
        ]}],
    }}))

    rendered = sync._claude_settings(home)
    value = json.loads(rendered)
    wake_locations = [
        (event, group.get("matcher"), hook)
        for event, groups in value["hooks"].items()
        for group in groups
        for hook in group.get("hooks", [])
        if "inbox-wake" in hook.get("command", "")
    ]
    assert len(wake_locations) == 1
    event, matcher, wake = wake_locations[0]
    assert (event, matcher) == ("Stop", None)
    assert wake["asyncRewake"] is True
    assert wake["timeout"] == sync.CLAUDE_WAKE_TIMEOUT_SECONDS
    assert custom_stop in value["hooks"]["Stop"][0]["hooks"]
    assert custom_notification in value["hooks"]["Notification"][0]["hooks"]
    settings.write_bytes(rendered)
    assert sync._claude_settings(home) == rendered


def test_clean_home_installs_complete_hooks_for_both_runtimes(tmp_path: Path) -> None:
    home = tmp_path / "clean-home"

    result = sync.apply(home)

    assert result["verification"]["ok"] is True
    for runtime, path in (
        ("claude", home / ".claude" / "settings.json"),
        ("codex", home / ".codex" / "hooks.json"),
    ):
        locations = _hook_locations(json.loads(path.read_text()))
        for event, matcher, hook_name in sync._registrations(runtime):
            expected = sync._hook_command(home, runtime, hook_name)
            assert locations[(event, matcher)].count(expected) == 1
        commands = [command for commands in locations.values() for command in commands]
        assert not any(name in command for name in sync.HOOK_COMMANDS for command in commands)

    claude = json.loads((home / ".claude" / "settings.json").read_text())
    wake_group = next(
        group for group in claude["hooks"]["Stop"]
        if any("inbox-wake" in hook.get("command", "") for hook in group["hooks"])
    )
    assert len(wake_group["hooks"]) == 1
    wake = wake_group["hooks"][0]
    assert wake == {
        "type": "command",
        "command": sync._hook_command(home, "claude", "session-inbox-wake.sh"),
        "asyncRewake": True,
        "timeout": sync.CLAUDE_WAKE_TIMEOUT_SECONDS,
    }
    codex = json.loads((home / ".codex" / "hooks.json").read_text())
    assert not any(
        "inbox-wake" in hook.get("command", "")
        for groups in codex["hooks"].values()
        for group in groups
        for hook in group.get("hooks", [])
    )
    merge_command = sync._hook_command(home, "codex", "comms-merge-gate.py")
    guarded = subprocess.run(
        ["/bin/sh", "-c", merge_command],
        input=json.dumps(
            {
                "hook_event_name": "PreToolUse",
                "tool_input": {"command": "gh pr merge 47"},
            }
        ),
        env={"HOME": str(home), "PATH": ""},
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert guarded.returncode == 0, guarded.stderr
    decision = json.loads(guarded.stdout)["hookSpecificOutput"]
    assert decision["permissionDecision"] == "deny"
    assert "requires --repo owner/repo" in decision["permissionDecisionReason"]


def test_hook_commands_quote_spaces_and_apostrophes(tmp_path: Path) -> None:
    home = tmp_path / "home with ' quote"
    sync.apply(home)

    settings = json.loads((home / ".claude" / "settings.json").read_text())
    commands = _hook_locations(settings)[("PreToolUse", "Bash")]
    launcher = str(home / ".agents" / "bin" / "agentic-continuity")
    trailers = str(sync._commit_trailers_payload(home.resolve()))

    assert any(shlex.split(command)[0] == launcher for command in commands)
    assert sum(trailers in shlex.split(command) for command in commands) == 2
    for command in commands:
        result = subprocess.run(
            ["/bin/sh", "-c", command],
            input="{}",
            env={"HOME": str(home), "PATH": ""},
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, (command, result.stderr)


def test_installed_runtime_is_bound_and_smokes_without_path(tmp_path: Path) -> None:
    home = tmp_path / "home with ' quote"

    applied = sync.apply(home)

    wrapper = home / ".agents" / "bin" / "agentic-continuity"
    payload = home / ".agents" / "lib" / "agentic-continuity.py"
    wrapper_text = wrapper.read_text()
    assert wrapper_text.startswith("#!/bin/sh\n")
    assert shlex.quote(str(sync._bound_python())) in wrapper_text
    assert shlex.quote(str(payload)) in wrapper_text
    assert payload.read_bytes() == sync.CONTINUITY_SOURCE.read_bytes()
    assert stat.S_IMODE(payload.stat().st_mode) == 0o600
    result = subprocess.run(
        [str(wrapper), "--help"],
        env={"HOME": str(home), "PATH": ""},
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert applied["verification"]["runtime_adapter_smoke"]["ok"] is True
    assert applied["verification"]["runtime_adapter_smoke"]["returncode"] == 0


def test_verify_rejects_runtime_payload_that_cannot_execute(tmp_path: Path) -> None:
    home = tmp_path / "home"
    sync.apply(home)
    payload = home / ".agents" / "lib" / "agentic-continuity.py"
    payload.write_text("this is not valid Python\n")

    result = sync.verify(home)

    assert result["ok"] is False
    assert str(payload) in result["desired_file_mismatches"]
    assert result["runtime_adapter_smoke"]["ok"] is False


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
    original_write = sync._exclusive_write_migration_file

    def fail_install_manifest(path, content, *, mode=0o400):
        if path.parent.name == "install-manifests":
            raise OSError("injected manifest failure")
        return original_write(path, content, mode=mode)

    monkeypatch.setattr(sync, "_exclusive_write_migration_file", fail_install_manifest)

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


def _apply_active_job(
    home: Path, content: bytes = b'{"expires_at":"2000-01-01T00:00:00Z"}\n'
) -> tuple[Path, Path, Path, dict[str, object]]:
    legacy = home / ".claude" / "active-jobs" / "training.json"
    legacy.parent.mkdir(parents=True)
    legacy.write_bytes(content)
    applied = sync.apply(home)
    manifest_path = Path(applied["migration_manifest"])
    migration = json.loads(manifest_path.read_text())
    entries = [entry for entry in migration["entries"] if entry["kind"] == "active-jobs"]
    assert len(entries) == 1
    target = Path(entries[0]["target"])
    return manifest_path, legacy, target, migration


def test_verify_allows_expired_migrated_active_job_to_be_removed(tmp_path: Path) -> None:
    home = tmp_path / "home"
    _manifest, _legacy, migrated, _migration = _apply_active_job(home)

    migrated.unlink()
    result = sync.verify(home)

    assert result["ok"] is True
    assert result["migration_errors"] == []
    assert result["verified_migration_entries"] == 1


def test_verify_rejects_active_job_source_drift_after_target_removal(tmp_path: Path) -> None:
    home = tmp_path / "home"
    _manifest, legacy, migrated, _migration = _apply_active_job(home)
    migrated.unlink()

    legacy.write_text("tampered\n")
    result = sync.verify(home)

    assert result["ok"] is False
    assert result["migration_errors"] == [f"hash mismatch: {legacy}"]
    assert result["verified_migration_entries"] == 0


def test_verify_rejects_missing_unexpired_migrated_active_job(tmp_path: Path) -> None:
    home = tmp_path / "home"
    _manifest, _legacy, migrated, _migration = _apply_active_job(
        home, b'{"expires_at":"2999-01-01T00:00:00Z"}\n'
    )

    migrated.unlink()
    result = sync.verify(home)

    assert result["ok"] is False
    assert len(result["migration_errors"]) == 1
    assert str(migrated) in result["migration_errors"][0]
    assert result["verified_migration_entries"] == 0


@pytest.mark.parametrize("field_case", ["verified", "target-sha", "normalized-target"])
def test_verify_rejects_invalid_expired_job_manifest_gates(tmp_path: Path, field_case: str) -> None:
    home = tmp_path / "home"
    manifest_path, _legacy, target, migration = _apply_active_job(home)
    entry = migration["entries"][0]
    target.unlink()
    if field_case == "verified":
        entry["verified"] = False
    elif field_case == "target-sha":
        entry["target_sha256"] = "0" * 64
    else:
        entry["target"] = str(target.parent / ".." / target.parent.name / target.name)
    _tamper_json(manifest_path, migration)

    result = sync.verify(home)

    assert result["ok"] is False
    assert result["verified_migration_entries"] == 0
    assert any("invalid migration manifest" in error for error in result["migration_errors"])
    assert any(
        "missing evidenced migration manifest" in error for error in result["migration_errors"]
    )


def test_verify_rejects_expired_job_target_outside_canonical_layout(tmp_path: Path) -> None:
    home = tmp_path / "home"
    manifest_path, _legacy, target, migration = _apply_active_job(home)
    target.unlink()
    migration["entries"][0]["target"] = str(home / "outside" / "training.json")
    _tamper_json(manifest_path, migration)

    result = sync.verify(home)

    assert result["ok"] is False
    assert result["verified_migration_entries"] == 0
    assert any("not producible" in error for error in result["migration_errors"])


@pytest.mark.parametrize("source_case", ["foreign", "runtime-mismatch"])
def test_verify_rejects_expired_job_source_outside_runtime_layout(
    tmp_path: Path, source_case: str
) -> None:
    home = tmp_path / "home"
    manifest_path, legacy, target, migration = _apply_active_job(home)
    target.unlink()
    entry = migration["entries"][0]
    if source_case == "foreign":
        foreign = home / "foreign-expired.json"
        foreign.write_bytes(legacy.read_bytes())
        entry["source"] = str(foreign)
    else:
        entry["runtime"] = "codex"
    _tamper_json(manifest_path, migration)

    result = sync.verify(home)

    assert result["ok"] is False
    assert result["verified_migration_entries"] == 0
    assert any("runtime layout" in error for error in result["migration_errors"])


@pytest.mark.parametrize("link_target", ["missing", "legacy"])
def test_verify_rejects_symlinked_expired_job_target(tmp_path: Path, link_target: str) -> None:
    home = tmp_path / "home"
    _manifest, legacy, target, _migration = _apply_active_job(home)
    target.unlink()
    destination = home / "missing.json" if link_target == "missing" else legacy
    target.symlink_to(destination)

    result = sync.verify(home)

    assert result["ok"] is False
    assert result["verified_migration_entries"] == 0
    assert "not a regular file" in result["migration_errors"][0]


def test_verify_rejects_symlinked_expired_job_target_parent(tmp_path: Path) -> None:
    home = tmp_path / "home"
    manifest_path, _legacy, target, migration = _apply_active_job(home)
    target.unlink()
    external = home / "external"
    external.mkdir()
    linked_parent = target.parent / "linked"
    linked_parent.symlink_to(external, target_is_directory=True)
    migration["entries"][0]["target"] = str(linked_parent / target.name)
    _tamper_json(manifest_path, migration)

    result = sync.verify(home)

    assert result["ok"] is False
    assert result["verified_migration_entries"] == 0
    assert any("not producible" in error for error in result["migration_errors"])


def test_verify_rejects_missing_expired_job_target_parent(tmp_path: Path) -> None:
    home = tmp_path / "home"
    _manifest, _legacy, target, _migration = _apply_active_job(home)
    target.unlink()
    target.parent.rmdir()

    result = sync.verify(home)

    assert result["ok"] is False
    assert result["verified_migration_entries"] == 0
    assert any(str(target) in error for error in result["migration_errors"])


def test_verify_rejects_expired_job_target_hash_drift(tmp_path: Path) -> None:
    home = tmp_path / "home"
    _manifest, _legacy, target, _migration = _apply_active_job(home)
    target.write_text("tampered\n")

    result = sync.verify(home)

    assert result["ok"] is False
    assert result["verified_migration_entries"] == 0
    assert result["migration_errors"] == [f"hash mismatch: {target}"]


@pytest.mark.parametrize("source_content", [b"not-json\n", b"\xff\xfe{\x00}\x00"])
def test_verify_rejects_non_operational_expired_job_source(
    tmp_path: Path, source_content: bytes
) -> None:
    home = tmp_path / "home"
    manifest_path, legacy, target, migration = _apply_active_job(home)
    target.unlink()
    legacy.write_bytes(source_content)
    digest = hashlib.sha256(source_content).hexdigest()
    entry = migration["entries"][0]
    entry["sha256"] = digest
    entry["target_sha256"] = digest
    _tamper_json(manifest_path, migration)

    result = sync.verify(home)

    assert result["ok"] is False
    assert result["verified_migration_entries"] == 0
    assert any(str(target) in error for error in result["migration_errors"])


def test_verify_rejects_deeply_nested_expired_job_json(tmp_path: Path) -> None:
    home = tmp_path / "home"
    manifest_path, legacy, target, migration = _apply_active_job(home)
    target.unlink()
    source_content = b'{"expires_at":' + b"[" * 2000 + b"0" + b"]" * 2000 + b"}\n"
    legacy.write_bytes(source_content)
    digest = hashlib.sha256(source_content).hexdigest()
    entry = migration["entries"][0]
    entry["sha256"] = digest
    entry["target_sha256"] = digest
    _tamper_json(manifest_path, migration)

    result = sync.verify(home)

    assert result["ok"] is False
    assert result["verified_migration_entries"] == 0
    assert any(str(target) in error for error in result["migration_errors"])


def test_apply_rejects_symlinked_legacy_source_before_migration(tmp_path: Path) -> None:
    home = tmp_path / "home"
    external = home / "external-job.json"
    external.parent.mkdir(parents=True)
    external.write_text('{"expires_at":"2000-01-01T00:00:00Z"}\n')
    legacy = home / ".claude" / "active-jobs" / "training.json"
    legacy.parent.mkdir(parents=True)
    legacy.symlink_to(external)

    with pytest.raises(RuntimeError, match="unsafe legacy migration source"):
        sync.apply(home)

    root = home / ".agents" / "continuity"
    assert not (root / "active-jobs" / "claude--training.json").exists()
    assert list((root / "migration" / "manifests").glob("*.json")) == []


def test_verify_rejects_non_object_migration_manifest(tmp_path: Path) -> None:
    home = tmp_path / "home"
    manifest_path, _legacy, _target, _migration = _apply_active_job(home)
    _tamper_bytes(manifest_path, b"[]\n")

    result = sync.verify(home)

    assert result["ok"] is False
    assert result["verified_migration_entries"] == 0
    assert any("invalid migration manifest" in error for error in result["migration_errors"])


def test_verify_rejects_deleted_durable_migration_target(tmp_path: Path) -> None:
    home = tmp_path / "home"
    legacy = home / ".claude" / "checkpoints" / "demo" / "old.md"
    legacy.parent.mkdir(parents=True)
    legacy.write_text("durable\n")
    applied = sync.apply(home)
    migration = json.loads(Path(applied["migration_manifest"]).read_text())
    target = Path(migration["entries"][0]["target"])
    target.unlink()

    result = sync.verify(home)

    assert result["ok"] is False
    assert result["verified_migration_entries"] == 0
    assert str(target) in result["migration_errors"][0]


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
    assert any(
        f"missing evidenced migration manifest: {migration_manifest}" in error
        for error in result["migration_errors"]
    )


def test_verify_rejects_transaction_reference_escape(tmp_path: Path) -> None:
    home = tmp_path / "home"
    _seed(home)
    sync.apply(home)
    install_manifest = next(
        (home / ".agents" / "continuity" / "migration" / "install-manifests").glob("*.json")
    )
    install_record = json.loads(install_manifest.read_text())
    transaction = Path(install_record["transaction"])
    install_record["transaction"] = str(
        transaction.parent / ".." / "transactions" / transaction.name
    )
    _tamper_json(install_manifest, install_record)

    result = sync.verify(home)

    assert result["ok"] is False
    assert len(result["migration_errors"]) == 1
    assert "transaction is not normalized" in result["migration_errors"][0]


def _install_receipt(home: Path) -> Path:
    receipts = sorted(
        (home / ".agents" / "continuity" / "migration" / "install-manifests").glob("*.json")
    )
    assert receipts
    return receipts[-1]


def _make_legacy_receipt(home: Path, manifest: Path) -> Path:
    receipt = _install_receipt(home)
    record = {
        "schema_version": "1",
        "home": str(home),
        "migration_manifest": str(manifest),
        "legacy_sources_deleted": False,
    }
    _tamper_json(receipt, record, final_mode=0o600)
    return receipt


@pytest.mark.parametrize(
    "target_case",
    ["missing-runtime-prefix", "collision-name-base-status", "base-name-collision-status"],
)
def test_verify_rejects_non_producible_migration_target(tmp_path: Path, target_case: str) -> None:
    home = tmp_path / "home"
    manifest_path, _legacy, target, migration = _apply_active_job(home)
    entry = migration["entries"][0]
    if target_case == "missing-runtime-prefix":
        entry["target"] = str(target.with_name("training.json"))
    elif target_case == "collision-name-base-status":
        entry["target"] = str(
            target.with_name(f"{target.stem}__from-claude-{entry['sha256'][:8]}{target.suffix}")
        )
    else:
        entry["status"] = "copied-collision"
    _tamper_json(manifest_path, migration)

    result = sync.verify(home)

    assert result["ok"] is False
    assert any("not producible" in error for error in result["migration_errors"])


@pytest.mark.parametrize(
    "manifest_case", ["extra-field", "wrong-self", "changed-false", "verified-count", "entry-extra"]
)
def test_verify_requires_exact_canonical_apply_manifest(tmp_path: Path, manifest_case: str) -> None:
    home = tmp_path / "home"
    manifest_path, _legacy, _target, migration = _apply_active_job(home)
    if manifest_case == "extra-field":
        migration["unexpected"] = True
    elif manifest_case == "wrong-self":
        migration["manifest"] = str(manifest_path.with_name("other.json"))
    elif manifest_case == "changed-false":
        migration["changed"] = False
    elif manifest_case == "verified-count":
        migration["verified_entries"] += 1
    else:
        migration["entries"][0]["unexpected"] = True
    _tamper_json(manifest_path, migration)

    result = sync.verify(home)

    assert result["ok"] is False
    assert any("invalid migration manifest" in error for error in result["migration_errors"])


def test_apply_receipt_binds_exact_migration_manifest_bytes(tmp_path: Path) -> None:
    home = tmp_path / "home"
    applied = sync.apply(home)
    manifest = Path(applied["migration_manifest"])
    receipt_path = Path(applied["install_manifest"])
    receipt = json.loads(receipt_path.read_text())
    evidenced = {
        item["manifest"]: item["manifest_sha256"]
        for item in receipt["migration_evidence"]["manifests"]
    }
    transaction_path = Path(receipt["transaction"])
    transaction_bytes = transaction_path.read_bytes()
    transaction = json.loads(transaction_bytes)

    assert evidenced[str(manifest)] == hashlib.sha256(manifest.read_bytes()).hexdigest()
    assert receipt["transaction_sha256"] == hashlib.sha256(transaction_bytes).hexdigest()
    assert transaction["status"] == "complete"
    assert transaction["receipt"] == str(receipt_path)
    assert (
        transaction["migration_evidence_sha256"]
        == hashlib.sha256(sync._migration_evidence_bytes(receipt["migration_evidence"])).hexdigest()
    )
    assert stat.S_IMODE(manifest.stat().st_mode) == 0o400
    assert stat.S_IMODE(receipt_path.stat().st_mode) == 0o400
    assert stat.S_IMODE(transaction_path.stat().st_mode) == 0o400


def test_apply_never_publishes_receipt_before_provisional_verify(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    original_verify = sync.verify
    observed = False

    def reject_provisional(
        selected_home: Path, *, provisional_evidence: object | None = None
    ) -> dict[str, object]:
        nonlocal observed
        result = original_verify(
            selected_home,
            provisional_evidence=provisional_evidence,
        )
        if provisional_evidence is not None:
            receipts = selected_home / ".agents" / "continuity" / "migration" / "install-manifests"
            assert list(receipts.glob("*.json")) == []
            observed = True
            result["ok"] = False
        return result

    monkeypatch.setattr(sync, "verify", reject_provisional)

    with pytest.raises(sync.SyncError, match="provisional post-install verification failed"):
        sync.apply(home)

    assert observed is True
    receipts = home / ".agents" / "continuity" / "migration" / "install-manifests"
    assert list(receipts.glob("*.json")) == []


def test_legacy_receipt_verifies_present_target_without_binding(tmp_path: Path) -> None:
    home = tmp_path / "home"
    manifest, _legacy, _target, _migration = _apply_active_job(home)
    receipt = _make_legacy_receipt(home, manifest)

    result = sync.verify(home)

    assert result["ok"] is True
    assert stat.S_IMODE(receipt.stat().st_mode) == 0o600


def test_legacy_receipt_cannot_exempt_missing_ephemeral_target(tmp_path: Path) -> None:
    home = tmp_path / "home"
    manifest, _legacy, target, _migration = _apply_active_job(home)
    _make_legacy_receipt(home, manifest)
    target.unlink()

    result = sync.verify(home)

    assert result["ok"] is False
    assert any(str(target) in error for error in result["migration_errors"])


def test_apply_upgrades_unbound_missing_expired_target_safely(tmp_path: Path) -> None:
    home = tmp_path / "home"
    manifest, _legacy, target, _migration = _apply_active_job(home)
    _make_legacy_receipt(home, manifest)
    manifest.chmod(0o600)
    target.unlink()

    upgraded = sync.apply(home)

    assert upgraded["verification"]["ok"] is True
    assert upgraded["status"] == "applied"
    assert stat.S_IMODE(manifest.stat().st_mode) == 0o400
    target.unlink()
    assert sync.verify(home)["ok"] is True


def test_apply_upgrade_binds_old_manifest_with_existing_target(tmp_path: Path) -> None:
    home = tmp_path / "home"
    manifest, _legacy, target, _migration = _apply_active_job(home)
    _make_legacy_receipt(home, manifest)
    manifest.chmod(0o600)

    upgraded = sync.apply(home)

    assert upgraded["verification"]["ok"] is True
    assert stat.S_IMODE(manifest.stat().st_mode) == 0o400
    receipt = json.loads(Path(upgraded["install_manifest"]).read_text())
    assert str(manifest) in {
        item["manifest"] for item in receipt["migration_evidence"]["manifests"]
    }
    target.unlink()
    assert sync.verify(home)["ok"] is True


def test_verify_rejects_transaction_digest_drift_with_present_target(tmp_path: Path) -> None:
    home = tmp_path / "home"
    _apply_active_job(home)
    receipt = _install_receipt(home)
    record = json.loads(receipt.read_text())
    record["transaction_sha256"] = "0" * 64
    _tamper_json(receipt, record)

    result = sync.verify(home)

    assert result["ok"] is False
    assert any("transaction digest mismatch" in error for error in result["migration_errors"])


@pytest.mark.parametrize(
    ("field", "value"),
    [("runtime", []), ("status", {}), ("kind", [])],
)
def test_verify_structures_non_string_manifest_discriminators(
    tmp_path: Path, field: str, value: object
) -> None:
    home = tmp_path / "home"
    manifest, _legacy, _target, migration = _apply_active_job(home)
    migration["entries"][0][field] = value
    _tamper_json(manifest, migration)

    result = sync.verify(home)

    assert result["ok"] is False
    assert any("invalid migration manifest" in error for error in result["migration_errors"])


def test_verify_rejects_source_replacement_with_same_bytes(tmp_path: Path) -> None:
    home = tmp_path / "home"
    _manifest, source, target, _migration = _apply_active_job(home)
    original = source.read_bytes()
    replacement = source.with_name("replacement.json")
    replacement.write_bytes(original)
    os.replace(replacement, source)
    target.unlink()

    result = sync.verify(home)

    assert result["ok"] is False
    assert any(f"source identity drift: {source}" == error for error in result["migration_errors"])


def test_future_source_cannot_be_authorized_by_receipt_tamper(tmp_path: Path) -> None:
    home = tmp_path / "home"
    _manifest, source, target, _migration = _apply_active_job(home)
    future_ns = 4_102_444_800 * 1_000_000_000  # 2100-01-01 UTC
    os.utime(source, ns=(future_ns, future_ns))
    target.unlink()

    first = sync.verify(home)

    assert first["ok"] is False
    assert any("source identity drift" in error for error in first["migration_errors"])

    receipt_path = _install_receipt(home)
    receipt = json.loads(receipt_path.read_text())
    entry = receipt["migration_evidence"]["manifests"][0]["entries"][0]
    marker = source.stat()
    entry["source_stat"] = {
        "dev": marker.st_dev,
        "ino": marker.st_ino,
        "size": marker.st_size,
        "mtime_ns": marker.st_mtime_ns,
        "ctime_ns": marker.st_ctime_ns,
    }
    receipt["migration_evidence"]["captured_at_ns"] = future_ns + 1
    _tamper_json(receipt_path, receipt)

    second = sync.verify(home)

    assert second["ok"] is False
    assert any(
        "complete transaction metadata is invalid" in error for error in second["migration_errors"]
    )


@pytest.mark.parametrize(
    "tamper_case",
    ["receipt-digest", "transaction-digest", "transaction-status"],
)
def test_verify_rejects_transaction_tamper(tmp_path: Path, tamper_case: str) -> None:
    home = tmp_path / "home"
    _apply_active_job(home)
    receipt_path = _install_receipt(home)
    receipt = json.loads(receipt_path.read_text())
    transaction_path = Path(receipt["transaction"])
    transaction = json.loads(transaction_path.read_text())

    if tamper_case == "receipt-digest":
        receipt["transaction_sha256"] = "0" * 64
        _tamper_json(receipt_path, receipt)
    elif tamper_case == "transaction-digest":
        transaction["completed_at"] = "2099-01-01T00:00:00+00:00"
        _tamper_json(transaction_path, transaction)
    else:
        transaction["status"] = "rolled_back"
        _tamper_json(transaction_path, transaction)
        receipt["transaction_sha256"] = hashlib.sha256(transaction_path.read_bytes()).hexdigest()
        _tamper_json(receipt_path, receipt)

    result = sync.verify(home)

    assert result["ok"] is False
    assert any("sealed install receipt" in error for error in result["migration_errors"])


def test_stale_receipt_is_untrusted_when_unlink_fails_and_recovery_succeeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    manifest, _source, target, _migration = _apply_active_job(home)
    _make_legacy_receipt(home, manifest)
    manifest.chmod(0o600)
    original_verify = sync.verify
    original_unlink = sync._unlink_migration_file
    original_journal = sync._journal_write

    def fail_final_verify(
        selected_home: Path, *, provisional_evidence: object | None = None
    ) -> dict[str, object]:
        result = original_verify(
            selected_home,
            provisional_evidence=provisional_evidence,
        )
        if provisional_evidence is None and list(
            (selected_home / ".agents" / "continuity" / "migration" / "install-manifests").glob(
                "*.json"
            )
        ):
            result["ok"] = False
        return result

    def fail_receipt_unlink(path: Path, *, missing_ok: bool = False) -> None:
        if path.parent.name == "install-manifests":
            raise OSError("injected receipt unlink failure")
        original_unlink(path, missing_ok=missing_ok)

    def fail_failure_journal(path: Path, value: dict[str, object], *, mode: int = 0o600) -> None:
        if value.get("status") in {
            "finalization_failed",
            "managed_actions_rolled_back_migration_retained",
            "rollback_failed",
            "rolled_back",
        }:
            raise OSError("injected failure journal error")
        original_journal(path, value, mode=mode)

    monkeypatch.setattr(sync, "verify", fail_final_verify)
    monkeypatch.setattr(sync, "_unlink_migration_file", fail_receipt_unlink)
    monkeypatch.setattr(sync, "_journal_write", fail_failure_journal)
    with pytest.raises(sync.SyncError, match="finalization failed"):
        sync.apply(home)

    monkeypatch.setattr(sync, "verify", original_verify)
    monkeypatch.setattr(sync, "_unlink_migration_file", original_unlink)
    monkeypatch.setattr(sync, "_journal_write", original_journal)
    target.unlink()
    stale = sync.verify(home)
    assert stale["ok"] is False
    assert any("sealed install receipt" in error for error in stale["migration_errors"])

    recovered = sync.apply(home)

    assert recovered["verification"]["ok"] is True
    target.unlink()
    assert sync.verify(home)["ok"] is True


@pytest.mark.parametrize("record_name", ["manifest", "receipt", "transaction"])
def test_verify_rejects_group_world_writable_evidence_records(
    tmp_path: Path, record_name: str
) -> None:
    home = tmp_path / "home"
    applied = sync.apply(home)
    receipt = Path(applied["install_manifest"])
    receipt_value = json.loads(receipt.read_text())
    records = {
        "manifest": Path(applied["migration_manifest"]),
        "receipt": receipt,
        "transaction": Path(receipt_value["transaction"]),
    }
    records[record_name].chmod(0o666)

    result = sync.verify(home)

    assert result["ok"] is False
    assert any("unsafe migration record metadata" in error for error in result["migration_errors"])


@pytest.mark.parametrize("store_name", ["manifests", "install-manifests", "transactions"])
def test_verify_and_apply_reject_world_writable_evidence_store(
    tmp_path: Path, store_name: str
) -> None:
    home = tmp_path / "home"
    sync.apply(home)
    store = home / ".agents" / "continuity" / "migration" / store_name
    store.chmod(0o777)

    result = sync.verify(home)

    assert result["ok"] is False
    with pytest.raises(OSError, match="unsafe migration store metadata"):
        sync.apply(home)
    assert stat.S_IMODE(store.stat().st_mode) == 0o777


@pytest.mark.parametrize("store_name", ["manifests", "install-manifests", "transactions"])
@pytest.mark.parametrize("replacement", ["symlink", "file"])
def test_verify_rejects_unsafe_empty_migration_store(
    tmp_path: Path, store_name: str, replacement: str
) -> None:
    home = tmp_path / "home"
    sync.apply(home)
    migration_root = home / ".agents" / "continuity" / "migration"
    for name in ("manifests", "install-manifests", "transactions"):
        for path in (migration_root / name).glob("*.json"):
            path.unlink()
    assert sync.verify(home)["ok"] is True

    store = migration_root / store_name
    store.rmdir()
    if replacement == "symlink":
        outside = tmp_path / f"outside-{store_name}"
        outside.mkdir()
        store.symlink_to(outside, target_is_directory=True)
    else:
        store.write_text("not a directory\n")

    result = sync.verify(home)

    assert result["ok"] is False
    assert any("store" in error for error in result["migration_errors"])


def test_direct_migrate_rejects_symlinked_canonical_parent(tmp_path: Path) -> None:
    home = tmp_path / "home"
    legacy = home / ".claude" / "checkpoints" / "demo" / "old.md"
    legacy.parent.mkdir(parents=True)
    legacy.write_text("legacy\n")
    root = home / ".agents" / "continuity"
    outside = tmp_path / "outside"
    outside.mkdir()
    root.mkdir(parents=True)
    (root / "checkpoints").symlink_to(outside, target_is_directory=True)

    with pytest.raises(OSError):
        sync.migration_plan(home, apply=True)

    assert list(outside.iterdir()) == []
    assert not (root / "migration" / "manifests").exists()


@pytest.mark.parametrize("runtime", ["claude", "codex"])
@pytest.mark.parametrize("command", [
    "bash /me/audit.sh --also session-snapshot.sh",
    "python3 /me/notify.py  # logs to session-inbox-ack.sh style",
    "bash /custom/session-snapshot.sh",
    r"bash \$HOME/.claude/hooks/session-snapshot.sh",
    "bash '$HOME/.claude/hooks/session-snapshot.sh'",
    'bash "~/.claude/hooks/session-snapshot.sh"',
    "echo ~/.claude/hooks/session-snapshot.sh",
    "bash ~/.claude/hooks/session-snapshot.sh && /custom/after.sh",
    "bash ~/.claude/hooks/session-snapshot.sh --custom-option",
])
def test_incidental_legacy_names_preserve_unrelated_hooks(tmp_path, runtime, command):
    home = tmp_path / "home"
    entry = {"type": "command", "command": command, "timeout": 7}
    value = {"hooks": {"Stop": [{"hooks": [dict(entry)]}]}}
    sync._normalize_hooks(value, home, runtime)
    assert value["hooks"]["Stop"][0]["hooks"][0] == entry
    once = json.dumps(value)
    sync._normalize_hooks(value, home, runtime)
    assert json.dumps(value) == once


@pytest.mark.parametrize("prefix", ["~", "$HOME", "${HOME}", "absolute"])
@pytest.mark.parametrize("launcher", ["", "bash ", "/bin/sh ", "python3 "])
def test_exact_legacy_launcher_is_migrated(tmp_path, prefix, launcher):
    home = tmp_path / "home with spaces"
    prefix = str(home) if prefix == "absolute" else prefix
    path = prefix + "/.claude/hooks/session-snapshot.sh"
    command = launcher + (shlex.quote(path) if prefix == str(home) else path)
    assert sync._is_managed_hook_command(command, home, "claude")
    assert not sync._is_managed_hook_command(command, home, "codex")


def _retired_checkpoint_index_commands(home: Path, runtime: str) -> list[str]:
    """Both forms an earlier release could have left registered."""
    managed = shlex.join([
        str(home / ".agents" / "bin" / "agentic-continuity"),
        "hook", "--runtime", runtime, "checkpoint-index",
    ])
    return [managed, f"bash ~/.{runtime}/hooks/checkpoint-pattern-scan.sh"]


@pytest.mark.parametrize("runtime", ["claude", "codex"])
def test_upgrade_removes_retired_checkpoint_index_registration(tmp_path, runtime):
    home = tmp_path / "home"
    unrelated = {"type": "command", "command": "bash /custom/post-write.sh"}
    value = {"hooks": {"PostToolUse": [
        {"matcher": "Write", "hooks": [
            {"type": "command", "command": command}
            for command in _retired_checkpoint_index_commands(home, runtime)
        ]},
        {"matcher": "Edit", "hooks": [dict(unrelated)]},
    ]}}

    sync._normalize_hooks(value, home, runtime)

    commands = [command for commands in _hook_locations(value).values()
                for command in commands]
    assert not any("checkpoint-index" in c or "checkpoint-pattern-scan" in c
                   for c in commands)
    # The emptied Write group goes; the unrelated PostToolUse hook stays.
    assert value["hooks"]["PostToolUse"] == [{"matcher": "Edit", "hooks": [unrelated]}]
    once = json.dumps(value)
    sync._normalize_hooks(value, home, runtime)
    assert json.dumps(value) == once


@pytest.mark.parametrize("runtime", ["claude", "codex"])
def test_upgrade_drops_event_emptied_by_retired_registration(tmp_path, runtime):
    home = tmp_path / "home"
    value = {"hooks": {
        "PostToolUse": [{"matcher": "Write", "hooks": [
            {"type": "command", "command": _retired_checkpoint_index_commands(home, runtime)[0]},
        ]}],
        "Notification": [{"hooks": []}],
    }}

    sync._normalize_hooks(value, home, runtime)

    assert "PostToolUse" not in value["hooks"]
    # An empty group nobody managed is still preserved untouched.
    assert value["hooks"]["Notification"] == [{"hooks": []}]


def test_apply_over_previous_install_removes_checkpoint_index(tmp_path: Path) -> None:
    home = tmp_path / "home"
    _seed(home)
    for runtime, path in (
        ("claude", home / ".claude" / "settings.json"),
        ("codex", home / ".codex" / "hooks.json"),
    ):
        value = json.loads(path.read_text())
        value["hooks"]["PostToolUse"] = [{"matcher": "Write", "hooks": [{
            "type": "command",
            "command": _retired_checkpoint_index_commands(home.resolve(), runtime)[0],
        }]}]
        path.write_text(json.dumps(value))

    result = sync.apply(home)

    assert result["verification"]["ok"] is True
    for path in (home / ".claude" / "settings.json", home / ".codex" / "hooks.json"):
        assert "checkpoint-index" not in path.read_text()
        assert "PostToolUse" not in json.loads(path.read_text())["hooks"]


def _per_runtime_trailer_commands(home: Path, runtime: str) -> list[str]:
    """The hand-made registrations observed on 2026-11-05, one per runtime."""
    if runtime == "claude":
        return [f"bash $HOME/.claude/hooks/{name}" for name in sync.TRAILER_HOOKS]
    return [f"bash {shlex.quote(str(home / '.codex' / 'hooks' / name))}"
            for name in sync.TRAILER_HOOKS]


@pytest.mark.parametrize("runtime", ["claude", "codex"])
def test_upgrade_replaces_per_runtime_trailer_hooks_with_shared_payload(tmp_path, runtime):
    home = tmp_path / "home"
    unrelated = {"type": "command", "command": "bash /custom/pre-bash.sh", "timeout": 7}
    value = {"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [
        *({"type": "command", "command": c} for c in _per_runtime_trailer_commands(home, runtime)),
        dict(unrelated),
    ]}]}}

    sync._normalize_hooks(value, home, runtime)

    bash = _hook_locations(value)[("PreToolUse", "Bash")]
    assert not any(name in command for name in sync.TRAILER_HOOKS for command in bash)
    shared = [sync._hook_command(home, runtime, name) for name in sync.TRAILER_HOOKS]
    assert [command for command in bash if command in shared] == shared
    assert unrelated in value["hooks"]["PreToolUse"][0]["hooks"]
    once = json.dumps(value)
    sync._normalize_hooks(value, home, runtime)
    assert json.dumps(value) == once


@pytest.mark.parametrize("runtime", ["claude", "codex"])
@pytest.mark.parametrize("variant", [
    "other_runtime", "other_payload", "extra_argument", "unknown_key", "relative_python",
])
def test_trailer_hook_match_preserves_nonmanaged_commands(tmp_path, runtime, variant):
    home = tmp_path / "home"
    arguments = [str(tmp_path / "old/bin/python3.14"), "-I",
                 str(sync._commit_trailers_payload(home)), "hook", "--runtime", runtime,
                 "Co-Authored-By"]
    assert sync._is_managed_hook_command(shlex.join(arguments), home, runtime)
    if variant == "other_runtime":
        arguments[5] = "codex" if runtime == "claude" else "claude"
    elif variant == "other_payload":
        arguments[2] = str(home / "elsewhere" / "agentic-commit-trailers.py")
    elif variant == "extra_argument":
        arguments.append("--extra")
    elif variant == "unknown_key":
        arguments[6] = "Signed-off-by"
    else:
        arguments[0] = "python3"
    assert not sync._is_managed_hook_command(shlex.join(arguments), home, runtime)


def test_installed_trailer_hooks_run_the_shared_payload(tmp_path: Path) -> None:
    home = tmp_path / "home"
    _seed(home)
    for runtime, path in (
        ("claude", home / ".claude" / "settings.json"),
        ("codex", home / ".codex" / "hooks.json"),
    ):
        value = json.loads(path.read_text())
        value["hooks"]["PreToolUse"] = [{"matcher": "Bash", "hooks": [
            {"type": "command", "command": command}
            for command in _per_runtime_trailer_commands(home.resolve(), runtime)
        ]}]
        path.write_text(json.dumps(value))

    assert sync.apply(home)["verification"]["ok"] is True

    installed = sync._commit_trailers_payload(home.resolve())
    assert installed.read_bytes() == sync.COMMIT_TRAILERS_SOURCE.read_bytes()
    assert stat.S_IMODE(installed.stat().st_mode) == 0o600
    payload = json.dumps({"tool_name": "Bash", "hook_event_name": "PreToolUse",
                          "tool_input": {"command": "git commit -m 'feat: x'"}})
    environment = {"HOME": str(home), "PATH": os.environ.get("PATH", ""),
                   "AGENT_CONTINUITY_HOME": str(home / ".agents" / "continuity")}
    for runtime, path, decision in (
        ("claude", home / ".claude" / "settings.json", "ask"),
        ("codex", home / ".codex" / "hooks.json", "deny"),
    ):
        text = path.read_text()
        assert "co-authored-by.sh" not in text and "verify-artefakt.sh" not in text
        bash = _hook_locations(json.loads(text))[("PreToolUse", "Bash")]
        trailer_commands = [c for c in bash if str(installed) in c]
        assert len(trailer_commands) == 2
        for command in trailer_commands:
            result = subprocess.run(["/bin/sh", "-c", command], input=payload,
                                    capture_output=True, text=True, env=environment)
            assert result.returncode == 0, result.stderr
            output = json.loads(result.stdout)["hookSpecificOutput"]
            assert output["permissionDecision"] == decision


def test_codex_active_jobs_moves_to_the_apply_patch_matcher(tmp_path: Path) -> None:
    home = tmp_path / "home"
    guard = {"type": "command", "command": sync._hook_command(home, "codex", "active-jobs-guard.sh")}
    unrelated = {"type": "command", "command": "bash /custom/on-edit.sh"}
    value = {"hooks": {"PreToolUse": [
        {"matcher": "Edit|Write", "hooks": [dict(guard)]},
        {"matcher": "Edit", "hooks": [dict(unrelated)]},
    ]}}

    sync._normalize_hooks(value, home, "codex")

    locations = _hook_locations(value)
    assert ("PreToolUse", "Edit|Write") not in locations
    assert locations[("PreToolUse", "apply_patch|Edit|Write")] == [guard["command"]]
    assert locations[("PreToolUse", "Edit")] == [unrelated["command"]]
    claude = {"hooks": {}}
    sync._normalize_hooks(claude, home, "claude")
    assert ("PreToolUse", "Edit|Write") in _hook_locations(claude)


def test_installed_codex_guard_denies_apply_patch_to_locked_path(tmp_path: Path) -> None:
    home = tmp_path / "home"
    sync.apply(home)
    repo = tmp_path / "repo"
    repo.mkdir()
    continuity = home.resolve() / ".agents" / "continuity"
    from agentic_task.continuity import register_active_job

    register_active_job("training", "live training", [str(repo / "running.py")], root=continuity)
    codex = json.loads((home / ".codex" / "hooks.json").read_text())
    [command] = _hook_locations(codex)[("PreToolUse", "apply_patch|Edit|Write")]
    environment = {"HOME": str(home.resolve()), "PATH": ""}

    def run(path: str) -> subprocess.CompletedProcess[str]:
        payload = {"hook_event_name": "PreToolUse", "tool_name": "apply_patch",
                   "cwd": str(repo), "tool_input": {"command": (
                       f"*** Begin Patch\n*** Update File: {path}\n@@\n-a\n+b\n*** End Patch\n")}}
        return subprocess.run(["/bin/sh", "-c", command], input=json.dumps(payload),
                              capture_output=True, text=True, env=environment)

    locked = run("running.py")
    assert locked.returncode == 0, locked.stderr
    assert json.loads(locked.stdout)["hookSpecificOutput"]["permissionDecision"] == "deny"
    free = run("other.py")
    assert (free.returncode, free.stdout) == (0, "")


@pytest.mark.parametrize("runtime", ["claude", "codex"])
@pytest.mark.parametrize("old_name", ["python", "python3", "python3.14"])
def test_migrate_gate_from_previous_interpreter(tmp_path, runtime, old_name):
    home = tmp_path / "home with spaces"
    # A removed old environment must still be recognized by its generated form.
    old_python = tmp_path / "removed runtime" / "bin" / old_name
    old_command = shlex.join([
        str(old_python), "-I", str(sync._comms_protocol_payload(home)),
        "--hook-runtime", runtime,
    ])
    unrelated = {"type": "command", "command": "bash /custom/audit.sh", "timeout": 7}
    value = {"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [
        {"type": "command", "command": old_command}, dict(unrelated),
    ]}]}}

    sync._normalize_hooks(value, home, runtime)

    entries = value["hooks"]["PreToolUse"][0]["hooks"]
    assert unrelated in entries
    gates = [entry["command"] for entry in entries
             if str(sync._comms_protocol_payload(home)) in entry["command"]]
    assert gates == [sync._hook_command(home, runtime, "comms-merge-gate.py")]
    once = json.dumps(value)
    sync._normalize_hooks(value, home, runtime)
    assert json.dumps(value) == once


@pytest.mark.parametrize("runtime", ["claude", "codex"])
@pytest.mark.parametrize("variant", [
    "other_payload", "other_runtime", "extra_argument", "shell_wrapper",
    "relative_python", "non_python", "shell_suffix", "shell_expansion",
])
def test_previous_interpreter_match_preserves_nonmanaged_commands(tmp_path, runtime, variant):
    home = tmp_path / "home"
    arguments = [str(tmp_path / "old/bin/python3.14"), "-I",
                 str(sync._comms_protocol_payload(home)), "--hook-runtime", runtime]
    if variant == "other_payload":
        arguments[2] = str(home / "other/agentic-comms-protocol.py")
    elif variant == "other_runtime":
        arguments[-1] = "codex" if runtime == "claude" else "claude"
    elif variant == "extra_argument":
        arguments.append("--extra")
    elif variant == "shell_wrapper":
        arguments.insert(0, "sh")
    elif variant == "relative_python":
        arguments[0] = "python3"
    elif variant == "non_python":
        arguments[0] = "/bin/echo"
    elif variant == "shell_expansion":
        arguments[0] = "/old/$RUNTIME/bin/python"
    command = shlex.join(arguments)
    if variant == "shell_suffix":
        command += " && /custom/after.sh"
    elif variant == "shell_expansion":
        command = command.replace(shlex.quote(arguments[0]), arguments[0])
    entry = {"type": "command", "command": command, "timeout": 7}
    value = {"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [dict(entry)]}]}}

    sync._normalize_hooks(value, home, runtime)

    assert entry in value["hooks"]["PreToolUse"][0]["hooks"]


@pytest.mark.parametrize("runtime", ["claude", "codex"])
def test_apply_rolls_back_duplicate_gate_if_normalization_regresses(tmp_path, monkeypatch, runtime):
    home = tmp_path / "home"
    _seed(home)
    config = home / (".claude/settings.json" if runtime == "claude" else ".codex/hooks.json")
    value = json.loads(config.read_text())
    old_command = shlex.join([
        str(tmp_path / "old/bin/python"), "-I", str(sync._comms_protocol_payload(home)),
        "--hook-runtime", runtime,
    ])
    value["hooks"]["PreToolUse"] = [{"matcher": "Bash", "hooks": [
        {"type": "command", "command": old_command},
    ]}]
    original = (json.dumps(value, indent=2) + "\n").encode()
    config.write_bytes(original)
    classifier = sync._is_managed_hook_command
    monkeypatch.setattr(sync, "_is_managed_hook_command", lambda command, home, owner:
                        command != old_command and classifier(command, home, owner))

    with pytest.raises(sync.SyncError, match="provisional post-install verification failed"):
        sync.apply(home)

    assert config.read_bytes() == original
    receipts = home / ".agents/continuity/migration/install-manifests"
    assert not list(receipts.glob("*.json"))


@pytest.mark.parametrize("runtime", ["claude", "codex"])
def test_apply_replaces_old_interpreter_gate_once(tmp_path, runtime):
    home = tmp_path / "home"
    _seed(home)
    config = home / (".claude/settings.json" if runtime == "claude" else ".codex/hooks.json")
    value = json.loads(config.read_text())
    value["hooks"]["PreToolUse"] = [{"matcher": "Bash", "hooks": [{
        "type": "command", "command": shlex.join([
            str(tmp_path / "old/bin/python"), "-I", str(sync._comms_protocol_payload(home)),
            "--hook-runtime", runtime,
        ]),
    }]}]
    config.write_text(json.dumps(value))

    result = sync.apply(home)

    assert result["verification"]["ok"] is True
    assert not any(result["verification"]["gate_configuration_errors"].values())
    after = json.loads(config.read_text())
    payload = str(sync._comms_protocol_payload(home))
    gates = [entry["command"] for group in after["hooks"]["PreToolUse"]
             for entry in group["hooks"] if payload in entry.get("command", "")]
    assert gates == [sync._hook_command(home, runtime, "comms-merge-gate.py")]
    assert sync.apply(home)["status"] == "unchanged"


@pytest.mark.parametrize("runtime", ["claude", "codex"])
def test_disabled_gate_group_cannot_seal(tmp_path, runtime):
    home = tmp_path / "home"
    _seed(home)
    config = home / (".claude/settings.json" if runtime == "claude" else ".codex/hooks.json")
    value = json.loads(config.read_bytes())
    value["hooks"]["PreToolUse"] = [{"matcher": "Bash", "disabled": True, "hooks": [
        {"type": "command", "command": "bash /custom/audit.sh"},
    ]}]
    original = (json.dumps(value) + "\n").encode()
    config.write_bytes(original)
    with pytest.raises(sync.SyncError, match="provisional post-install verification failed"):
        sync.apply(home)
    assert config.read_bytes() == original
    assert not list((home / ".agents/continuity/migration/install-manifests").glob("*.json"))


@pytest.mark.parametrize("runtime", ["claude", "codex"])
@pytest.mark.parametrize("custom", [
    {"type": "prompt", "prompt": "Review the requested action."},
    {"type": "agent", "prompt": "Review the requested action."},
    {"type": "mcp_tool", "server": "scanner", "tool": "scan_patch"},
    {"type": "http", "url": "https://example.test/hook"},
])
def test_unrelated_noncommand_hook_does_not_block_apply(tmp_path, runtime, custom):
    home = tmp_path / "home"
    _seed(home)
    config = home / (".claude/settings.json" if runtime == "claude" else ".codex/hooks.json")
    value = json.loads(config.read_bytes())
    value["hooks"]["PreToolUse"] = [{"matcher": "Bash", "hooks": [custom]}]
    config.write_text(json.dumps(value))
    result = sync.apply(home)
    assert result["verification"]["ok"] is True
    assert result["verification"]["gate_configuration_errors"][runtime] == []
    after = json.loads(config.read_bytes())
    assert any(custom in group["hooks"] for group in after["hooks"]["PreToolUse"])


@pytest.fixture
def installed_inbox_runtime(tmp_path: Path):
    import shutil
    from agentic_task import continuity

    home = tmp_path / "bounded home with ' quote"
    applied = sync.apply(home)
    assert applied["verification"]["ok"] is True
    root = home / ".agents" / "continuity"
    git = shutil.which("git")
    assert git is not None
    git = str(Path(git).resolve())
    repo = tmp_path / "synthetic-repository"
    subprocess.run([git, "init", "-q", "-b", "main", str(repo)], check=True)
    transcript = tmp_path / "synthetic-transcript.jsonl"
    transcript.write_text("")
    payload = {
        "session_id": "bounded-installed-receiver",
        "cwd": str(repo),
        "hook_event_name": "PreToolUse",
        "transcript_path": str(transcript),
    }
    wrapper = home / ".agents" / "bin" / "agentic-continuity"
    installed = home / ".agents" / "lib" / "agentic-continuity.py"
    assert installed.read_bytes() == sync.CONTINUITY_SOURCE.read_bytes()
    assert hashlib.sha256(installed.read_bytes()).digest() == hashlib.sha256(
        sync.CONTINUITY_SOURCE.read_bytes()
    ).digest()
    assert shlex.quote(str(sync._bound_python())) in wrapper.read_text()
    assert " -I " in wrapper.read_text()
    settings_paths = {
        "claude": home / ".claude" / "settings.json",
        "codex": home / ".codex" / "hooks.json",
    }
    configuration = {p: p.read_bytes() for p in (*settings_paths.values(), wrapper, installed)}

    def command(operation, runtime):
        settings = json.loads(settings_paths[runtime].read_text())
        expected = (
            shlex.split(sync._hook_command(home, runtime, "comms-merge-gate.py"))
            if operation == "merge-gate"
            else [str(wrapper), "hook", "--runtime", runtime, operation]
        )
        found = {
            entry["command"]
            for groups in settings["hooks"].values()
            for group in groups
            for entry in group["hooks"]
            if shlex.split(entry.get("command", ""))
            == expected
        }
        assert len(found) == 1, (operation, runtime, found)
        return found.pop()

    def invoke(operation, *, data=None, mode="bounded", runtime="claude", with_git=False):
        environment = {"HOME": str(home), "PATH": "", "AGENT_CONTINUITY_HOME": str(root)}
        if mode is not None:
            environment["AGENTIC_CONTINUITY_CLAUDE_INBOX_MODE"] = mode
        if with_git:
            environment["AGENTIC_GIT_EXECUTABLE"] = git
        value = payload if data is None else data
        result = subprocess.run(
            ["/bin/sh", "-c", command(operation, runtime)],
            input=json.dumps(value) if isinstance(value, dict) else value,
            env=environment, capture_output=True, text=True, timeout=10,
        )
        for path, original in configuration.items():
            assert path.read_bytes() == original
        return result

    def send(body="synthetic bounded message", runtime="codex"):
        def forbidden_wake(*args, **kwargs):
            raise AssertionError("test must not invoke an external native runtime")

        return continuity.send_message(
            repo, runtime, "synthetic-sender", body, root=root,
            codex_executable=tmp_path / "no-native-codex", wake_runner=forbidden_wake,
        )

    return home, root, repo, transcript, payload, invoke, send


def _installed_inbox_tree(root: Path):
    return {
        str(path.relative_to(root)): (
            stat.S_IMODE(path.stat().st_mode), path.read_bytes() if path.is_file() else None
        )
        for path in sorted(root.rglob("*"))
    }


@pytest.mark.parametrize("state", ["empty", "malformed"])
def test_installed_bounded_inbox_needs_no_git_or_state_access(installed_inbox_runtime, state):
    _, root, _, _, _, invoke, _ = installed_inbox_runtime
    if state == "malformed":
        for name in ("malformed.jsonl", ".seen/broken.json", ".wake/broken.json"):
            path = root / "session-inbox" / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"not JSON\n")
    before = _installed_inbox_tree(root)
    # A non-repository cwd and absent Git are deliberate: bounded entry points
    # must return before even resolving the repository or state identity.
    payload = {"session_id": "receiver", "cwd": "/missing/synthetic-repository"}
    for operation in ("inbox", "inbox-ack", "inbox-wake"):
        for active in (False, True):
            result = invoke(operation, data={**payload, "stop_hook_active": active})
            assert (result.returncode, result.stdout, result.stderr) == (0, "", "")
            assert _installed_inbox_tree(root) == before


def test_installed_bounded_inbox_preserves_receipts_and_rearms(installed_inbox_runtime):
    _, root, _, transcript, _, invoke, send = installed_inbox_runtime
    first = send("first synthetic message")
    offered = invoke("inbox", mode="interactive", with_git=True)
    assert offered.returncode == 0, offered.stderr
    context = json.loads(offered.stdout)["hookSpecificOutput"]["additionalContext"]
    assert "first synthetic message" in context
    transcript.write_text(context)
    first_wake = invoke("inbox-wake", mode="interactive", with_git=True)
    assert first_wake.returncode == 2
    assert "first synthetic message" not in first_wake.stderr
    second = send("second synthetic message")
    before = _installed_inbox_tree(root)
    cursors = list((root / "session-inbox" / ".seen").glob("*.json"))
    assert len(cursors) == 1
    cursor = json.loads(cursors[0].read_text())
    assert first["message"]["id"] in cursor["pending"]
    assert first["message"]["id"] not in cursor["seen"]
    for operation in ("inbox", "inbox-ack", "inbox-wake"):
        result = invoke(operation)
        assert (result.returncode, result.stdout, result.stderr) == (0, "", "")
        assert _installed_inbox_tree(root) == before
    resumed = invoke("inbox", mode=None, with_git=True)
    assert resumed.returncode == 0, resumed.stderr
    resumed_context = json.loads(resumed.stdout)["hookSpecificOutput"]["additionalContext"]
    assert "second synthetic message" in resumed_context
    assert "first synthetic message" not in resumed_context
    cursor = json.loads(cursors[0].read_text())
    assert first["message"]["id"] in cursor["seen"]
    assert second["message"]["id"] in cursor["pending"]
    rearmed = invoke("inbox-wake", mode=None, with_git=True)
    assert rearmed.returncode == 2
    assert "second synthetic message" not in rearmed.stderr
    assert "1 new record(s)" in rearmed.stderr
    with transcript.open("a") as stream:
        stream.write(resumed_context)
    acknowledged = invoke("inbox-ack", mode="interactive", with_git=True)
    assert acknowledged.returncode == 0, acknowledged.stderr
    assert second["message"]["id"] in json.loads(cursors[0].read_text())["seen"]


@pytest.mark.parametrize("mode", ["", "Bounded", "bounded ", "invalid-sensitive-value"])
def test_installed_invalid_inbox_mode_is_advisory_and_preserves_state(
    installed_inbox_runtime, mode
):
    _, root, _, _, _, invoke, send = installed_inbox_runtime
    send()
    before = _installed_inbox_tree(root)
    for operation in ("inbox", "inbox-ack", "inbox-wake"):
        result = invoke(operation, mode=mode)
        assert result.returncode == 0
        assert "AGENTIC_CONTINUITY_CLAUDE_INBOX_MODE" in result.stdout + result.stderr
        assert "interactive" in result.stdout + result.stderr
        assert "bounded" in result.stdout + result.stderr
        assert "invalid-sensitive-value" not in result.stdout + result.stderr
        assert "UNTRUSTED-INBOX" not in result.stdout + result.stderr
        assert _installed_inbox_tree(root) == before
    malformed = invoke("inbox", mode="bounded", data="{broken")
    assert malformed.returncode == 0
    assert malformed.stdout + malformed.stderr
    assert _installed_inbox_tree(root) == before


@pytest.mark.parametrize("mode", ["bounded", "invalid"])
def test_installed_claude_mode_preserves_codex_delivery_and_safety(
    installed_inbox_runtime, mode
):
    from agentic_task import continuity

    _, root, repo, transcript, payload, invoke, send = installed_inbox_runtime
    sent = send("synthetic Codex control", runtime="claude")
    offered = invoke("inbox", runtime="codex", mode=mode, with_git=True)
    assert offered.returncode == 0, offered.stderr
    context = json.loads(offered.stdout)["hookSpecificOutput"]["additionalContext"]
    assert "synthetic Codex control" in context
    assert "AGENTIC_CONTINUITY_CLAUDE_INBOX_MODE" not in context
    transcript.write_text(context)
    ack = invoke("inbox-ack", runtime="codex", mode=mode, with_git=True)
    assert ack.returncode == 0, ack.stderr
    cursor = next((root / "session-inbox" / ".seen").glob("*.json"))
    assert sent["message"]["id"] in json.loads(cursor.read_text())["seen"]
    protected = repo / "running.py"
    protected.write_bytes(b"synthetic running source\n")
    continuity.register_active_job("synthetic-job", "test only", [str(protected)], root=root)
    guarded = invoke("active-jobs", mode=mode, data={
        **payload, "tool_name": "Write", "tool_input": {"file_path": str(protected)},
    })
    assert guarded.returncode == 0, guarded.stderr
    assert json.loads(guarded.stdout)["hookSpecificOutput"]["permissionDecision"] == "ask"
    assert protected.read_bytes() == b"synthetic running source\n"
    malformed = invoke("active-jobs", mode=mode, data="{broken")
    assert malformed.returncode == 0
    assert json.loads(malformed.stdout)["hookSpecificOutput"]["permissionDecision"] == "ask"
    merge = invoke("merge-gate", mode=mode, data={
        "hook_event_name": "PreToolUse", "tool_input": {"command": "gh pr merge 47"},
    })
    assert merge.returncode == 0, merge.stderr
    assert json.loads(merge.stdout)["hookSpecificOutput"]["permissionDecision"] == "deny"
    snapshot = invoke("snapshot", mode=mode, with_git=True, data={
        **payload, "hook_event_name": "Stop",
    })
    assert snapshot.returncode == 0, snapshot.stderr
    assert list((root / "session-snapshots").rglob("*.md"))


def test_trailer_hooks_share_the_bound_release_interpreter(tmp_path: Path) -> None:
    # Owner decision 2026-11-05: the trailer hooks run on the interpreter of
    # the toolkit release environment that ran the installer, as the
    # continuity launcher and the merge gate do, never on a PATH python3.
    # Re-running the installer under a newer release moves all of them.
    home = tmp_path / "home"
    sync.apply(home)
    bound = str(sync._bound_python())
    wrapper = (home / ".agents" / "bin" / "agentic-continuity").read_text()
    assert shlex.quote(bound) in wrapper
    for path in (home / ".claude" / "settings.json", home / ".codex" / "hooks.json"):
        bash = _hook_locations(json.loads(path.read_text()))[("PreToolUse", "Bash")]
        python_hooks = [
            shlex.split(command) for command in bash
            if "agentic-commit-trailers.py" in command or "agentic-comms-protocol.py" in command
        ]
        assert len(python_hooks) == 3
        assert {words[0] for words in python_hooks} == {bound}
        assert all(words[1] == "-I" for words in python_hooks)
        assert all(Path(shlex.split(command)[0]).is_absolute() for command in bash)
