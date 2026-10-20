"""Process-local repository binding installed by the verified toolchain."""

from __future__ import annotations

import errno
import os
import hashlib
import stat
import subprocess
import sys
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator, Mapping
from weakref import WeakValueDictionary


class VerifiedContextError(RuntimeError):
    """A child command attempted to escape its verified repository."""


@dataclass
class _InstallerTransaction:
    """Process-local authority; never reconstructed from caller environment."""

    repo: Path
    plan: Any = None
    consumed: bool = False
    active: bool = False
    lock_changed: bool = False
    lock_removed: bool = False
    agents_removed: bool = False
    lock_marker: str | None = None
    lock_sha256: str | None = None
    agents_identity: str | None = None


_installer_dispatch: _InstallerTransaction | None = None


@dataclass
class _InitRecovery:
    """One failed authenticated apply, held roots and its actual applied journal."""

    plan: Any
    roots: Any
    previous: tuple[str | None, ...]
    journal: tuple[Any, ...] = ()
    active: bool = False
    drift: str | None = None


_init_plans: WeakValueDictionary[int, Any] = WeakValueDictionary()
_init_recovery: _InitRecovery | None = None


def _register_init_plan(plan: Any) -> None:
    if os.environ.get("AGENTIC_VERIFIED_REPO"):
        _init_plans[id(plan)] = plan


def _forget_init_plan(plan: Any) -> None:
    _init_plans.pop(id(plan), None)


def _arm_init_recovery(plan: Any, roots: Any) -> _InitRecovery | None:
    global _init_recovery
    if not os.environ.get("AGENTIC_VERIFIED_REPO") or plan.command != "init":
        return None
    if _init_recovery is not None or _init_plans.pop(id(plan), None) is not plan:
        raise VerifiedContextError("verified initialization requires its authenticated plan")
    require_verified_repo(plan.repo)
    recovery = _InitRecovery(plan, roots, _previous_release_values())
    _init_recovery = recovery
    return recovery


def _activate_init_recovery(recovery: _InitRecovery | None, journal: tuple[Any, ...]) -> None:
    if recovery is not None:
        if recovery is not _init_recovery or recovery.active or not journal:
            raise VerifiedContextError("invalid failed initialization recovery")
        recovery.journal = journal
        recovery.active = True


def _revoke_init_recovery(recovery: _InitRecovery | None) -> None:
    global _init_recovery
    if recovery is not None:
        recovery.active = False
        recovery.journal = ()
        if _init_recovery is recovery:
            _init_recovery = None


def _check_init_recovery(recovery: _InitRecovery, plan: Any, roots: Any, applied: Any) -> None:
    if (
        recovery is not _init_recovery or not recovery.active
        or recovery.plan is not plan or recovery.roots is not roots
        or not any(applied is entry for entry in recovery.journal)
        or _previous_release_values() != recovery.previous
    ):
        raise VerifiedContextError("initialization recovery binding changed or expired")


def _require_verified_repo_for_recovery(
    repo: Path, recovery: _InitRecovery, plan: Any, roots: Any, applied: Any,
) -> Path:
    _check_init_recovery(recovery, plan, roots, applied)
    if repo != recovery.plan.repo:
        raise VerifiedContextError("initialization recovery repository changed")
    return _require_verified_repo(repo, recovery=recovery)


@contextmanager
def verified_dispatch(module: str, arguments: list[str]) -> Iterator[None]:
    """Bootstrap-only scope for one exact verified uninstall invocation."""
    global _installer_dispatch
    repo = require_verified_repo(_required_environment("AGENTIC_VERIFIED_REPO"))
    if _installer_dispatch is not None:
        raise VerifiedContextError("nested verified installer dispatch")
    exact = module == "agentic_task.cli" and arguments in (
        ["uninit", str(repo), "--apply"],
        ["uninit", str(repo), "--apply", "--json"],
    )
    authority = _InstallerTransaction(repo) if exact else None
    _installer_dispatch = authority
    try:
        yield
    finally:
        if authority is not None:
            authority.active = False
            authority.consumed = True
            authority.plan = None
        _installer_dispatch = None
        _init_plans.clear()
        _revoke_init_recovery(_init_recovery)


def _register_uninit_plan(plan: Any) -> None:
    """Called only after the installer authenticates manifest and Git receipt."""
    authority = _installer_dispatch
    if authority is not None and not authority.consumed and plan.repo == authority.repo:
        if authority.plan is not None:
            raise VerifiedContextError("verified uninstall plan already issued")
        authority.plan = plan


