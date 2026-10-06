#!/usr/bin/env python3
"""Plan, apply, and verify the shared Claude/Codex continuity installation."""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tomllib
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence

from agentic_task.continuity_migration import (
    _atomic_write_migration_file,
    _atomic_write_trusted_migration_file,
    _capture_provisional_migration_evidence,
    _exclusive_write_migration_file,
    _migration_evidence_bytes,
    _prepare_migration_evidence_stores,
    _read_regular_migration_file,
    _unlink_migration_file,
    migration_plan,
    verify_install,
)
from agentic_task.runtime_doctor import _gate_configuration


REPO_ROOT = Path(__file__).resolve().parents[1]
SKILLS_ROOT = REPO_ROOT / "skills"
CONTINUITY_SOURCE = REPO_ROOT / "src" / "agentic_task" / "continuity.py"
COMMS_PROTOCOL_SOURCE = REPO_ROOT / "src" / "agentic_task" / "comms_protocol.py"
BLOCK_START = "<!-- multi-agentic:multimodel-continuity:start -->"
BLOCK_END = "<!-- multi-agentic:multimodel-continuity:end -->"
CODEX_WRITABLE_ROOT_MARKER = "# multi-agentic:multimodel-continuity writable root"
HOOK_COMMANDS = {
    "active-jobs-guard.sh": "active-jobs",
    "cadence-reminder.sh": "cadence",
    "checkpoint-pattern-scan.sh": "checkpoint-index",
    "comms-merge-gate.py": "merge-gate",
    "concurrent-session-warn.sh": "concurrent",
    "post-compact-anchor.sh": "post-compact",
    "pre-compact-warn.sh": "pre-compact",
    "session-inbox-ack.sh": "inbox-ack",
    "session-inbox-surface.sh": "inbox",
    "session-inbox-wake.sh": "inbox-wake",
    "session-snapshot.sh": "snapshot",
}
HOOK_REGISTRATIONS = (
    ("PreToolUse", "Bash", "cadence-reminder.sh"),
    ("PreToolUse", "Bash", "pre-compact-warn.sh"),
    ("PreToolUse", "Bash", "session-inbox-surface.sh"),
    ("PreToolUse", "Bash", "comms-merge-gate.py"),
    ("PreToolUse", "Edit|Write", "active-jobs-guard.sh"),
    ("PostToolUse", "Write", "checkpoint-pattern-scan.sh"),
    ("SessionStart", None, "concurrent-session-warn.sh"),
    ("SessionStart", None, "session-inbox-surface.sh"),
    ("SessionStart", "compact", "post-compact-anchor.sh"),
    ("Stop", None, "session-inbox-ack.sh"),
    ("Stop", None, "session-snapshot.sh"),
    ("SessionEnd", None, "session-inbox-ack.sh"),
    ("SessionEnd", None, "session-snapshot.sh"),
)
CLAUDE_WAKE_REGISTRATION = ("Stop", None, "session-inbox-wake.sh")
CLAUDE_WAKE_TIMEOUT_SECONDS = 24 * 60 * 60
MANAGED_SKILLS = ("checkpoint", "recall", "tell", "handoff")
GLOBAL_BLOCK = """## Shared multimodel continuity

Claude, Codex, and future runtimes use one canonical personal state root:
`~/.agents/continuity/`. New checkpoints, mechanical snapshots, active-session
records, active-job locks, and live inbox messages must never be written to
vendor-specific state directories. Those legacy directories are read-only
migration sources.

Shared skills live at `~/.agents/skills/`; runtime skill locations are adapters
to that source. Durable cross-machine transfer uses immutable, validated
`.agents/handoffs/<task-id>/*.json` in the repository. Never use one mutable
`LATEST.md` checkpoint because concurrent tasks and worktrees race on it.

Register running-code locks with `~/.agents/bin/agentic-continuity active-job`
so both runtimes enforce the same read-only guard.

Local `tell` messages are pushed through runtime-supported wake surfaces when
available (Claude `asyncRewake`, Codex `queue`). Wake payloads are pointers and
remain unauthenticated, untrusted coordination data. GitHub refs, reviews, and
checks remain the durable authority for claims, approvals, and merges.

After this block changes, start a new runtime session: instruction and hook
configuration is loaded at session start and must not be assumed to hot-reload.
"""


class SyncError(RuntimeError):
    """A safe multimodel installer failure."""


