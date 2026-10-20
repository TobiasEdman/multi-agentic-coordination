"""Production verified-context + transactional installer lifecycle checks.

These are source tests on disposable real Git repositories, not installed
release acceptance. Snapshots include the trusted Git receipt namespace.
"""

from __future__ import annotations

import base64
import hashlib
import os
import stat
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from agentic_task import installer
from agentic_task import verified_context as context
from agentic_task import verified_toolchain as toolchain
from test_installed_review_resources import (
    _activate_verified_environment,
    _git,
    _repository,
    _verified_environment,
)

LOCK = Path(".agents/toolchain-lock.json")
OUTSIDE_FAILURES = (installer.InstallerError, context.VerifiedContextError)


@pytest.fixture
def hold_identity():
    """Keep removed inodes allocated through assertions on real POSIX filesystems."""
    descriptors = []

    def hold(path):
        flags = os.O_RDONLY | os.O_NOFOLLOW
        if path.is_dir():
            flags |= os.O_DIRECTORY
        descriptor = os.open(path, flags)
        descriptors.append(descriptor)
        return os.fstat(descriptor)

    yield hold
    for descriptor in reversed(descriptors):
        os.close(descriptor)


def _activate(repo: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    values = _verified_environment(repo)
    values["AGENTIC_VERIFIED_REPO_LOCK_SHA256"] = hashlib.sha256(
        installer._resource_bytes("toolchain-lock.json")
    ).hexdigest()
    if (repo / ".agents").exists():
        values["AGENTIC_VERIFIED_REPO_AGENTS_STATE"] = "present"
        values["AGENTIC_VERIFIED_REPO_AGENTS_IDENTITY"] = toolchain._mutable_directory_identity(
            repo / ".agents", "repository lock parent"
        )
    if (repo / LOCK).exists():
        values["AGENTIC_VERIFIED_REPO_LOCK_STATE"] = "present"
        values["AGENTIC_VERIFIED_REPO_LOCK_MARKER"] = toolchain._config_marker((repo / LOCK).stat())
    _activate_verified_environment(monkeypatch, values)
    assert context.require_verified_repo(repo) == repo
    return values


def _install(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _activate(repo, monkeypatch)
    installer.apply_plan(installer.plan_init(repo))
    # A new verified invocation binds the installed lock and mutable parent.
    _activate(repo, monkeypatch)


def _snapshot(repo: Path) -> dict[str, object]:
    common = installer._git_common_dir(repo)
    roots = [("repo", repo), ("trusted", common / "agentic-task")]
    result: dict[str, object] = {}
    for scope, root in roots:
        if not root.exists():
            continue
        for path in sorted(root.rglob("*")):
            relative = path.relative_to(root)
            if scope == "repo" and relative.parts[0] == ".git":
                continue
            marker = path.lstat()
            assert not path.is_symlink()
            value = (stat.S_IMODE(marker.st_mode), marker.st_uid, marker.st_gid)
            if path.is_file():
                value += (
                    path.read_bytes(),
                    marker.st_mtime_ns,
                    installer._read_extended_attributes(path),
                )
            else:
                value += (installer._read_extended_attributes(path),)
            result[f"{scope}/{relative}"] = value
    return result


def _external_evidence(repo: Path) -> dict[str, object]:
    """Record adversarial paths without following a substituted symlink."""
    result = {}
    for label, root in (("repo", repo), ("trusted", installer._git_common_dir(repo) / "agentic-task")):
        for path in root.rglob("*"):
            relative = path.relative_to(root)
            if label == "repo" and relative.parts[0] == ".git":
                continue
            marker = path.lstat()
            value = (marker.st_dev, marker.st_ino, marker.st_mode, marker.st_uid, marker.st_nlink)
            value += ((str(path.readlink()),) if path.is_symlink() else
                      ((path.read_bytes(), marker.st_mtime_ns) if path.is_file() else ()))
            result[f"{label}/{relative}"] = value
    return result


def _dispatch(repo: Path):
    return context.verified_dispatch("agentic_task.cli", ["uninit", str(repo), "--apply"])


def test_verified_init_existing_agents_and_roundtrip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repository(tmp_path / "repo")
    agents = repo / ".agents"
    agents.mkdir(mode=0o700)
    (agents / "notes.md").write_text("committed unmanaged note\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "note")
    before = _snapshot(repo)
    identity = toolchain._mutable_directory_identity(agents, "agents")
    _install(repo, monkeypatch)
    assert toolchain._mutable_directory_identity(agents, "agents") == identity
    receipt = installer._git_common_dir(repo) / "agentic-task/receipts/other.json"
    receipt.write_text("another worktree receipt\n")
    with _dispatch(repo):
        installer.apply_plan(installer.plan_uninit(repo))
        with pytest.raises(context.VerifiedContextError, match="lock disappeared"):
            context.require_verified_repo(repo)
    assert receipt.read_text() == "another worktree receipt\n"
    after = _snapshot(repo)
    assert {k: v for k, v in after.items() if k.startswith("repo/")} == before
    assert context._installer_dispatch is None


@pytest.mark.parametrize("linked", [False, True])
def test_verified_roundtrip_removes_owned_parent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, linked: bool
) -> None:
    main = _repository(tmp_path / "main")
    repo = main
    if linked:
        repo = tmp_path / "linked"
        _git(main, "worktree", "add", "-qb", "linked", str(repo))
    before = _snapshot(repo)
    _install(repo, monkeypatch)
    with _dispatch(repo):
        plan = installer.plan_uninit(repo)
        installer.apply_plan(plan)
        with pytest.raises(context.VerifiedContextError, match="parent disappeared"):
            context.require_verified_repo(repo)
        with pytest.raises(context.VerifiedContextError):
            installer.apply_plan(plan)
    assert _snapshot(repo) == before
    assert not (repo / ".agents").exists()
    assert not (installer._git_common_dir(repo) / "agentic-task").exists()
    assert context._installer_dispatch is None


def test_exact_dispatch_and_forged_plan_cannot_authorize(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repository(tmp_path / "repo")
    _install(repo, monkeypatch)
    before = _snapshot(repo)
    invalid = [
        ("agentic_task.cli", ["uninit", str(repo)]),
        ("agentic_task.cli", ["uninit", str(repo), "--apply", "--apply"]),
        ("agentic_task.cli", ["uninit", str(repo), "--apply", "--unknown"]),
        ("agentic_task.cli", ["uninit", str(repo), "--json", "--apply"]),
        ("agentic_task.cli", ["uninit", ".", "--apply"]),
        ("agentic_task.cli", ["init", str(repo), "--apply"]),
        ("agentic_task.other", ["uninit", str(repo), "--apply"]),
    ]
    monkeypatch.setenv("AGENTIC_VERIFIED_UNINIT_APPLY", "1")
    for module, arguments in invalid:
        with context.verified_dispatch(module, arguments):
            plan = installer.plan_uninit(repo)
            with pytest.raises(context.VerifiedContextError, match="authenticated dispatch plan"):
                installer.apply_plan(plan)
        assert _snapshot(repo) == before
    with _dispatch(repo):
        plan = installer.plan_uninit(repo)
        with pytest.raises(context.VerifiedContextError, match="authenticated dispatch plan"):
            installer.apply_plan(replace(plan))
        # A failed attempt consumes the dispatch too.
        with pytest.raises(context.VerifiedContextError, match="authenticated dispatch plan"):
            installer.apply_plan(plan)
    for forged, diagnostic in (
        (replace(plan, command="init"), "lock removal requires its authenticated dispatch plan"),
        (replace(plan, repository_preconditions=()), "verified installer plan lacks repository preconditions"),
        (replace(plan, command="init", repository_preconditions=()), "verified installer plan lacks repository preconditions"),
    ):
        with pytest.raises(OUTSIDE_FAILURES, match=diagnostic):
            installer.apply_plan(forged)
    assert _snapshot(repo) == before
    assert context._installer_dispatch is None


def test_real_bootstrap_issues_and_revokes_capability(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repository(tmp_path / "repo")
    _install(repo, monkeypatch)
    monkeypatch.setenv(
        "AGENTIC_VERIFIED_TOOLCHAIN_LOCK_B64", base64.b64encode((repo / LOCK).read_bytes()).decode()
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "-c",
            str(Path(installer.__file__).parents[1]),
            "agentic_task.cli",
            "uninit",
            str(repo),
            "--apply",
            "--json",
        ],
    )
    import runpy

    def run(module, **kwargs):
        assert module == "agentic_task.cli"
        installer.apply_plan(installer.plan_uninit(repo))
        raise SystemExit(0)

    monkeypatch.setattr(runpy, "run_module", run)
    original_resource = installer._resource_bytes
    original_path = list(sys.path)
    try:
        with pytest.raises(SystemExit) as result:
            exec(toolchain._CHILD_BOOTSTRAP_CODE, {})
        assert result.value.code == 0
    finally:
        monkeypatch.setattr(installer, "_resource_bytes", original_resource)
        sys.path[:] = original_path
    assert context._installer_dispatch is None
    with pytest.raises(context.VerifiedContextError):
        context.require_verified_repo(repo)


@pytest.mark.parametrize("target", ["lock", "manifest", "receipt", "agents", "trusted-directory"])
@pytest.mark.parametrize("when", ["before", "after"])
def test_failure_restores_repository_and_trusted_receipts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, target: str, when: str, hold_identity
) -> None:
    repo = _repository(tmp_path / "repo")
    _install(repo, monkeypatch)
    # Non-default, authenticated directory metadata must survive recreation.
    (repo / ".agents").chmod(0o700)
    _activate(repo, monkeypatch)
    before = _snapshot(repo)
    old_agents = hold_identity(repo / ".agents")
    old_lock_inode = hold_identity(repo / LOCK).st_ino
    names = {
        "lock": LOCK.name,
        "manifest": installer.MANIFEST_PATH.name,
        "receipt": installer._receipt_path(repo).name,
        "agents": ".agents",
        "trusted-directory": "receipts",
    }
    operation = "rmdir" if target in {"agents", "trusted-directory"} else "unlink"
    original = getattr(os, operation)
    original_sync = installer._fsync_directory_fd
    injected = False
    armed = False

    def mutate(name, *args, **kwargs):
        nonlocal injected, armed
        if str(name) == names[target] and not injected:
            injected = True
            if when == "before":
                raise OSError("injected before mutation")
            result = original(name, *args, **kwargs)
            armed = True
            return result
        return original(name, *args, **kwargs)

    def sync(descriptor):
        nonlocal armed
        if armed:
            armed = False
            raise OSError("injected post-mutation directory fsync")
        return original_sync(descriptor)

    monkeypatch.setattr(os, operation, mutate)
    monkeypatch.setattr(installer, "_fsync_directory_fd", sync)
    with _dispatch(repo):
        with pytest.raises(installer.InstallerError) as result:
            installer.apply_plan(installer.plan_uninit(repo))
        assert "rollback incomplete" not in str(result.value), str(result.value)
        assert context.require_verified_repo(repo) == repo
    assert injected
    assert _snapshot(repo) == before
    if target == "agents" and when == "after":
        assert (repo / ".agents").stat().st_mtime_ns == old_agents.st_mtime_ns
        assert (repo / ".agents").stat().st_ino != old_agents.st_ino
    if target != "lock" or when == "after":
        assert (repo / LOCK).stat().st_ino != old_lock_inode
    assert context._installer_dispatch is None


@pytest.mark.parametrize(
    "tamper",
    [
        "missing-lock",
        "replace-lock",
        "replace-parent",
        "symlink-parent",
        "unsafe-mode",
        "lock-bytes",
        "hardlink",
    ],
)
def test_early_binding_tampering_refuses_without_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tamper: str
) -> None:
    repo = _repository(tmp_path / "repo")
    _install(repo, monkeypatch)
    with _dispatch(repo):
        plan = installer.plan_uninit(repo)
        lock = repo / LOCK
        if tamper == "missing-lock":
            lock.unlink()
        elif tamper == "replace-lock":
            original = lock.read_bytes()
            lock.unlink()
            lock.write_bytes(original)
        elif tamper in {"replace-parent", "symlink-parent"}:
            (repo / ".agents").rename(tmp_path / "saved")
            if tamper == "replace-parent":
                (repo / ".agents").mkdir()
            else:
                (repo / ".agents").symlink_to(tmp_path / "saved", target_is_directory=True)
        elif tamper == "unsafe-mode":
            (repo / ".agents").chmod(0o777)
        elif tamper == "lock-bytes":
            lock.write_bytes(b"tampered\n")
        else:
            os.link(lock, tmp_path / "hard-link")
        external_before = _external_evidence(repo)
        writes = []
        monkeypatch.setattr(installer, "_replace_at", lambda *a, **k: writes.append(a))
        diagnostic = "lock disappeared" if tamper == "missing-lock" else (
            "lock parent changed" if tamper in {"replace-parent", "symlink-parent", "unsafe-mode"}
            else "repository lock changed"
        )
        # The verified context itself, independently of artifact byte checks.
        with pytest.raises(context.VerifiedContextError, match=diagnostic):
            context.require_verified_repo(repo)
        with pytest.raises(context.VerifiedContextError, match=diagnostic):
            installer.apply_plan(plan)
        assert writes == []
        assert _external_evidence(repo) == external_before
    assert context._installer_dispatch is None


@pytest.mark.parametrize(
    "tamper",
    [
        "lock-reappears",
        "parent-replaced",
        "parent-mode",
        "directory-child",
        "head",
        "config",
        "runtime",
        "release",
    ],
)
def test_post_mutation_checks_preserve_concurrent_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tamper: str
) -> None:
    repo = _repository(tmp_path / "repo")
    _install(repo, monkeypatch)
    original = installer._replace_at
    changed = False
    at_failure = None
    external = b"concurrent content\n"

    def mutate(root, relative, content, metadata, **kwargs):
        nonlocal changed, at_failure
        marker = original(root, relative, content, metadata, **kwargs)
        if relative == LOCK and content is None and not changed:
            changed = True
            if tamper == "lock-reappears":
                (repo / LOCK).write_bytes(external)
            elif tamper == "parent-replaced":
                (repo / ".agents").rename(tmp_path / "saved")
                (repo / ".agents").mkdir()
                (repo / ".agents" / "external.txt").write_bytes(external)
            elif tamper == "parent-mode":
                (repo / ".agents").chmod(0o700)
            elif tamper == "directory-child":
                (repo / ".agents/tasks/user.txt").write_bytes(external)
            elif tamper == "config":
                with (installer._git_common_dir(repo) / "config").open("ab") as file:
                    file.write(b"\n# concurrent change\n")
            elif tamper == "runtime":
                Path(os.environ["AGENTIC_VERIFIED_RUNTIME_LIBRARY_PATH"]).write_bytes(external)
            else:
                Path(os.environ["AGENTIC_VERIFIED_RELEASE_LOCK_PATH"]).write_bytes(external)
            at_failure = _snapshot(repo)
        return marker

    # Use a different valid existing commit, without running commit hooks.
    if tamper == "head":
        tree = _git(repo, "rev-parse", "HEAD^{tree}").stdout.strip()
        import subprocess

        other = subprocess.run(
            ["/usr/bin/git", "-C", str(repo), "commit-tree", tree, "-m", "other"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

        def change_head(root, relative, content, metadata, **kwargs):
            nonlocal changed, at_failure
            marker = original(root, relative, content, metadata, **kwargs)
            if relative == LOCK and content is None and not changed:
                changed = True
                _git(repo, "update-ref", "HEAD", other)
                at_failure = _snapshot(repo)
            return marker

        monkeypatch.setattr(installer, "_replace_at", change_head)
    else:
        monkeypatch.setattr(installer, "_replace_at", mutate)
    diagnostic = {
        "lock-reappears": "removed repository lock reappeared",
        "parent-replaced": "repository lock parent changed",
        "parent-mode": "repository lock parent changed",
        "directory-child": "working tree has unmanaged changes",
        "head": "repository HEAD changed after planning",
        "config": "verified Git configuration changed",
        "runtime": "verified Git configuration changed",
        "release": "verified Git configuration changed",
    }[tamper]
    with _dispatch(repo):
        with pytest.raises(installer.InstallerError, match=diagnostic) as error:
            installer.apply_plan(installer.plan_uninit(repo))
    assert "rollback incomplete" in str(error.value)
    assert changed and at_failure is not None and _snapshot(repo) == at_failure
    if tamper == "lock-reappears":
        assert (repo / LOCK).read_bytes() == external
    if tamper == "parent-replaced":
        assert (repo / ".agents/external.txt").read_bytes() == external
    if tamper == "parent-mode":
        assert stat.S_IMODE((repo / ".agents").stat().st_mode) == 0o700
    if tamper == "directory-child":
        assert (repo / ".agents/tasks/user.txt").read_bytes() == external
    with pytest.raises(OUTSIDE_FAILURES):
        context.require_verified_repo(repo)
    assert context._installer_dispatch is None


@pytest.mark.parametrize("failure", ["xattrs", "file-fsync"])
def test_post_replace_failure_owns_inode_before_fallible_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    repo = _repository(tmp_path / "repo")
    _activate(repo, monkeypatch)
    before = _snapshot(repo)
    original = installer._write_extended_attributes_fd
    original_fsync = os.fsync
    calls = 0
    fired = False

    def xattrs(descriptor, display, attributes):
        nonlocal calls, fired
        if display.name == "AGENTS.md":
            calls += 1
            if calls == 2 and failure == "xattrs":
                fired = True
                raise installer.InstallerError("post-write xattr failure")
        original(descriptor, display, attributes)

    def fsync(descriptor):
        nonlocal fired
        if calls == 2 and not fired and failure == "file-fsync":
            fired = True
            raise OSError("post-write file fsync failure")
        original_fsync(descriptor)

    monkeypatch.setattr(installer, "_write_extended_attributes_fd", xattrs)
    monkeypatch.setattr(os, "fsync", fsync)
    with pytest.raises(installer.InstallerError) as result:
        installer.apply_plan(installer.plan_init(repo))
    assert fired
    assert "rollback incomplete" not in str(result.value), str(result.value)
    assert _snapshot(repo) == before


def test_mutable_parent_ignores_only_child_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repository(tmp_path / "repo")
    agents = repo / ".agents"
    agents.mkdir()
    _activate(repo, monkeypatch)
    original = agents.stat()
    synthetic = list(original)
    synthetic[3] += 17  # APFS-style child-count variation on the same inode.
    changed = os.stat_result(synthetic)
    assert context._mutable_directory_marker(original) == context._mutable_directory_marker(changed)
    assert context._directory_marker(original) != context._directory_marker(changed)
    (agents / "new-child").mkdir()
    assert context.require_verified_repo(repo) == repo
    agents.rename(tmp_path / "previous-agents")
    agents.mkdir()
    with pytest.raises(context.VerifiedContextError, match="parent changed"):
        context.require_verified_repo(repo)


@pytest.mark.parametrize("dirty", ["untracked", "modified", "staged", "conflicted"])
def test_verified_init_rejects_unmanaged_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dirty: str
) -> None:
    repo = _repository(tmp_path / "repo")
    agents = repo / ".agents"
    agents.mkdir()
    note = agents / "notes.md"
    note.write_text("original\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "note")
    if dirty == "untracked":
        (agents / "other.txt").write_text("new\n")
    else:
        note.write_text("changed\n")
        if dirty == "staged":
            _git(repo, "add", ".")
        elif dirty == "conflicted":
            import subprocess

            oid = _git(repo, "rev-parse", "HEAD:.agents/notes.md").stdout.strip()
            subprocess.run(
                ["/usr/bin/git", "-C", str(repo), "update-index", "--index-info"],
                input=f"0 {'0' * 40}\t.agents/notes.md\n100644 {oid} 1\t.agents/notes.md\n100644 {oid} 2\t.agents/notes.md\n",
                text=True,
                check=True,
            )
    _activate(repo, monkeypatch)
    before = _snapshot(repo)
    with pytest.raises(installer.InstallerError, match="unmanaged|unmerged|clean"):
        installer.apply_plan(installer.plan_init(repo))
    assert _snapshot(repo) == before


def test_final_mutation_still_rechecks_repository_binding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repository(tmp_path / "repo")
    _install(repo, monkeypatch)
    original = installer._remove_directory_at
    changed = False

    def mutate(root, relative, **kwargs):
        nonlocal changed
        original(root, relative, **kwargs)
        if root.path == installer._git_common_dir(repo) and relative == Path("agentic-task"):
            changed = True
            with (root.path / "config").open("ab") as file:
                file.write(b"\n# final mutation tamper\n")

    monkeypatch.setattr(installer, "_remove_directory_at", mutate)
    with _dispatch(repo):
        with pytest.raises(installer.InstallerError, match="rollback incomplete"):
            installer.apply_plan(installer.plan_uninit(repo))
    assert changed
    assert context._installer_dispatch is None


def test_ordinary_missing_lock_never_admitted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repository(tmp_path / "repo")
    _install(repo, monkeypatch)
    (repo / LOCK).unlink()
    monkeypatch.setenv("AGENTIC_VERIFIED_UNINIT_APPLY", "1")
    with pytest.raises(context.VerifiedContextError, match="lock disappeared"):
        context.require_verified_repo(repo)


def test_adopted_lock_retains_original_binding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repository(tmp_path / "repo")
    (repo / ".agents").mkdir()
    (repo / LOCK).write_bytes(installer._resource_bytes("toolchain-lock.json"))
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "adopted lock")
    before = _snapshot(repo)
    inode = (repo / LOCK).stat().st_ino
    _install(repo, monkeypatch)
    with _dispatch(repo):
        installer.apply_plan(installer.plan_uninit(repo))
    assert (repo / LOCK).stat().st_ino == inode
    assert context.require_verified_repo(repo) == repo
    assert _snapshot(repo) == before


@pytest.mark.parametrize("tamper", ["safe-mode-change", "owner", "acl"])
def test_mutable_parent_retains_security_bindings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tamper: str
) -> None:
    repo = _repository(tmp_path / "repo")
    agents = repo / ".agents"
    agents.mkdir(mode=0o755)
    _activate(repo, monkeypatch)
    inode = agents.stat().st_ino
    original = os.fstat
    if tamper == "safe-mode-change":
        agents.chmod(0o700)
    elif tamper == "owner":

        def fstat(descriptor):
            marker = original(descriptor)
            if marker.st_ino == inode:
                fields = list(marker)
                fields[4] = os.geteuid() + 1000
                return os.stat_result(fields)
            return marker

        monkeypatch.setattr(os, "fstat", fstat)
    else:
        original_acl = context._reject_fd_access_controls

        def acl(descriptor, display):
            if original(descriptor).st_ino == inode:
                raise context.VerifiedContextError("injected unsupported access controls")
            original_acl(descriptor, display)

        monkeypatch.setattr(context, "_reject_fd_access_controls", acl)
    with pytest.raises(context.VerifiedContextError, match=(
        "unsupported access controls" if tamper == "acl" else "lock parent changed"
    )):
        context.require_verified_repo(repo)