def _begin_installer_transaction(plan: Any) -> _InstallerTransaction | None:
    if not os.environ.get("AGENTIC_VERIFIED_REPO"):
        return None
    if plan.command != "uninit":
        expected_digest = os.environ.get(
            "AGENTIC_VERIFIED_REPO_LOCK_TARGET_SHA256"
            if os.environ.get("AGENTIC_VERIFIED_REPO_LOCK_STATE") == "migration-existing"
            else "AGENTIC_VERIFIED_REPO_LOCK_SHA256"
        )
        if any(
            change.scope == "repo" and change.path == Path(".agents/toolchain-lock.json")
            and (
                plan.command != "init" or change.after is None
                or hashlib.sha256(change.after).hexdigest() != expected_digest
            )
            for change in plan.changes
        ) or any(
            directory.scope == "repo" and directory.path == Path(".agents")
            for directory in plan.remove_directories
        ):
            raise VerifiedContextError("verified lock removal requires its authenticated dispatch plan")
        return None
    authority = _installer_dispatch
    if (
        authority is None or authority.consumed or authority.plan is not plan
        or authority.repo != plan.repo
    ):
        raise VerifiedContextError("verified uninstall requires its authenticated dispatch plan")
    authority.consumed = True
    authority.active = True
    return authority


def _check_installer_transaction(transaction: _InstallerTransaction, repo: Path) -> None:
    if (
        transaction is not _installer_dispatch or not transaction.active
        or not transaction.consumed or transaction.repo != repo
    ):
        raise VerifiedContextError("verified installer transaction is no longer active")


def _finish_installer_transaction(transaction: _InstallerTransaction | None) -> None:
    # Restoration creates new inodes. Only the authenticated restoration path
    # supplies these markers; absence authority is never exported to the env.
    if transaction is not None:
        _check_installer_transaction(transaction, transaction.repo)
        if not transaction.lock_changed and transaction.lock_marker is not None:
            os.environ["AGENTIC_VERIFIED_REPO_LOCK_MARKER"] = transaction.lock_marker
        if not transaction.agents_removed and transaction.agents_identity is not None:
            os.environ["AGENTIC_VERIFIED_REPO_AGENTS_IDENTITY"] = transaction.agents_identity
        transaction.active = False
    if _installer_dispatch is not None:
        _installer_dispatch.consumed = True
        _installer_dispatch.plan = None


def _reject_fd_access_controls(descriptor: int, display: Path) -> None:
    if sys.platform == "darwin":
        import ctypes

        libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
        libc.acl_get_fd_np.argtypes = [ctypes.c_int, ctypes.c_int]
        libc.acl_get_fd_np.restype = ctypes.c_void_p
        libc.acl_to_text.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ssize_t)]
        libc.acl_to_text.restype = ctypes.c_void_p
        libc.acl_free.argtypes = [ctypes.c_void_p]
        libc.acl_free.restype = ctypes.c_int
        acl = libc.acl_get_fd_np(descriptor, 0x00000100)
        if not acl:
            error = ctypes.get_errno()
            if error == errno.ENOENT:
                return
            raise VerifiedContextError(f"could not recheck access controls: {display}")
        text_pointer: int | None = None
        try:
            length = ctypes.c_ssize_t()
            text_pointer = libc.acl_to_text(acl, ctypes.byref(length))
            if not text_pointer:
                raise VerifiedContextError(f"could not recheck access controls: {display}")
            try:
                text = ctypes.string_at(text_pointer, length.value).decode("utf-8", "strict")
            except UnicodeError as exc:
                raise VerifiedContextError(f"verified path ACL is not UTF-8: {display}") from exc
            for raw_entry in text.splitlines():
                entry = raw_entry.strip().lower()
                if not entry or entry.startswith("!#acl") or ":deny:" in entry:
                    continue
                raise VerifiedContextError(
                    f"verified path has unsupported access controls: {display}"
                )
        finally:
            if text_pointer:
                libc.acl_free(text_pointer)
            libc.acl_free(acl)
        return

    listxattr = getattr(os, "listxattr", None)
    attributes: set[str] = set()
    if listxattr is not None:
        try:
            attributes = set(listxattr(descriptor))
        except OSError as exc:
            if exc.errno not in {errno.ENOTSUP, errno.EOPNOTSUPP}:
                raise VerifiedContextError(f"could not recheck access controls: {display}") from exc
    acl_names = {"com.apple.acl.text", "system.posix_acl_access", "system.posix_acl_default"}
    if sys.platform != "darwin" and attributes.intersection(acl_names):
        raise VerifiedContextError(f"verified path has unsupported access controls: {display}")


def _directory_marker(marker: os.stat_result) -> str:
    return ":".join(
        str(value)
        for value in (
            marker.st_dev,
            marker.st_ino,
            stat.S_IMODE(marker.st_mode),
            marker.st_uid,
            marker.st_nlink,
        )
    )


def _mutable_directory_marker(marker: os.stat_result) -> str:
    """Return stable identity for a held directory with mutable children."""
    return ":".join(
        str(value)
        for value in (
            marker.st_dev,
            marker.st_ino,
            stat.S_IMODE(marker.st_mode),
            marker.st_uid,
        )
    )


def _file_marker(marker: os.stat_result) -> str:
    return ":".join(
        str(value)
        for value in (
            marker.st_dev,
            marker.st_ino,
            stat.S_IMODE(marker.st_mode),
            marker.st_uid,
            marker.st_nlink,
            marker.st_size,
            marker.st_mtime_ns,
            marker.st_ctime_ns,
        )
    )


