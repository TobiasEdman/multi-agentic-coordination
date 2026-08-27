#!/usr/bin/env python3
"""Runtime-neutral local continuity for Claude, Codex, and future agents.

The canonical state root is ``~/.agents/continuity`` (override with
``AGENT_CONTINUITY_HOME``).  Runtime adapters feed their hook payloads into
this module; they never select a separate checkpoint, snapshot, or inbox
store.  Legacy runtime stores are migrated by copy and remain untouched.
"""

from __future__ import annotations

import argparse
import fcntl
import fnmatch
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Iterator, Mapping, Sequence


SCHEMA_VERSION = "1"
RUNTIMES = frozenset({"claude", "codex", "mistral", "human"})
CONTINUITY_DIR = "continuity"
CHECKPOINT_TEMPLATE = """# Session checkpoint

**Active goal:**

**Completed outcomes:**

**Files changed:**

**Files that must NOT change:**

**Next 3 steps:**

**Blocked on:** nothing

**Active rules (echo-back):**
"""
CHECKPOINT_README = """# Shared agent checkpoints

This is the runtime-neutral continuity store for Claude, Codex, and future
agent runtimes. New checkpoints are written by the shared `checkpoint` skill.
Legacy runtime directories are immutable migration sources and are not deleted.

Migrated filenames are prefixed with their source runtime so equal legacy
basenames cannot overwrite each other. Current-format files also carry runtime,
session, and repository provenance in an `agent-continuity-v1` header.
"""
DEFAULT_INBOX_TTL_SECONDS = 3600
PRE_COMPACT_THRESHOLDS = (75, 85, 95)
AUTO_MODE_CATEGORIES = frozenset({"cadence", "compact"})
_SAFE_COMPONENT = re.compile(r"[^A-Za-z0-9._-]+")
_TASK_ID = re.compile(r"[0-9]{4}")
_SHA = re.compile(r"[0-9a-f]{40}")
_FORBIDDEN_HANDOFF_KEYS = {
    "chain_of_thought",
    "credential",
    "credentials",
    "password",
    "private_reasoning",
    "prompt",
    "raw_environment",
    "reasoning",
    "secret",
    "token",
    "transcript",
}


class ContinuityError(RuntimeError):
    """A safe, user-facing continuity error."""


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def continuity_root(home: Path | None = None) -> Path:
    override = os.environ.get("AGENT_CONTINUITY_HOME") if home is None else None
    if override:
        return Path(override).expanduser().resolve()
    base = (home or Path.home()).expanduser().resolve()
    return base / ".agents" / CONTINUITY_DIR


def _run_git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    if result.returncode:
        raise ContinuityError(f"not a readable Git repository: {repo}")
    return result.stdout.strip()


def repository_identity(repo: Path) -> dict[str, str]:
    """Return a stable local identity shared by all worktrees of one repo."""
    requested = repo.expanduser().resolve(strict=True)
    top = Path(_run_git(requested, "rev-parse", "--show-toplevel")).resolve()
    common_text = _run_git(top, "rev-parse", "--path-format=absolute", "--git-common-dir")
    common = Path(common_text).resolve()
    name = common.parent.name if common.name == ".git" else top.name
    safe_name = _safe_component(name, fallback="repository")
    digest = hashlib.sha256(str(common).encode()).hexdigest()[:12]
    return {
        "name": safe_name,
        "key": f"{safe_name}--{digest}",
        "root": str(top),
        "common_dir": str(common),
    }


def _safe_component(value: str, *, fallback: str) -> str:
    cleaned = _SAFE_COMPONENT.sub("-", value.strip()).strip("-.")
    return cleaned[:96] or fallback


def _session_component(runtime: str, session_id: str) -> str:
    runtime = _runtime(runtime)
    if not session_id.strip():
        raise ContinuityError("session id must not be empty")
    digest = hashlib.sha256(session_id.encode()).hexdigest()[:16]
    return f"{runtime}-{digest}"


def _runtime(runtime: str) -> str:
    normalized = runtime.strip().lower()
    if normalized not in RUNTIMES:
        raise ContinuityError(f"unsupported runtime: {runtime}")
    return normalized