def test_removed_parent_reappearance_is_preserved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repository(tmp_path / "repo")
    _install(repo, monkeypatch)
    original = installer._remove_directory_at
    changed = False

    def mutate(root, relative, **kwargs):
        nonlocal changed
        original(root, relative, **kwargs)
        if root.path == repo and relative == Path(".agents") and not changed:
            changed = True
            (repo / ".agents").mkdir()
            (repo / ".agents/user.txt").write_text("concurrent parent\n")

    monkeypatch.setattr(installer, "_remove_directory_at", mutate)
    with _dispatch(repo):
        with pytest.raises(installer.InstallerError, match="reappeared.*rollback incomplete"):
            installer.apply_plan(installer.plan_uninit(repo))
    assert changed
    assert (repo / ".agents/user.txt").read_text() == "concurrent parent\n"
    assert context._installer_dispatch is None


def test_recreated_directory_restores_real_xattrs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repository(tmp_path / "repo")
    _install(repo, monkeypatch)
    agents = repo / ".agents"
    agents.chmod(0o700)
    attributes = (("user.agentic-lifecycle", b"authenticated directory metadata"),)
    try:
        installer._write_extended_attributes(agents, attributes)
    except installer.InstallerError as exc:
        pytest.skip(f"filesystem cannot store test xattrs: {exc}")
    _activate(repo, monkeypatch)
    before = _snapshot(repo)
    timestamp = agents.stat().st_mtime_ns
    original = installer._remove_directory_at
    injected = False

    def mutate(root, relative, **kwargs):
        nonlocal injected
        original(root, relative, **kwargs)
        if root.path == repo and relative == Path(".agents") and not injected:
            injected = True
            raise installer._MutationAppliedError("injected after directory removal")

    monkeypatch.setattr(installer, "_remove_directory_at", mutate)
    with _dispatch(repo):
        with pytest.raises(installer.InstallerError) as result:
            installer.apply_plan(installer.plan_uninit(repo))
        assert "rollback incomplete" not in str(result.value), str(result.value)
    assert injected
    assert _snapshot(repo) == before
    assert agents.stat().st_mtime_ns == timestamp
    assert installer._read_extended_attributes(agents) == attributes
    assert context.require_verified_repo(repo) == repo