def _read_limited(descriptor: int, maximum: int) -> bytes:
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = os.read(descriptor, min(65536, maximum + 1 - total))
        if not chunk:
            return b"".join(chunks)
        chunks.append(chunk)
        total += len(chunk)
        if total > maximum:
            raise VerifiedContextError("verified file exceeded its size limit")


def _run_git_bounded(command: list[str]) -> subprocess.CompletedProcess[bytes]:
    process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    buffers = (bytearray(), bytearray())
    exceeded = threading.Event()
    reader_errors: list[BaseException] = []

    def drain(stream: object, buffer: bytearray) -> None:
        try:
            while chunk := stream.read(4096):  # type: ignore[attr-defined]
                if len(buffer) + len(chunk) > 4096:
                    exceeded.set()
                    try:
                        process.kill()
                    except OSError:
                        pass
                    continue
                if not exceeded.is_set():
                    buffer.extend(chunk)
        except BaseException as exc:  # pragma: no cover - defensive OS boundary
            reader_errors.append(exc)

    assert process.stdout is not None and process.stderr is not None
    readers = (
        threading.Thread(target=drain, args=(process.stdout, buffers[0]), daemon=True),
        threading.Thread(target=drain, args=(process.stderr, buffers[1]), daemon=True),
    )
    for reader in readers:
        reader.start()
    timed_out = False
    try:
        returncode = process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        timed_out = True
        process.kill()
        returncode = process.wait()
    finally:
        for reader in readers:
            reader.join(timeout=5)
    if any(reader.is_alive() for reader in readers) or reader_errors:
        raise VerifiedContextError("verified Git command output failed")
    if exceeded.is_set():
        raise VerifiedContextError("verified Git command exceeded its output limit")
    if timed_out:
        raise VerifiedContextError("verified Git command timed out")
    return subprocess.CompletedProcess(command, returncode, bytes(buffers[0]), bytes(buffers[1]))


def _open_directory(path: Path, label: str) -> int:
    if not path.is_absolute() or os.fspath(path) != os.path.normpath(path):
        raise VerifiedContextError(f"verified {label} path is not canonical")
    required = ("O_DIRECTORY", "O_NOFOLLOW")
    if any(not hasattr(os, name) for name in required) or os.open not in os.supports_dir_fd:
        raise VerifiedContextError("verified repository requires POSIX no-follow support")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    descriptor = os.open("/", flags)
    current = Path("/")
    try:
        root_marker = os.fstat(descriptor)
        if (
            not stat.S_ISDIR(root_marker.st_mode)
            or root_marker.st_uid not in {0, os.geteuid()}
            or stat.S_IMODE(root_marker.st_mode) & 0o022
        ):
            raise VerifiedContextError(f"verified {label} root metadata changed")
        _reject_fd_access_controls(descriptor, current)
        for component in path.parts[1:]:
            marker = os.stat(component, dir_fd=descriptor, follow_symlinks=False)
            current /= component
            if (
                not stat.S_ISDIR(marker.st_mode)
                or marker.st_uid not in {0, os.geteuid()}
                or stat.S_IMODE(marker.st_mode) & 0o022
            ):
                raise VerifiedContextError(f"verified {label} path metadata changed")
            child = os.open(component, flags, dir_fd=descriptor)
            opened = os.fstat(child)
            if (opened.st_dev, opened.st_ino) != (marker.st_dev, marker.st_ino):
                os.close(child)
                raise VerifiedContextError(f"verified {label} path changed")
            _reject_fd_access_controls(child, current)
            os.close(descriptor)
            descriptor = child
        return descriptor
    except VerifiedContextError:
        os.close(descriptor)
        raise
    except OSError as exc:
        os.close(descriptor)
        raise VerifiedContextError(f"verified {label} path changed") from exc


def open_verified_directory(path: Path, label: str) -> int:
    """Open a fully no-follow, ACL-checked trusted directory; caller closes fd."""
    return _open_directory(path, label)


def reject_fd_access_controls(descriptor: int, display: Path) -> None:
    """Fail closed if a held descriptor has unsupported access controls."""
    _reject_fd_access_controls(descriptor, display)


def _directory_identity(path: Path, label: str) -> str:
    descriptor = _open_directory(path, label)
    try:
        marker = os.fstat(descriptor)
        return _directory_marker(marker)
    finally:
        os.close(descriptor)


def _mutable_directory_identity(path: Path, label: str) -> str:
    """Bind a directory whose direct-child set is expected to change.

    The no-follow walk still rechecks directory type, owner, mode, ACLs, and
    inode identity.  Link count is deliberately excluded: creating a reviewed
    child directory changes it on POSIX filesystems without replacing the
    bound directory.
    """
    descriptor = _open_directory(path, label)
    try:
        return _mutable_directory_marker(os.fstat(descriptor))
    finally:
        os.close(descriptor)