def _atomic_write(path: Path, content: bytes, *, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        os.fchmod(descriptor, mode)
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _exclusive_write(path: Path, content: bytes, *, mode: int = 0o600) -> None:
    """Create one immutable file without following any parent symlink."""
    absolute = path.expanduser()
    if not absolute.is_absolute():
        absolute = Path.cwd() / absolute
    parts = absolute.parts
    if not parts or parts[0] != os.sep:
        raise ContinuityError(f"immutable file path must be absolute: {path}")

    directory_flags = os.O_RDONLY
    if hasattr(os, "O_DIRECTORY"):
        directory_flags |= os.O_DIRECTORY
    if hasattr(os, "O_NOFOLLOW"):
        directory_flags |= os.O_NOFOLLOW
    directory_fd = os.open(os.sep, directory_flags)
    try:
        for component in parts[1:-1]:
            try:
                os.mkdir(component, mode=0o700, dir_fd=directory_fd)
            except FileExistsError:
                pass
            try:
                child_fd = os.open(component, directory_flags, dir_fd=directory_fd)
            except OSError as exc:
                raise ContinuityError(
                    f"refuse non-directory or symlinked immutable-file parent: {absolute.parent}"
                ) from exc
            os.close(directory_fd)
            directory_fd = child_fd

        filename = parts[-1]
        flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        try:
            descriptor = os.open(filename, flags, mode, dir_fd=directory_fd)
        except FileExistsError as exc:
            raise ContinuityError(f"file already exists: {absolute}") from exc
        try:
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
        except Exception:
            try:
                os.unlink(filename, dir_fd=directory_fd)
            except OSError:
                pass
            raise
    finally:
        os.close(directory_fd)


def _append_jsonl(path: Path, record: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    flags = os.O_APPEND | os.O_CREAT | os.O_WRONLY
    descriptor = os.open(path, flags, 0o600)
    try:
        line = json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n"
        os.write(descriptor, line.encode())
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _json_bytes(value: Mapping[str, Any]) -> bytes:
    return (json.dumps(value, indent=2, sort_keys=True, ensure_ascii=False) + "\n").encode()


def checkpoint_path(
    repo: Path,
    runtime: str,
    session_id: str,
    slug: str,
    *,
    mode: str,
    turn: int | None = None,
    root: Path | None = None,
) -> Path:
    identity = repository_identity(repo)
    runtime = _runtime(runtime)
    if mode not in {"drift", "milestone"}:
        raise ContinuityError("checkpoint mode must be drift or milestone")
    safe_slug = _safe_component(slug.lower(), fallback="checkpoint")
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d_%H%M%SZ")
    turn_text = f"_turn{turn}" if turn is not None else ""
    session = _session_component(runtime, session_id)
    filename = f"{stamp}_{mode}-{safe_slug}_{session}{turn_text}.md"
    return (root or continuity_root()) / "checkpoints" / identity["key"] / filename


def write_checkpoint(
    repo: Path,
    runtime: str,
    session_id: str,
    slug: str,
    mode: str,
    content: str,
    *,
    turn: int | None = None,
    root: Path | None = None,
) -> dict[str, Any]:
    if not content.strip():
        raise ContinuityError("checkpoint content must not be empty")
    identity = repository_identity(repo)
    path = checkpoint_path(repo, runtime, session_id, slug, mode=mode, turn=turn, root=root)
    if path.exists():
        raise ContinuityError(f"checkpoint already exists: {path}")
    header = (
        "<!-- agent-continuity-v1\n"
        f"runtime: {_runtime(runtime)}\n"
        f"session: {_session_component(runtime, session_id)}\n"
        f"repository_key: {identity['key']}\n"
        "-->\n"
    )
    _atomic_write(path, (header + content.rstrip() + "\n").encode())
    marker = (root or continuity_root()) / "index" / "dirty.json"
    _atomic_write(
        marker,
        _json_bytes(
            {
                "schema_version": SCHEMA_VERSION,
                "checkpoint": str(path),
                "updated_at": utc_now(),
                "index": "agent-checkpoints",
            }
        ),
    )
    return {"path": str(path), "repository": identity, "runtime": _runtime(runtime)}


def _checkpoint_files(root: Path, repo_names: str | Sequence[str] | None = None) -> list[Path]:
    base = root / "checkpoints"
    if repo_names is None:
        patterns = ("*/*.md",)
    elif isinstance(repo_names, str):
        patterns = (f"{repo_names}/*.md",)
    else:
        patterns = tuple(f"{name}/*.md" for name in dict.fromkeys(repo_names))
    files = [path for pattern in patterns for path in base.glob(pattern) if path.is_file()]
    return sorted(files, key=lambda path: (path.stat().st_mtime_ns, path.name), reverse=True)


def recall(
    repo: Path | None,
    *,
    root: Path | None = None,
    limit: int = 3,
    since: str | None = None,
) -> dict[str, Any]:
    base = root or continuity_root()
    identity = repository_identity(repo) if repo is not None else None
    files = _checkpoint_files(base, (identity["key"], identity["name"]) if identity else None)
    if since:
        try:
            threshold = datetime.fromisoformat(since).replace(tzinfo=timezone.utc).timestamp()
        except ValueError as exc:
            raise ContinuityError("--since must be YYYY-MM-DD") from exc
        files = [path for path in files if path.stat().st_mtime >= threshold]
    selected = files[: max(1, limit)]
    checkpoints = [
        {
            "path": str(path),
            "updated_at": datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc).isoformat(
                timespec="seconds"
            ),
            "content": path.read_text(encoding="utf-8", errors="replace"),
        }
        for path in selected
    ]
    snapshots: list[dict[str, Any]] = []
    if identity:
        newest_checkpoint = max((path.stat().st_mtime for path in selected), default=0)
        for path in (base / "session-snapshots").glob("*/*.md"):
            if not path.is_file() or path.stat().st_mtime <= newest_checkpoint:
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
            if not _snapshot_matches_repository(text, identity):
                continue
            snapshots.append(
                {
                    "path": str(path),
                    "updated_at": datetime.fromtimestamp(
                        path.stat().st_mtime, tz=timezone.utc
                    ).isoformat(timespec="seconds"),
                    "content": text,
                }
            )
        snapshots.sort(key=lambda item: item["updated_at"], reverse=True)
    return {
        "schema_version": SCHEMA_VERSION,
        "repository": identity,
        "checkpoints": checkpoints,
        "newer_snapshots": snapshots[: max(1, limit)],
    }


def _snapshot_matches_repository(text: str, identity: Mapping[str, str]) -> bool:
    if f"**Repository key:** `{identity['key']}`" in text:
        return True
    # Legacy snapshots predate repository keys. Resolve their recorded cwd
    # through Git so a snapshot made in another worktree still matches safely.
    match = re.search(
        r"^\*\*cwd:\*\*\s*(?:`([^`]+)`|([^\r\n]+?))\s*$",
        text,
        flags=re.MULTILINE,
    )
    if match is None:
        return False
    try:
        recorded_cwd = match.group(1) or match.group(2)
        return repository_identity(Path(recorded_cwd))["key"] == identity["key"]
    except (ContinuityError, OSError):
        return False


def send_message(
    repo: Path,
    runtime: str,
    session_id: str,
    message: str,
    *,
    root: Path | None = None,
    ttl_seconds: int = DEFAULT_INBOX_TTL_SECONDS,
) -> dict[str, Any]:
    identity = repository_identity(repo)
    runtime = _runtime(runtime)
    if not message.strip():
        raise ContinuityError("message must not be empty")
    if len(message) > 2000:
        raise ContinuityError("message exceeds 2000 characters")
    if ttl_seconds < 1 or ttl_seconds > 86400:
        raise ContinuityError("message TTL must be between 1 and 86400 seconds")
    now_value = datetime.now(timezone.utc)
    now = now_value.isoformat(timespec="seconds").replace("+00:00", "Z")
    sender = _session_component(runtime, session_id)
    record = {
        "schema_version": SCHEMA_VERSION,
        "id": f"{int(time.time() * 1000)}-{hashlib.sha256(os.urandom(16)).hexdigest()[:8]}",
        "repository_key": identity["key"],
        "from": sender,
        "from_runtime": runtime,
        "ts": now,
        "expires_at": (now_value + timedelta(seconds=ttl_seconds))
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z"),
        "message": message.strip(),
    }
    path = (root or continuity_root()) / "session-inbox" / f"{identity['key']}.jsonl"
    _append_jsonl(path, record)
    return {"path": str(path), "message": record}


def _payload() -> dict[str, Any]:
    try:
        value = json.loads(sys.stdin.read() or "{}")
    except json.JSONDecodeError as exc:
        raise ContinuityError("hook payload is not valid JSON") from exc
    if not isinstance(value, dict):
        raise ContinuityError("hook payload must be a JSON object")
    return value


def _hook_session(payload: Mapping[str, Any], runtime: str) -> tuple[str, Path]:
    session = str(payload.get("session_id") or payload.get("sessionId") or "").strip()
    cwd = str(payload.get("cwd") or "").strip()
    if not session or not cwd:
        raise ContinuityError("hook payload requires session_id and cwd")
    return session, Path(cwd)


def hook_inbox(
    payload: Mapping[str, Any], runtime: str, *, root: Path | None = None
) -> dict[str, Any] | None:
    session_id, repo = _hook_session(payload, runtime)
    identity = repository_identity(repo)
    base = root or continuity_root()
    inbox = base / "session-inbox" / f"{identity['key']}.jsonl"
    if not inbox.exists():
        return None
    receiver = _session_component(runtime, session_id)
    seen_path = base / "session-inbox" / ".seen" / f"{receiver}.json"
    try:
        seen_value = json.loads(seen_path.read_text()) if seen_path.exists() else []
        seen = set(seen_value if isinstance(seen_value, list) else [])
    except (OSError, json.JSONDecodeError):
        seen = set()
    fresh: list[dict[str, Any]] = []
    now = datetime.now(timezone.utc)
    for line in inbox.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(record, dict) or not isinstance(record.get("id"), str):
            continue
        message_id = record["id"]
        expires_at = record.get("expires_at")
        if not isinstance(expires_at, str):
            # Pre-migration inbox records were permanent. They are retained as
            # evidence but never broadcast into future sessions.
            seen.add(message_id)
            continue
        try:
            expiry = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
            if expiry.tzinfo is None:
                expiry = expiry.replace(tzinfo=timezone.utc)
        except ValueError:
            seen.add(message_id)
            continue
        if expiry <= now:
            seen.add(message_id)
            continue
        if message_id in seen:
            continue
        seen.add(message_id)
        if record.get("from") != receiver:
            fresh.append(record)
    # Keep the on-disk representation compact. The reader treats malformed or
    # interrupted state as empty and messages are therefore delivered again,
    # never silently lost.
    _atomic_write(seen_path, (json.dumps(sorted(seen)) + "\n").encode())
    if not fresh:
        return None
    lines = [
        f"  • [{item.get('ts', '?')}] {item.get('from_runtime', '?')} "
        f"{item.get('from', '?')}: {item.get('message', '')}"
        for item in fresh
    ]
    event = str(payload.get("hook_event_name") or "SessionStart")
    return {
        "hookSpecificOutput": {
            "hookEventName": event,
            "additionalContext": (
                f"📨 {len(fresh)} shared multimodel message(s):\n" + "\n".join(lines)
            ),
        }
    }


def _git_snapshot(repo: Path) -> tuple[str, int, str]:
    try:
        branch = _run_git(repo, "branch", "--show-current")
        dirty = _run_git(repo, "status", "--porcelain")
        last = _run_git(repo, "log", "--oneline", "-1")
        return branch, len(dirty.splitlines()) if dirty else 0, last
    except ContinuityError:
        return "", 0, ""


def _content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        texts = [
            str(block.get("text", ""))
            for block in content
            if isinstance(block, dict) and block.get("type") in {"text", "input_text"}
        ]
        return " ".join(texts)
    return ""


def _last_user_turn(transcript: Path | None) -> tuple[int, str]:
    if transcript is None or not transcript.is_file():
        return 0, ""
    claude_messages: list[str] = []
    codex_user_messages: list[str] = []
    codex_role_messages: list[str] = []
    try:
        for line in transcript.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(event, dict):
                continue
            payload = event.get("payload")
            if isinstance(payload, dict):
                if payload.get("type") == "user_message":
                    codex_user_messages.append(_content_text(payload.get("message")))
                elif payload.get("type") == "message" and payload.get("role") == "user":
                    codex_role_messages.append(_content_text(payload.get("content")))
                continue
            message = event.get("message")
            role = message.get("role") if isinstance(message, dict) else event.get("role")
            event_type = event.get("type")
            if role != "user" and event_type not in {"user", "user_message"}:
                continue
            content = message.get("content") if isinstance(message, dict) else event.get("content")
            claude_messages.append(_content_text(content))
    except OSError:
        return 0, ""

    # Some Codex transcripts contain both event_msg/user_message and
    # response_item/message records for the same user turn. Prefer the former
    # when present; otherwise use role=user. Never count both representations.
    messages = codex_user_messages or codex_role_messages or claude_messages
    normalized = [" ".join(message.split()) for message in messages]
    visible = [message for message in normalized if message and not message.startswith("<")]
    return len(visible), visible[-1][:300] if visible else ""


def _context_usage(transcript: Path | None) -> tuple[int, int, int, str]:
    """Return latest context, ceiling, compaction count, and model."""
    if transcript is None or not transcript.is_file():
        return 0, 0, 0, ""
    latest = 0
    ceiling = 0
    compactions = 0
    model = ""
    last_seen = 0
    at_compaction: list[int] = []
    compact_marker = "This session is being continued from a previous conversation"
    try:
        for line in transcript.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(event, dict):
                continue
            payload = event.get("payload")
            if isinstance(payload, dict):
                if event.get("type") == "compacted":
                    if last_seen:
                        at_compaction.append(last_seen)
                    compactions += 1
                    last_seen = 0
                if payload.get("type") == "token_count":
                    info = payload.get("info")
                    if isinstance(info, dict):
                        usage = info.get("last_token_usage")
                        if isinstance(usage, dict):
                            candidate = usage.get("total_tokens", 0)
                            if isinstance(candidate, int) and candidate > 0:
                                latest = candidate
                                last_seen = candidate
                        candidate_ceiling = info.get("model_context_window", 0)
                        if isinstance(candidate_ceiling, int) and candidate_ceiling > 0:
                            ceiling = candidate_ceiling
                if event.get("type") == "turn_context":
                    value = payload.get("model")
                    if isinstance(value, str) and value:
                        model = value
                continue

            message = event.get("message")
            if not isinstance(message, dict):
                continue
            content = message.get("content")
            if (
                event.get("type") == "user"
                and isinstance(content, str)
                and content.lstrip().startswith(compact_marker)
            ):
                if last_seen:
                    at_compaction.append(last_seen)
                compactions += 1
                last_seen = 0
                continue
            if event.get("type") != "assistant":
                continue
            usage = message.get("usage")
            if isinstance(usage, dict):
                candidate = sum(
                    int(usage.get(key, 0) or 0)
                    for key in (
                        "input_tokens",
                        "cache_read_input_tokens",
                        "cache_creation_input_tokens",
                    )
                )
                if candidate:
                    latest = candidate
                    last_seen = candidate
            value = message.get("model")
            if isinstance(value, str) and value and value != "<synthetic>":
                model = value
    except OSError:
        return 0, 0, 0, ""

    if at_compaction:
        ordered = sorted(at_compaction)
        ceiling = ordered[len(ordered) // 2]
    elif not ceiling:
        is_large = model.endswith("[1m]") or any(
            model.startswith(prefix)
            for prefix in ("claude-opus-4-8", "claude-opus-4-7", "claude-fable-5")
        )
        ceiling = 965_000 if is_large else 165_000
        if latest > ceiling * 1.05:
            ceiling = 965_000
    return latest, ceiling, compactions, model


def hook_pre_compact(
    payload: Mapping[str, Any],
    runtime: str,
    *,
    root: Path | None = None,
) -> dict[str, Any] | None:
    session_id, _ = _hook_session(payload, runtime)
    transcript_text = str(payload.get("transcript_path") or "").strip()
    context, ceiling, segment, model = _context_usage(
        Path(transcript_text) if transcript_text else None
    )
    if not context or not ceiling:
        return None
    base = root or continuity_root()
    state_path = (
        base / "active-sessions" / f"{_session_component(runtime, session_id)}.compact.json"
    )
    try:
        value = json.loads(state_path.read_text()) if state_path.exists() else {}
        state = value if isinstance(value, dict) else {}
    except (OSError, json.JSONDecodeError):
        state = {}
    if state.get("segment") != segment or state.get("ceiling") != ceiling:
        state["warned"] = []
    warned = {value for value in state.get("warned", []) if isinstance(value, int)}
    percent = context * 100 / ceiling
    crossed = [
        value for value in PRE_COMPACT_THRESHOLDS if percent >= value and value not in warned
    ]
    state.update(
        {
            "schema_version": SCHEMA_VERSION,
            "runtime": _runtime(runtime),
            "session": _session_component(runtime, session_id),
            "segment": segment,
            "ceiling": ceiling,
            "context_tokens": context,
            "model": model,
            "updated_at": utc_now(),
        }
    )
    if not crossed:
        state["warned"] = sorted(warned)
        _atomic_write(state_path, _json_bytes(state))
        return None
    threshold = max(crossed)
    warned.update(value for value in PRE_COMPACT_THRESHOLDS if value <= threshold)
    state["warned"] = sorted(warned)
    _atomic_write(state_path, _json_bytes(state))
    output: dict[str, Any] = {
        "hookEventName": str(payload.get("hook_event_name") or "PreToolUse"),
        "additionalContext": (
            f"Shared multimodel context warning: {context:,}/{ceiling:,} tokens "
            f"({percent:.0f}%, segment {segment + 1}, model {model or '?'}). "
            "Use /fold or /checkpoint before automatic compaction loses fidelity."
        ),
    }
    if threshold >= 85 and not _auto_mode_active("compact", base):
        output["permissionDecision"] = "ask"
        output["permissionDecisionReason"] = (
            f"Context usage crossed the {threshold}% pre-compaction threshold."
        )
    elif threshold >= 85:
        output["additionalContext"] += " Auto-mode downgraded this advisory prompt."
    return {"hookSpecificOutput": output}


def hook_snapshot(
    payload: Mapping[str, Any], runtime: str, *, root: Path | None = None
) -> dict[str, Any] | None:
    session_id, repo = _hook_session(payload, runtime)
    base = root or continuity_root()
    runtime = _runtime(runtime)
    target = base / "session-snapshots" / runtime / f"{_session_component(runtime, session_id)}.md"
    event = str(payload.get("hook_event_name") or "Stop")
    if event == "Stop" and target.exists() and time.time() - target.stat().st_mtime < 30:
        return None
    identity = repository_identity(repo)
    branch, dirty_count, last_commit = _git_snapshot(repo)
    transcript_text = str(payload.get("transcript_path") or "").strip()
    turns, last_user = _last_user_turn(Path(transcript_text) if transcript_text else None)
    checkpoints = _checkpoint_files(base, (identity["key"], identity["name"]))
    newest = str(checkpoints[0]) if checkpoints else "(none)"
    reason = str(payload.get("reason") or "")
    lines = [
        f"## Session snapshot — {_session_component(runtime, session_id)}",
        "",
        f"**Updated:** {utc_now()}",
        f"**Runtime:** `{runtime}`",
        f"**Event:** {event}" + (f" · **Ended:** {reason}" if reason else ""),
        f"**Repository key:** `{identity['key']}`",
        f"**cwd:** `{identity['root']}`",
        f"**Git:** `{branch or '(detached)'}` · {dirty_count} dirty file(s) · last: {last_commit or '(none)'}",
        f"**User turns:** {turns}",
        f"**Last user turn:** {last_user or '(none captured)'}",
        f"**Newest checkpoint:** {newest}",
        "",
        "_Mechanical multimodel snapshot; not a substitute for a checkpoint._",
    ]
    _atomic_write(target, ("\n".join(lines) + "\n").encode())
    try:
        with _migration_lock(base, blocking=False):
            retained = _retained_migration_targets(base, kind="session-snapshots")
            if retained is not None:
                _prune(
                    base / "session-snapshots",
                    suffix=".md",
                    days=14,
                    protected=retained,
                )
    except OSError:
        pass
    if event == "SessionEnd":
        _clear_session_state(base, runtime, session_id)
    return {"snapshot": str(target)}


def _clear_session_state(base: Path, runtime: str, session_id: str) -> None:
    """Remove ephemeral liveness state after a terminal session snapshot."""
    component = _session_component(runtime, session_id)
    for path in (
        base / "active-sessions" / f"{component}.json",
        base / "active-sessions" / f"{component}.compact.json",
    ):
        try:
            path.unlink(missing_ok=True)
        except OSError:
            continue


@contextmanager
def _migration_lock(root: Path, *, blocking: bool = True) -> Iterator[None]:
    """Serialize migration publication with retention-aware pruning."""
    lock_path = root / "migration" / ".lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with lock_path.open("a+b") as lock_file:
        operation = fcntl.LOCK_EX if blocking else fcntl.LOCK_EX | fcntl.LOCK_NB
        fcntl.flock(lock_file.fileno(), operation)
        try:
            yield
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def _retained_migration_targets(root: Path, *, kind: str) -> set[Path] | None:
    """Return retained copies, or ``None`` when a complete safe scan is impossible."""
    root = Path(os.path.abspath(root))
    target_roots = {
        "checkpoints": root / "checkpoints",
        "session-snapshots": root / "session-snapshots",
        "session-inbox": root / "legacy" / "session-inbox",
        "active-sessions": root / "legacy" / "active-sessions",
        "active-jobs": root / "active-jobs",
    }
    if kind not in target_roots:
        return None
    retained: set[Path] = set()
    manifest_root = root / "migration" / "manifests"
    try:
        manifests = sorted(manifest_root.glob("*.json"))
    except OSError:
        return None
    for manifest in manifests:
        try:
            value = json.loads(manifest.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        if (
            not isinstance(value, dict)
            or value.get("schema_version") != SCHEMA_VERSION
            or value.get("mode") != "apply"
            or value.get("canonical_root") != str(root)
            or value.get("legacy_sources_deleted") is not False
            or "entries" not in value
        ):
            return None
        entries = value["entries"]
        if not isinstance(entries, list):
            return None
        for entry in entries:
            if not isinstance(entry, dict):
                return None
            entry_kind = entry.get("kind")
            if not isinstance(entry_kind, str) or entry_kind not in target_roots:
                return None
            raw_target = entry.get("target")
            if (
                not isinstance(raw_target, str)
                or not raw_target
                or not Path(raw_target).is_absolute()
                or entry.get("verified") is not True
            ):
                return None
            target = Path(os.path.abspath(raw_target))
            if raw_target != str(target):
                return None
            try:
                relative = target.relative_to(root)
                layout_relative = target.relative_to(target_roots[entry_kind])
            except ValueError:
                return None
            if not layout_relative.parts or ".." in relative.parts:
                return None
            if entry_kind == kind:
                retained.add(target)
    return retained


def _prune(
    base: Path,
    *,
    suffix: str,
    days: int,
    protected: set[Path] | None = None,
) -> None:
    cutoff = time.time() - days * 86400
    protected = protected or set()
    try:
        for path in base.glob(f"**/*{suffix}"):
            if (
                path.is_file()
                and Path(os.path.abspath(path)) not in protected
                and path.stat().st_mtime < cutoff
            ):
                path.unlink()
    except OSError:
        return


def hook_post_compact(
    payload: Mapping[str, Any], runtime: str, *, root: Path | None = None
) -> dict[str, Any] | None:
    source = str(payload.get("source") or payload.get("matcher") or "").lower()
    if source != "compact":
        return None
    _, repo = _hook_session(payload, runtime)
    identity = repository_identity(repo)
    base = root or continuity_root()
    checkpoints = _checkpoint_files(base, (identity["key"], identity["name"]))
    if checkpoints:
        latest = checkpoints[0]
        checkpoint_text = latest.read_text(encoding="utf-8", errors="replace")[:4000]
        anchor = f"Newest shared checkpoint ({latest.name}):\n\n{checkpoint_text}"
    else:
        anchor = f"No shared checkpoint exists for {identity['name']}."
    jobs = sorted(path.stem for path in (base / "active-jobs").glob("*.json"))
    if jobs:
        anchor += "\n\nRegistered active jobs: " + ", ".join(jobs)
    return {
        "hookSpecificOutput": {
            "hookEventName": "SessionStart",
            "additionalContext": (
                "🔁 Shared multimodel post-compact re-anchor:\n\n"
                + anchor
                + "\n\nReconcile the active plan and any in-flight jobs before continuing."
            ),
        }
    }


def _session_state_path(base: Path, runtime: str, session_id: str) -> Path:
    return base / "active-sessions" / f"{_session_component(runtime, session_id)}.json"


def _auto_mode_active(category: str, base: Path) -> bool:
    """Read a scoped, expiring advisory-hook sentinel; fail closed."""
    if category not in AUTO_MODE_CATEGORIES:
        return False
    override = os.environ.get("AGENT_AUTO_MODE_FILE")
    candidates = [Path(override).expanduser()] if override else [base / "auto-mode.json"]
    home = base.parent.parent
    candidates.extend(
        home / runtime_dir / "auto-mode.json" for runtime_dir in (".Codex", ".claude", ".codex")
    )
    now = datetime.now(timezone.utc)
    for path in candidates:
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(value, dict) or value.get("enabled") is not True:
            continue
        scope = value.get("scope")
        until = value.get("until")
        if not isinstance(scope, list) or not all(isinstance(item, str) for item in scope):
            continue
        if not isinstance(until, str) or not until:
            continue
        try:
            expiry = datetime.fromisoformat(until.replace("Z", "+00:00"))
            if expiry.tzinfo is None:
                expiry = expiry.replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        if expiry > now and (category in scope or "all" in scope):
            return True
    return False


def hook_cadence(
    payload: Mapping[str, Any], runtime: str, *, root: Path | None = None
) -> dict[str, Any] | None:
    session_id, repo = _hook_session(payload, runtime)
    base = root or continuity_root()
    identity = repository_identity(repo)
    state_path = _session_state_path(base, runtime, session_id)
    state: dict[str, Any] = {}
    if state_path.exists():
        try:
            value = json.loads(state_path.read_text())
            state = value if isinstance(value, dict) else {}
        except (OSError, json.JSONDecodeError):
            state = {}
    transcript_text = str(payload.get("transcript_path") or "").strip()
    turns, _ = _last_user_turn(Path(transcript_text) if transcript_text else None)
    warned = {int(value) for value in state.get("warned", []) if isinstance(value, int)}
    threshold = next(
        (value for value in (50, 100, 250, 500, 1000) if turns >= value and value not in warned),
        None,
    )
    if threshold is not None:
        warned.add(threshold)
    new_state = {
        "schema_version": SCHEMA_VERSION,
        "runtime": _runtime(runtime),
        "session": _session_component(runtime, session_id),
        "repository_key": identity["key"],
        "cwd": identity["root"],
        "turns": turns,
        "warned": sorted(warned),
        "updated_at": utc_now(),
    }
    _atomic_write(state_path, _json_bytes(new_state))
    if threshold is None:
        return None
    output = {
        "hookEventName": str(payload.get("hook_event_name") or "PreToolUse"),
        "additionalContext": (
            f"Shared multimodel cadence: {turns} user turns in this session; "
            f"checkpoint threshold {threshold} reached."
        ),
    }
    if _auto_mode_active("cadence", base):
        output["additionalContext"] += " Auto-mode downgraded this advisory prompt."
    else:
        output["permissionDecision"] = "ask"
        output["permissionDecisionReason"] = (
            f"Shared continuity cadence reached {threshold} user turns. "
            "Acknowledge now and offer /checkpoint at the next natural break."
        )
    return {"hookSpecificOutput": output}


def hook_concurrent(
    payload: Mapping[str, Any], runtime: str, *, root: Path | None = None
) -> dict[str, Any] | None:
    session_id, repo = _hook_session(payload, runtime)
    base = root or continuity_root()
    identity = repository_identity(repo)
    current = _session_component(runtime, session_id)
    now = time.time()
    matches: list[tuple[dict[str, Any], float]] = []
    for path in (base / "active-sessions").glob("*.json"):
        if path.stem == current:
            continue
        try:
            state = json.loads(path.read_text())
            age = now - path.stat().st_mtime
        except (OSError, json.JSONDecodeError):
            continue
        if (
            not isinstance(state, dict)
            or state.get("repository_key") != identity["key"]
            or state.get("cwd") != identity["root"]
        ):
            continue
        if age <= 86400:
            matches.append((state, age))
    if not matches:
        # SessionStart happens before cadence can create this session's state.
        hook_cadence(payload, runtime, root=base)
        return None
    matches.sort(key=lambda item: item[1])
    active = [item for item in matches if item[1] <= 3600]
    lines = [
        f"⚠ {len(matches)} other runtime session(s) touched this working tree in the last 24h.",
        *[
            f"  - {state.get('runtime', '?')} {state.get('session', '?')} ({age / 3600:.1f}h ago)"
            for state, age in matches[:5]
        ],
        "Use an isolated branch/worktree before writing.",
    ]
    output: dict[str, Any] = {
        "hookEventName": "SessionStart",
        "additionalContext": "\n".join(lines),
    }
    if active:
        output["permissionDecision"] = "ask"
        output["permissionDecisionReason"] = (
            "A different Claude/Codex session was active in this working tree less than one hour ago."
        )
    hook_cadence(payload, runtime, root=base)
    return {"hookSpecificOutput": output}


def hook_checkpoint_index(
    payload: Mapping[str, Any], *, root: Path | None = None
) -> dict[str, Any] | None:
    tool_input = payload.get("tool_input")
    path_text = tool_input.get("file_path") if isinstance(tool_input, dict) else None
    if not isinstance(path_text, str):
        return None
    checkpoint_root = (root or continuity_root()) / "checkpoints"
    try:
        candidate = Path(path_text).expanduser().resolve()
        candidate.relative_to(checkpoint_root.resolve())
    except (OSError, ValueError):
        return None
    marker = (root or continuity_root()) / "index" / "dirty.json"
    _atomic_write(
        marker,
        _json_bytes(
            {
                "schema_version": SCHEMA_VERSION,
                "checkpoint": str(candidate),
                "updated_at": utc_now(),
                "index": "agent-checkpoints",
            }
        ),
    )
    return {"index_dirty_marker": str(marker)}


def _active_job_expired(record: Mapping[str, Any], now: datetime | None = None) -> bool:
    value = record.get("expires_at")
    if not isinstance(value, str) or not value:
        return False
    try:
        expiry = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if expiry.tzinfo is None:
            expiry = expiry.replace(tzinfo=timezone.utc)
    except ValueError:
        return False
    return expiry <= (now or datetime.now(timezone.utc))


def register_active_job(
    slug: str,
    note: str,
    paths: Sequence[str],
    *,
    ttl_seconds: int | None = None,
    root: Path | None = None,
) -> dict[str, Any]:
    if not re.fullmatch(r"[A-Za-z0-9_-]+", slug):
        raise ContinuityError("active-job slug must use letters, digits, dash, or underscore")
    if not note.strip():
        raise ContinuityError("active-job note must not be empty")
    if not paths or not all(isinstance(path, str) and path.strip() for path in paths):
        raise ContinuityError("active-job requires at least one non-empty path glob")
    if ttl_seconds is not None and (ttl_seconds < 1 or ttl_seconds > 31 * 86400):
        raise ContinuityError("active-job TTL must be between 1 and 2678400 seconds")
    normalized_paths = []
    for raw in paths:
        expanded = os.path.expanduser(raw)
        normalized_paths.append(
            os.path.abspath(expanded) if not os.path.isabs(expanded) else expanded
        )
    record: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "slug": slug,
        "note": note.strip(),
        "paths": normalized_paths,
        "created_at": utc_now(),
    }
    if ttl_seconds is not None:
        record["expires_at"] = (
            (datetime.now(timezone.utc) + timedelta(seconds=ttl_seconds))
            .isoformat(timespec="seconds")
            .replace("+00:00", "Z")
        )
    path = (root or continuity_root()) / "active-jobs" / f"{slug}.json"
    _atomic_write(path, _json_bytes(record))
    return {"path": str(path), "active_job": record}


def _duration_seconds(value: str) -> int:
    match = re.fullmatch(r"([0-9]+)([mhd])", value.strip().lower())
    if match is None:
        raise ContinuityError("TTL must look like 30m, 4h, or 2d")
    scale = {"m": 60, "h": 3600, "d": 86400}[match.group(2)]
    return int(match.group(1)) * scale


def remove_active_job(slug: str, *, root: Path | None = None) -> dict[str, Any]:
    if not re.fullmatch(r"[A-Za-z0-9_-]+", slug):
        raise ContinuityError("active-job slug must use letters, digits, dash, or underscore")
    directory = (root or continuity_root()) / "active-jobs"
    removed: list[str] = []
    for path in directory.glob("*.json"):
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(value, dict) and value.get("slug") == slug:
            path.unlink()
            removed.append(str(path))
    canonical = directory / f"{slug}.json"
    if canonical.exists() and str(canonical) not in removed:
        canonical.unlink()
        removed.append(str(canonical))
    if not removed:
        raise ContinuityError(f"active job does not exist: {slug}")
    return {"removed": removed}


def list_active_jobs(*, root: Path | None = None) -> dict[str, Any]:
    jobs: list[dict[str, Any]] = []
    paths = sorted(
        (root or continuity_root()).joinpath("active-jobs").glob("*.json"),
        key=lambda path: ("--" in path.stem, path.name),
    )
    seen_slugs: set[str] = set()
    for path in paths:
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(value, dict):
            slug = str(value.get("slug") or path.stem)
            if slug in seen_slugs:
                continue
            seen_slugs.add(slug)
            jobs.append({**value, "path": str(path), "expired": _active_job_expired(value)})
    return {"active_jobs": jobs}


def hook_active_jobs(
    payload: Mapping[str, Any],
    *,
    root: Path | None = None,
) -> dict[str, Any] | None:
    if payload.get("tool_name") not in {"Edit", "Write"}:
        return None
    tool_input = payload.get("tool_input")
    path_text = tool_input.get("file_path") if isinstance(tool_input, dict) else None
    if not isinstance(path_text, str) or not path_text:
        return None
    target = os.path.abspath(os.path.expanduser(path_text))
    paths = sorted(
        (root or continuity_root()).joinpath("active-jobs").glob("*.json"),
        key=lambda path: ("--" in path.stem, path.name),
    )
    seen_slugs: set[str] = set()
    for path in paths:
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(value, dict) or _active_job_expired(value):
            continue
        slug = str(value.get("slug") or path.stem)
        if slug in seen_slugs:
            continue
        seen_slugs.add(slug)
        globs = value.get("paths")
        if not isinstance(globs, list):
            continue
        for raw_glob in globs:
            if not isinstance(raw_glob, str) or not raw_glob:
                continue
            expanded = os.path.abspath(os.path.expanduser(raw_glob))
            prefix = expanded.split("**", 1)[0].rstrip(os.sep)
            if fnmatch.fnmatch(target, expanded) or (
                "**" in expanded and prefix and target.startswith(prefix + os.sep)
            ):
                note = str(value.get("note") or "")
                return {
                    "hookSpecificOutput": {
                        "hookEventName": str(payload.get("hook_event_name") or "PreToolUse"),
                        "permissionDecision": "ask",
                        "permissionDecisionReason": (
                            f"{target} matches shared active job '{slug}' via "
                            f"'{raw_glob}'. Note: {note}. Running code is read-only "
                            "until the user confirms an explicit imperative."
                        ),
                    }
                }
    return None


def validate_handoff(value: Mapping[str, Any], repo: Path) -> dict[str, Any]:
    required = {
        "task_id",
        "source_runtime",
        "source_session",
        "active_goal",
        "current_state",
        "changed_paths",
        "off_limits",
        "next_steps",
        "blockers",
        "active_rules",
        "verification",
    }
    missing = sorted(required - set(value))
    if missing:
        raise ContinuityError("handoff missing fields: " + ", ".join(missing))
    forbidden = sorted(_FORBIDDEN_HANDOFF_KEYS & set(value))
    if forbidden:
        raise ContinuityError("handoff contains prohibited fields: " + ", ".join(forbidden))
    task_id = value["task_id"]
    if not isinstance(task_id, str) or _TASK_ID.fullmatch(task_id) is None:
        raise ContinuityError("handoff task_id must be four digits")
    runtime = value["source_runtime"]
    if not isinstance(runtime, str):
        raise ContinuityError("handoff source_runtime must be a string")
    runtime = _runtime(runtime)
    for field in ("source_session", "active_goal", "current_state", "verification"):
        if not isinstance(value[field], str) or not value[field].strip():
            raise ContinuityError(f"handoff {field} must be a non-empty string")
    for field in ("changed_paths", "off_limits", "next_steps", "blockers", "active_rules"):
        items = value[field]
        if not isinstance(items, list) or not all(isinstance(item, str) for item in items):
            raise ContinuityError(f"handoff {field} must be a string array")
    if not value["next_steps"]:
        raise ContinuityError("handoff next_steps must not be empty")
    if any(not item for item in value["next_steps"]):
        raise ContinuityError("handoff next_steps items must not be empty")
    root = Path(repository_identity(repo)["root"])
    normalized_paths: list[str] = []
    for path_text in value["changed_paths"]:
        candidate = PurePosixPath(path_text)
        if candidate.is_absolute() or ".." in candidate.parts or str(candidate) != path_text:
            raise ContinuityError(f"unsafe handoff changed path: {path_text}")
        normalized_paths.append(path_text)
    commit = value.get("commit")
    if commit is not None and (not isinstance(commit, str) or _SHA.fullmatch(commit) is None):
        raise ContinuityError("handoff commit must be a full lowercase Git SHA or null")
    target = value.get("target")
    if target is not None and (not isinstance(target, str) or not target.strip()):
        raise ContinuityError("handoff target must be null or a non-empty string")
    record = {
        "schema_version": SCHEMA_VERSION,
        "task_id": task_id,
        "created_at": utc_now(),
        "repository_key": repository_identity(root)["key"],
        "source_runtime": runtime,
        "source_session": _session_component(runtime, value["source_session"]),
        "target": target,
        "active_goal": value["active_goal"].strip(),
        "current_state": value["current_state"].strip(),
        "changed_paths": normalized_paths,
        "off_limits": value["off_limits"],
        "next_steps": value["next_steps"],
        "blockers": value["blockers"],
        "active_rules": value["active_rules"],
        "commit": commit,
        "verification": value["verification"].strip(),
    }
    _validate_final_handoff(record)
    return record


def _validate_final_handoff(record: Mapping[str, Any]) -> None:
    """Enforce the complete bundled handoff schema without dependencies."""
    required = {
        "schema_version",
        "task_id",
        "created_at",
        "repository_key",
        "source_runtime",
        "source_session",
        "target",
        "active_goal",
        "current_state",
        "changed_paths",
        "off_limits",
        "next_steps",
        "blockers",
        "active_rules",
        "commit",
        "verification",
    }
    if set(record) != required:
        raise ContinuityError("handoff record does not match the canonical schema fields")
    for field in (
        "repository_key",
        "source_session",
        "active_goal",
        "current_state",
        "verification",
    ):
        if not isinstance(record[field], str) or not record[field]:
            raise ContinuityError(f"handoff {field} must be a non-empty string")
    if record["schema_version"] != SCHEMA_VERSION:
        raise ContinuityError("handoff schema_version is unsupported")
    if not isinstance(record["created_at"], str):
        raise ContinuityError("handoff created_at must be a string")
    try:
        datetime.fromisoformat(record["created_at"].replace("Z", "+00:00"))
    except ValueError as exc:
        raise ContinuityError("handoff created_at must be ISO-8601") from exc
    if record["target"] is not None and not isinstance(record["target"], str):
        raise ContinuityError("handoff target must be a string or null")
    for field in ("changed_paths", "off_limits", "next_steps", "blockers", "active_rules"):
        if not isinstance(record[field], list) or not all(
            isinstance(item, str) for item in record[field]
        ):
            raise ContinuityError(f"handoff {field} must be a string array")
    if not record["next_steps"] or any(not item for item in record["next_steps"]):
        raise ContinuityError("handoff next_steps must contain non-empty strings")
    if any(not item for item in record["changed_paths"]):
        raise ContinuityError("handoff changed_paths items must not be empty")


def write_handoff(repo: Path, value: Mapping[str, Any]) -> dict[str, Any]:
    record = validate_handoff(value, repo)
    root = Path(repository_identity(repo)["root"])
    directory = root / ".agents" / "handoffs" / record["task_id"]
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    filename = f"{stamp}_{record['source_runtime']}_{record['source_session']}.json"
    path = directory / filename
    _exclusive_write(path, _json_bytes(record), mode=0o644)
    return {"path": str(path), "handoff": record}


def _copy_preserving_collision(source: Path, target: Path, runtime: str) -> tuple[Path, str]:
    content = source.read_bytes()
    digest = hashlib.sha256(content).hexdigest()
    candidate = target
    if candidate.exists():
        if candidate.is_file() and hashlib.sha256(candidate.read_bytes()).hexdigest() == digest:
            return candidate, "deduplicated"
        candidate = target.with_name(f"{target.stem}__from-{runtime}-{digest[:8]}{target.suffix}")
        if candidate.exists():
            if hashlib.sha256(candidate.read_bytes()).hexdigest() == digest:
                return candidate, "deduplicated-collision"
            raise ContinuityError(f"unresolved migration collision: {candidate}")
    _atomic_write(candidate, content)
    os.utime(candidate, ns=(source.stat().st_atime_ns, source.stat().st_mtime_ns))
    return candidate, "copied"


def migration_plan(home: Path | None = None, *, apply: bool = False) -> dict[str, Any]:
    home = (home or Path.home()).expanduser().resolve()
    root = continuity_root(home)
    if apply:
        with _migration_lock(root):
            return _migration_plan_unlocked(home, root, apply=True)
    return _migration_plan_unlocked(home, root, apply=False)


def _migration_plan_unlocked(home: Path, root: Path, *, apply: bool) -> dict[str, Any]:
    legacy = (
        ("claude", home / ".claude"),
        ("codex", home / ".Codex"),
        ("codex", home / ".codex"),
    )
    entries: list[dict[str, Any]] = []
    seen_sources: set[tuple[int, int]] = set()
    mappings = (
        ("checkpoints", root / "checkpoints"),
        ("session-snapshots", root / "session-snapshots"),
        ("session-inbox", root / "legacy" / "session-inbox"),
        ("active-sessions", root / "legacy" / "active-sessions"),
        ("active-jobs", root / "active-jobs"),
    )
    for runtime, runtime_root in legacy:
        try:
            marker = runtime_root.stat()
        except OSError:
            continue
        identity = (marker.st_dev, marker.st_ino)
        if identity in seen_sources:
            continue
        seen_sources.add(identity)
        for relative_name, target_base in mappings:
            source_base = runtime_root / relative_name
            if not source_base.is_dir():
                continue
            for source in sorted(path for path in source_base.rglob("*") if path.is_file()):
                relative = source.relative_to(source_base)
                if relative_name == "checkpoints":
                    target = target_base / relative.parent / f"{runtime}--{relative.name}"
                elif relative_name in {"session-snapshots", "session-inbox", "active-sessions"}:
                    target = target_base / runtime / relative
                elif relative_name == "active-jobs":
                    target = target_base / relative.parent / f"{runtime}--{relative.name}"
                else:
                    target = target_base / relative
                record = {
                    "runtime": runtime,
                    "kind": relative_name,
                    "source": str(source),
                    "target": str(target),
                    "sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
                    "status": "planned",
                }
                if apply:
                    actual, status = _copy_preserving_collision(source, target, runtime)
                    record["target"] = str(actual)
                    record["status"] = status
                    record["target_sha256"] = hashlib.sha256(actual.read_bytes()).hexdigest()
                    record["verified"] = record["target_sha256"] == record["sha256"]
                    if not record["verified"]:
                        raise ContinuityError(f"migration hash mismatch: {actual}")
                entries.append(record)
    result: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "mode": "apply" if apply else "dry-run",
        "canonical_root": str(root),
        "legacy_sources_deleted": False,
        "entries": entries,
    }
    if apply:
        template = root / "checkpoints" / "TEMPLATE.md"
        readme = root / "checkpoints" / "README.md"
        metadata_changed = False
        if not template.exists() or template.read_bytes() != CHECKPOINT_TEMPLATE.encode():
            _atomic_write(template, CHECKPOINT_TEMPLATE.encode())
            metadata_changed = True
        if not readme.exists() or readme.read_bytes() != CHECKPOINT_README.encode():
            _atomic_write(readme, CHECKPOINT_README.encode())
            metadata_changed = True
        changed = metadata_changed or any(
            entry["status"] not in {"deduplicated", "deduplicated-collision"} for entry in entries
        )
        result["verified_entries"] = sum(1 for entry in entries if entry.get("verified") is True)
        result["changed"] = changed
        if changed:
            manifest = (
                root
                / "migration"
                / "manifests"
                / (datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ") + ".json")
            )
            result["manifest"] = str(manifest)
            _atomic_write(manifest, _json_bytes(result))
    return result


def verify_install(home: Path | None = None) -> dict[str, Any]:
    home = (home or Path.home()).expanduser().resolve()
    root = continuity_root(home)
    required = [
        root / "checkpoints",
        root / "checkpoints" / "README.md",
        root / "checkpoints" / "TEMPLATE.md",
        home / ".agents" / "bin" / "agentic-continuity",
        home / ".agents" / "skills" / "checkpoint" / "SKILL.md",
        home / ".agents" / "skills" / "recall" / "SKILL.md",
        home / ".agents" / "skills" / "tell" / "SKILL.md",
        home / ".agents" / "skills" / "handoff" / "SKILL.md",
    ]
    missing = [str(path) for path in required if not path.exists()]
    claude_links: dict[str, str] = {}
    split: list[str] = []
    for skill in ("checkpoint", "recall", "tell", "handoff"):
        path = home / ".claude" / "skills" / skill
        expected = (home / ".agents" / "skills" / skill).resolve()
        target = path.resolve() if path.is_symlink() else None
        claude_links[skill] = str(target) if target is not None else "missing"
        if target != expected:
            split.append(skill)
    executable = home / ".agents" / "bin" / "agentic-continuity"
    executable_ok = False
    try:
        executable_ok = (
            executable.is_file()
            and not executable.is_symlink()
            and stat.S_IMODE(executable.stat().st_mode) == 0o700
        )
    except OSError:
        pass
    migration_errors: list[str] = []
    verified_migration_entries = 0
    manifest_root = root / "migration" / "manifests"
    manifests = sorted(manifest_root.glob("*.json"))
    install_manifests = sorted((root / "migration" / "install-manifests").glob("*.json"))
    for install_manifest in install_manifests:
        try:
            install_record = json.loads(install_manifest.read_text(encoding="utf-8"))
            if not isinstance(install_record, dict):
                raise ValueError("install manifest is not an object")
            reference = install_record.get("migration_manifest")
            if reference is None:
                continue
            if not isinstance(reference, str) or not reference:
                raise ValueError("migration_manifest is not a path or null")
            referenced = Path(reference)
            if (
                not referenced.is_absolute()
                or referenced.parent != manifest_root
                or referenced.suffix != ".json"
                or ".." in referenced.parts
            ):
                raise ValueError("migration manifest reference leaves its store")
            if referenced.is_symlink() or not referenced.is_file():
                migration_errors.append(f"missing referenced migration manifest: {referenced}")
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            migration_errors.append(f"invalid install manifest {install_manifest}: {exc}")

    for manifest in manifests:
        try:
            migration = json.loads(manifest.read_text(encoding="utf-8"))
            entries = migration.get("entries", []) if isinstance(migration, dict) else []
            if not isinstance(entries, list):
                raise ValueError("entries is not a list")
            for entry in entries:
                if not isinstance(entry, dict):
                    migration_errors.append("non-object migration entry")
                    continue
                source = Path(str(entry.get("source", "")))
                target = Path(str(entry.get("target", "")))
                expected = entry.get("sha256")
                try:
                    source_hash = hashlib.sha256(source.read_bytes()).hexdigest()
                    target_hash = hashlib.sha256(target.read_bytes()).hexdigest()
                except OSError as exc:
                    migration_errors.append(f"{target}: {exc}")
                    continue
                if expected != source_hash or expected != target_hash:
                    migration_errors.append(f"hash mismatch: {target}")
                    continue
                verified_migration_entries += 1
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            migration_errors.append(f"invalid migration manifest {manifest}: {exc}")
    return {
        "ok": not missing and not split and executable_ok and not migration_errors,
        "canonical_root": str(root),
        "missing": missing,
        "split_claude_skills": split,
        "claude_skill_targets": claude_links,
        "executable_ok": executable_ok,
        "migration_errors": migration_errors,
        "verified_migration_entries": verified_migration_entries,
    }


def _emit(value: Mapping[str, Any]) -> None:
    print(json.dumps(value, ensure_ascii=False, sort_keys=True))


def _hook(command: str, runtime: str, root: Path | None) -> None:
    payload = _payload()
    functions = {
        "active-jobs": lambda: hook_active_jobs(payload, root=root),
        "cadence": lambda: hook_cadence(payload, runtime, root=root),
        "checkpoint-index": lambda: hook_checkpoint_index(payload, root=root),
        "concurrent": lambda: hook_concurrent(payload, runtime, root=root),
        "inbox": lambda: hook_inbox(payload, runtime, root=root),
        "post-compact": lambda: hook_post_compact(payload, runtime, root=root),
        "pre-compact": lambda: hook_pre_compact(payload, runtime, root=root),
        "snapshot": lambda: hook_snapshot(payload, runtime, root=root),
    }
    result = functions[command]()
    if result is not None:
        _emit(result)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    checkpoint = sub.add_parser("checkpoint")
    checkpoint.add_argument("--repo", type=Path, required=True)
    checkpoint.add_argument("--runtime", required=True)
    checkpoint.add_argument("--session", required=True)
    checkpoint.add_argument("--slug", required=True)
    checkpoint.add_argument("--mode", choices=("drift", "milestone"), required=True)
    checkpoint.add_argument("--turn", type=int)

    recall_parser = sub.add_parser("recall")
    recall_parser.add_argument("--repo", type=Path)
    recall_parser.add_argument("--all", action="store_true")
    recall_parser.add_argument("--limit", type=int, default=3)
    recall_parser.add_argument("--since")

    tell = sub.add_parser("tell")
    tell.add_argument("--repo", type=Path, required=True)
    tell.add_argument("--runtime", required=True)
    tell.add_argument("--session", required=True)
    tell.add_argument("--message", required=True)
    tell.add_argument("--ttl-seconds", type=int, default=DEFAULT_INBOX_TTL_SECONDS)

    handoff = sub.add_parser("handoff")
    handoff.add_argument("--repo", type=Path, required=True)

    active_job = sub.add_parser("active-job")
    active_job_sub = active_job.add_subparsers(dest="active_job_command", required=True)
    active_job_add = active_job_sub.add_parser("add")
    active_job_add.add_argument("slug")
    active_job_add.add_argument("paths", nargs="+")
    active_job_add.add_argument("--note", default="(no note provided)")
    active_job_add.add_argument("--ttl-seconds", type=int)
    active_job_add.add_argument("--ttl")
    active_job_sub.add_parser("list")
    active_job_remove = active_job_sub.add_parser("remove", aliases=["rm"])
    active_job_remove.add_argument("slug")

    migrate = sub.add_parser("migrate")
    migrate.add_argument("--home", type=Path)
    migrate.add_argument("--apply", action="store_true")

    verify = sub.add_parser("verify")
    verify.add_argument("--home", type=Path)

    hook = sub.add_parser("hook")
    hook.add_argument("--runtime", required=True)
    hook.add_argument("--root", type=Path)
    hook.add_argument(
        "hook_name",
        choices=(
            "active-jobs",
            "cadence",
            "checkpoint-index",
            "concurrent",
            "inbox",
            "post-compact",
            "pre-compact",
            "snapshot",
        ),
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "hook":
        try:
            _hook(args.hook_name, args.runtime, args.root)
        except Exception as exc:  # Hooks must never prevent a runtime from starting or stopping.
            print(f"agentic-continuity hook failed open: {exc}", file=sys.stderr)
        return 0
    try:
        if args.command == "checkpoint":
            _emit(
                write_checkpoint(
                    args.repo,
                    args.runtime,
                    args.session,
                    args.slug,
                    args.mode,
                    sys.stdin.read(),
                    turn=args.turn,
                )
            )
        elif args.command == "recall":
            if args.all and args.repo is not None:
                raise ContinuityError("--all and --repo are mutually exclusive")
            _emit(
                recall(
                    None if args.all else (args.repo or Path.cwd()),
                    limit=args.limit,
                    since=args.since,
                )
            )
        elif args.command == "tell":
            _emit(
                send_message(
                    args.repo,
                    args.runtime,
                    args.session,
                    args.message,
                    ttl_seconds=args.ttl_seconds,
                )
            )
        elif args.command == "handoff":
            value = json.loads(sys.stdin.read() or "{}")
            if not isinstance(value, dict):
                raise ContinuityError("handoff input must be a JSON object")
            _emit(write_handoff(args.repo, value))
        elif args.command == "active-job":
            if args.active_job_command == "add":
                if args.ttl and args.ttl_seconds is not None:
                    raise ContinuityError("--ttl and --ttl-seconds are mutually exclusive")
                _emit(
                    register_active_job(
                        args.slug,
                        args.note,
                        args.paths,
                        ttl_seconds=(_duration_seconds(args.ttl) if args.ttl else args.ttl_seconds),
                    )
                )
            elif args.active_job_command == "list":
                _emit(list_active_jobs())
            else:
                _emit(remove_active_job(args.slug))
        elif args.command == "migrate":
            _emit(migration_plan(args.home, apply=args.apply))
        elif args.command == "verify":
            result = verify_install(args.home)
            _emit(result)
            return 0 if result["ok"] else 1
        return 0
    except (ContinuityError, json.JSONDecodeError, OSError) as exc:
        _emit({"ok": False, "error": type(exc).__name__, "message": str(exc)})
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