def test_uncertain_inode_capture_is_reported_and_preserved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repository(tmp_path / "repo")
    _activate(repo, monkeypatch)
    original_link = os.link
    original_stat = os.fstat
    armed = False
    injected = False

    def link(source, destination, **kwargs):
        nonlocal armed
        original_link(source, destination, **kwargs)
        if str(destination) == "AGENTS.md":
            armed = True

    def fstat(descriptor):
        nonlocal armed, injected
        if armed:
            armed = False
            injected = True
            raise OSError("cannot capture owned inode after link")
        return original_stat(descriptor)

    monkeypatch.setattr(os, "link", link)
    monkeypatch.setattr(os, "fstat", fstat)
    with pytest.raises(
        installer.InstallerError, match="rollback incomplete or uncertain.*outcome uncertain"
    ):
        installer.apply_plan(installer.plan_init(repo))
    assert injected
    assert (repo / "AGENTS.md").is_file()
    assert (repo / "README.md").read_text() == "fixture\n"
    assert context._installer_dispatch is None


def test_linked_uninstall_preserves_primary_installation_and_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    main = _repository(tmp_path / "main")
    _install(main, monkeypatch)
    primary = _snapshot(main)
    linked = tmp_path / "linked"
    _git(main, "worktree", "add", "-qb", "linked", str(linked))
    _install(linked, monkeypatch)
    primary_receipt = installer._git_common_dir(main) / installer._receipt_path(main)
    linked_receipt = installer._git_common_dir(linked) / installer._receipt_path(linked)
    assert primary_receipt.is_file() and linked_receipt.is_file()
    with _dispatch(linked):
        installer.apply_plan(installer.plan_uninit(linked))
    assert _snapshot(main) == primary
    assert primary_receipt.is_file()
    assert not linked_receipt.exists()
    assert not (linked / ".agents").exists()