def open_verified_governance_credential_root(
    environ: Mapping[str, str] | None = None,
) -> tuple[Path, int]:
    """Open the launcher-bound governance credential root for descriptor-relative I/O.

    The caller owns the returned descriptor and must close it.  This intentionally
    repeats the no-follow ancestor, ownership, mode, ACL, and identity checks at
    the point where a governance client is about to read or replace a credential.
    """
    environment = os.environ if environ is None else environ
    public_value = environment.get("AGENTIC_GOVERNANCE_CREDENTIAL_ROOT")
    verified_value = environment.get("AGENTIC_VERIFIED_GOVERNANCE_CREDENTIAL_ROOT")
    expected_identity = environment.get("AGENTIC_VERIFIED_GOVERNANCE_CREDENTIAL_ROOT_IDENTITY")
    if (
        not public_value
        or not verified_value
        or not expected_identity
        or public_value != verified_value
    ):
        raise VerifiedContextError("verified governance credential-root binding is incomplete")

    path = Path(verified_value)
    descriptor = _open_directory(path, "governance credential root")
    try:
        marker = os.fstat(descriptor)
        if (
            not stat.S_ISDIR(marker.st_mode)
            or marker.st_uid != os.geteuid()
            or stat.S_IMODE(marker.st_mode) != 0o700
            or _mutable_directory_marker(marker) != expected_identity
        ):
            raise VerifiedContextError("verified governance credential root changed")
        return path, descriptor
    except BaseException:
        os.close(descriptor)
        raise


def open_verified_active_binding_output_root(
    environ: Mapping[str, str] | None = None,
) -> tuple[Path, int]:
    """Reopen the launcher-bound active-binding output root; caller closes fd."""
    environment = os.environ if environ is None else environ
    path_text = environment.get("AGENTIC_VERIFIED_ACTIVE_BINDING_OUTPUT_ROOT")
    expected_identity = environment.get("AGENTIC_VERIFIED_ACTIVE_BINDING_OUTPUT_ROOT_IDENTITY")
    if not path_text or not expected_identity:
        raise VerifiedContextError("verified active-binding output-root binding is incomplete")
    path = Path(path_text)
    descriptor = _open_directory(path, "active-binding output root")
    try:
        marker = os.fstat(descriptor)
        if (
            not stat.S_ISDIR(marker.st_mode)
            or marker.st_uid != os.geteuid()
            or stat.S_IMODE(marker.st_mode) != 0o700
            or _mutable_directory_marker(marker) != expected_identity
        ):
            raise VerifiedContextError("verified active-binding output root changed")
        return path, descriptor
    except BaseException:
        os.close(descriptor)
        raise


def _regular_identity(path: Path) -> str:
    parent_fd = _open_directory(path.parent, "trusted executable parent")
    try:
        before = os.stat(path.name, dir_fd=parent_fd, follow_symlinks=False)
        descriptor = os.open(
            path.name,
            os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0),
            dir_fd=parent_fd,
        )
        try:
            marker = os.fstat(descriptor)
            if (
                not stat.S_ISREG(marker.st_mode)
                or marker.st_uid not in {0, os.geteuid()}
                or stat.S_IMODE(marker.st_mode) & 0o022
                or (marker.st_nlink != 1 and marker.st_uid != 0)
                or (before.st_dev, before.st_ino) != (marker.st_dev, marker.st_ino)
            ):
                raise VerifiedContextError("verified executable changed")
            _reject_fd_access_controls(descriptor, path)
            return _file_marker(marker)
        finally:
            os.close(descriptor)
    except OSError as exc:
        raise VerifiedContextError("verified executable changed") from exc
    finally:
        os.close(parent_fd)


def _git_marker(repo: Path) -> tuple[str, str, str, str]:
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    repo_fd = os.open(repo, flags)
    try:
        marker = os.stat(".git", dir_fd=repo_fd, follow_symlinks=False)
        identity = f"{marker.st_dev}:{marker.st_ino}"
        if stat.S_ISDIR(marker.st_mode):
            return (
                "directory",
                identity,
                "",
                _mutable_directory_identity(repo / ".git", ".git marker"),
            )
        if (
            not stat.S_ISREG(marker.st_mode)
            or marker.st_nlink != 1
            or marker.st_uid not in {0, os.geteuid()}
            or stat.S_IMODE(marker.st_mode) & 0o022
        ):
            raise VerifiedContextError("verified .git marker changed")
        descriptor = os.open(
            ".git",
            os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0),
            dir_fd=repo_fd,
        )
        try:
            opened = os.fstat(descriptor)
            if (opened.st_dev, opened.st_ino) != (marker.st_dev, marker.st_ino):
                raise VerifiedContextError("verified .git marker changed")
            _reject_fd_access_controls(descriptor, repo / ".git")
            content = _read_limited(descriptor, 4096)
            after = os.fstat(descriptor)
            if _file_marker(opened) != _file_marker(after):
                raise VerifiedContextError("verified .git marker changed")
            return "file", identity, hashlib.sha256(content).hexdigest(), _file_marker(opened)
        finally:
            os.close(descriptor)
    except OSError as exc:
        raise VerifiedContextError("verified .git marker changed") from exc
    finally:
        os.close(repo_fd)


