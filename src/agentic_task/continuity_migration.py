"""One-time legacy migration layer for the shared continuity store.

This module holds the ``migrate``/``verify`` mechanics — TOCTOU/symlink-hardened
legacy scans, atomic migration publication, and migration-evidence sealing —
split out of :mod:`agentic_task.continuity` so the live continuity layer stays
reviewable.  Shared primitives remain in ``agentic_task.continuity`` and are
imported lazily inside functions: ``continuity`` re-exports this module's entry
points, so a module-level import here would create a cycle.
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import stat
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

_SEALED_INSTALL_RECEIPT_FIELDS = {
    "actions",
    "applied_at",
    "evidence_protocol",
    "home",
    "legacy_sources_deleted",
    "migration_evidence",
    "schema_version",
    "source",
    "source_head",
    "transaction",
    "transaction_sha256",
}
_COMPLETE_TRANSACTION_FIELDS = {
    "actions",
    "completed_at",
    "copy_only_migration",
    "evidence_protocol",
    "home",
    "migration_evidence_sha256",
    "receipt",
    "schema_version",
    "started_at",
    "status",
    "transaction",
}
_EVIDENCE_FIELDS = {"captured_at_ns", "manifests", "schema_version"}
_EVIDENCE_MANIFEST_FIELDS = {"entries", "manifest", "manifest_sha256"}
_EVIDENCE_ENTRY_FIELDS = {
    "kind",
    "runtime",
    "sha256",
    "source",
    "source_stat",
    "target",
}
_SOURCE_STAT_FIELDS = {"ctime_ns", "dev", "ino", "mtime_ns", "size"}
_EVIDENCE_PROTOCOL = "migration-evidence-v2"
_PROVISIONAL_EVIDENCE_TOKEN = object()


@dataclass(frozen=True)
class _ProvisionalMigrationEvidence:
    """Process-local evidence; never serialized as provisional authority."""

    home: Path
    value: dict[str, Any]
    token: object


def _read_regular_file_at(directory_fd: int, name: str, *, display: Path) -> bytes:
    from agentic_task import continuity

    return continuity._read_regular_file_record_at(directory_fd, name, display=display)[0]


def _read_regular_migration_file(path: Path) -> bytes:
    """Read a file through a held, non-symlinked parent descriptor."""
    from agentic_task import continuity

    absolute = Path(os.path.abspath(path))
    directory_fd = continuity._open_migration_directory_fd(absolute.parent)
    try:
        return _read_regular_file_at(directory_fd, absolute.name, display=absolute)
    finally:
        os.close(directory_fd)


def _read_regular_migration_file_record(path: Path) -> tuple[bytes, os.stat_result]:
    from agentic_task import continuity

    absolute = Path(os.path.abspath(path))
    directory_fd = continuity._open_migration_directory_fd(absolute.parent)
    try:
        return continuity._read_regular_file_record_at(directory_fd, absolute.name, display=absolute)
    finally:
        os.close(directory_fd)


def _temporary_migration_name(name: str) -> str:
    return f".{name}.{os.getpid()}.{secrets.token_hex(8)}.tmp"


def _write_migration_file_at(
    directory_fd: int,
    name: str,
    content: bytes,
    *,
    mode: int,
    replace: bool,
    timestamps_ns: tuple[int, int] | None = None,
) -> bool:
    """Publish bytes atomically under one already secured directory fd."""
    temporary = _temporary_migration_name(name)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_CLOEXEC", 0)
    flags |= getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(temporary, flags, mode, dir_fd=directory_fd)
    try:
        os.fchmod(descriptor, mode)
        with os.fdopen(descriptor, "wb", closefd=False) as handle:
            handle.write(content)
            handle.flush()
            os.fsync(descriptor)
        if timestamps_ns is not None:
            os.utime(descriptor, ns=timestamps_ns)
        if replace:
            try:
                leaf = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
            except FileNotFoundError:
                leaf = None
            if leaf is not None and not stat.S_ISREG(leaf.st_mode):
                raise OSError(f"migration destination is not a regular file: {name}")
            os.rename(
                temporary,
                name,
                src_dir_fd=directory_fd,
                dst_dir_fd=directory_fd,
            )
        else:
            os.link(
                temporary,
                name,
                src_dir_fd=directory_fd,
                dst_dir_fd=directory_fd,
                follow_symlinks=False,
            )
            os.unlink(temporary, dir_fd=directory_fd)
        os.fsync(directory_fd)
        return True
    finally:
        os.close(descriptor)
        try:
            os.unlink(temporary, dir_fd=directory_fd)
        except FileNotFoundError:
            pass


def _atomic_write_migration_file(
    path: Path,
    content: bytes,
    *,
    mode: int = 0o600,
    timestamps_ns: tuple[int, int] | None = None,
) -> None:
    from agentic_task import continuity

    absolute = Path(os.path.abspath(path))
    directory_fd = continuity._open_migration_directory_fd(absolute.parent, create=True)
    try:
        _write_migration_file_at(
            directory_fd,
            absolute.name,
            content,
            mode=mode,
            replace=True,
            timestamps_ns=timestamps_ns,
        )
    finally:
        os.close(directory_fd)


def _atomic_write_trusted_migration_file(path: Path, content: bytes, *, mode: int = 0o600) -> None:
    """Replace a record under the same fd whose store metadata is trusted."""
    from agentic_task import continuity

    absolute = Path(os.path.abspath(path))
    directory_fd = continuity._open_migration_directory_fd(absolute.parent, create=True)
    try:
        continuity._require_trusted_migration_store_metadata(
            absolute.parent,
            os.fstat(directory_fd),
        )
        _write_migration_file_at(
            directory_fd,
            absolute.name,
            content,
            mode=mode,
            replace=True,
        )
    finally:
        os.close(directory_fd)


def _exclusive_write_migration_file(path: Path, content: bytes, *, mode: int = 0o400) -> None:
    from agentic_task import continuity

    absolute = Path(os.path.abspath(path))
    directory_fd = continuity._open_migration_directory_fd(absolute.parent, create=True)
    try:
        continuity._require_trusted_migration_store_metadata(
            absolute.parent,
            os.fstat(directory_fd),
        )
        _write_migration_file_at(
            directory_fd,
            absolute.name,
            content,
            mode=mode,
            replace=False,
        )
    finally:
        os.close(directory_fd)


def _require_trusted_migration_store(path: Path, *, create: bool = False) -> None:
    from agentic_task import continuity

    descriptor = continuity._open_migration_directory_fd(path, create=create)
    try:
        continuity._require_trusted_migration_store_metadata(path, os.fstat(descriptor))
    finally:
        os.close(descriptor)


def _harden_legacy_manifest(
    path: Path, expected_content: bytes, expected_marker: os.stat_result
) -> None:
    from agentic_task import continuity

    absolute = Path(os.path.abspath(path))
    directory_fd = continuity._open_migration_directory_fd(absolute.parent)
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0)
    flags |= getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(absolute.name, flags, dir_fd=directory_fd)
        try:
            marker = os.fstat(descriptor)
            continuity._require_trusted_record_metadata(
                absolute, marker, allowed_modes=frozenset({0o600})
            )
            if continuity._source_stat_identity(marker) != continuity._source_stat_identity(
                expected_marker
            ):
                raise OSError(f"legacy migration manifest changed: {absolute}")
            chunks: list[bytes] = []
            while True:
                chunk = os.read(descriptor, 1024 * 1024)
                if not chunk:
                    break
                chunks.append(chunk)
            if b"".join(chunks) != expected_content:
                raise OSError(f"legacy migration manifest changed: {absolute}")
            os.fchmod(descriptor, 0o400)
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)


def _unlink_migration_file(path: Path, *, missing_ok: bool = False) -> None:
    from agentic_task import continuity

    absolute = Path(os.path.abspath(path))
    try:
        directory_fd = continuity._open_migration_directory_fd(absolute.parent)
    except FileNotFoundError:
        if missing_ok:
            return
        raise
    try:
        try:
            marker = os.stat(absolute.name, dir_fd=directory_fd, follow_symlinks=False)
        except FileNotFoundError:
            if missing_ok:
                return
            raise
        if not stat.S_ISREG(marker.st_mode):
            raise OSError(f"migration path is not a regular file: {absolute}")
        os.unlink(absolute.name, dir_fd=directory_fd)
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)


def _read_or_create_migration_target(
    path: Path,
    content: bytes,
    *,
    timestamps_ns: tuple[int, int],
) -> tuple[bytes, bool]:
    """Read an existing regular target or create it without clobbering races."""
    from agentic_task import continuity

    absolute = Path(os.path.abspath(path))
    directory_fd = continuity._open_migration_directory_fd(absolute.parent, create=True)
    try:
        try:
            return (
                _read_regular_file_at(directory_fd, absolute.name, display=absolute),
                False,
            )
        except FileNotFoundError:
            pass
        try:
            _write_migration_file_at(
                directory_fd,
                absolute.name,
                content,
                mode=0o600,
                replace=False,
                timestamps_ns=timestamps_ns,
            )
            return content, True
        except FileExistsError:
            return (
                _read_regular_file_at(directory_fd, absolute.name, display=absolute),
                False,
            )
    finally:
        os.close(directory_fd)


def _migration_evidence_identity(
    runtime: str, kind: str, source: Path, target: Path, digest: str
) -> tuple[str, str, Path, Path, str]:
    return runtime, kind, source, target, digest


def _migration_evidence_bytes(value: Mapping[str, Any]) -> bytes:
    from agentic_task import continuity

    return continuity._json_bytes(value)


def _prepare_migration_evidence_stores(home: Path) -> None:
    from agentic_task import continuity

    root = continuity.continuity_root(home)
    for store in (
        root / "migration" / "manifests",
        root / "migration" / "install-manifests",
        root / "migration" / "transactions",
    ):
        _require_trusted_migration_store(store, create=True)


def _capture_provisional_migration_evidence(
    home: Path, *, seal_legacy_manifests: bool
) -> _ProvisionalMigrationEvidence:
    from agentic_task import continuity

    home = home.expanduser().resolve()
    root = continuity.continuity_root(home)
    _prepare_migration_evidence_stores(home)
    manifest_root = root / "migration" / "manifests"
    records = continuity._read_migration_store(manifest_root)
    parsed: list[
        tuple[
            Path,
            bytes,
            os.stat_result,
            list[tuple[dict[str, Any], Path, Path]],
        ]
    ] = []
    for path, content, marker in records:
        value = json.loads(content.decode("utf-8"))
        entries = continuity._validated_migration_entries(root, value, manifest_path=path)
        parsed.append((path, content, marker, entries))
    if seal_legacy_manifests:
        for path, content, marker, _entries in parsed:
            if stat.S_IMODE(marker.st_mode) == 0o600:
                _harden_legacy_manifest(path, content, marker)
        records = continuity._read_migration_store(manifest_root, allowed_modes=frozenset({0o400}))
        parsed = []
        for path, content, marker in records:
            value = json.loads(content.decode("utf-8"))
            entries = continuity._validated_migration_entries(root, value, manifest_path=path)
            parsed.append((path, content, marker, entries))

    captured_at_ns = time.time_ns()
    evidence_manifests: list[dict[str, Any]] = []
    for path, content, _marker, entries in parsed:
        evidence_entries: list[dict[str, Any]] = []
        for entry, source, target in entries:
            source_content, source_marker = _read_regular_migration_file_record(source)
            digest = str(entry["sha256"])
            if hashlib.sha256(source_content).hexdigest() != digest:
                raise ValueError(f"hash mismatch: {source}")
            source_stat = continuity._source_stat_identity(source_marker)
            if source_stat["mtime_ns"] > captured_at_ns or source_stat["ctime_ns"] > captured_at_ns:
                raise ValueError(f"migration source is postdated: {source}")
            evidence_entries.append(
                {
                    "runtime": str(entry["runtime"]),
                    "kind": str(entry["kind"]),
                    "source": str(source),
                    "target": str(target),
                    "sha256": digest,
                    "source_stat": source_stat,
                }
            )
        evidence_manifests.append(
            {
                "manifest": str(path),
                "manifest_sha256": hashlib.sha256(content).hexdigest(),
                "entries": evidence_entries,
            }
        )
    value = {
        "schema_version": continuity.SCHEMA_VERSION,
        "captured_at_ns": captured_at_ns,
        "manifests": evidence_manifests,
    }
    return _ProvisionalMigrationEvidence(
        home=home,
        value=value,
        token=_PROVISIONAL_EVIDENCE_TOKEN,
    )


def _validate_migration_evidence(
    root: Path,
    value: object,
    manifest_info: Mapping[
        Path,
        tuple[
            bytes,
            os.stat_result,
            list[tuple[dict[str, Any], Path, Path]],
        ],
    ],
) -> dict[tuple[str, str, Path, Path, str], dict[str, int]]:
    from agentic_task import continuity

    if not isinstance(value, dict) or set(value) != _EVIDENCE_FIELDS:
        raise ValueError("migration evidence schema is invalid")
    captured_at_ns = value.get("captured_at_ns")
    manifests = value.get("manifests")
    if (
        not isinstance(captured_at_ns, int)
        or isinstance(captured_at_ns, bool)
        or captured_at_ns <= 0
        or not isinstance(manifests, list)
    ):
        raise ValueError("migration evidence metadata is invalid")
    paths: list[Path] = []
    trusted: dict[tuple[str, str, Path, Path, str], dict[str, int]] = {}
    for manifest_record in manifests:
        if (
            not isinstance(manifest_record, dict)
            or set(manifest_record) != _EVIDENCE_MANIFEST_FIELDS
        ):
            raise ValueError("migration evidence manifest is invalid")
        manifest = continuity._normalized_absolute_path(
            manifest_record.get("manifest"), field="manifest"
        )
        if manifest.parent != root / "migration" / "manifests":
            raise ValueError("migration evidence manifest leaves its store")
        info = manifest_info.get(manifest)
        if info is None:
            raise ValueError(f"missing evidenced migration manifest: {manifest}")
        content, marker, actual_entries = info
        continuity._require_trusted_record_metadata(
            manifest, marker, allowed_modes=frozenset({0o400})
        )
        manifest_digest = manifest_record.get("manifest_sha256")
        if (
            not isinstance(manifest_digest, str)
            or continuity._SHA256.fullmatch(manifest_digest) is None
            or manifest_digest != hashlib.sha256(content).hexdigest()
        ):
            raise ValueError("migration evidence manifest digest mismatch")
        evidence_entries = manifest_record.get("entries")
        if not isinstance(evidence_entries, list) or len(evidence_entries) != len(actual_entries):
            raise ValueError("migration evidence entries are incomplete")
        for evidence_entry, (entry, source, target) in zip(
            evidence_entries, actual_entries, strict=True
        ):
            if (
                not isinstance(evidence_entry, dict)
                or set(evidence_entry) != _EVIDENCE_ENTRY_FIELDS
            ):
                raise ValueError("migration evidence entry is invalid")
            runtime = entry["runtime"]
            kind = entry["kind"]
            digest = entry["sha256"]
            if evidence_entry != {
                "runtime": runtime,
                "kind": kind,
                "source": str(source),
                "target": str(target),
                "sha256": digest,
                "source_stat": evidence_entry.get("source_stat"),
            }:
                raise ValueError("migration evidence entry does not match manifest")
            source_stat = evidence_entry["source_stat"]
            if (
                not isinstance(source_stat, dict)
                or set(source_stat) != _SOURCE_STAT_FIELDS
                or not all(
                    isinstance(item, int) and not isinstance(item, bool)
                    for item in source_stat.values()
                )
                or source_stat["mtime_ns"] > captured_at_ns
                or source_stat["ctime_ns"] > captured_at_ns
            ):
                raise ValueError("migration evidence source stat is invalid")
            identity = _migration_evidence_identity(runtime, kind, source, target, digest)
            previous = trusted.setdefault(identity, dict(source_stat))
            if previous != source_stat:
                raise ValueError("conflicting migration source evidence")
        paths.append(manifest)
    if paths != sorted(paths) or len(paths) != len(set(paths)):
        raise ValueError("migration evidence manifests are not canonical")
    if set(paths) != set(manifest_info):
        raise ValueError("migration evidence does not cover every manifest")
    return trusted


def _require_iso_timestamp(value: object, *, field: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"{field} is not an ISO-8601 timestamp")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"{field} is not an ISO-8601 timestamp") from exc
    if parsed.tzinfo is None:
        raise ValueError(f"{field} is not timezone-aware")
    return value


def _validate_legacy_install_receipt(
    root: Path,
    value: Mapping[str, Any],
    manifest_info: Mapping[
        Path,
        tuple[
            bytes,
            os.stat_result,
            list[tuple[dict[str, Any], Path, Path]],
        ],
    ],
) -> None:
    """Validate old references without granting ephemeral-target authority."""
    from agentic_task import continuity

    reference = value.get("migration_manifest")
    digest = value.get("migration_manifest_sha256")
    if reference is None:
        if digest is not None:
            raise ValueError("null migration manifest has a digest")
        return
    manifest = continuity._normalized_absolute_path(reference, field="migration_manifest")
    if manifest.parent != root / "migration" / "manifests" or manifest.suffix != ".json":
        raise ValueError("migration manifest reference leaves its store")
    info = manifest_info.get(manifest)
    if info is None:
        raise ValueError(f"missing referenced migration manifest: {manifest}")
    if digest is not None:
        if (
            not isinstance(digest, str)
            or continuity._SHA256.fullmatch(digest) is None
            or digest != hashlib.sha256(info[0]).hexdigest()
        ):
            raise ValueError("migration manifest receipt digest mismatch")


def _validate_sealed_install_receipt(
    home: Path,
    root: Path,
    receipt_path: Path,
    receipt_content: bytes,
    receipt_marker: os.stat_result,
    receipt: object,
    manifest_info: Mapping[
        Path,
        tuple[
            bytes,
            os.stat_result,
            list[tuple[dict[str, Any], Path, Path]],
        ],
    ],
    transaction_info: Mapping[Path, tuple[bytes, os.stat_result, object]],
) -> dict[tuple[str, str, Path, Path, str], dict[str, int]]:
    """Validate the newest write-once receipt and its exact complete transaction."""
    from agentic_task import continuity

    del receipt_content  # The store reader already held and stabilized these exact bytes.
    continuity._require_trusted_record_metadata(
        receipt_path, receipt_marker, allowed_modes=frozenset({0o400})
    )
    if (
        not isinstance(receipt, dict)
        or set(receipt) != _SEALED_INSTALL_RECEIPT_FIELDS
        or receipt.get("schema_version") != continuity.SCHEMA_VERSION
        or receipt.get("evidence_protocol") != _EVIDENCE_PROTOCOL
        or receipt.get("home") != str(home)
        or receipt.get("legacy_sources_deleted") is not False
        or not isinstance(receipt.get("source"), str)
        or not receipt.get("source")
        or (
            receipt.get("source_head") is not None
            and not isinstance(receipt.get("source_head"), str)
        )
        or not isinstance(receipt.get("actions"), list)
    ):
        raise ValueError("sealed install receipt metadata is invalid")
    _require_iso_timestamp(receipt.get("applied_at"), field="applied_at")
    transaction_path = continuity._normalized_absolute_path(
        receipt.get("transaction"), field="transaction"
    )
    if (
        transaction_path.parent != root / "migration" / "transactions"
        or transaction_path.suffix != ".json"
    ):
        raise ValueError("transaction reference leaves its store")
    transaction_record = transaction_info.get(transaction_path)
    if transaction_record is None:
        raise ValueError(f"missing referenced transaction: {transaction_path}")
    transaction_content, transaction_marker, transaction = transaction_record
    continuity._require_trusted_record_metadata(
        transaction_path,
        transaction_marker,
        allowed_modes=frozenset({0o400}),
    )
    transaction_digest = receipt.get("transaction_sha256")
    if (
        not isinstance(transaction_digest, str)
        or continuity._SHA256.fullmatch(transaction_digest) is None
        or transaction_digest != hashlib.sha256(transaction_content).hexdigest()
    ):
        raise ValueError("complete transaction digest mismatch")
    evidence = receipt.get("migration_evidence")
    evidence_digest = hashlib.sha256(_migration_evidence_bytes(evidence)).hexdigest()
    if (
        not isinstance(transaction, dict)
        or set(transaction) != _COMPLETE_TRANSACTION_FIELDS
        or transaction.get("schema_version") != continuity.SCHEMA_VERSION
        or transaction.get("evidence_protocol") != _EVIDENCE_PROTOCOL
        or transaction.get("status") != "complete"
        or transaction.get("home") != str(home)
        or transaction.get("transaction") != str(transaction_path)
        or transaction.get("receipt") != str(receipt_path)
        or transaction.get("migration_evidence_sha256") != evidence_digest
        or transaction.get("actions") != receipt.get("actions")
        or not isinstance(transaction.get("copy_only_migration"), dict)
    ):
        raise ValueError("complete transaction metadata is invalid")
    _require_iso_timestamp(transaction.get("started_at"), field="started_at")
    _require_iso_timestamp(transaction.get("completed_at"), field="completed_at")
    return _validate_migration_evidence(root, evidence, manifest_info)


def _require_regular_migration_directory(path: Path) -> None:
    """Require every directory component to exist without symlinks."""
    from agentic_task import continuity

    descriptor = continuity._open_migration_directory_fd(path)
    os.close(descriptor)


def _scan_regular_migration_files(
    source_base: Path,
) -> list[tuple[Path, bytes, os.stat_result]]:
    """Enumerate a legacy tree without resolving any pathname symlink."""
    from agentic_task import continuity

    absolute = Path(os.path.abspath(source_base))
    root_fd = continuity._open_migration_directory_fd(absolute)
    result: list[tuple[Path, bytes, os.stat_result]] = []

    def scan(directory_fd: int, relative: Path) -> None:
        for name in sorted(os.listdir(directory_fd)):
            display = absolute / relative / name
            try:
                marker = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
            except OSError as exc:
                raise continuity.ContinuityError(
                    f"unreadable legacy migration path: {display}"
                ) from exc
            child_relative = relative / name
            if stat.S_ISDIR(marker.st_mode):
                try:
                    child_fd = os.open(
                        name, continuity._migration_directory_flags(), dir_fd=directory_fd
                    )
                except OSError as exc:
                    raise continuity.ContinuityError(
                        f"unsafe legacy migration source: {display}"
                    ) from exc
                try:
                    scan(child_fd, child_relative)
                finally:
                    os.close(child_fd)
                continue
            if stat.S_ISLNK(marker.st_mode) or not stat.S_ISREG(marker.st_mode):
                raise continuity.ContinuityError(f"unsafe legacy migration source: {display}")
            try:
                content, opened = continuity._read_regular_file_record_at(
                    directory_fd, name, display=display
                )
            except OSError as exc:
                raise continuity.ContinuityError(
                    f"unsafe legacy migration source: {display}"
                ) from exc
            result.append((child_relative, content, opened))

    try:
        scan(root_fd, Path())
    finally:
        os.close(root_fd)
    return result


def _copy_preserving_collision(
    content: bytes,
    target: Path,
    runtime: str,
    *,
    source_marker: os.stat_result,
) -> tuple[Path, str]:
    from agentic_task import continuity

    digest = hashlib.sha256(content).hexdigest()
    timestamps = (source_marker.st_atime_ns, source_marker.st_mtime_ns)
    existing, created = _read_or_create_migration_target(target, content, timestamps_ns=timestamps)
    if hashlib.sha256(existing).hexdigest() == digest:
        return target, "copied" if created else "deduplicated"

    collision = continuity._migration_collision_target(target, runtime, digest)
    existing, created = _read_or_create_migration_target(
        collision, content, timestamps_ns=timestamps
    )
    if hashlib.sha256(existing).hexdigest() != digest:
        raise continuity.ContinuityError(f"unresolved migration collision: {collision}")
    return (
        collision,
        "copied-collision" if created else "deduplicated-collision",
    )


def migration_plan(home: Path | None = None, *, apply: bool = False) -> dict[str, Any]:
    from agentic_task import continuity

    home = (home or Path.home()).expanduser().resolve()
    root = continuity.continuity_root(home)
    if apply:
        with continuity._migration_lock(root):
            return _migration_plan_unlocked(home, root, apply=True)
    return _migration_plan_unlocked(home, root, apply=False)


def _migration_plan_unlocked(home: Path, root: Path, *, apply: bool) -> dict[str, Any]:
    from agentic_task import continuity

    legacy = (
        ("claude", home / ".claude"),
        ("codex", home / ".Codex"),
        ("codex", home / ".codex"),
    )
    entries: list[dict[str, Any]] = []
    seen_sources: set[tuple[int, int]] = set()
    kinds = tuple(continuity._migration_target_roots(root))
    planned: list[tuple[str, str, Path, Path, bytes, os.stat_result]] = []
    for runtime, runtime_root in legacy:
        try:
            runtime_fd = continuity._open_migration_directory_fd(runtime_root)
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise continuity.ContinuityError(f"unsafe legacy runtime root: {runtime_root}") from exc
        try:
            marker = os.fstat(runtime_fd)
        finally:
            os.close(runtime_fd)
        identity = (marker.st_dev, marker.st_ino)
        if identity in seen_sources:
            continue
        seen_sources.add(identity)
        for relative_name in kinds:
            source_base = runtime_root / relative_name
            try:
                sources = _scan_regular_migration_files(source_base)
            except FileNotFoundError:
                continue
            except continuity.ContinuityError:
                raise
            except OSError as exc:
                raise continuity.ContinuityError(
                    f"unsafe legacy migration root: {source_base}"
                ) from exc
            for relative, source_content, source_marker in sources:
                source = Path(os.path.abspath(source_base / relative))
                target = continuity._migration_base_target(
                    root, source, runtime=runtime, kind=relative_name
                )
                planned.append(
                    (
                        runtime,
                        relative_name,
                        source,
                        target,
                        source_content,
                        source_marker,
                    )
                )

    for runtime, relative_name, source, target, source_content, source_marker in planned:
        source_hash = hashlib.sha256(source_content).hexdigest()
        record = {
            "runtime": runtime,
            "kind": relative_name,
            "source": str(source),
            "target": str(target),
            "sha256": source_hash,
            "status": "planned",
        }
        if apply:
            actual, status = _copy_preserving_collision(
                source_content,
                target,
                runtime,
                source_marker=source_marker,
            )
            record["target"] = str(actual)
            record["status"] = status
            record["target_sha256"] = hashlib.sha256(
                _read_regular_migration_file(actual)
            ).hexdigest()
            record["verified"] = record["target_sha256"] == record["sha256"]
            if not record["verified"]:
                raise continuity.ContinuityError(f"migration hash mismatch: {actual}")
        entries.append(record)
    result: dict[str, Any] = {
        "schema_version": continuity.SCHEMA_VERSION,
        "mode": "apply" if apply else "dry-run",
        "canonical_root": str(root),
        "legacy_sources_deleted": False,
        "entries": entries,
    }
    if apply:
        template = root / "checkpoints" / "TEMPLATE.md"
        readme = root / "checkpoints" / "README.md"
        metadata_changed = False
        try:
            template_current = _read_regular_migration_file(template)
        except FileNotFoundError:
            template_current = None
        if template_current != continuity.CHECKPOINT_TEMPLATE.encode():
            _atomic_write_migration_file(template, continuity.CHECKPOINT_TEMPLATE.encode())
            metadata_changed = True
        try:
            readme_current = _read_regular_migration_file(readme)
        except FileNotFoundError:
            readme_current = None
        if readme_current != continuity.CHECKPOINT_README.encode():
            _atomic_write_migration_file(readme, continuity.CHECKPOINT_README.encode())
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
            _require_trusted_migration_store(manifest.parent, create=True)
            _exclusive_write_migration_file(manifest, continuity._json_bytes(result), mode=0o400)
    return result


def verify_install(
    home: Path | None = None,
    *,
    provisional_evidence: _ProvisionalMigrationEvidence | None = None,
) -> dict[str, Any]:
    from agentic_task import continuity

    home = (home or Path.home()).expanduser().resolve()
    root = continuity.continuity_root(home)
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
    install_manifest_root = root / "migration" / "install-manifests"
    transaction_root = root / "migration" / "transactions"
    try:
        manifest_records = continuity._read_migration_store(manifest_root)
    except OSError as exc:
        manifest_records = []
        migration_errors.append(f"invalid migration manifest store {manifest_root}: {exc}")
    try:
        install_manifest_records = continuity._read_migration_store(install_manifest_root)
    except OSError as exc:
        install_manifest_records = []
        migration_errors.append(f"invalid install manifest store {install_manifest_root}: {exc}")
    try:
        transaction_records = continuity._read_migration_store(transaction_root)
    except OSError as exc:
        transaction_records = []
        migration_errors.append(f"invalid transaction store {transaction_root}: {exc}")

    manifest_info: dict[
        Path,
        tuple[
            bytes,
            os.stat_result,
            list[tuple[dict[str, Any], Path, Path]],
        ],
    ] = {}
    for manifest, manifest_content, manifest_marker in manifest_records:
        try:
            migration = json.loads(manifest_content.decode("utf-8"))
            entries = continuity._validated_migration_entries(
                root, migration, manifest_path=manifest
            )
            manifest_info[manifest] = (manifest_content, manifest_marker, entries)
        except (
            OSError,
            UnicodeDecodeError,
            json.JSONDecodeError,
            RecursionError,
            ValueError,
        ) as exc:
            migration_errors.append(f"invalid migration manifest {manifest}: {exc}")

    transaction_info: dict[Path, tuple[bytes, os.stat_result, object]] = {}
    for transaction_path, transaction_content, transaction_marker in transaction_records:
        try:
            transaction = json.loads(transaction_content.decode("utf-8"))
            if not isinstance(transaction, dict):
                raise ValueError("transaction is not an object")
            transaction_info[transaction_path] = (
                transaction_content,
                transaction_marker,
                transaction,
            )
        except (
            UnicodeDecodeError,
            json.JSONDecodeError,
            RecursionError,
            ValueError,
        ) as exc:
            migration_errors.append(f"invalid transaction {transaction_path}: {exc}")

    receipt_info: list[tuple[Path, bytes, os.stat_result, dict[str, Any]]] = []
    for receipt_path, receipt_content, receipt_marker in install_manifest_records:
        try:
            receipt = json.loads(receipt_content.decode("utf-8"))
            if not isinstance(receipt, dict):
                raise ValueError("install manifest is not an object")
            receipt_info.append((receipt_path, receipt_content, receipt_marker, receipt))
        except (
            UnicodeDecodeError,
            json.JSONDecodeError,
            RecursionError,
            ValueError,
        ) as exc:
            migration_errors.append(f"invalid install manifest {receipt_path}: {exc}")

    trusted_source_stats: dict[tuple[str, str, Path, Path, str], dict[str, int]] = {}
    sealed_migration_evidence = False
    if provisional_evidence is not None:
        try:
            if (
                not isinstance(provisional_evidence, _ProvisionalMigrationEvidence)
                or provisional_evidence.token is not _PROVISIONAL_EVIDENCE_TOKEN
                or provisional_evidence.home != home
            ):
                raise ValueError("provisional migration evidence is not process-bound")
            trusted_source_stats = _validate_migration_evidence(
                root,
                provisional_evidence.value,
                manifest_info,
            )
        except (OSError, TypeError, ValueError) as exc:
            migration_errors.append(f"invalid provisional migration evidence: {exc}")
    else:
        sealed_receipts = [
            record
            for record in receipt_info
            if (
                record[3].get("evidence_protocol") == _EVIDENCE_PROTOCOL
                or "migration_evidence" in record[3]
                or "transaction_sha256" in record[3]
            )
        ]
        if sealed_receipts:
            receipt_path, receipt_content, receipt_marker, receipt = max(
                sealed_receipts, key=lambda record: record[0]
            )
            try:
                trusted_source_stats = _validate_sealed_install_receipt(
                    home,
                    root,
                    receipt_path,
                    receipt_content,
                    receipt_marker,
                    receipt,
                    manifest_info,
                    transaction_info,
                )
                sealed_migration_evidence = True
            except (
                OSError,
                TypeError,
                UnicodeDecodeError,
                RecursionError,
                ValueError,
            ) as exc:
                migration_errors.append(f"invalid sealed install receipt {receipt_path}: {exc}")
        else:
            for receipt_path, _content, _marker, receipt in receipt_info:
                try:
                    _validate_legacy_install_receipt(root, receipt, manifest_info)
                except (OSError, TypeError, RecursionError, ValueError) as exc:
                    migration_errors.append(f"invalid install manifest {receipt_path}: {exc}")

    for _manifest, (_content, _marker, entries) in manifest_info.items():
        for entry, source, target in entries:
            expected = str(entry["sha256"])
            try:
                source_content, source_marker = _read_regular_migration_file_record(source)
                source_hash = hashlib.sha256(source_content).hexdigest()
            except OSError as exc:
                migration_errors.append(f"{source}: {exc}")
                continue
            if expected != source_hash:
                migration_errors.append(f"hash mismatch: {source}")
                continue
            identity = _migration_evidence_identity(
                str(entry["runtime"]),
                str(entry["kind"]),
                source,
                target,
                expected,
            )
            trusted_stat = trusted_source_stats.get(identity)
            if (
                trusted_stat is not None
                and continuity._source_stat_identity(source_marker) != trusted_stat
            ):
                migration_errors.append(f"source identity drift: {source}")
                continue
            try:
                target_content = _read_regular_migration_file(target)
            except FileNotFoundError as exc:
                try:
                    _require_regular_migration_directory(target.parent)
                    missing_leaf = True
                except OSError:
                    missing_leaf = False
                if missing_leaf and trusted_stat is not None and entry["kind"] == "active-jobs":
                    try:
                        source_record = json.loads(source_content.decode("utf-8"))
                    except (
                        UnicodeDecodeError,
                        json.JSONDecodeError,
                        RecursionError,
                    ):
                        source_record = None
                    if isinstance(source_record, dict) and continuity._active_job_expired(
                        source_record
                    ):
                        verified_migration_entries += 1
                        continue
                migration_errors.append(f"{target}: {exc}")
                continue
            except OSError as exc:
                migration_errors.append(f"{target}: {exc}")
                continue
            target_hash = hashlib.sha256(target_content).hexdigest()
            if expected != target_hash:
                migration_errors.append(f"hash mismatch: {target}")
                continue
            verified_migration_entries += 1
    return {
        "ok": not missing and not split and executable_ok and not migration_errors,
        "canonical_root": str(root),
        "missing": missing,
        "split_claude_skills": split,
        "claude_skill_targets": claude_links,
        "executable_ok": executable_ok,
        "migration_errors": migration_errors,
        "verified_migration_entries": verified_migration_entries,
        "sealed_migration_evidence": sealed_migration_evidence,
    }