def _seed_adopted_migration(repo: Path, monkeypatch: pytest.MonkeyPatch) -> bytes:
    legacy = installer._resource_bytes("toolchain-lock-installer-v4.json")
    target = installer._resource_bytes("toolchain-lock.json")
    assert legacy != target
    (repo / ".agents").mkdir(mode=0o700)
    (repo / LOCK).write_bytes(legacy)
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "adopted historical lock")
    values = _verified_environment(repo)
    values.update(
        {
            "AGENTIC_VERIFIED_REPO_AGENTS_STATE": "present",
            "AGENTIC_VERIFIED_REPO_AGENTS_IDENTITY": toolchain._mutable_directory_identity(
                repo / ".agents", "agents"
            ),
            "AGENTIC_VERIFIED_REPO_LOCK_STATE": "migration-existing",
            "AGENTIC_VERIFIED_REPO_LOCK_SHA256": hashlib.sha256(legacy).hexdigest(),
            "AGENTIC_VERIFIED_REPO_LOCK_TARGET_SHA256": hashlib.sha256(target).hexdigest(),
            "AGENTIC_VERIFIED_REPO_LOCK_MARKER": toolchain._config_marker((repo / LOCK).stat()),
        }
    )
    _activate_verified_environment(monkeypatch, values)
    assert context.require_verified_repo(repo) == repo
    return legacy