def _required_environment(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise VerifiedContextError("verified repository binding is incomplete")
    return value


def _require_config_binding(prefix: str) -> None:
    state = _required_environment(f"{prefix}_STATE")
    path = Path(_required_environment(f"{prefix}_PATH"))
    parent_fd = _open_directory(path.parent, "Git configuration parent")
    try:
        try:
            before = os.stat(path.name, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            if state == "absent":
                return
            raise VerifiedContextError("verified Git configuration disappeared") from None
        if (
            state != "present"
            or not stat.S_ISREG(before.st_mode)
            or before.st_nlink != 1
            or before.st_uid not in {0, os.geteuid()}
            or stat.S_IMODE(before.st_mode) & 0o022
        ):
            raise VerifiedContextError("verified Git configuration changed")
        descriptor = os.open(
            path.name,
            os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0),
            dir_fd=parent_fd,
        )
        try:
            opened = os.fstat(descriptor)
            if (opened.st_dev, opened.st_ino) != (before.st_dev, before.st_ino):
                raise VerifiedContextError("verified Git configuration changed")
            _reject_fd_access_controls(descriptor, path)
            maximum_text = os.environ.get(f"{prefix}_MAX_BYTES", str(1024 * 1024))
            try:
                maximum = int(maximum_text)
            except ValueError as exc:
                raise VerifiedContextError(
                    "verified file binding has an invalid size limit"
                ) from exc
            if maximum < 1 or maximum > 64 * 1024 * 1024:
                raise VerifiedContextError("verified file binding has an invalid size limit")
            content = _read_limited(descriptor, maximum)
            after = os.fstat(descriptor)
            if _file_marker(opened) != _file_marker(after):
                raise VerifiedContextError("verified Git configuration changed")
            if _file_marker(opened) != _required_environment(f"{prefix}_MARKER") or hashlib.sha256(
                content
            ).hexdigest() != _required_environment(f"{prefix}_SHA256"):
                raise VerifiedContextError("verified Git configuration changed")
        finally:
            os.close(descriptor)
    except OSError as exc:
        raise VerifiedContextError("verified Git configuration changed") from exc
    finally:
        os.close(parent_fd)


def _previous_release_values() -> tuple[str | None, ...]:
    root_key = "AGENTIC_VERIFIED_PREVIOUS_RELEASE_ROOT"
    lock_prefix = "AGENTIC_VERIFIED_PREVIOUS_RELEASE_LOCK"
    names = (root_key, f"{root_key}_IDENTITY", *(
        f"{lock_prefix}_{suffix}"
        for suffix in ("PATH", "STATE", "MARKER", "SHA256", "MAX_BYTES")
    ))
    return tuple(os.environ.get(name) for name in names)


@dataclass(frozen=True)
class _PreviousReceiptDataDrift:
    message: str = "verified previous release receipt data changed"


def _previous_release_observation(
    values: tuple[str | None, ...],
) -> _PreviousReceiptDataDrift | None:
    if all(value is None for value in values):
        return None
    if not all(values):
        raise VerifiedContextError("verified previous release binding is incomplete")
    root_text, identity, path_text, state, expected, digest, limit = values
    assert root_text and path_text and expected and limit and digest
    root, path = Path(root_text), Path(path_text)
    fields = expected.split(":")
    if (
        path.parent != root or not path.is_absolute()
        or os.fspath(path) != os.path.normpath(path) or state != "present"
        or len(fields) != 8 or not all(field.isdecimal() for field in fields)
        or len(digest) != 64 or any(char not in "0123456789abcdef" for char in digest)
    ):
        raise VerifiedContextError("verified previous release binding is invalid")
    try:
        maximum = int(limit)
    except ValueError as exc:
        raise VerifiedContextError("verified previous release size limit is invalid") from exc
    if not 1 <= maximum <= 64 * 1024 * 1024:
        raise VerifiedContextError("verified previous release size limit is invalid")
    parent = _open_directory(root, "previous release trust root")
    try:
        if _directory_marker(os.fstat(parent)) != identity:
            raise VerifiedContextError("verified previous release trust root changed")
        before = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
        if (
            not stat.S_ISREG(before.st_mode) or before.st_nlink != 1
            or before.st_uid not in {0, os.geteuid()} or stat.S_IMODE(before.st_mode) & 0o022
            or _file_marker(before).split(":")[:5] != fields[:5]
        ):
            raise VerifiedContextError("verified previous release receipt identity changed")
        descriptor = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=parent)
        try:
            opened = os.fstat(descriptor)
            if _file_marker(opened) != _file_marker(before):
                raise VerifiedContextError("verified previous release receipt changed during read")
            _reject_fd_access_controls(descriptor, path)
            content = _read_limited(descriptor, maximum)
            after = os.fstat(descriptor)
            current = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
            if _file_marker(opened) != _file_marker(after) or _file_marker(after) != _file_marker(current):
                raise VerifiedContextError("verified previous release receipt changed during read")
            _reject_fd_access_controls(descriptor, path)
            if _directory_identity(root, "previous release trust root") != identity:
                raise VerifiedContextError("verified previous release trust root changed")
            if _file_marker(opened) != expected or hashlib.sha256(content).hexdigest() != digest:
                return _PreviousReceiptDataDrift()
        finally:
            os.close(descriptor)
    except OSError as exc:
        raise VerifiedContextError("verified previous release receipt identity changed") from exc
    finally:
        os.close(parent)
    return None


