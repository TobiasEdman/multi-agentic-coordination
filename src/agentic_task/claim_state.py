"""Durable prepared-operation records for the App-backed claim path.

Inside the verified launcher the toolkit cannot push objects, so a claim,
completion or abandonment splits into *prepare* (local commit, branch
advance) and *publish* (compare-and-swap of the authority ref through the
App transport). An abandonment also records its reason, so a recovery
re-derives the same task record from the prepared record alone. The state
between the two must survive a crash and must be reserved exclusively across
linked worktrees, so it lives under the repository's Git **common directory**:

    <common-dir>/agentic-task/prepared/<task-id>.json
    <common-dir>/agentic-task/published/<task-id>.<operation>.<operation-id>.json

Publication of the reservation is atomic and no-replace: the complete record
is written to a temporary name, fsynced, then ``link(2)``-ed to the final
name — a hard link fails with ``EEXIST`` if the final name exists and is
all-or-nothing, which a replacing ``rename`` is not. Later phase rewrites use
temp + ``rename`` over the existing name, which is the intended replacement.
Every path is opened descriptor-relative with ``O_NOFOLLOW`` and the directory
chain is checked for ownership, mode and ACLs like the coordination lock.

See ``docs/specs/app-backed-claim-authority.md`` §6.
"""

from __future__ import annotations

from dataclasses import dataclass
import errno
import json
import os
from pathlib import Path
import re
import secrets
import stat
from typing import Any, Iterator, Mapping

_PHASES = ("reserved", "committed", "prepared", "published")
_OPERATIONS = ("claim", "complete", "abandon")
_MAX_ABANDON_REASON_CHARS = 1000
_TASK_ID = re.compile(r"[0-9]{4}")
_OPERATION_ID = re.compile(r"[0-9a-f]{32}")
_SHA = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
_BRANCH = re.compile(r"refs/heads/[A-Za-z0-9._/-]+")
_TOMBSTONE = re.compile(r"(?P<task>[0-9]{4})\.(?P<operation>claim|complete|abandon)\.(?P<id>[0-9a-f]{32})\.json")
_TEMPORARY = re.compile(r"\.[0-9]{4}\.[0-9a-f]{32}\.tmp")
_MAX_RECORD_BYTES = 64 * 1024

_REQUIRED_FIELDS = {
    "schema_version": str,
    "phase": str,
    "operation_id": str,
    "operation": str,
    "task_id": str,
    "repository_identity": dict,
    "expected_authority_sha": (str, type(None)),
    "branch": str,
    "base_head": str,
    "actor": dict,
    "prepared_at": str,
}


class PreparedStateError(RuntimeError):
    """The prepared-state store or a record failed its trust contract."""


class PreparedStateAbsent(PreparedStateError):
    """A prepared-state directory does not exist yet (nothing was prepared)."""


class PreparedRecordExists(PreparedStateError):
    """A reservation for this task already exists (this or another worktree)."""

    def __init__(self, existing: Mapping[str, Any]) -> None:
        self.existing = dict(existing)
        actor = existing.get("actor") if isinstance(existing.get("actor"), Mapping) else {}
        super().__init__(
            f"task {existing.get('task_id')} is already prepared (operation "
            f"{existing.get('operation_id')}, {existing.get('operation')} by "
            f"{actor.get('agent_id')}/{actor.get('runtime')} on {existing.get('branch')} at "
            f"{existing.get('prepared_at')}); run --resume {existing.get('task_id')} from that "
            "worktree or reconcile it"
        )


def new_operation_id() -> str:
    return secrets.token_hex(16)


def _directory_flags() -> int:
    return os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)


def _safe_owner_directory(marker: os.stat_result, display: str) -> None:
    if (
        not stat.S_ISDIR(marker.st_mode)
        or marker.st_uid != os.geteuid()
        or stat.S_IMODE(marker.st_mode) != 0o700
    ):
        raise PreparedStateError(f"unsafe prepared-state directory: {display}")