def test_verified_uninit_restores_migrated_adopted_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repository(tmp_path / "repo")
    legacy = _seed_adopted_migration(repo, monkeypatch)
    before = _snapshot(repo)
    installer.apply_plan(installer.plan_init(repo))
    _activate(repo, monkeypatch)
    installed = _snapshot(repo)
    with _dispatch(repo):
        plan = installer.plan_uninit(repo)
        with pytest.raises(context.VerifiedContextError, match="authenticated dispatch plan"):
            installer.apply_plan(replace(plan, command="init"))
    assert _snapshot(repo) == installed
    with _dispatch(repo):
        plan = installer.plan_uninit(repo)
        lock_change = next(change for change in plan.changes if change.path == LOCK)
        assert lock_change.after == legacy
        installer.apply_plan(plan)
        with pytest.raises(context.VerifiedContextError, match="lock changed"):
            context.require_verified_repo(repo)
    assert _snapshot(repo) == before
    assert (repo / LOCK).read_bytes() == legacy
    assert context._installer_dispatch is None


@pytest.mark.parametrize("target", ["post-replacement", "manifest", "receipt"])
def test_verified_adopted_lock_replacement_failure_restores_current_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, hold_identity, target: str
) -> None:
    repo = _repository(tmp_path / "repo")
    _seed_adopted_migration(repo, monkeypatch)
    installer.apply_plan(installer.plan_init(repo))
    _activate(repo, monkeypatch)
    before = _snapshot(repo)
    inode = hold_identity(repo / LOCK).st_ino
    original_replace = os.replace
    original_unlink = os.unlink
    original_sync = os.fsync
    armed = False
    injected = False
    target_name = (
        installer.MANIFEST_PATH.name if target == "manifest" else installer._receipt_path(repo).name
    )

    def replace_file(source, destination, **kwargs):
        nonlocal armed
        original_replace(source, destination, **kwargs)
        if str(destination) == LOCK.name and target == "post-replacement" and not injected:
            armed = True

    def unlink(name, **kwargs):
        nonlocal armed
        original_unlink(name, **kwargs)
        if str(name) == target_name and target != "post-replacement" and not injected:
            armed = True

    def sync(descriptor):
        nonlocal armed, injected
        if armed:
            armed = False
            injected = True
            raise OSError("injected after authenticated lock replacement")
        original_sync(descriptor)

    monkeypatch.setattr(os, "replace", replace_file)
    monkeypatch.setattr(os, "unlink", unlink)
    monkeypatch.setattr(os, "fsync", sync)
    with _dispatch(repo):
        with pytest.raises(installer.InstallerError) as result:
            installer.apply_plan(installer.plan_uninit(repo))
        assert "rollback incomplete" not in str(result.value), str(result.value)
        assert context.require_verified_repo(repo) == repo
    assert injected
    assert _snapshot(repo) == before
    assert (repo / LOCK).stat().st_ino != inode
    assert context._installer_dispatch is None