def _require_previous_release_binding() -> None:
    drift = _previous_release_observation(_previous_release_values())
    if drift is not None:
        raise VerifiedContextError(drift.message)


def _require_repository_lock_binding(
    repo: Path, transaction: _InstallerTransaction | None = None
) -> None:
    if transaction is not None:
        _check_installer_transaction(transaction, repo)
    state = _required_environment("AGENTIC_VERIFIED_REPO_LOCK_STATE")
    expected_path = Path(_required_environment("AGENTIC_VERIFIED_REPO_LOCK_PATH"))
    expected_sha256 = _required_environment("AGENTIC_VERIFIED_REPO_LOCK_SHA256")
    if expected_path != repo / ".agents/toolchain-lock.json" or state not in {
        "present",
        "bootstrap-absent",
        "migration-existing",
    }:
        raise VerifiedContextError("verified repository lock binding is invalid")
    agents_state = _required_environment("AGENTIC_VERIFIED_REPO_AGENTS_STATE")
    if agents_state not in {"present", "absent"}:
        raise VerifiedContextError("verified repository lock parent binding is invalid")

    repo_fd = _open_directory(repo, "repository lock root")
    try:
        try:
            agents_marker = os.stat(".agents", dir_fd=repo_fd, follow_symlinks=False)
        except FileNotFoundError:
            if transaction is not None and transaction.agents_removed:
                return
            if state == "bootstrap-absent" and agents_state == "absent":
                return
            raise VerifiedContextError("verified repository lock parent disappeared") from None
        if transaction is not None and transaction.agents_removed:
            raise VerifiedContextError("removed repository lock parent reappeared")
        if (
            not stat.S_ISDIR(agents_marker.st_mode)
            or agents_marker.st_uid not in {0, os.geteuid()}
            or stat.S_IMODE(agents_marker.st_mode) & 0o022
        ):
            raise VerifiedContextError("verified repository lock parent changed")
        agents_fd = os.open(
            ".agents",
            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0),
            dir_fd=repo_fd,
        )
        try:
            opened_agents = os.fstat(agents_fd)
            if (opened_agents.st_dev, opened_agents.st_ino) != (
                agents_marker.st_dev,
                agents_marker.st_ino,
            ):
                raise VerifiedContextError("verified repository lock parent changed")
            _reject_fd_access_controls(agents_fd, repo / ".agents")
            expected_agents = (
                transaction.agents_identity if transaction is not None else None
            ) or os.environ.get("AGENTIC_VERIFIED_REPO_AGENTS_IDENTITY")
            if agents_state == "present" and _mutable_directory_marker(
                opened_agents
            ) != expected_agents:
                raise VerifiedContextError("verified repository lock parent changed")
            try:
                before = os.stat("toolchain-lock.json", dir_fd=agents_fd, follow_symlinks=False)
            except FileNotFoundError:
                if transaction is not None and transaction.lock_removed:
                    return
                if state == "bootstrap-absent":
                    return
                raise VerifiedContextError("verified repository lock disappeared") from None
            if transaction is not None and transaction.lock_removed:
                raise VerifiedContextError("removed repository lock reappeared")
            if (
                not stat.S_ISREG(before.st_mode)
                or before.st_nlink != 1
                or before.st_uid not in {0, os.geteuid()}
                or stat.S_IMODE(before.st_mode) & 0o022
            ):
                raise VerifiedContextError("verified repository lock changed")
            descriptor = os.open(
                "toolchain-lock.json",
                os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0),
                dir_fd=agents_fd,
            )
            try:
                opened = os.fstat(descriptor)
                if (opened.st_dev, opened.st_ino) != (before.st_dev, before.st_ino):
                    raise VerifiedContextError("verified repository lock changed")
                _reject_fd_access_controls(descriptor, expected_path)
                content = _read_limited(descriptor, 64 * 1024)
                after = os.fstat(descriptor)
                if _file_marker(opened) != _file_marker(after):
                    raise VerifiedContextError("verified repository lock changed")
                observed_sha256 = hashlib.sha256(content).hexdigest()
                if transaction is not None and transaction.lock_sha256 is not None:
                    if (
                        observed_sha256 != transaction.lock_sha256
                        or _file_marker(opened) != transaction.lock_marker
                    ):
                        raise VerifiedContextError("verified repository lock changed")
                elif state == "migration-existing":
                    target_sha256 = _required_environment(
                        "AGENTIC_VERIFIED_REPO_LOCK_TARGET_SHA256"
                    )
                    if observed_sha256 == expected_sha256:
                        if _file_marker(opened) != _required_environment(
                            "AGENTIC_VERIFIED_REPO_LOCK_MARKER"
                        ):
                            raise VerifiedContextError("verified repository lock changed")
                    elif observed_sha256 != target_sha256:
                        raise VerifiedContextError("verified repository lock changed")
                else:
                    if observed_sha256 != expected_sha256:
                        raise VerifiedContextError("verified repository lock changed")
                    expected_marker = (
                        transaction.lock_marker if transaction is not None else None
                    ) or os.environ.get("AGENTIC_VERIFIED_REPO_LOCK_MARKER")
                    if state == "present" and _file_marker(opened) != expected_marker:
                        raise VerifiedContextError("verified repository lock changed")
            finally:
                os.close(descriptor)
        finally:
            os.close(agents_fd)
    except OSError as exc:
        raise VerifiedContextError("verified repository lock changed") from exc
    finally:
        os.close(repo_fd)