def _sha256(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def _atomic_write(path: Path, content: bytes, *, mode: int = 0o600) -> None:
    _atomic_write_migration_file(path, content, mode=mode)


def _managed_block(content: str) -> str:
    fragment = f"{BLOCK_START}\n{GLOBAL_BLOCK.rstrip()}\n{BLOCK_END}"
    if BLOCK_START in content or BLOCK_END in content:
        if content.count(BLOCK_START) != 1 or content.count(BLOCK_END) != 1:
            raise SyncError("global instruction file has malformed continuity markers")
        start = content.index(BLOCK_START)
        end = content.index(BLOCK_END, start) + len(BLOCK_END)
        return content[:start] + fragment + content[end:]
    separator = "" if not content else ("\n" if content.endswith("\n") else "\n\n")
    return content + separator + fragment + "\n"


def _load_json(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SyncError(f"invalid JSON configuration: {path}") from exc
    if not isinstance(value, dict):
        raise SyncError(f"JSON configuration must be an object: {path}")
    return value


def _hook_command(home: Path, runtime: str, hook_name: str) -> str:
    if hook_name == "comms-merge-gate.py":
        interpreter = shlex.quote(str(_bound_python()))
        payload = shlex.quote(str(_comms_protocol_payload(home)))
        return f"{interpreter} -I {payload} --hook-runtime {shlex.quote(runtime)}"
    executable = home / ".agents" / "bin" / "agentic-continuity"
    return (
        f"{shlex.quote(str(executable))} hook --runtime {shlex.quote(runtime)} "
        f"{shlex.quote(HOOK_COMMANDS[hook_name])}"
    )


def _bound_python() -> Path:
    """Return the exact interpreter that reviewed and runs this installer."""
    executable = Path(sys.executable)
    if not executable.is_absolute():
        raise SyncError("installer Python interpreter is not an absolute path")
    try:
        metadata = executable.stat()
    except OSError as exc:
        raise SyncError(f"installer Python interpreter is unavailable: {executable}") from exc
    if not stat.S_ISREG(metadata.st_mode) or not os.access(executable, os.X_OK):
        raise SyncError(f"installer Python interpreter is not executable: {executable}")
    # Preserve the venv launcher path instead of resolving its symlink. Python
    # uses that path to select the reviewed environment's site-packages.
    return executable


def _continuity_payload(home: Path) -> Path:
    return home / ".agents" / "lib" / "agentic-continuity.py"


def _comms_protocol_payload(home: Path) -> Path:
    return home / ".agents" / "lib" / "agentic-comms-protocol.py"


def _continuity_wrapper(home: Path) -> bytes:
    interpreter = shlex.quote(str(_bound_python()))
    payload = shlex.quote(str(_continuity_payload(home)))
    return (
        "#!/bin/sh\n"
        "# Managed launcher bound to the interpreter that ran the installer.\n"
        f'exec {interpreter} -I {payload} "$@"\n'
    ).encode()


def _legacy_managed_hook(command: str, home: Path, runtime: str) -> bool:
    """Recognize only a complete legacy launcher, never incidental text."""
    try:
        arguments = shlex.split(command)
    except ValueError:
        return False
    interpreters = {"bash", "sh", "python", "python3"}
    interpreters |= {f"{directory}/{name}" for directory in ("/bin", "/usr/bin")
                     for name in tuple(interpreters)}
    if len(arguments) == 2 and arguments[0] in interpreters:
        arguments = arguments[1:]
    if len(arguments) != 1:
        return False
    adapters = {f".{runtime}"}
    if runtime == "codex":
        adapters.add(".Codex")
    script = arguments[0]
    if script.startswith(("~/", "$HOME/", "${HOME}/")):
        # shlex removes quotes but does not model shell expansion. A quoted
        # tilde or single-quoted variable denotes a different literal path.
        forms = [script]
        if not script.startswith("~/"):
            forms.append('"' + script + '"')
        raw = command.strip()
        if not any(
            raw.endswith(form) and raw[:-len(form)].strip() in ({""} | interpreters)
            for form in forms
        ):
            return False
    return script in {
        f"{prefix}/{adapter}/hooks/{filename}"
        for prefix in (str(home), "~", "$HOME", "${HOME}")
        for adapter in adapters
        for filename in HOOK_COMMANDS
    }


def _is_managed_hook_command(command: str, home: Path, runtime: str) -> bool:
    if _legacy_managed_hook(command, home, runtime):
        return True
    executable = str(home / ".agents" / "bin" / "agentic-continuity")
    try:
        arguments = shlex.split(command)
    except ValueError:
        return False
    # The installer owns this exact isolated payload invocation across Python
    # upgrades. The previous environment may already have been removed. Match
    # only our emitted shell form, not wrappers, expansions or incidental text.
    if (
        len(arguments) == 5
        and Path(arguments[0]).is_absolute()
        and re.fullmatch(r"python(?:[0-9]+(?:\.[0-9]+)*)?", Path(arguments[0]).name)
        and arguments[1:] == ["-I", str(_comms_protocol_payload(home)), "--hook-runtime", runtime]
        and command == shlex.join(arguments)
    ):
        return True
    return (
        len(arguments) == 5
        and arguments[0] == executable
        and arguments[1:4] == ["hook", "--runtime", runtime]
        and arguments[4] in HOOK_COMMANDS.values()
    )


def _normalize_hooks(value: dict[str, Any], home: Path, runtime: str) -> None:
    hooks = value.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        raise SyncError(f"{runtime} hooks config must be an object")

    for event, groups in hooks.items():
        if not isinstance(groups, list):
            raise SyncError(f"{runtime} hook event {event} must be a list")
        retained = []
        for group in groups:
            if not isinstance(group, dict):
                raise SyncError(f"{runtime} hook group must be an object")
            entries = group.get("hooks", [])
            if not isinstance(entries, list):
                raise SyncError(f"{runtime} hook entries must be a list")
            group["hooks"] = [
                entry
                for entry in entries
                if not (
                    isinstance(entry, dict)
                    and isinstance(entry.get("command"), str)
                    and _is_managed_hook_command(entry["command"], home, runtime)
                )
            ]
            # Remove groups emptied by managed-hook migration, including the
            # previous independent wake group. Preserve unrelated empty groups.
            if group["hooks"] or not entries:
                retained.append(group)
        groups[:] = retained

    for event, matcher, hook_name in HOOK_REGISTRATIONS:
        groups = hooks.setdefault(event, [])
        matching = next(
            (
                group
                for group in groups
                if isinstance(group, dict) and group.get("matcher") == matcher
            ),
            None,
        )
        if matching is None:
            matching = {"hooks": []}
            if matcher is not None:
                matching["matcher"] = matcher
            groups.append(matching)
        matching["hooks"].append(
            {
                "type": "command",
                "command": _hook_command(home, runtime, hook_name),
            }
        )
    if runtime == "claude":
        event, matcher, hook_name = CLAUDE_WAKE_REGISTRATION
        groups = hooks.setdefault(event, [])
        # Keep the long-lived asynchronous command out of synchronous
        # snapshot/ack and user Stop groups. The next normalization removes
        # this managed-only group before rebuilding it, so this is idempotent.
        group: dict[str, Any] = {"hooks": [{
            "type": "command",
            "command": _hook_command(home, runtime, hook_name),
            "asyncRewake": True,
            "timeout": CLAUDE_WAKE_TIMEOUT_SECONDS,
        }]}
        if matcher is not None:
            group["matcher"] = matcher
        groups.append(group)


def _claude_settings(home: Path) -> bytes:
    path = home / ".claude" / "settings.json"
    value = _load_json(path)
    permissions = value.setdefault("permissions", {})
    if not isinstance(permissions, dict):
        raise SyncError("Claude permissions config must be an object")
    directories = permissions.setdefault("additionalDirectories", [])
    if not isinstance(directories, list) or not all(isinstance(item, str) for item in directories):
        raise SyncError("Claude additionalDirectories must be a string list")
    legacy = {
        str(home / ".claude" / "checkpoints"),
        str(home / ".claude" / "session-snapshots"),
        str(home / ".claude" / "session-inbox"),
        str(home / ".claude" / "active-sessions"),
        str(home / ".claude" / "active-jobs"),
        str(home / ".agents"),
    }
    directories[:] = [item for item in directories if item not in legacy]
    for canonical in (
        str(home / ".agents" / "continuity"),
        str(home / ".agents" / "skills"),
    ):
        if canonical not in directories:
            directories.append(canonical)
    _normalize_hooks(value, home, "claude")
    return (json.dumps(value, indent=2, ensure_ascii=False) + "\n").encode()


def _codex_hooks(home: Path) -> bytes:
    path = home / ".codex" / "hooks.json"
    value = _load_json(path)
    _normalize_hooks(value, home, "codex")
    return (json.dumps(value, indent=2, ensure_ascii=False) + "\n").encode()


def _toml_assignment_end(lines: list[str], start: int) -> int:
    """Return the exclusive line end for one TOML array assignment."""
    seen_array = False
    depth = 0
    quote = ""
    escaped = False
    for index in range(start, len(lines)):
        comment = False
        for character in lines[index].split("=", 1)[-1] if index == start else lines[index]:
            if comment:
                continue
            if quote:
                if quote == '"' and escaped:
                    escaped = False
                elif quote == '"' and character == "\\":
                    escaped = True
                elif character == quote:
                    quote = ""
                continue
            if character == "#":
                comment = True
            elif character in {'"', "'"}:
                quote = character
            elif character == "[":
                seen_array = True
                depth += 1
            elif character == "]":
                depth -= 1
                if seen_array and depth == 0:
                    return index + 1
        if seen_array and depth < 0:
            break
    raise SyncError("Codex writable_roots must be a TOML array")


def _codex_config(home: Path) -> bytes:
    """Replace legacy continuity roots without reserializing user config."""
    path = home / ".codex" / "config.toml"
    content = path.read_text(encoding="utf-8") if path.exists() else ""
    try:
        value = tomllib.loads(content)
    except tomllib.TOMLDecodeError as exc:
        raise SyncError(f"invalid TOML configuration: {path}") from exc
    sandbox = value.get("sandbox_workspace_write", {})
    if not isinstance(sandbox, dict):
        raise SyncError("Codex sandbox_workspace_write config must be a table")
    roots = sandbox.get("writable_roots", [])
    if not isinstance(roots, list) or not all(isinstance(item, str) for item in roots):
        raise SyncError("Codex sandbox_workspace_write.writable_roots must be a string list")
    canonical = str(home / ".agents" / "continuity")
    legacy = {
        str(home / ".codex" / "checkpoints"),
        str(home / ".codex" / "session-snapshots"),
        str(home / ".codex" / "session-inbox"),
        str(home / ".codex" / "active-sessions"),
        str(home / ".codex" / "active-jobs"),
        str(home / ".Codex" / "checkpoints"),
        str(home / ".Codex" / "session-snapshots"),
        str(home / ".Codex" / "session-inbox"),
        str(home / ".Codex" / "active-sessions"),
        str(home / ".Codex" / "active-jobs"),
    }
    merged = [item for item in roots if item not in legacy]
    if canonical not in merged:
        merged.append(canonical)
    assignment = "writable_roots = [" + ", ".join(json.dumps(item) for item in merged) + "]\n"
    dotted_assignment = "sandbox_workspace_write." + assignment
    lines = content.splitlines(keepends=True)

    section_start: int | None = None
    section_end = len(lines)
    for index, line in enumerate(lines):
        if line.strip().split("#", 1)[0].strip() == "[sandbox_workspace_write]":
            section_start = index
            continue
        if section_start is not None and index > section_start and line.lstrip().startswith("["):
            section_end = index
            break

    if section_start is not None:
        for index in range(section_start + 1, section_end):
            if re.match(r"^\s*writable_roots\s*=", lines[index]):
                end = _toml_assignment_end(lines, index)
                indent = lines[index][: len(lines[index]) - len(lines[index].lstrip())]
                lines[index:end] = [indent + assignment]
                break
        else:
            lines[section_start + 1 : section_start + 1] = [
                CODEX_WRITABLE_ROOT_MARKER + "\n",
                assignment,
            ]
    else:
        for index, line in enumerate(lines):
            if re.match(r"^\s*sandbox_workspace_write\.writable_roots\s*=", line):
                end = _toml_assignment_end(lines, index)
                indent = line[: len(line) - len(line.lstrip())]
                lines[index:end] = [indent + dotted_assignment]
                break
        else:
            if sandbox:
                raise SyncError(
                    "unsupported inline sandbox_workspace_write TOML; convert it to a table first"
                )
            separator = "" if not lines or lines[-1].endswith("\n") else "\n"
            if lines and any(line.strip() for line in lines):
                lines.extend([separator, "\n"] if separator else ["\n"])
            lines.extend(
                [
                    CODEX_WRITABLE_ROOT_MARKER + "\n",
                    "[sandbox_workspace_write]\n",
                    assignment,
                ]
            )
    rendered = "".join(lines)
    try:
        parsed = tomllib.loads(rendered)
    except tomllib.TOMLDecodeError as exc:  # pragma: no cover - defensive invariant
        raise SyncError("generated Codex TOML is invalid") from exc
    if canonical not in parsed["sandbox_workspace_write"]["writable_roots"]:
        raise SyncError("generated Codex TOML omitted the continuity writable root")
    return rendered.encode()


def _skill_sources() -> dict[str, bytes]:
    result: dict[str, bytes] = {}
    for name in MANAGED_SKILLS:
        path = SKILLS_ROOT / name / "SKILL.md"
        if not path.is_file():
            raise SyncError(f"canonical skill is missing: {name}")
        result[name] = path.read_bytes()
    return result


def _active_job_adapter(home: Path) -> bytes:
    executable = shlex.quote(str(home / ".agents" / "bin" / "agentic-continuity"))
    return (
        "#!/bin/sh\n"
        "# Managed runtime adapter; state lives in ~/.agents/continuity/active-jobs.\n"
        f'exec {executable} active-job "$@"\n'
    ).encode()


def _desired_files(home: Path) -> dict[Path, tuple[bytes, int]]:
    desired: dict[Path, tuple[bytes, int]] = {
        home / ".agents" / "bin" / "agentic-continuity": (
            _continuity_wrapper(home),
            0o700,
        ),
        _continuity_payload(home): (CONTINUITY_SOURCE.read_bytes(), 0o600),
        _comms_protocol_payload(home): (COMMS_PROTOCOL_SOURCE.read_bytes(), 0o600),
        home / ".claude" / "settings.json": (_claude_settings(home), 0o600),
        home / ".codex" / "hooks.json": (_codex_hooks(home), 0o600),
        home / ".codex" / "config.toml": (_codex_config(home), 0o600),
        home / ".claude" / "scripts" / "lock-job.sh": (
            _active_job_adapter(home),
            0o700,
        ),
        home / ".codex" / "scripts" / "lock-job.sh": (
            _active_job_adapter(home),
            0o700,
        ),
    }
    for name, content in _skill_sources().items():
        desired[home / ".agents" / "skills" / name / "SKILL.md"] = (content, 0o600)
    for path in (home / ".claude" / "CLAUDE.md", home / ".codex" / "AGENTS.md"):
        content = path.read_text(encoding="utf-8") if path.exists() else ""
        desired[path] = (_managed_block(content).encode(), 0o600)
    return desired


def _backup(path: Path, home: Path, backup_root: Path) -> dict[str, str] | None:
    if not os.path.lexists(path):
        return None
    try:
        relative = path.relative_to(home)
    except ValueError as exc:
        raise SyncError(f"refuse backup outside selected home: {path}") from exc
    destination = backup_root / relative
    destination.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        marker = destination.with_suffix(destination.suffix + ".symlink")
        marker.write_text(os.readlink(path))
        return {"path": str(marker), "kind": "symlink"}
    if path.is_dir():
        shutil.copytree(path, destination, symlinks=True)
        kind = "directory"
    else:
        shutil.copy2(path, destination)
        kind = "file"
    return {"path": str(destination), "kind": kind}


def _preflight_target(
    path: Path,
    home: Path,
    *,
    allow_leaf_symlink: bool = False,
) -> None:
    try:
        relative = path.relative_to(home)
    except ValueError as exc:
        raise SyncError(f"refuse target outside selected home: {path}") from exc
    current = home
    for component in relative.parts[:-1]:
        current = current / component
        try:
            metadata = current.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(metadata.st_mode):
            raise SyncError(f"refuse symlinked parent in install path: {current}")
        if not stat.S_ISDIR(metadata.st_mode):
            raise SyncError(f"install parent is not a directory: {current}")
    try:
        leaf = path.lstat()
    except FileNotFoundError:
        return
    if stat.S_ISLNK(leaf.st_mode) and not allow_leaf_symlink:
        raise SyncError(f"refuse symlink at managed file path: {path}")


def _preflight_install(
    home: Path,
    desired: dict[Path, tuple[bytes, int]],
) -> None:
    for path in desired:
        _preflight_target(path, home)
    for name in MANAGED_SKILLS:
        _preflight_target(
            home / ".claude" / "skills" / name,
            home,
            allow_leaf_symlink=True,
        )
    continuity = home / ".agents" / "continuity"
    for relative in (
        "checkpoints/README.md",
        "checkpoints/TEMPLATE.md",
        "migration/manifests/.preflight",
        "migration/backups/.preflight",
        "migration/transactions/.preflight",
        "migration/install-manifests/.preflight",
    ):
        _preflight_target(continuity / relative, home)
    migration = migration_plan(home, apply=False)
    for entry in migration["entries"]:
        _preflight_target(Path(entry["target"]), home)


def _remove_path(path: Path) -> None:
    if not os.path.lexists(path):
        return
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    else:
        path.unlink()


def _restore(path: Path, backup: dict[str, str] | None) -> None:
    _remove_path(path)
    if backup is None:
        return
    source = Path(backup["path"])
    path.parent.mkdir(parents=True, exist_ok=True)
    if backup["kind"] == "symlink":
        path.symlink_to(source.read_text())
    elif backup["kind"] == "directory":
        shutil.copytree(source, path, symlinks=True)
    else:
        shutil.copy2(source, path)


def _journal_write(path: Path, value: dict[str, Any], *, mode: int = 0o600) -> None:
    _atomic_write_trusted_migration_file(
        path,
        (json.dumps(value, indent=2, sort_keys=True) + "\n").encode(),
        mode=mode,
    )


def _revoke_complete_transaction(
    path: Path,
    *,
    home: Path,
    receipt: Path,
    error: BaseException,
) -> None:
    """Persist revocation without sharing the mutable journal write path."""
    value = {
        "schema_version": "1",
        "evidence_protocol": "migration-evidence-v2",
        "status": "finalization_failed",
        "home": str(home),
        "transaction": str(path),
        "receipt": str(receipt),
        "invalidated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "error": str(error),
    }
    _atomic_write_trusted_migration_file(
        path,
        (json.dumps(value, indent=2, sort_keys=True) + "\n").encode(),
        mode=0o400,
    )


def _same_file(path: Path, content: bytes, mode: int) -> bool:
    try:
        metadata = path.stat()
        return (
            path.is_file()
            and not path.is_symlink()
            and path.read_bytes() == content
            and stat.S_IMODE(metadata.st_mode) == mode
        )
    except OSError:
        return False


def plan(home: Path) -> dict[str, Any]:
    home = home.expanduser().resolve()
    actions: list[dict[str, Any]] = []
    for path, (content, mode) in _desired_files(home).items():
        if not _same_file(path, content, mode):
            actions.append(
                {
                    "action": "write",
                    "path": str(path),
                    "sha256": _sha256(content),
                    "mode": oct(mode),
                }
            )
    canonical_skills = _skill_sources()
    for name in canonical_skills:
        adapter = home / ".claude" / "skills" / name
        target = home / ".agents" / "skills" / name
        if not adapter.is_symlink() or adapter.resolve() != target.resolve():
            actions.append({"action": "symlink", "path": str(adapter), "target": str(target)})
    migration = migration_plan(home, apply=False)
    return {
        "schema_version": "1",
        "mode": "dry-run",
        "home": str(home),
        "actions": actions,
        "migration_entries": len(migration["entries"]),
    }


def apply(home: Path) -> dict[str, Any]:
    home = home.expanduser().resolve()
    desired = _desired_files(home)
    _preflight_install(home, desired)
    preview = plan(home)
    _prepare_migration_evidence_stores(home)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
    backup_root = home / ".agents" / "continuity" / "migration" / "backups" / stamp
    transaction_path = (
        home / ".agents" / "continuity" / "migration" / "transactions" / f"{stamp}.json"
    )
    manifest_path = (
        home / ".agents" / "continuity" / "migration" / "install-manifests" / f"{stamp}.json"
    )
    journal: list[dict[str, Any]] = []
    has_install_actions = bool(preview["actions"])
    started_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    transaction: dict[str, Any] = {
        "schema_version": "1",
        "status": "in_progress",
        "started_at": started_at,
        "home": str(home),
        "actions": journal,
    }
    _journal_write(transaction_path, transaction)
    migration: dict[str, Any] = {}
    migration_started = False
    transaction_sealed = False
    finalizing = False
    try:
        migration_started = True
        migration = migration_plan(home, apply=True)
        copy_only_migration = {
            "status": "retained",
            "changed": bool(migration.get("changed", False)),
            "manifest": migration.get("manifest"),
            "entries": len(migration.get("entries", [])),
        }
        transaction["copy_only_migration"] = copy_only_migration
        _journal_write(transaction_path, transaction)
        if not has_install_actions and not migration.get("changed", False):
            verified = verify(home)
            if verified["ok"] and verified.get("sealed_migration_evidence") is True:
                _unlink_migration_file(transaction_path)
                return {
                    **preview,
                    "mode": "apply",
                    "status": "unchanged",
                    "install_manifest": None,
                    "migration_manifest": None,
                    "verification": verified,
                }

        for path, (content, mode) in desired.items():
            if _same_file(path, content, mode):
                continue
            backup = _backup(path, home, backup_root)
            entry: dict[str, Any] = {
                "action": "write",
                "path": str(path),
                "backup": backup,
                "sha256": _sha256(content),
                "mode": oct(mode),
                "status": "backed_up",
            }
            journal.append(entry)
            _journal_write(transaction_path, transaction)
            _atomic_write(path, content, mode=mode)
            entry["status"] = "applied"
            _journal_write(transaction_path, transaction)
        for name in _skill_sources():
            adapter = home / ".claude" / "skills" / name
            target = home / ".agents" / "skills" / name
            if adapter.is_symlink() and adapter.resolve() == target.resolve():
                continue
            backup = _backup(adapter, home, backup_root)
            entry = {
                "action": "symlink",
                "path": str(adapter),
                "target": str(target),
                "backup": backup,
                "status": "backed_up",
            }
            journal.append(entry)
            _journal_write(transaction_path, transaction)
            _remove_path(adapter)
            adapter.parent.mkdir(parents=True, exist_ok=True)
            temporary = adapter.with_name(f".{adapter.name}.{stamp}.tmp")
            temporary.symlink_to(target, target_is_directory=True)
            try:
                os.replace(temporary, adapter)
            finally:
                if os.path.lexists(temporary):
                    temporary.unlink()
            entry["status"] = "applied"
            _journal_write(transaction_path, transaction)

        finalizing = True
        evidence = _capture_provisional_migration_evidence(
            home,
            seal_legacy_manifests=True,
        )
        provisional = verify(home, provisional_evidence=evidence)
        if not provisional["ok"]:
            raise SyncError(
                "provisional post-install verification failed: "
                + json.dumps(provisional, sort_keys=True)
            )

        complete_transaction = {
            "schema_version": "1",
            "evidence_protocol": "migration-evidence-v2",
            "status": "complete",
            "started_at": started_at,
            "completed_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "home": str(home),
            "actions": journal,
            "copy_only_migration": copy_only_migration,
            "transaction": str(transaction_path),
            "receipt": str(manifest_path),
            "migration_evidence_sha256": _sha256(_migration_evidence_bytes(evidence.value)),
        }
        _journal_write(transaction_path, complete_transaction, mode=0o400)
        transaction_sealed = True
        transaction_content = _read_regular_migration_file(transaction_path)
        receipt = {
            "schema_version": "1",
            "evidence_protocol": "migration-evidence-v2",
            "applied_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "home": str(home),
            "source": str(REPO_ROOT),
            "source_head": _git_head(REPO_ROOT),
            "legacy_sources_deleted": False,
            "actions": journal,
            "transaction": str(transaction_path),
            "transaction_sha256": _sha256(transaction_content),
            "migration_evidence": evidence.value,
        }
        _exclusive_write_migration_file(
            manifest_path,
            (json.dumps(receipt, indent=2, sort_keys=True) + "\n").encode(),
            mode=0o400,
        )

        verified = verify(home)
        if not verified["ok"]:
            raise SyncError(
                "post-install verification failed: " + json.dumps(verified, sort_keys=True)
            )
    except Exception as exc:
        invalidation_error: str | None = None
        transaction_revoked = not transaction_sealed
        receipt_absent = not transaction_sealed
        if transaction_sealed:
            try:
                _revoke_complete_transaction(
                    transaction_path,
                    home=home,
                    receipt=manifest_path,
                    error=exc,
                )
                transaction_revoked = True
            except OSError as invalidation_exc:  # pragma: no cover - catastrophic IO
                invalidation_error = str(invalidation_exc)
            try:
                _unlink_migration_file(manifest_path, missing_ok=True)
                receipt_absent = True
            except OSError as unlink_exc:
                if invalidation_error is None:
                    invalidation_error = f"receipt unlink failed: {unlink_exc}"
                else:
                    invalidation_error += f"; receipt unlink failed: {unlink_exc}"
        if transaction_sealed and not (transaction_revoked or receipt_absent):
            raise SyncError(
                "installation finalization entered an indeterminate state; "
                "the sealed receipt could not be durably revoked, so managed "
                f"actions were retained: {exc}; revocation errors: {invalidation_error}"
            ) from exc
        rollback_errors = []
        for entry in reversed(journal):
            try:
                _restore(Path(entry["path"]), entry.get("backup"))
            except Exception as rollback_exc:  # pragma: no cover - catastrophic IO
                rollback_errors.append(f"{entry['path']}: {rollback_exc}")
        migration_retained = bool(migration.get("changed", False)) or migration_started
        transaction["status"] = (
            "rollback_failed"
            if rollback_errors
            else (
                "managed_actions_rolled_back_migration_retained"
                if migration_retained
                else "rolled_back"
            )
        )
        transaction["error"] = str(exc)
        transaction["rollback_errors"] = rollback_errors
        if invalidation_error is not None:
            transaction["invalidation_error"] = invalidation_error
        try:
            _journal_write(transaction_path, transaction)
        except OSError:
            pass
        if rollback_errors:
            raise SyncError(
                f"installation failed ({exc}); rollback also failed: " + "; ".join(rollback_errors)
            ) from exc
        retained = "; copy-only migration artifacts were retained" if migration_retained else ""
        if finalizing:
            raise SyncError(
                "installation finalization failed and managed actions were rolled back"
                f"{retained}: {exc}"
            ) from exc
        raise SyncError(
            f"installation failed and managed actions were rolled back{retained}: {exc}"
        ) from exc
    return {
        **preview,
        "mode": "apply",
        "status": "applied",
        "install_manifest": str(manifest_path),
        "migration_manifest": migration.get("manifest"),
        "verification": verified,
    }


def _git_head(repo: Path) -> str | None:
    result = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=False,
    )
    return result.stdout.strip() if result.returncode == 0 else None


def _runtime_adapter_smoke(home: Path) -> dict[str, Any]:
    """Execute the installed launcher without any ambient command lookup."""
    executable = home / ".agents" / "bin" / "agentic-continuity"
    try:
        result = subprocess.run(
            [str(executable), "--help"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
            env={
                "HOME": str(home),
                "PATH": "",
                "AGENT_CONTINUITY_HOME": str(home / ".agents" / "continuity"),
            },
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {"ok": False, "error": str(exc)}
    return {
        "ok": result.returncode == 0,
        "returncode": result.returncode,
        "stderr": result.stderr[-2000:],
    }


def _codex_hook_execution(home: Path) -> dict[str, Any]:
    """Observe that the current payload/config pair emitted session state.

    The record lives in the same-UID continuity root and is therefore execution
    evidence only. It is deliberately not treated as proof that the user trusted
    the hook in Codex; that requires a separate, explicit attestation.
    """

    payload = _continuity_payload(home)
    hooks = home / ".codex" / "hooks.json"
    try:
        expected_sha256 = _sha256(payload.read_bytes())
        expected_hooks_sha256 = _sha256(hooks.read_bytes())
        installed_after_ns = max(payload.stat().st_mtime_ns, hooks.stat().st_mtime_ns)
    except OSError as exc:
        return {"status": "unavailable", "error": str(exc), "observed": False}
    candidates = []
    active_root = home / ".agents" / "continuity" / "active-sessions"
    for path in active_root.glob("codex-*.json"):
        try:
            marker = path.lstat()
            if (
                not stat.S_ISREG(marker.st_mode)
                or marker.st_uid != os.getuid()
                or marker.st_nlink != 1
                or marker.st_mtime_ns < installed_after_ns
            ):
                continue
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        implementation = value.get("continuity_implementation") if isinstance(value, dict) else None
        hook_configuration = value.get("hook_configuration") if isinstance(value, dict) else None
        if (
            isinstance(implementation, dict)
            and implementation.get("path") == str(payload)
            and implementation.get("sha256") == expected_sha256
            and isinstance(hook_configuration, dict)
            and hook_configuration.get("path") == str(hooks)
            and hook_configuration.get("sha256") == expected_hooks_sha256
        ):
            candidates.append(str(path))
    if candidates:
        return {
            "status": "payload_execution_observed",
            "observed": True,
            "implementation_sha256": expected_sha256,
            "hooks_sha256": expected_hooks_sha256,
            "evidence": sorted(candidates),
            "trust_proven": False,
        }
    return {
        "status": "awaiting_fresh_session_execution",
        "observed": False,
        "implementation_sha256": expected_sha256,
        "hooks_sha256": expected_hooks_sha256,
        "required_action": (
            "After trusting the exact hooks, start a fresh Codex session in a Git "
            "repository and rerun --verify with the explicit trust attestation."
        ),
    }


def _codex_hook_trust_attestation(home: Path, trusted_hooks_sha256: str | None) -> dict[str, Any]:
    """Validate an operator-supplied digest; never infer trust from agent state."""

    hooks = home / ".codex" / "hooks.json"
    try:
        expected = _sha256(hooks.read_bytes())
    except OSError as exc:
        return {"status": "unavailable", "error": str(exc), "verified": False}
    if trusted_hooks_sha256 is None:
        return {
            "status": "missing",
            "verified": False,
            "hooks_sha256": expected,
            "required_action": (
                "Review and trust this exact configuration with /hooks, then rerun "
                f"--verify --trusted-codex-hooks-sha256 {expected}."
            ),
        }
    supplied = trusted_hooks_sha256.strip().lower()
    if re.fullmatch(r"[0-9a-f]{64}", supplied) is None:
        return {
            "status": "invalid",
            "verified": False,
            "hooks_sha256": expected,
        }
    if not hmac.compare_digest(supplied, expected):
        return {
            "status": "mismatch",
            "verified": False,
            "hooks_sha256": expected,
            "supplied_sha256": supplied,
        }
    return {
        "status": "explicit_digest_match",
        "verified": True,
        "hooks_sha256": expected,
    }


def verify(
    home: Path,
    *,
    provisional_evidence: object | None = None,
    trusted_codex_hooks_sha256: str | None = None,
) -> dict[str, Any]:
    home = home.expanduser().resolve()
    result = verify_install(home, provisional_evidence=provisional_evidence)
    desired_mismatches: list[str] = []
    try:
        desired = _desired_files(home)
    except (OSError, SyncError) as exc:
        desired = {}
        desired_mismatches.append(f"desired-state-error: {exc}")
    for path, (content, mode) in desired.items():
        if not _same_file(path, content, mode):
            desired_mismatches.append(str(path))

    adapter_mismatches: list[str] = []
    for name in MANAGED_SKILLS:
        adapter = home / ".claude" / "skills" / name
        target = home / ".agents" / "skills" / name
        if not adapter.is_symlink() or adapter.resolve() != target.resolve():
            adapter_mismatches.append(name)

    config_path = home / ".codex" / "config.toml"
    try:
        config = tomllib.loads(config_path.read_text(encoding="utf-8"))
        roots = config.get("sandbox_workspace_write", {}).get("writable_roots", [])
    except (OSError, tomllib.TOMLDecodeError, AttributeError):
        roots = []
    expected = str(home / ".agents" / "continuity")
    writable = expected in roots
    runtime_adapter_smoke = _runtime_adapter_smoke(home)
    codex_hook_execution = _codex_hook_execution(home)
    codex_hook_trust = _codex_hook_trust_attestation(home, trusted_codex_hooks_sha256)
    gate_configuration_errors = {
        runtime: [finding.message for finding in _gate_configuration(home, runtime)]
        for runtime in ("claude", "codex")
    }
    result["codex_continuity_writable"] = writable
    result["desired_file_mismatches"] = desired_mismatches
    result["adapter_mismatches"] = adapter_mismatches
    result["runtime_adapter_smoke"] = runtime_adapter_smoke
    result["codex_hook_execution"] = codex_hook_execution
    result["codex_hook_trust_attestation"] = codex_hook_trust
    result["gate_configuration_errors"] = gate_configuration_errors
    result["ok"] = bool(
        result["ok"]
        and writable
        and not desired_mismatches
        and not adapter_mismatches
        and runtime_adapter_smoke["ok"]
        and not any(gate_configuration_errors.values())
    )
    result["operational_ready"] = bool(
        result["ok"] and codex_hook_execution["observed"] and codex_hook_trust["verified"]
    )
    return result


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--plan", action="store_true")
    mode.add_argument("--apply", action="store_true")
    mode.add_argument("--verify", action="store_true")
    parser.add_argument("--home", type=Path, default=Path.home())
    parser.add_argument(
        "--trusted-codex-hooks-sha256",
        help=(
            "exact hooks.json digest explicitly attested after reviewing and trusting "
            "the configuration with /hooks"
        ),
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.plan:
            result = plan(args.home)
        elif args.apply:
            result = apply(args.home)
        else:
            result = verify(
                args.home,
                trusted_codex_hooks_sha256=args.trusted_codex_hooks_sha256,
            )
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
        return 0 if result.get("ok", True) else 1
    except (OSError, SyncError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, sort_keys=True))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