def test_verified_init_migration_failure_rebinds_restored_original_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, hold_identity
) -> None:
    repo = _repository(tmp_path / "repo")
    legacy = _seed_adopted_migration(repo, monkeypatch)
    before = _snapshot(repo)
    inode = hold_identity(repo / LOCK).st_ino
    original = installer._replace_at
    injected = False

    def mutate(root, relative, content, metadata, **kwargs):
        nonlocal injected
        if relative == installer._receipt_path(repo) and content is not None and not injected:
            injected = True
            raise OSError("injected before receipt after migration")
        return original(root, relative, content, metadata, **kwargs)

    monkeypatch.setattr(installer, "_replace_at", mutate)
    with pytest.raises(installer.InstallerError) as result:
        installer.apply_plan(installer.plan_init(repo))
    assert "rollback incomplete" not in str(result.value), str(result.value)
    assert injected
    assert _snapshot(repo) == before
    assert (repo / LOCK).read_bytes() == legacy
    assert (repo / LOCK).stat().st_ino != inode
    assert context.require_verified_repo(repo) == repo
    assert context._installer_dispatch is None


def test_verified_uninstall_without_manifest_is_bound_noop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repository(tmp_path / "repo")
    (repo / ".agents").mkdir()
    (repo / LOCK).write_bytes(installer._resource_bytes("toolchain-lock.json"))
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "user-owned current lock")
    _activate(repo, monkeypatch)
    before = _snapshot(repo)
    with _dispatch(repo):
        plan = installer.plan_uninit(repo)
        result = installer.apply_plan(plan)
        assert result["status"] == "unchanged"
        assert context._installer_dispatch.active is False
    assert _snapshot(repo) == before
    assert context.require_verified_repo(repo) == repo
    unexpected = repo / "unmanaged.txt"
    unexpected.write_text("concurrent user content\n")
    with pytest.raises(installer.InstallerError, match="unmanaged changes"):
        installer.apply_plan(plan)
    assert unexpected.read_text() == "concurrent user content\n"
    unexpected.unlink()
    head = _git(repo, "rev-parse", "HEAD").stdout.strip()
    tree = _git(repo, "rev-parse", "HEAD^{tree}").stdout.strip()
    other = _git(repo, "commit-tree", tree, "-m", "different head").stdout.strip()
    _git(repo, "update-ref", "HEAD", other)
    with pytest.raises(installer.InstallerError, match="HEAD changed"):
        installer.apply_plan(plan)
    _git(repo, "update-ref", "HEAD", head)
    (repo / LOCK).unlink()
    with pytest.raises(context.VerifiedContextError, match="lock disappeared"):
        installer.apply_plan(plan)
    assert context._installer_dispatch is None