def _safe_shared_parent(marker: os.stat_result, display: str) -> None:
    """The installer-created ``agentic-task`` parent: owner-only writable.

    Init creates it with mode 0755 (umask 022) for the installer receipts, and
    every repository bound by 0.7.6 or later has it that way. Readable names
    are harmless; what matters is that no other user can create, rename or
    replace entries, so only owner-only write is required here, as for the
    common-directory path in cli.py. The store's own prepared/ and published/
    directories stay exactly 0700 and their records 0600.

    The owner must also be able to read, write and search it. A parent the
    owner cannot use would otherwise pass here and fail later with a raw
    ``PermissionError`` at ``mkdir`` or ``open``, after ``--resume`` may already
    have published.
    """
    if (
        not stat.S_ISDIR(marker.st_mode)
        or marker.st_uid != os.geteuid()
        or stat.S_IMODE(marker.st_mode) & 0o022
    ):
        raise PreparedStateError(f"unsafe prepared-state directory: {display}")
    if stat.S_IMODE(marker.st_mode) & 0o700 != 0o700:
        raise PreparedStateError(
            f"prepared-state directory is not readable, writable and searchable by its owner: "
            f"{display}"
        )


def _refused(display: str, exc: OSError) -> PreparedStateError:
    """An operating-system refusal on a state directory, reported as a trust failure."""
    return PreparedStateError(
        f"prepared-state directory refused by the operating system: {display}: "
        f"{exc.strerror or exc}"
    )


def _reject_writable_acl(descriptor: int, display: str) -> None:
    """Refuse an ACL that lets another principal write the directory."""
    from agentic_task.verified_context import (
        VerifiedContextError,
        _reject_fd_access_controls,
    )

    try:
        _reject_fd_access_controls(descriptor, Path(display))
    except VerifiedContextError as exc:
        raise PreparedStateError(f"unsafe prepared-state directory: {display}: {exc}") from exc


def _fsync_directory(descriptor: int) -> None:
    try:
        os.fsync(descriptor)
    except OSError:  # pragma: no cover - some filesystems refuse directory fsync
        pass


def validate_record(record: Any) -> dict[str, Any]:
    """Return ``record`` if it has the exact shape a prepared record must have."""
    if not isinstance(record, dict):
        raise PreparedStateError("prepared record is not an object")
    for field, kind in _REQUIRED_FIELDS.items():
        if field not in record or not isinstance(record[field], kind):
            raise PreparedStateError(f"prepared record field is missing or invalid: {field}")
    if record["schema_version"] != "1":
        raise PreparedStateError("prepared record schema version is unsupported")
    if record["phase"] not in _PHASES:
        raise PreparedStateError("prepared record phase is invalid")
    if record["operation"] not in _OPERATIONS:
        raise PreparedStateError("prepared record operation is invalid")
    if _TASK_ID.fullmatch(record["task_id"]) is None:
        raise PreparedStateError("prepared record task id is invalid")
    if _OPERATION_ID.fullmatch(record["operation_id"]) is None:
        raise PreparedStateError("prepared record operation id is invalid")
    if _SHA.fullmatch(record["base_head"]) is None:
        raise PreparedStateError("prepared record base head is invalid")
    if _BRANCH.fullmatch(record["branch"]) is None:
        raise PreparedStateError("prepared record branch is invalid")
    expected = record["expected_authority_sha"]
    if expected is not None and _SHA.fullmatch(expected) is None:
        raise PreparedStateError("prepared record expected authority is invalid")
    if record["operation"] in {"complete", "abandon"} and expected is None:
        noun = "a completion" if record["operation"] == "complete" else "an abandonment"
        raise PreparedStateError(f"{noun} must record the claim it replaces")
    reason = record.get("abandon_reason")
    if record["operation"] == "abandon":
        if (
            not isinstance(reason, str)
            or not reason.strip()
            or reason != reason.strip()
            or len(reason) > _MAX_ABANDON_REASON_CHARS
        ):
            raise PreparedStateError("an abandonment must record its reason")
    elif "abandon_reason" in record:
        raise PreparedStateError("only an abandonment records a reason")
    identity = record["repository_identity"]
    if set(identity) != {"dev_ino", "authority"} or not all(
        isinstance(value, str) and value for value in identity.values()
    ):
        raise PreparedStateError("prepared record repository identity is invalid")
    actor = record["actor"]
    if set(actor) != {"agent_id", "runtime", "model"} or not all(
        isinstance(value, str) and value for value in actor.values()
    ):
        raise PreparedStateError("prepared record actor is invalid")
    new_sha = record.get("new_sha")
    if record["phase"] in {"committed", "prepared", "published"}:
        if not isinstance(new_sha, str) or _SHA.fullmatch(new_sha) is None:
            raise PreparedStateError("prepared record new sha is missing or invalid")
    elif new_sha is not None:
        raise PreparedStateError("a reserved record cannot carry a new sha")
    if record["phase"] == "published":
        confirmed = record.get("confirmed_authority_sha")
        if not isinstance(confirmed, str) or _SHA.fullmatch(confirmed) is None:
            raise PreparedStateError("published record lacks its confirmed authority")
    return record