def _git_path(git: str, repo: Path, argument: str, label: str) -> Path:
    result = _run_git_bounded(
        [git, "-C", os.fspath(repo), "rev-parse", "--path-format=absolute", argument],
    )
    if result.returncode != 0:
        raise VerifiedContextError(f"verified {label} is unreadable")
    try:
        value = Path(result.stdout.decode("utf-8", "strict").strip())
    except UnicodeDecodeError as exc:
        raise VerifiedContextError(f"verified {label} is not UTF-8") from exc
    if not value.is_absolute() or os.fspath(value) != os.path.normpath(value):
        raise VerifiedContextError(f"verified {label} path changed")
    return value


def require_verified_repo(
    repo: Path | str, *, transaction: _InstallerTransaction | None = None
) -> Path:
    """Return the resolved repo; ordinary calls never acquire recovery authority."""
    return _require_verified_repo(repo, transaction=transaction)


def _require_verified_repo(
    repo: Path | str, *, transaction: _InstallerTransaction | None = None,
    recovery: _InitRecovery | None = None,
) -> Path:
    expected_text = os.environ.get("AGENTIC_VERIFIED_REPO")
    expected_identity = os.environ.get("AGENTIC_VERIFIED_REPO_IDENTITY")
    resolved = Path(repo).expanduser().resolve(strict=True)
    if expected_text is None and expected_identity is None:
        return resolved
    if not expected_text or not expected_identity:
        raise VerifiedContextError("verified repository binding is incomplete")
    marker = resolved.stat()
    if resolved != Path(expected_text) or f"{marker.st_dev}:{marker.st_ino}" != expected_identity:
        raise VerifiedContextError("command repository differs from the verified repository")
    git = os.environ.get("AGENTIC_GIT_EXECUTABLE")
    if not git or not Path(git).is_absolute():
        raise VerifiedContextError("verified Git binding is missing")
    if _regular_identity(Path(git)) != _required_environment(
        "AGENTIC_VERIFIED_GIT_EXECUTABLE_IDENTITY"
    ):
        raise VerifiedContextError("verified Git executable changed")
    python = Path(_required_environment("AGENTIC_VERIFIED_PYTHON"))
    if _regular_identity(python) != _required_environment("AGENTIC_VERIFIED_PYTHON_IDENTITY"):
        raise VerifiedContextError("verified operator Python changed")
    if (
        os.environ.get("AGENTIC_VERIFIED_CREDENTIAL_HELPER") is not None
        or os.environ.get("AGENTIC_VERIFIED_CREDENTIAL_HELPER_IDENTITY") is not None
    ):
        raise VerifiedContextError("verified Git credential helpers are forbidden")
    for path_name, identity_name, label in (
        (
            "AGENTIC_VERIFIED_BASE_PREFIX",
            "AGENTIC_VERIFIED_BASE_PREFIX_IDENTITY",
            "base Python prefix",
        ),
        (
            "AGENTIC_VERIFIED_RUNTIME_ROOT",
            "AGENTIC_VERIFIED_RUNTIME_ROOT_IDENTITY",
            "operator runtime root",
        ),
        (
            "AGENTIC_VERIFIED_STDLIB",
            "AGENTIC_VERIFIED_STDLIB_IDENTITY",
            "base Python stdlib",
        ),
        (
            "AGENTIC_VERIFIED_OPERATOR_PREFIX",
            "AGENTIC_VERIFIED_OPERATOR_PREFIX_IDENTITY",
            "operator virtual environment",
        ),
        (
            "AGENTIC_VERIFIED_SITE_ROOT",
            "AGENTIC_VERIFIED_SITE_ROOT_IDENTITY",
            "operator site-packages",
        ),
        (
            "AGENTIC_VERIFIED_RELEASE_ROOT",
            "AGENTIC_VERIFIED_RELEASE_ROOT_IDENTITY",
            "operator release trust root",
        ),
    ):
        runtime_path = Path(_required_environment(path_name))
        if _directory_identity(runtime_path, label) != _required_environment(identity_name):
            raise VerifiedContextError(f"verified {label} changed")
    _require_config_binding("AGENTIC_VERIFIED_PYVENV")
    _require_config_binding("AGENTIC_VERIFIED_STDLIB_ZIP")
    _require_config_binding("AGENTIC_VERIFIED_RUNTIME_LIBRARY")
    _require_config_binding("AGENTIC_VERIFIED_RELEASE_LOCK")
    if recovery is None:
        _require_previous_release_binding()
    else:
        # Deferring data drift never skips a structural check or any later binding.
        drift = _previous_release_observation(recovery.previous)
        if drift is not None:
            recovery.drift = drift.message
    service_origin = os.environ.get("AGENTIC_VERIFIED_GOVERNANCE_ORIGIN")
    service_values = (
        service_origin,
        os.environ.get("AGENTIC_GOVERNANCE_URL"),
        os.environ.get("AGENTIC_GOVERNANCE_TOKEN_FILE"),
        os.environ.get("AGENTIC_GOVERNANCE_CREDENTIAL_ROOT"),
        os.environ.get("AGENTIC_VERIFIED_GOVERNANCE_ORIGIN_LOCK_PATH"),
        os.environ.get("AGENTIC_VERIFIED_GOVERNANCE_TOKEN_PATH"),
        os.environ.get("AGENTIC_VERIFIED_GOVERNANCE_CREDENTIAL_ROOT"),
        os.environ.get("AGENTIC_VERIFIED_GOVERNANCE_CREDENTIAL_ROOT_IDENTITY"),
    )
    if any(service_values):
        if not all(service_values):
            raise VerifiedContextError("verified governance service binding is incomplete")
        if (
            service_values[1] != service_origin
            or service_values[2] != service_values[5]
            or service_values[3] != service_values[6]
        ):
            raise VerifiedContextError("verified governance service binding changed")
        credential_path, credential_fd = open_verified_governance_credential_root()
        try:
            if os.fspath(credential_path) != service_values[6]:
                raise VerifiedContextError("verified governance service binding changed")
        finally:
            os.close(credential_fd)
        _require_config_binding("AGENTIC_VERIFIED_GOVERNANCE_ORIGIN_LOCK")
        _require_config_binding("AGENTIC_VERIFIED_GOVERNANCE_TOKEN")
    active_binding = os.environ.get("AGENTIC_GOVERNANCE_ACTIVE_BINDING_FILE")
    verified_active_binding = os.environ.get("AGENTIC_VERIFIED_ACTIVE_BINDING_PATH")
    if active_binding or verified_active_binding:
        if not active_binding or active_binding != verified_active_binding:
            raise VerifiedContextError("verified active-binding path changed")
        _require_config_binding("AGENTIC_VERIFIED_ACTIVE_BINDING")
    _require_repository_lock_binding(resolved, transaction)
    marker_binding = _git_marker(resolved)
    expected_marker = (
        _required_environment("AGENTIC_VERIFIED_GIT_MARKER_KIND"),
        _required_environment("AGENTIC_VERIFIED_GIT_MARKER_IDENTITY"),
        os.environ.get("AGENTIC_VERIFIED_GIT_MARKER_SHA256", ""),
        _required_environment("AGENTIC_VERIFIED_GIT_MARKER_METADATA"),
    )
    if marker_binding != expected_marker:
        raise VerifiedContextError("verified .git marker changed")
    _require_config_binding("AGENTIC_VERIFIED_COMMONDIR_MARKER")
    _require_config_binding("AGENTIC_VERIFIED_COMMON_CONFIG")
    _require_config_binding("AGENTIC_VERIFIED_WORKTREE_CONFIG")
    top = _run_git_bounded(
        [git, "-C", os.fspath(resolved), "rev-parse", "--show-toplevel"],
    )
    try:
        top_path = Path(top.stdout.decode("utf-8", "strict").strip())
    except UnicodeDecodeError as exc:
        raise VerifiedContextError("verified repository top-level is not UTF-8") from exc
    if top.returncode != 0 or top_path != resolved:
        raise VerifiedContextError("verified repository is not the exact Git top-level")
    for argument, path_name, identity_name, label in (
        (
            "--absolute-git-dir",
            "AGENTIC_VERIFIED_GIT_DIR",
            "AGENTIC_VERIFIED_GIT_DIR_IDENTITY",
            "Git directory",
        ),
        (
            "--git-common-dir",
            "AGENTIC_VERIFIED_GIT_COMMON_DIR",
            "AGENTIC_VERIFIED_GIT_COMMON_DIR_IDENTITY",
            "Git common directory",
        ),
    ):
        current = _git_path(git, resolved, argument, label)
        expected_path = Path(_required_environment(path_name))
        if current != expected_path or _mutable_directory_identity(
            current, label
        ) != _required_environment(identity_name):
            raise VerifiedContextError(f"verified {label} changed")
    return resolved