def test_post_replace_target_race_preserves_external_inode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Native M3c: no later binding check covers this instruction-file target."""
    repo = _repository(tmp_path / "repo")
    (repo / "AGENTS.md").write_text("user instructions\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "instructions")
    _activate(repo, monkeypatch)
    before = _snapshot(repo)
    original = installer._write_extended_attributes_fd
    calls = 0
    external = b"independent replacement\n"
    external_state = None

    def replace_after_atomic_write(descriptor, display, attributes):
        nonlocal calls, external_state
        original(descriptor, display, attributes)
        if display == repo / "AGENTS.md":
            calls += 1
            if calls == 2:
                display.unlink()
                display.write_bytes(external)
                external_state = _snapshot(repo)["repo/AGENTS.md"]

    monkeypatch.setattr(installer, "_write_extended_attributes_fd", replace_after_atomic_write)
    with pytest.raises(installer.InstallerError, match="target changed after planning:.*AGENTS.md"):
        installer.apply_plan(installer.plan_init(repo))
    assert calls == 2 and external_state is not None
    before["repo/AGENTS.md"] = external_state
    assert _snapshot(repo) == before
    assert context._init_recovery is None


@pytest.mark.parametrize("binding", ["config", "runtime"])
def test_final_init_file_mutation_rechecks_binding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, binding: str,
) -> None:
    """Native M3b: the trusted receipt is the final init file mutation."""
    repo = _repository(tmp_path / "repo")
    _activate(repo, monkeypatch)
    plan = installer.plan_init(repo)
    assert plan.changes[-1].scope == "trusted"
    original = installer._replace_at
    at_failure = None
    external = b"\n# external binding mutation\n"
    path = (installer._git_common_dir(repo) / "config" if binding == "config" else
            Path(os.environ["AGENTIC_VERIFIED_RUNTIME_LIBRARY_PATH"]))
    prior = path.read_bytes()
    calls_after_failure = []

    def mutate(root, relative, content, metadata, **kwargs):
        nonlocal at_failure
        if at_failure is not None:
            calls_after_failure.append(relative)
        marker = original(root, relative, content, metadata, **kwargs)
        if relative == plan.changes[-1].path and at_failure is None:
            path.write_bytes(prior + external)
            at_failure = _snapshot(repo)
        return marker

    monkeypatch.setattr(installer, "_replace_at", mutate)
    with pytest.raises(installer.InstallerError, match="verified Git configuration changed") as error:
        installer.apply_plan(plan)
    assert "rollback incomplete or uncertain" in str(error.value)
    assert at_failure is not None and _snapshot(repo) == at_failure
    assert path.read_bytes() == prior + external
    assert calls_after_failure == []
    assert context._init_recovery is None
    with pytest.raises(context.VerifiedContextError, match="verified Git configuration changed"):
        context.require_verified_repo(repo)


def test_unexpected_missing_lock_before_owned_lock_transition(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Second native M1b counterexample: active apply has not removed its lock."""
    repo = _repository(tmp_path / "repo")
    _install(repo, monkeypatch)
    original = installer._replace_at
    at_failure = None
    with _dispatch(repo):
        plan = installer.plan_uninit(repo)
        first = plan.changes[0]
        assert first.path != LOCK

        def mutate(root, relative, content, metadata, **kwargs):
            nonlocal at_failure
            marker = original(root, relative, content, metadata, **kwargs)
            if relative == first.path and at_failure is None:
                (repo / LOCK).unlink()
                at_failure = _snapshot(repo)
            return marker

        monkeypatch.setattr(installer, "_replace_at", mutate)
        with pytest.raises(installer.InstallerError, match="verified repository lock disappeared") as error:
            installer.apply_plan(plan)
        assert "rollback incomplete or uncertain" in str(error.value)
    assert at_failure is not None and _snapshot(repo) == at_failure


def test_removed_parent_reappears_during_later_trusted_removal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Second M2b: parent absence was valid through an intervening mutation."""
    repo = _repository(tmp_path / "repo")
    _install(repo, monkeypatch)
    original = installer._remove_directory_at
    at_failure = None

    def mutate(root, relative, **kwargs):
        nonlocal at_failure
        original(root, relative, **kwargs)
        if relative == Path("agentic-task/receipts"):
            assert not (repo / ".agents").exists()
            (repo / ".agents").mkdir()
            (repo / ".agents/external").write_bytes(b"external parent\n")
            at_failure = _snapshot(repo)

    monkeypatch.setattr(installer, "_remove_directory_at", mutate)
    with _dispatch(repo):
        with pytest.raises(installer.InstallerError, match="removed repository lock parent reappeared"):
            installer.apply_plan(installer.plan_uninit(repo))
    assert at_failure is not None and _snapshot(repo) == at_failure


def test_final_directory_mutation_rechecks_head(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Second M3a: HEAD changes after the final trusted-directory removal."""
    repo = _repository(tmp_path / "repo")
    _install(repo, monkeypatch)
    tree = _git(repo, "rev-parse", "HEAD^{tree}").stdout.strip()
    other = _git(repo, "commit-tree", tree, "-m", "concurrent head").stdout.strip()
    original = installer._remove_directory_at
    at_failure = None

    def mutate(root, relative, **kwargs):
        nonlocal at_failure
        original(root, relative, **kwargs)
        if relative == Path("agentic-task"):
            _git(repo, "update-ref", "HEAD", other)
            at_failure = _snapshot(repo)

    monkeypatch.setattr(installer, "_remove_directory_at", mutate)
    with _dispatch(repo):
        with pytest.raises(installer.InstallerError, match="repository HEAD changed after planning"):
            installer.apply_plan(installer.plan_uninit(repo))
    assert at_failure is not None and _snapshot(repo) == at_failure
    assert _git(repo, "rev-parse", "HEAD").stdout.strip() == other


def test_mid_transaction_symlink_parent_preserves_external_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _repository(tmp_path / "repo")
    _install(repo, monkeypatch)
    original = installer._replace_at
    saved = tmp_path / "displaced-agents"
    trusted = installer._git_common_dir(repo) / installer._receipt_path(repo)
    trusted_before = trusted.read_bytes()
    changed = False

    def mutate(root, relative, content, metadata, **kwargs):
        nonlocal changed
        marker = original(root, relative, content, metadata, **kwargs)
        if relative == LOCK and content is None and not changed:
            changed = True
            (repo / ".agents").rename(saved)
            (repo / ".agents").symlink_to(saved, target_is_directory=True)
        return marker

    monkeypatch.setattr(installer, "_replace_at", mutate)
    with _dispatch(repo):
        plan = installer.plan_uninit(repo)
        with pytest.raises(installer.InstallerError, match="verified repository lock parent changed"):
            installer.apply_plan(plan)
    assert changed and (repo / ".agents").is_symlink()
    assert (repo / ".agents").readlink() == saved
    assert not (saved / LOCK.name).exists()
    assert trusted.read_bytes() == trusted_before
    assert (saved / installer.MANIFEST_PATH.name).exists()