def _render(record: Mapping[str, Any]) -> bytes:
    return (json.dumps(record, indent=2, sort_keys=True) + "\n").encode("utf-8")


@dataclass(frozen=True)
class PreparedStore:
    """Prepared and published records under ``<common-dir>/agentic-task``."""

    common_dir: Path

    # -- directory handling -------------------------------------------------

    def _open_state_directory(self, name: str, *, create: bool) -> int:
        """Open ``<common-dir>/agentic-task/<name>`` no-follow, 0700, owner-only, no ACL."""
        common_fd = os.open(self.common_dir, _directory_flags())
        try:
            common = os.fstat(common_fd)
            if not stat.S_ISDIR(common.st_mode) or common.st_uid != os.geteuid():
                raise PreparedStateError(f"unsafe Git common directory: {self.common_dir}")
            root_fd = self._open_child(
                common_fd, "agentic-task", create=create, check=_safe_shared_parent
            )
        finally:
            os.close(common_fd)
        try:
            return self._open_child(root_fd, name, create=create)
        finally:
            os.close(root_fd)

    def _open_child(
        self,
        parent_fd: int,
        name: str,
        *,
        create: bool,
        check: Any = _safe_owner_directory,
    ) -> int:
        display = f"{self.common_dir}/agentic-task/{name}" if name != "agentic-task" else (
            f"{self.common_dir}/agentic-task"
        )
        try:
            marker = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            if not create:
                raise PreparedStateAbsent(f"prepared-state directory is absent: {display}") from None
            marker = self._create_child(parent_fd, name, display)
        except OSError as exc:
            raise _refused(display, exc) from exc
        if stat.S_ISLNK(marker.st_mode):
            raise PreparedStateError(f"symlinked prepared-state directory: {display}")
        check(marker, display)
        try:
            descriptor = os.open(name, _directory_flags(), dir_fd=parent_fd)
        except OSError as exc:
            raise _refused(display, exc) from exc
        try:
            held = os.fstat(descriptor)
            if (held.st_dev, held.st_ino) != (marker.st_dev, marker.st_ino):
                raise PreparedStateError(f"prepared-state directory changed: {display}")
            check(held, display)
            _reject_writable_acl(descriptor, display)
        except BaseException:
            os.close(descriptor)
            raise
        return descriptor

    @staticmethod
    def _create_child(parent_fd: int, name: str, display: str) -> os.stat_result:
        try:
            try:
                os.mkdir(name, 0o700, dir_fd=parent_fd)
            except FileExistsError:
                pass
            return os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        except OSError as exc:
            raise _refused(display, exc) from exc

    # -- reading ------------------------------------------------------------

    @staticmethod
    def _read_at(directory_fd: int, name: str) -> dict[str, Any]:
        flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
        descriptor = os.open(name, flags, dir_fd=directory_fd)
        try:
            marker = os.fstat(descriptor)
            if (
                not stat.S_ISREG(marker.st_mode)
                or marker.st_uid != os.geteuid()
                or stat.S_IMODE(marker.st_mode) != 0o600
                or marker.st_size > _MAX_RECORD_BYTES
            ):
                raise PreparedStateError(f"unsafe prepared record: {name}")
            content = os.read(descriptor, _MAX_RECORD_BYTES + 1)
        finally:
            os.close(descriptor)
        if len(content) > _MAX_RECORD_BYTES:
            raise PreparedStateError(f"prepared record is too large: {name}")
        try:
            value = json.loads(content.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise PreparedStateError(f"prepared record is not valid JSON: {name}") from exc
        return validate_record(value)

    def load(self, task_id: str) -> dict[str, Any] | None:
        """The prepared record for ``task_id``, or None when nothing is prepared."""
        if _TASK_ID.fullmatch(task_id) is None:
            raise PreparedStateError("task id must be four digits")
        try:
            directory_fd = self._open_state_directory("prepared", create=False)
        except PreparedStateAbsent:
            # Only absence means "nothing prepared"; an unsafe directory is
            # reported as itself so --resume names the real cause.
            return None
        try:
            try:
                record = self._read_at(directory_fd, f"{task_id}.json")
            except FileNotFoundError:
                return None
        finally:
            os.close(directory_fd)
        if record["task_id"] != task_id or record["phase"] == "published":
            raise PreparedStateError(f"prepared record names another state: {task_id}")
        return record

    def tombstones(self, task_id: str) -> list[dict[str, Any]]:
        """Every published record for ``task_id``, oldest first by publication time."""
        if _TASK_ID.fullmatch(task_id) is None:
            raise PreparedStateError("task id must be four digits")
        try:
            directory_fd = self._open_state_directory("published", create=False)
        except PreparedStateAbsent:
            return []
        ordered: list[tuple[str, int, dict[str, Any]]] = []
        try:
            for name in sorted(os.listdir(directory_fd)):
                match = _TOMBSTONE.fullmatch(name)
                if match is None or match.group("task") != task_id:
                    continue
                record = self._read_at(directory_fd, name)
                if (
                    record["phase"] != "published"
                    or record["operation"] != match.group("operation")
                    or record["operation_id"] != match.group("id")
                ):
                    raise PreparedStateError(f"tombstone names another operation: {name}")
                written = os.stat(name, dir_fd=directory_fd, follow_symlinks=False).st_mtime_ns
                ordered.append((str(record.get("published_at", "")), written, record))
        finally:
            os.close(directory_fd)
        # published_at has one-second resolution, so a claim and its abandon
        # can share it. Tombstones are written in publication order on this
        # host, so the file's write time breaks the tie. Name order would put
        # "abandon" before "claim".
        ordered.sort(key=lambda item: (item[0], item[1]))
        return [record for _, _, record in ordered]

    # -- writing ------------------------------------------------------------

    def reserve(self, record: Mapping[str, Any]) -> dict[str, Any]:
        """Publish a complete ``reserved`` record atomically; EEXIST refuses."""
        value = validate_record(dict(record))
        if value["phase"] != "reserved":
            raise PreparedStateError("only a reserved record can be reserved")
        name = f"{value['task_id']}.json"
        temporary = f".{value['task_id']}.{value['operation_id']}.tmp"
        directory_fd = self._open_state_directory("prepared", create=True)
        try:
            self._sweep_temporaries(directory_fd)
            self._write_temporary(directory_fd, temporary, _render(value))
            try:
                os.link(temporary, name, src_dir_fd=directory_fd, dst_dir_fd=directory_fd)
            except FileExistsError:
                os.unlink(temporary, dir_fd=directory_fd)
                existing = self._read_at(directory_fd, name)
                raise PreparedRecordExists(existing) from None
            except OSError as exc:
                os.unlink(temporary, dir_fd=directory_fd)
                if exc.errno == errno.EEXIST:
                    existing = self._read_at(directory_fd, name)
                    raise PreparedRecordExists(existing) from None
                raise
            os.unlink(temporary, dir_fd=directory_fd)
            _fsync_directory(directory_fd)
        finally:
            os.close(directory_fd)
        return value

    def rewrite(self, record: Mapping[str, Any]) -> dict[str, Any]:
        """Replace the existing prepared record atomically (phase advance).

        The temporary is swept first: an interruption between writing it and
        the rename leaves a name that would otherwise block every later
        attempt with ``EEXIST``. A temporary is by construction never the
        reservation, so removing it can lose nothing.
        """
        value = validate_record(dict(record))
        if value["phase"] not in {"reserved", "committed", "prepared"}:
            raise PreparedStateError("a published record is written as a tombstone")
        name = f"{value['task_id']}.json"
        temporary = f".{value['task_id']}.{value['operation_id']}.tmp"
        directory_fd = self._open_state_directory("prepared", create=False)
        try:
            current = self._read_at(directory_fd, name)
            if current["operation_id"] != value["operation_id"]:
                raise PreparedStateError("prepared record belongs to another operation")
            self._sweep_temporaries(directory_fd)
            self._write_temporary(directory_fd, temporary, _render(value))
            os.rename(temporary, name, src_dir_fd=directory_fd, dst_dir_fd=directory_fd)
            _fsync_directory(directory_fd)
        finally:
            os.close(directory_fd)
        return value

    def publish(self, record: Mapping[str, Any], confirmed_authority_sha: str, published_at: str) -> dict[str, Any]:
        """Move the record to a tombstone, then remove the prepared record.

        Both steps are resumable. An interruption between the link and the
        unlink leaves the authority ref already correct, the tombstone
        written and the prepared record still present; the retry must accept
        its own tombstone and finish the local cleanup rather than mutate the
        authority again. An existing tombstone is therefore an error only when
        it describes a *different* operation or outcome.

        Both directories pass their checks before anything is written, so an
        unsafe prepared/ is refused before a tombstone exists.
        """
        value = dict(record)
        value["phase"] = "published"
        value["confirmed_authority_sha"] = confirmed_authority_sha
        value["published_at"] = published_at
        value = validate_record(value)
        tombstone = f"{value['task_id']}.{value['operation']}.{value['operation_id']}.json"
        temporary = f".{value['task_id']}.{value['operation_id']}.tmp"
        prepared_fd = self._open_state_directory("prepared", create=False)
        try:
            published_fd = self._open_state_directory("published", create=True)
            try:
                self._sweep_temporaries(published_fd)
                self._write_temporary(published_fd, temporary, _render(value))
                try:
                    try:
                        os.link(
                            temporary, tombstone, src_dir_fd=published_fd, dst_dir_fd=published_fd
                        )
                    except FileExistsError:
                        value = self._accept_existing_tombstone(published_fd, tombstone, value)
                finally:
                    os.unlink(temporary, dir_fd=published_fd)
                _fsync_directory(published_fd)
            finally:
                os.close(published_fd)
            try:
                os.unlink(f"{value['task_id']}.json", dir_fd=prepared_fd)
            except FileNotFoundError:
                pass
            _fsync_directory(prepared_fd)
        finally:
            os.close(prepared_fd)
        return value

    def _accept_existing_tombstone(
        self, published_fd: int, tombstone: str, value: Mapping[str, Any]
    ) -> dict[str, Any]:
        """Return the tombstone already on disk when it is this exact outcome."""
        existing = self._read_at(published_fd, tombstone)
        differing = [
            field
            for field in (
                "task_id",
                "operation",
                "operation_id",
                "new_sha",
                "confirmed_authority_sha",
                "repository_identity",
                "actor",
                "branch",
                "base_head",
                "expected_authority_sha",
                "abandon_reason",
            )
            if existing.get(field) != value.get(field)
        ]
        if differing:
            raise PreparedStateError(
                f"a different published record already exists for this operation: {tombstone} "
                f"(differs in {', '.join(differing)})"
            )
        # Keep the original publication time: the outcome was recorded then.
        return existing

    @staticmethod
    def _write_temporary(directory_fd: int, temporary: str, content: bytes) -> None:
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
        descriptor = os.open(temporary, flags, 0o600, dir_fd=directory_fd)
        try:
            os.fchmod(descriptor, 0o600)
            written = 0
            while written < len(content):
                written += os.write(descriptor, content[written:])
            os.fsync(descriptor)
        except BaseException:
            os.close(descriptor)
            try:
                os.unlink(temporary, dir_fd=directory_fd)
            except OSError:
                pass
            raise
        os.close(descriptor)

    @staticmethod
    def _sweep_temporaries(directory_fd: int) -> None:
        """Remove temporaries left by an interrupted publication (never the record)."""
        for name in os.listdir(directory_fd):
            if _TEMPORARY.fullmatch(name) is not None:
                try:
                    marker = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
                    if stat.S_ISREG(marker.st_mode):
                        os.unlink(name, dir_fd=directory_fd)
                except FileNotFoundError:
                    pass

    def prepared_names(self) -> Iterator[str]:  # pragma: no cover - diagnostics
        try:
            directory_fd = self._open_state_directory("prepared", create=False)
        except PreparedStateError:
            return iter(())
        try:
            return iter(sorted(name for name in os.listdir(directory_fd) if name.endswith(".json")))
        finally:
            os.close(directory_fd)