@pytest.mark.parametrize("mutation", ["acl", "owner"])
def test_real_mid_transaction_access_control_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mutation: str, record_property,
) -> None:
    import shutil
    import subprocess

    probe = tmp_path / "capability-probe"
    probe.mkdir()
    original_uid = probe.stat().st_uid

    def alter(path):
        if mutation == "owner":
            os.chown(path, 65534 if original_uid != 65534 else 65533, -1)
        elif sys.platform == "darwin":
            subprocess.run(["/bin/chmod", "+a", "everyone allow read", str(path)],
                           check=True, capture_output=True)
        else:
            program = shutil.which("setfacl")
            if program is None:
                raise OSError("setfacl unavailable")
            subprocess.run([program, "-m", "u:65534:r-x", str(path)],
                           check=True, capture_output=True)

    try:
        alter(probe)
    except (OSError, subprocess.CalledProcessError) as exc:
        record_property("native_capability", f"{mutation}: unavailable: {exc}")
        pytest.skip(f"real {mutation} capability unavailable; native acceptance remains: {exc}")
    else:
        record_property("native_capability", f"{mutation}: real filesystem operation supported")
    finally:
        if mutation == "owner" and probe.stat().st_uid != original_uid:
            os.chown(probe, original_uid, -1)
    repo = _repository(tmp_path / "repo")
    _install(repo, monkeypatch)
    original = installer._replace_at
    changed = False
    at_failure = None

    def mutate(root, relative, content, metadata, **kwargs):
        nonlocal changed, at_failure
        marker = original(root, relative, content, metadata, **kwargs)
        if relative == LOCK and content is None and not changed:
            changed = True
            alter(repo / ".agents")
            at_failure = _snapshot(repo)
        return marker

    monkeypatch.setattr(installer, "_replace_at", mutate)
    diagnostic = "unsupported access controls" if mutation == "acl" else "lock parent changed"
    try:
        with _dispatch(repo):
            with pytest.raises(installer.InstallerError, match=diagnostic):
                installer.apply_plan(installer.plan_uninit(repo))
        assert changed and at_failure is not None and _snapshot(repo) == at_failure
    finally:
        if mutation == "owner":
            os.chown(repo / ".agents", original_uid, -1)


def test_authenticated_restoration_accepts_reused_numeric_inode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Allocator-independent complement: real restoration returns the original inode.

    Preserve the removed original inode outside the repository, then return it
    as the actual owned reverse-write result. No stat result is manufactured.
    This deliberately tests equality of original/restored inode numbers; the
    separate held-FD tests prove distinct recreated identities on Linux.
    """
    repo = _repository(tmp_path / "repo")
    _seed_adopted_migration(repo, monkeypatch)
    before = _snapshot(repo)
    original_inode = (repo / LOCK).stat().st_ino
    saved = tmp_path / "owned-original-lock"
    atomic_replace = os.replace
    write = installer._replace_at
    captured = False
    restoring = False

    def replace_atomic(source, destination, **kwargs):
        nonlocal captured
        if str(destination) == LOCK.name and not captured:
            os.rename(destination, saved, src_dir_fd=kwargs["dst_dir_fd"])
            captured = True
        return atomic_replace(source, destination, **kwargs)

    def restore_original(root, relative, content, metadata, **kwargs):
        nonlocal restoring
        if relative == installer._receipt_path(repo) and not restoring:
            restoring = True
            raise OSError("force owned restoration")
        marker = write(root, relative, content, metadata, **kwargs)
        if relative == LOCK and restoring:
            # The reverse mutation is journal-owned; deliver the same bytes
            # and metadata on the saved original inode through the bound parent.
            atomic_replace(saved, repo / LOCK)
            marker = installer._filesystem_marker((repo / LOCK).stat())
        return marker

    monkeypatch.setattr(os, "replace", replace_atomic)
    monkeypatch.setattr(installer, "_replace_at", restore_original)
    with pytest.raises(installer.InstallerError, match="force owned restoration") as error:
        installer.apply_plan(installer.plan_init(repo))
    assert captured and restoring
    assert "rollback incomplete" not in str(error.value)
    assert _snapshot(repo) == before
    assert (repo / LOCK).stat().st_ino == original_inode
    assert context.require_verified_repo(repo) == repo


def test_missing_lock_after_owned_restoration_stops_remaining_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """M1b at a second phase: lock_removed became false after real restoration."""
    repo = _repository(tmp_path / "repo")
    _install(repo, monkeypatch)
    write = installer._replace_at
    record = installer._record_lifecycle_change
    at_failure = None
    subsequent_writes = []
    forward_failed = False

    def fail(root, relative, content, metadata, **kwargs):
        nonlocal forward_failed
        if at_failure is not None:
            subsequent_writes.append(relative)
        if relative == installer.MANIFEST_PATH and content is None and not forward_failed:
            forward_failed = True
            raise OSError("forward manifest fault")
        return write(root, relative, content, metadata, **kwargs)

    def disturb(transaction, item, marker, *, restoring=False):
        nonlocal at_failure
        record(transaction, item, marker, restoring=restoring)
        if restoring and item.path == LOCK:
            (repo / LOCK).unlink()
            at_failure = _snapshot(repo)

    monkeypatch.setattr(installer, "_replace_at", fail)
    monkeypatch.setattr(installer, "_record_lifecycle_change", disturb)
    with _dispatch(repo):
        with pytest.raises(installer.InstallerError, match="verified repository lock disappeared"):
            installer.apply_plan(installer.plan_uninit(repo))
    assert forward_failed and at_failure is not None
    assert _snapshot(repo) == at_failure and subsequent_writes == []
