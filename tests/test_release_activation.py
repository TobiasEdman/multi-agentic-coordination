"""Coordinated forge key-scheme activation (task 0091).

These tests drive scripts/sync_multimodel_continuity.py in disposable homes
with a stand-in for the staged verified launcher. They prove ordering and
recovery: install and verify before the marker, no marker on a refused
precondition, forward-only retry after it. The staged installed launcher is
exercised separately as release evidence; a source-checkout run is not.
"""

from __future__ import annotations

import fcntl
import importlib.util
import json
import os
import shutil
import site
import stat
import subprocess
import sys
import textwrap
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from agentic_task import continuity
from agentic_task import verified_toolchain as toolchain

ROOT = Path(__file__).parents[1]
SPEC = importlib.util.spec_from_file_location(
    "sync_multimodel_continuity_activation", ROOT / "scripts" / "sync_multimodel_continuity.py"
)
assert SPEC is not None and SPEC.loader is not None
sync = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(sync)

REMOTE = "https://github.com/example-owner/activation-probe.git"

# The stand-in launcher checks the exact activation tail, then behaves as
# its mode says. "enable" is what the real launcher dispatches to.
_LAUNCHER = """\
import json, os, subprocess, sys, time
sys.path[:0] = {paths!r}
from pathlib import Path
from agentic_task import continuity

MODE = {mode!r}
argv = sys.argv[1:]
tail = argv[-8:]
assert tail[:4] == ["agentic-continuity", "--", "key-scheme", "enable"], tail
repo, root = Path(tail[5]), Path(tail[7])
if MODE == "fail":
    sys.exit(2)
if MODE == "marker-then-fail":
    continuity.enable_forge_key_scheme(None, root=root)
    sys.exit(3)
if MODE == "hang":
    # A grandchild that would write the marker after the parent's timeout.
    subprocess.Popen([sys.executable, "-I", "-S", "-c",
        "import sys, time; sys.path[:0] = " + repr(sys.path[:2]) + "; time.sleep(8); "
        "from pathlib import Path; from agentic_task import continuity; "
        "continuity.enable_forge_key_scheme(None, root=Path(" + repr(str(root)) + "))"])
    time.sleep(30)
if MODE == "verified":
    from agentic_task import verified_toolchain
    lock = Path(argv[argv.index("--release-lock") + 1])
    site_root = Path(continuity.__file__).resolve().parents[1]
    verified_toolchain._require_activation_preconditions(site_root, tail[2:], repo, lock)
if MODE == "signal-parent":
    # The sync is told to stop while a grandchild would still write the marker.
    subprocess.Popen([sys.executable, "-I", "-S", "-c",
        "import sys, time; sys.path[:0] = " + repr(sys.path[:2]) + "; time.sleep(8); "
        "from pathlib import Path; from agentic_task import continuity; "
        "continuity.enable_forge_key_scheme(None, root=Path(" + repr(str(root)) + "))"])
    import signal
    os.kill(os.getppid(), signal.SIGTERM)
    time.sleep(30)
if MODE == "partial":
    def broken(*args, **kwargs):
        raise OSError("injected ledger failure")
    continuity._migrate_ledger_store = broken
    continuity.enable_forge_key_scheme(repo, root=root)
    sys.exit(1)
result = continuity.enable_forge_key_scheme(repo, root=root)
print(json.dumps({{"ok": True, "changed": result["changed"]}}))
"""


_SEARCH_PATH = [str(ROOT / "src"), *site.getsitepackages()]


def _launcher(tmp_path: Path, mode: str = "enable") -> Path:
    """Write the stand-in where a staged operator prefix keeps the launcher."""
    script = (
        tmp_path / f"operator-{mode}" / "lib" / "python3" / "site-packages" / "agentic_task"
        / "verified_toolchain.py"
    )
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text(
        textwrap.dedent(_LAUNCHER.format(mode=mode, paths=_SEARCH_PATH)), encoding="utf-8"
    )
    return script


def _argv(script: Path, repo: Path, home: Path) -> list[str]:
    root = home.resolve() / ".agents" / "continuity"
    release = script.parents[4] / "release"
    release.mkdir(exist_ok=True)
    lock = release / "toolchain-lock.json"
    if not lock.exists():
        lock.write_text('{"release": "stand-in"}\n', encoding="utf-8")
    return [
        sys.executable,
        *sync._LAUNCHER_FLAGS,
        str(script),
        "--repo", str(repo),
        "--operator-prefix", str(script.parents[4]),
        "--install-profile", "coordination",
        "--runtime-root", str(Path(sys.executable).resolve().parents[1]),
        "--git", "/usr/bin/git",
        "--author-name", "Release Test",
        "--author-email", "release@example.invalid",
        "--trust-root", str(release),
        "--release-lock", str(lock),
        "--wheel", str(release / "multi_agentic-0.7.8-py3-none-any.whl"),
        *sync._activation_tail(repo, root),
    ]


def _repository(tmp_path: Path) -> Path:
    repo = (tmp_path / "work" / "activation-probe").resolve()
    repo.mkdir(parents=True)
    subprocess.run(["git", "init", "--quiet", "--template=", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "remote.origin.url", REMOTE], check=True)
    return repo


def _seed_path_keyed_inbox(home: Path, repo: Path) -> tuple[Path, str]:
    root = home.resolve() / ".agents" / "continuity"
    identity = continuity.store_identity(continuity.repository_identity(repo), root)
    assert identity["key_scheme"] == "path"
    inbox = root / "session-inbox" / f"{identity['key']}.jsonl"
    inbox.parent.mkdir(parents=True, exist_ok=True)
    record = {
        "schema_version": "1",
        "id": "1792000000000-aaaaaaaa",
        "ts": "2026-10-23T00:00:00Z",
        "expires_at": "2099-01-01T00:00:00Z",
        "from": "claude-0000000000000000",
        "from_runtime": "claude",
        "repository_key": identity["key"],
        "message": "seeded before activation",
    }
    inbox.write_text(json.dumps(record) + "\n", encoding="utf-8")
    return inbox, identity["key"]


@pytest.fixture
def home(tmp_path: Path) -> Path:
    return tmp_path / "home"


def _marker(home: Path) -> bool:
    return continuity.forge_key_scheme_enabled(home.resolve() / ".agents" / "continuity")


def _records(home: Path) -> list[str]:
    directory = home.resolve() / ".agents" / "continuity" / "migration" / "activations"
    return sorted(path.name for path in directory.iterdir()) if directory.is_dir() else []


# --- The status reader is an authenticated package resource ------------------


def test_status_resource_is_byte_identical_to_the_reviewed_tool() -> None:
    resource = ROOT / "src" / "agentic_task" / "resources" / "agentic-status"
    assert resource.read_bytes() == (ROOT / "tools" / "agentic-status").read_bytes()
    assert sync.STATUS_SOURCE == Path(sync.agentic_task.__file__).resolve().parent / (
        "resources/agentic-status"
    )


def test_payloads_come_from_the_imported_package_not_the_checkout() -> None:
    package = Path(sync.agentic_task.__file__).resolve().parent
    assert sync.CONTINUITY_SOURCE == package / "continuity.py"
    assert sync.COMMS_PROTOCOL_SOURCE == package / "comms_protocol.py"


def test_apply_installs_the_status_reader_and_verify_flags_a_stale_copy(home: Path) -> None:
    sync.apply(home)
    installed = home.resolve() / ".agents" / "bin" / "agentic-status"
    assert installed.read_bytes() == sync.STATUS_SOURCE.read_bytes()
    assert stat.S_IMODE(installed.stat().st_mode) == 0o700
    verified = sync.verify(home)
    assert verified["ok"] and verified["activation_ready"]
    assert verified["status_agreement"]["ok"]
    assert set(verified["status_agreement"]["states"]) == {"path", "forge"}
    assert verified["library_agreement"] == {"ok": True, "mismatched": []}

    installed.write_bytes(installed.read_bytes() + b"\n# stale\n")
    stale = sync.verify(home)
    assert str(installed) in stale["desired_file_mismatches"]
    assert not stale["ok"] and not stale["activation_ready"]


def test_status_agreement_detects_a_reader_with_a_different_key_recipe(home: Path) -> None:
    sync.apply(home)
    installed = home.resolve() / ".agents" / "bin" / "agentic-status"
    assert sync._status_key_agreement(home.resolve())["ok"]
    before = installed.stat()
    text = installed.read_text(encoding="utf-8")
    drifted = text.replace("hexdigest()[:12]", "hexdigest()[:10]")
    assert drifted != text and len(drifted) == len(text)
    installed.write_text(drifted, encoding="utf-8")
    # Same size and mtime: a bytecode cache keyed on them would reuse the
    # agreeing reader. The probe compiles the bytes it read, so it cannot.
    os.utime(installed, ns=(before.st_atime_ns, before.st_mtime_ns))
    agreement = sync._status_key_agreement(home.resolve())
    assert not agreement["ok"]
    assert "forge_key" in agreement["states"]["path"]["mismatched"]
    assert not (installed.parent / "__pycache__").exists()


def test_probe_never_touches_the_repository_named_by_inherited_git_variables(
    tmp_path: Path, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sentinel = _repository(tmp_path)
    config = sentinel / ".git" / "config"
    before = config.read_bytes()
    sync.apply(home)
    # Hooks and `git rebase --exec` export these; the probe must ignore them.
    monkeypatch.setenv("GIT_DIR", str(sentinel / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(sentinel))
    verified = sync.verify(home)
    assert verified["status_agreement"]["ok"]
    assert config.read_bytes() == before
    subprocess.run(
        ["git", "-C", str(sentinel), "status", "--short"],
        check=True,
        capture_output=True,
        env={key: value for key, value in os.environ.items() if not key.startswith("GIT_")},
    )


def test_library_agreement_detects_a_payload_newer_than_its_interpreter(home: Path) -> None:
    sync.apply(home)
    payload = home.resolve() / ".agents" / "lib" / "agentic-continuity.py"
    payload.write_bytes(payload.read_bytes() + b"\n# newer payload\n")
    agreement = sync._library_agreement(home.resolve())
    assert agreement == {"ok": False, "mismatched": ["continuity"]}


# --- Launcher request validation (before any write) --------------------------


def _replace_option(argv: list[str], option: str, *replacement: str) -> list[str]:
    index = argv.index(option)
    return [*argv[:index], *replacement, *argv[index + 2 :]]


@pytest.mark.parametrize(
    "mutate",
    [
        lambda argv: argv[:-1],  # missing --root value
        lambda argv: [*argv[:-1], "/elsewhere"],  # wrong root
        lambda argv: ["python3", *argv[1:]],  # relative interpreter
        lambda argv: [argv[0], *argv[2:]],  # interpreter flags not exact
        lambda argv: [argv[0], "-c", "pass", *argv[1:]],  # python -c
        lambda argv: ["/bin/sh", "-c", "true", *argv[1:]],  # shell
        lambda argv: [*argv[:6], "/tmp/verified_toolchain.py", *argv[7:]],  # not agentic_task/
        lambda argv: [*argv[:7], "--", *argv[7:]],  # second separator
        lambda argv: [*argv[:7], "agentic-continuity", *argv[7:]],  # tool named twice
        lambda argv: _replace_option(argv, "--repo", "--rep", argv[argv.index("--repo") + 1]),
        lambda argv: _replace_option(argv, "--repo", f"--repo={argv[argv.index('--repo') + 1]}"),
        lambda argv: [*argv[:7], "--repo", "/other", *argv[7:]],  # repeated --repo
        lambda argv: [*argv[:7], "--release-lock", "/other/lock.json", *argv[7:]],  # repeated
        lambda argv: _replace_option(argv, "--release-lock"),  # missing release lock
        lambda argv: _replace_option(
            argv, "--release-lock", "--release-loc", argv[argv.index("--release-lock") + 1]
        ),
        lambda argv: [*argv[:7], "--governance-url", "https://x.invalid", *argv[7:]],  # extra
        lambda argv: _replace_option(argv, "--operator-prefix", "--operator-prefix", "/elsewhere"),
        lambda argv: _replace_option(argv, "--trust-root", "--trust-root", "relative/release"),
        lambda argv: [*argv, "--extra"],  # trailing argument
        lambda argv: "not a list",
        lambda argv: ["/usr/bin/true", *argv[1:]],  # interpreter outside both roots
        lambda argv: [  # script escaping the operator prefix
            *argv[:6],
            str(Path(argv[6]).parents[4] / "lib" / ".." / ".." / "escape" / "agentic_task"
                / "verified_toolchain.py"),
            *argv[7:],
        ],
    ],
)
def test_malformed_launcher_requests_refuse_before_install(
    tmp_path: Path, home: Path, mutate
) -> None:
    repo = _repository(tmp_path)
    argv = mutate(_argv(_launcher(tmp_path), repo, home))
    with pytest.raises(sync.SyncError):
        sync.activate(home, repo, argv)
    assert not (home / ".agents").exists()


def test_release_lock_must_be_a_regular_file(tmp_path: Path, home: Path) -> None:
    repo = _repository(tmp_path)
    argv = _argv(_launcher(tmp_path), repo, home)
    lock = Path(argv[argv.index("--release-lock") + 1])
    link = lock.with_name("linked-lock.json")
    link.symlink_to(lock)
    with pytest.raises(sync.SyncError, match="regular file"):
        sync.activate(home, repo, _replace_option(argv, "--release-lock", "--release-lock", str(link)))


def test_symlinked_repository_path_refuses(tmp_path: Path, home: Path) -> None:
    repo = _repository(tmp_path)
    alias = tmp_path / "alias"
    alias.symlink_to(repo)
    with pytest.raises(sync.SyncError, match="resolved"):
        sync.activate(home, alias, _argv(_launcher(tmp_path), alias, home))


def test_contradictory_continuity_home_refuses(
    tmp_path: Path, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repository(tmp_path)
    monkeypatch.setenv("AGENT_CONTINUITY_HOME", str(tmp_path / "other-root"))
    with pytest.raises(sync.SyncError, match="AGENT_CONTINUITY_HOME"):
        sync.activate(home, repo, _argv(_launcher(tmp_path), repo, home))


def test_relative_repository_refuses(tmp_path: Path, home: Path) -> None:
    with pytest.raises(sync.SyncError, match="absolute"):
        sync.activate(home, Path("relative/repo"), [])


# --- Ordering and outcomes ---------------------------------------------------


def test_activation_installs_verifies_enables_and_migrates(tmp_path: Path, home: Path) -> None:
    repo = _repository(tmp_path)
    sync.apply(home)
    inbox, legacy_key = _seed_path_keyed_inbox(home, repo)
    result = sync.activate(home, repo, _argv(_launcher(tmp_path), repo, home))

    assert result["ok"] and result["status"] == "succeeded"
    assert result["marker"] and result["restart_required"]
    assert result["migration"]["complete"] and result["migration"]["pending"] == []
    assert result["status_forge_agreement"]
    assert not inbox.exists()
    root = home.resolve() / ".agents" / "continuity"
    forge_key = continuity.store_identity(continuity.repository_identity(repo), root)["key"]
    assert forge_key != legacy_key
    migrated = (root / "session-inbox" / f"{forge_key}.jsonl").read_text(encoding="utf-8")
    assert "seeded before activation" in migrated

    intent = json.loads(Path(result["intent"]).read_text(encoding="utf-8"))
    outcome = json.loads(Path(result["outcome"]).read_text(encoding="utf-8"))
    assert intent["status"] == "intent" and not intent["marker_before"]
    argv = intent["launcher_argv"]
    lock = Path(argv[argv.index("--release-lock") + 1])
    assert intent["release_lock_sha256"] == sync._sha256(lock.read_bytes())
    assert intent["launcher_script_sha256"] == sync._sha256(Path(argv[6]).read_bytes())
    assert intent["installation"]["payload_sha256"]["status"] == sync._sha256(
        sync.STATUS_SOURCE.read_bytes()
    )
    assert outcome["status"] == "succeeded" and outcome["intent"] == result["intent"]
    assert _records(home) == sorted(
        [Path(result["intent"]).name, Path(result["outcome"]).name]
    )


def test_unchanged_installation_with_disabled_marker_still_activates(
    tmp_path: Path, home: Path
) -> None:
    repo = _repository(tmp_path)
    sync.apply(home)
    assert sync.apply(home)["status"] == "unchanged"
    result = sync.activate(home, repo, _argv(_launcher(tmp_path), repo, home))
    assert result["status"] == "succeeded"


def test_failed_precondition_leaves_marker_disabled_and_records_intact(
    tmp_path: Path, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repository(tmp_path)
    sync.apply(home)
    inbox, _ = _seed_path_keyed_inbox(home, repo)
    before = inbox.read_bytes()
    called: list[str] = []
    monkeypatch.setattr(sync, "_run_launcher", lambda *args: called.append("launcher"))
    monkeypatch.setattr(
        sync, "_status_key_agreement", lambda home: {"ok": False, "states": {}}
    )
    result = sync.activate(home, repo, _argv(_launcher(tmp_path), repo, home))
    assert result == {
        **result,
        "ok": False,
        "status": "refused_before_marker",
        "marker": False,
    }
    assert "status_agreement failed" in result["reasons"]
    assert called == [] and not _marker(home)
    assert inbox.read_bytes() == before
    assert _records(home) == []


def test_unmanaged_continuity_hook_blocks_activation(tmp_path: Path, home: Path) -> None:
    repo = _repository(tmp_path)
    sync.apply(home)
    settings_path = home / ".claude" / "settings.json"
    settings = json.loads(settings_path.read_text(encoding="utf-8"))
    settings["hooks"].setdefault("Stop", []).append(
        {
            "hooks": [
                {
                    "type": "command",
                    "command": "/opt/multi-agentic-0.7.7/bin/agentic-continuity hook inbox",
                }
            ]
        }
    )
    settings_path.write_text(json.dumps(settings), encoding="utf-8")
    result = sync.activate(home, repo, _argv(_launcher(tmp_path), repo, home))
    assert result["status"] == "refused_before_marker"
    assert any("unmanaged continuity hook" in reason for reason in result["reasons"])
    assert not _marker(home)


def test_path_only_release_environment_blocks_until_declared_retired(
    tmp_path: Path, home: Path
) -> None:
    repo = _repository(tmp_path)
    release = home / ".agents" / "environments" / "multi-agentic-0.7.7"
    library = (
        release / "ordinary" / "lib" / "python3.14" / "site-packages" / "agentic_task"
    )
    library.mkdir(parents=True)
    (library / "continuity.py").write_text("def repository_identity(repo):\n    ...\n")
    argv = _argv(_launcher(tmp_path), repo, home)

    blocked = sync.activate(home, repo, argv)
    assert blocked["status"] == "refused_before_marker"
    assert any("path-only release environment" in reason for reason in blocked["reasons"])
    assert not _marker(home)

    allowed = sync.activate(home, repo, argv, retired_environments=[release])
    assert allowed["status"] == "succeeded"
    intent = json.loads(Path(allowed["intent"]).read_text(encoding="utf-8"))
    assert intent["retired_environments"] == [str(release)]


def test_launcher_failure_before_marker_is_refused_and_retryable(
    tmp_path: Path, home: Path
) -> None:
    repo = _repository(tmp_path)
    sync.apply(home)
    failed = sync.activate(home, repo, _argv(_launcher(tmp_path, "fail"), repo, home))
    assert failed["status"] == "refused_before_marker" and not failed["ok"]
    assert failed["launcher"]["returncode"] == 2
    assert not _marker(home)
    retried = sync.activate(home, repo, _argv(_launcher(tmp_path), repo, home))
    assert retried["status"] == "succeeded"


def test_marker_written_then_failure_is_incomplete_and_recovers_forward(
    tmp_path: Path, home: Path
) -> None:
    repo = _repository(tmp_path)
    sync.apply(home)
    inbox, _ = _seed_path_keyed_inbox(home, repo)
    first = sync.activate(
        home, repo, _argv(_launcher(tmp_path, "marker-then-fail"), repo, home)
    )
    assert first["status"] == "incomplete" and first["marker"]
    assert not first["migration"]["complete"]
    assert str(inbox) in first["migration"]["pending"]
    # The installation stays; nothing restored the path-only readers.
    assert sync.verify(home)["ok"]

    retried = sync.activate(home, repo, _argv(_launcher(tmp_path), repo, home))
    assert retried["status"] == "succeeded"
    assert not retried["restart_required"]  # the marker predates this run
    assert not inbox.exists()


def test_partial_store_migration_is_incomplete_then_converges(
    tmp_path: Path, home: Path
) -> None:
    repo = _repository(tmp_path)
    sync.apply(home)
    inbox, _ = _seed_path_keyed_inbox(home, repo)
    root = home.resolve() / ".agents" / "continuity"
    identity = continuity.store_identity(continuity.repository_identity(repo), root)
    ledger = root / "comms-protocol" / f"{identity['key']}.jsonl"
    ledger.parent.mkdir(parents=True, exist_ok=True)
    ledger.write_text("", encoding="utf-8")

    partial = sync.activate(home, repo, _argv(_launcher(tmp_path, "partial"), repo, home))
    assert partial["status"] == "incomplete" and partial["marker"]
    assert str(ledger) in partial["migration"]["pending"]

    retried = sync.activate(home, repo, _argv(_launcher(tmp_path), repo, home))
    assert retried["status"] == "succeeded"
    assert retried["migration"]["pending"] == []


def test_interruption_after_intent_records_the_observed_root(
    tmp_path: Path, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repository(tmp_path)
    sync.apply(home)
    root = home.resolve() / ".agents" / "continuity"

    def interrupted(*args):
        continuity.enable_forge_key_scheme(None, root=root)
        raise KeyboardInterrupt

    monkeypatch.setattr(sync, "_run_launcher", interrupted)
    with pytest.raises(KeyboardInterrupt):
        sync.activate(home, repo, _argv(_launcher(tmp_path), repo, home))
    names = _records(home)
    assert len(names) == 2 and names[0].endswith("-intent.json")
    outcome = json.loads((root / "migration" / "activations" / names[1]).read_text())
    assert outcome["launcher"]["error"] == "KeyboardInterrupt"
    assert outcome["marker"] and outcome["status"] in {"incomplete", "succeeded"}

    monkeypatch.undo()
    assert sync.activate(home, repo, _argv(_launcher(tmp_path), repo, home))["status"] == (
        "succeeded"
    )


def test_launcher_timeout_kills_its_whole_process_group(tmp_path: Path, home: Path) -> None:
    repo = _repository(tmp_path)
    sync.apply(home)
    result = sync.activate(
        home, repo, _argv(_launcher(tmp_path, "hang"), repo, home), timeout=1
    )
    assert result["launcher"]["error"].startswith("timeout")
    assert result["status"] == "refused_before_marker"
    # The grandchild would have written the marker at t=8s had it survived.
    time.sleep(9)
    assert not _marker(home)


def test_concurrent_activation_is_refused(tmp_path: Path, home: Path) -> None:
    repo = _repository(tmp_path)
    sync.apply(home)
    lock = home.resolve() / ".agents" / "continuity" / "migration" / "home.lock"
    descriptor = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        with pytest.raises(sync.SyncError, match="another installation or activation"):
            sync.activate(home, repo, _argv(_launcher(tmp_path), repo, home))
    finally:
        os.close(descriptor)
    assert not _marker(home)


def test_apply_waits_for_the_same_home_lock(tmp_path: Path, home: Path) -> None:
    sync.apply(home)
    lock = home.resolve() / ".agents" / "continuity" / "migration" / "home.lock"
    descriptor = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(descriptor, fcntl.LOCK_EX)
    child = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import importlib.util, sys; from pathlib import Path; "
            f"spec = importlib.util.spec_from_file_location('s', {str(SPEC.origin)!r}); "
            "m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m); "
            f"m.apply(Path({str(home)!r}))",
        ],
        env={**os.environ, "PYTHONPATH": f"{ROOT}:{ROOT / 'src'}"},
    )
    try:
        time.sleep(2)
        assert child.poll() is None  # still waiting for the lock
    finally:
        os.close(descriptor)
    assert child.wait(timeout=120) == 0


def test_activation_creates_owner_only_directories(tmp_path: Path, home: Path) -> None:
    repo = _repository(tmp_path)
    result = sync.activate(home, repo, _argv(_launcher(tmp_path), repo, home))
    assert result["status"] == "succeeded"
    root = home.resolve() / ".agents" / "continuity"
    for directory in (root, root / "migration", root / "migration" / "activations"):
        assert stat.S_IMODE(directory.stat().st_mode) == 0o700, directory


def test_retired_environment_still_used_by_a_hook_blocks(tmp_path: Path, home: Path) -> None:
    repo = _repository(tmp_path)
    release = home / ".agents" / "environments" / "multi-agentic-0.7.7"
    library = release / "ordinary" / "lib" / "python3.14" / "site-packages" / "agentic_task"
    library.mkdir(parents=True)
    (library / "continuity.py").write_text("def repository_identity(repo):\n    ...\n")
    sync.apply(home)
    settings_path = home / ".claude" / "settings.json"
    settings = json.loads(settings_path.read_text(encoding="utf-8"))
    settings["hooks"].setdefault("Stop", []).append(
        {"hooks": [{"type": "command", "command": f"{release}/ordinary/bin/custom-report"}]}
    )
    settings_path.write_text(json.dumps(settings), encoding="utf-8")
    result = sync.activate(
        home, repo, _argv(_launcher(tmp_path), repo, home), retired_environments=[release]
    )
    assert result["status"] == "refused_before_marker"
    assert any("still used" in reason for reason in result["reasons"])


def test_default_apply_never_activates(tmp_path: Path, home: Path) -> None:
    repo = _repository(tmp_path)
    sync.apply(home)
    _seed_path_keyed_inbox(home, repo)
    sync.apply(home)
    assert not _marker(home)


def test_cli_confines_activation_options_to_the_activation_mode(
    tmp_path: Path, home: Path
) -> None:
    with pytest.raises(SystemExit):
        sync.main(["--verify", "--home", str(home), "--repo", str(tmp_path)])
    with pytest.raises(SystemExit):
        sync.main(["--activate-forge-keys", "--home", str(home)])


def test_cli_activation_reads_the_argv_file(
    tmp_path: Path, home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _repository(tmp_path)
    argv_file = tmp_path / "launcher-argv.json"
    argv_file.write_text(json.dumps(_argv(_launcher(tmp_path), repo, home)), encoding="utf-8")
    code = sync.main(
        [
            "--activate-forge-keys",
            "--home",
            str(home),
            "--repo",
            str(repo),
            "--launcher-argv-file",
            str(argv_file),
        ]
    )
    printed = json.loads(capsys.readouterr().out)
    assert code == 0 and printed["status"] == "succeeded"



# --- Launcher key-scheme grammar and preconditions (verified_toolchain) -------


def _key_scheme(repo: Path, root: Path, *extra: str) -> list[str]:
    return ["key-scheme", "enable", "--repo", str(repo), "--root", str(root), *extra]


@pytest.fixture
def launcher_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = (tmp_path / "launcher-home").resolve()
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("AGENT_CONTINUITY_HOME", raising=False)
    return home


def test_launcher_admits_the_exact_key_scheme_grammar(tmp_path: Path, launcher_home: Path) -> None:
    repo = (tmp_path / "repo").resolve()
    root = launcher_home / ".agents" / "continuity"
    assert toolchain._require_bound_repo("agentic-continuity", _key_scheme(repo, root), repo) is False
    inline = ["key-scheme", "enable", f"--root={root}", f"--repo={repo}"]
    assert toolchain._require_bound_repo("agentic-continuity", inline, repo) is False


@pytest.mark.parametrize(
    "build",
    [
        lambda repo, root: ["key-scheme"],
        lambda repo, root: ["key-scheme", "disable", "--repo", str(repo), "--root", str(root)],
        lambda repo, root: ["key-scheme", "--help"],
        lambda repo, root: ["key-scheme", "enable", "-h"],
        lambda repo, root: ["key-scheme", "enable", "--repo", str(repo)],
        lambda repo, root: ["key-scheme", "enable", "--root", str(root)],
        lambda repo, root: _key_scheme(repo, root, "--repo", str(repo)),
        lambda repo, root: _key_scheme(repo, root, "extra"),
        lambda repo, root: _key_scheme(repo, root, "--"),
        lambda repo, root: ["key-scheme", "enable", "--rep", str(repo), "--root", str(root)],
        lambda repo, root: ["key-scheme", "enable", "--repo", "--root", str(root)],
        lambda repo, root: ["key-scheme", "enable", "--repo=", "--root", str(root)],
        lambda repo, root: ["key-scheme", "--", "enable", "--repo", str(repo), "--root", str(root)],
        lambda repo, root: _key_scheme(repo.parent / "other", root),
        lambda repo, root: _key_scheme(repo, root.parent / "elsewhere"),
    ],
)
def test_launcher_refuses_malformed_key_scheme_requests(
    tmp_path: Path, launcher_home: Path, build
) -> None:
    repo = (tmp_path / "repo").resolve()
    root = launcher_home / ".agents" / "continuity"
    with pytest.raises(toolchain.VerificationError):
        toolchain._require_bound_repo("agentic-continuity", build(repo, root), repo)


def test_launcher_binds_the_root_to_the_forwarded_home(
    tmp_path: Path, launcher_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = (tmp_path / "repo").resolve()
    root = launcher_home / ".agents" / "continuity"
    request = _key_scheme(repo, root)
    monkeypatch.setenv("AGENT_CONTINUITY_HOME", str(root))
    assert toolchain._require_bound_repo("agentic-continuity", request, repo) is False
    monkeypatch.setenv("AGENT_CONTINUITY_HOME", str(tmp_path / "other-root"))
    with pytest.raises(toolchain.VerificationError, match="AGENT_CONTINUITY_HOME"):
        toolchain._require_bound_repo("agentic-continuity", request, repo)
    monkeypatch.delenv("AGENT_CONTINUITY_HOME")
    monkeypatch.setenv("HOME", "relative/home")
    with pytest.raises(toolchain.VerificationError, match="absolute HOME"):
        toolchain._require_bound_repo("agentic-continuity", request, repo)


def test_other_continuity_grammars_are_unchanged(tmp_path: Path, launcher_home: Path) -> None:
    repo = (tmp_path / "repo").resolve()
    assert toolchain._require_bound_repo("agentic-continuity", ["recall", "--repo", str(repo)], repo) is False
    with pytest.raises(toolchain.VerificationError, match="outside verified dispatch"):
        toolchain._require_bound_repo("agentic-continuity", ["active-job", "--repo", str(repo)], repo)


def _precondition_fixture(tmp_path: Path, home: Path, repo: Path) -> dict[str, Path]:
    site = tmp_path / "site"
    package = site / "agentic_task"
    (package / "resources").mkdir(parents=True)
    agents = home / ".agents"
    (agents / "lib").mkdir(parents=True)
    (agents / "bin").mkdir(parents=True)
    contents = {
        "continuity": b"# continuity\n",
        "comms_protocol": b"# comms\n",
        "status": b"# status\n",
    }
    for installed, packaged, name in toolchain._ACTIVATION_PAYLOADS:
        package.joinpath(*packaged).write_bytes(contents[name])
        agents.joinpath(*installed).write_bytes(contents[name])
    lock = tmp_path / "release" / "toolchain-lock.json"
    lock.parent.mkdir()
    lock.write_bytes(b'{"release": "0.7.8"}\n')
    root = agents / "continuity"
    records = root / "migration" / "activations"
    records.mkdir(parents=True)
    intent = {
        "kind": "forge-key-activation",
        "status": "intent",
        "recorded_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "repo": str(repo),
        "root": str(root),
        "release_lock_sha256": sync._sha256(lock.read_bytes()),
        "installation": {
            "payload_sha256": {name: sync._sha256(value) for name, value in contents.items()}
        },
    }
    record = records / "20261024T000000.000000Z-intent.json"
    record.write_text(json.dumps(intent), encoding="utf-8")
    return {"site": site, "lock": lock, "root": root, "record": record, "agents": agents}


def _rewrite_intent(fixture: dict[str, Path], **fields: object) -> None:
    """Change bound intent fields while the installed payloads stay correct."""
    record = fixture["record"]
    intent = json.loads(record.read_text(encoding="utf-8"))
    intent.update(fields)
    record.write_text(json.dumps(intent), encoding="utf-8")


def test_activation_precondition_accepts_a_matching_home(tmp_path: Path, launcher_home: Path) -> None:
    repo = (tmp_path / "repo").resolve()
    fixture = _precondition_fixture(tmp_path, launcher_home, repo)
    toolchain._require_activation_preconditions(
        fixture["site"], _key_scheme(repo, fixture["root"]), repo, fixture["lock"]
    )


@pytest.mark.parametrize(
    "spoil",
    [
        lambda f: (f["agents"] / "lib" / "agentic-continuity.py").write_bytes(b"# older\n"),
        lambda f: (f["agents"] / "bin" / "agentic-status").write_bytes(b"# older status\n"),
        lambda f: f["lock"].write_bytes(b'{"release": "other"}\n'),
        lambda f: f["record"].unlink(),
        lambda f: f["record"].with_name("20261024T000000.000000Z-outcome.json").write_text("{}"),
        lambda f: f["record"].write_text("[]"),
        lambda f: f["record"].write_text(
            f["record"].read_text().replace('"status": "intent"', '"status": "done"')
        ),
        lambda f: f["record"].with_name("20261025T000000.000000Z-intent.json").write_text(
            f["record"].read_text().replace("repo", "repository")
        ),
        lambda f: _rewrite_intent(f, repo="/elsewhere/repo"),
        lambda f: _rewrite_intent(f, root="/elsewhere/.agents/continuity"),
        lambda f: _rewrite_intent(f, kind="something-else"),
        lambda f: _rewrite_intent(  # left behind by a sync that died long ago
            f, recorded_at=(datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
        ),
        lambda f: _rewrite_intent(  # dated in the future
            f, recorded_at=(datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
        ),
        lambda f: _rewrite_intent(f, recorded_at="2026-10-24T12:00:00"),  # no timezone
        lambda f: _rewrite_intent(f, release_lock_sha256="0" * 64),
        lambda f: _rewrite_intent(
            f, installation={"payload_sha256": {"continuity": "0" * 64, "comms_protocol": "0" * 64,
                                                "status": "0" * 64}}
        ),
        lambda f: (
            (f["agents"] / "lib" / "agentic-comms-protocol.py").unlink(),
            (f["agents"] / "lib" / "agentic-comms-protocol.py").symlink_to(
                f["site"] / "agentic_task" / "comms_protocol.py"
            ),
        ),
    ],
)
def test_activation_precondition_refuses_a_mismatched_home(
    tmp_path: Path, launcher_home: Path, spoil
) -> None:
    repo = (tmp_path / "repo").resolve()
    fixture = _precondition_fixture(tmp_path, launcher_home, repo)
    spoil(fixture)
    with pytest.raises(toolchain.VerificationError, match="key-scheme activation"):
        toolchain._require_activation_preconditions(
            fixture["site"], _key_scheme(repo, fixture["root"]), repo, fixture["lock"]
        )


def test_sync_intent_satisfies_the_real_launcher_precondition(tmp_path: Path, home: Path) -> None:
    repo = _repository(tmp_path)
    result = sync.activate(home, repo, _argv(_launcher(tmp_path, "verified"), repo, home))
    assert result["status"] == "succeeded", result["launcher"]


def test_launcher_precondition_refuses_when_the_home_holds_older_payloads(
    tmp_path: Path, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repository(tmp_path)
    sync.apply(home)
    # Simulate a concurrent writer replacing the payload after the intent:
    # the launcher precondition, not only the sync's verify, must catch it.
    real_record = sync._activation_record

    def record_then_spoil(path, value):
        real_record(path, value)
        if path.name.endswith("-intent.json"):
            payload = home.resolve() / ".agents" / "lib" / "agentic-continuity.py"
            payload.write_bytes(payload.read_bytes() + b"\n# spoiled\n")

    monkeypatch.setattr(sync, "_activation_record", record_then_spoil)
    result = sync.activate(home, repo, _argv(_launcher(tmp_path, "verified"), repo, home))
    assert result["status"] == "refused_before_marker"
    assert result["launcher"]["returncode"] != 0
    assert "differs from the verified release" in result["launcher"]["stderr"]
    assert not _marker(home)



# --- Second-round review findings (R2-P3) -------------------------------------


def test_apply_refuses_a_symlinked_agents_directory_without_writing_through_it(
    tmp_path: Path, home: Path
) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    home.mkdir()
    (home / ".agents").symlink_to(elsewhere)
    with pytest.raises(sync.SyncError, match="symlinked continuity directory"):
        sync.apply(home)
    assert list(elsewhere.iterdir()) == []


def test_signal_during_the_launcher_kills_its_group_and_is_recorded(
    tmp_path: Path, home: Path
) -> None:
    repo = _repository(tmp_path)
    sync.apply(home)
    with pytest.raises(sync.ActivationInterrupted, match="SIGTERM"):
        sync.activate(home, repo, _argv(_launcher(tmp_path, "signal-parent"), repo, home))
    names = _records(home)
    assert len(names) == 2 and names[1].endswith("-outcome.json")
    outcome = json.loads(
        (home.resolve() / ".agents" / "continuity" / "migration" / "activations" / names[1])
        .read_text(encoding="utf-8")
    )
    assert outcome["launcher"]["signal"] == "SIGTERM"
    assert outcome["status"] == "refused_before_marker"
    # The grandchild would have written the marker at t=8s had it survived.
    time.sleep(9)
    assert not _marker(home)
    assert sync.activate(home, repo, _argv(_launcher(tmp_path), repo, home))["status"] == (
        "succeeded"
    )


@pytest.mark.parametrize("spelling", ["home", "tilde", "dollar", "braced"])
def test_retired_environment_spellings_in_hooks_are_recognized(
    tmp_path: Path, home: Path, spelling: str
) -> None:
    repo = _repository(tmp_path)
    release = home / ".agents" / "environments" / "multi-agentic-0.7.7"
    library = release / "ordinary" / "lib" / "python3.14" / "site-packages" / "agentic_task"
    library.mkdir(parents=True)
    (library / "continuity.py").write_text("def repository_identity(repo):\n    ...\n")
    sync.apply(home)
    relative = ".agents/environments/multi-agentic-0.7.7/ordinary/bin/report"
    command = {
        "home": str(home.resolve() / relative),
        "tilde": f"~/{relative}",
        "dollar": f"$HOME/{relative}",
        "braced": f"${{HOME}}/{relative}",
    }[spelling]
    settings_path = home / ".claude" / "settings.json"
    settings = json.loads(settings_path.read_text(encoding="utf-8"))
    settings["hooks"].setdefault("Stop", []).append(
        {"hooks": [{"type": "command", "command": command}]}
    )
    settings_path.write_text(json.dumps(settings), encoding="utf-8")
    result = sync.activate(
        home, repo, _argv(_launcher(tmp_path), repo, home), retired_environments=[release]
    )
    assert result["status"] == "refused_before_marker"
    assert any("still used" in reason for reason in result["reasons"])


def test_status_agreement_requires_both_marker_states(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    same = {field: "x" for field in sync._AGREEMENT_FIELDS}
    monkeypatch.setattr(
        sync,
        "_status_probe",
        lambda home, request: {"states": {"path": {"library": same, "reader": same}}},
    )
    assert sync._status_key_agreement(home)["ok"] is False


def test_intent_records_the_launcher_interpreter_digest(tmp_path: Path, home: Path) -> None:
    repo = _repository(tmp_path)
    result = sync.activate(home, repo, _argv(_launcher(tmp_path), repo, home))
    intent = json.loads(Path(result["intent"]).read_text(encoding="utf-8"))
    assert intent["launcher_interpreter_sha256"] == sync._sha256(
        Path(sys.executable).resolve().read_bytes()
    )



def test_launcher_main_runs_the_activation_precondition_before_any_child(
    tmp_path: Path, launcher_home: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    # Drive the real launcher entry point with verification stubbed: the
    # key-scheme request must be refused by the precondition (no intent here),
    # not reach configuration or a child.
    repo = (tmp_path / "repo").resolve()
    fixture = _precondition_fixture(tmp_path, launcher_home, repo)
    fixture["record"].unlink()
    monkeypatch.setattr(
        toolchain,
        "verify",
        lambda *args, **kwargs: (
            {"package": {"version": "0.7.8"}},
            {"AGENTIC_VERIFIED_SITE_ROOT": str(fixture["site"])},
        ),
    )

    def no_further_step(*args, **kwargs):
        raise AssertionError("dispatch continued past the activation precondition")

    monkeypatch.setattr(toolchain, "_configure_governance_service", no_further_step)
    code = toolchain.main(
        [
            "--repo", str(repo),
            "--operator-prefix", str(tmp_path / "prefix"),
            "--install-profile", "coordination",
            "--runtime-root", str(tmp_path / "runtime"),
            "--git", "/usr/bin/git",
            "--author-name", "Release Test",
            "--author-email", "release@example.invalid",
            "--trust-root", str(fixture["lock"].parent),
            "--release-lock", str(fixture["lock"]),
            "--wheel", str(fixture["lock"].parent / "multi_agentic-0.7.8-py3-none-any.whl"),
            "agentic-continuity", "--",
            *_key_scheme(repo, fixture["root"]),
        ]
    )
    assert code == 1
    assert "key-scheme activation: no activation intent record" in capsys.readouterr().err


def test_launcher_run_restores_the_previous_signal_handlers(tmp_path: Path, home: Path) -> None:
    import signal

    repo = _repository(tmp_path)

    def marker_handler(signum, frame):
        return None

    previous = {}
    for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        previous[signum] = signal.signal(signum, marker_handler)
    try:
        result = sync.activate(home, repo, _argv(_launcher(tmp_path), repo, home))
        assert result["status"] == "succeeded"
        for signum in previous:
            assert signal.getsignal(signum) is marker_handler, signum
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)


@pytest.mark.parametrize("linked", ["continuity", "migration"])
def test_apply_refuses_symlinked_continuity_or_migration_directories(
    tmp_path: Path, home: Path, linked: str
) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    agents = home / ".agents"
    if linked == "continuity":
        agents.mkdir(parents=True)
        (agents / "continuity").symlink_to(elsewhere)
    else:
        (agents / "continuity").mkdir(parents=True)
        (agents / "continuity" / "migration").symlink_to(elsewhere)
    with pytest.raises(sync.SyncError, match="symlinked continuity directory"):
        sync.apply(home)
    assert list(elsewhere.iterdir()) == []



def test_signal_before_the_launcher_is_bound_still_kills_its_group(
    tmp_path: Path, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # SIGTERM lands while Popen is still starting the child: the handler can
    # only record it; the group must be killed as soon as it exists.
    import signal

    repo = _repository(tmp_path)
    sync.apply(home)
    real_popen = subprocess.Popen

    def popen_with_signal(argv, *args, **kwargs):
        process = real_popen(argv, *args, **kwargs)
        # Only the launcher spawn; the agreement probes use Popen too.
        if "key-scheme" in argv:
            os.kill(os.getpid(), signal.SIGTERM)
        return process

    monkeypatch.setattr(sync.subprocess, "Popen", popen_with_signal)
    with pytest.raises(sync.ActivationInterrupted, match="SIGTERM"):
        sync.activate(home, repo, _argv(_launcher(tmp_path, "hang"), repo, home))
    time.sleep(9)
    assert not _marker(home)


def test_launcher_script_symlinked_out_of_the_operator_prefix_refuses(
    tmp_path: Path, home: Path
) -> None:
    repo = _repository(tmp_path)
    argv = _argv(_launcher(tmp_path), repo, home)
    script = Path(argv[6])
    outside = tmp_path / "outside" / "agentic_task" / "verified_toolchain.py"
    outside.parent.mkdir(parents=True)
    outside.write_bytes(script.read_bytes())
    script.unlink()
    script.symlink_to(outside)
    with pytest.raises(sync.SyncError, match="--operator-prefix"):
        sync.activate(home, repo, argv)
    assert not (home / ".agents").exists()


def test_launcher_interpreter_must_be_an_executable_in_the_runtime_root(
    tmp_path: Path, home: Path
) -> None:
    repo = _repository(tmp_path)
    argv = _argv(_launcher(tmp_path), repo, home)
    runtime = Path(argv[argv.index("--runtime-root") + 1])
    prefix_python = Path(argv[argv.index("--operator-prefix") + 1]) / "bin" / "python3"
    prefix_python.parent.mkdir(parents=True)
    # A real executable inside the prefix (a symlink into the runtime root
    # would resolve there and be accepted).
    shutil.copy2(Path(sys.executable).resolve(), prefix_python)
    with pytest.raises(sync.SyncError, match="--runtime-root"):
        sync.activate(home, repo, [str(prefix_python), *argv[1:]])
    stub = tmp_path / "runtime-stub"
    (stub / "bin").mkdir(parents=True)
    (stub / "bin" / "python3").write_text("not executable\n")
    with pytest.raises(sync.SyncError, match="not an executable file"):
        sync.activate(
            home,
            repo,
            [
                str(stub / "bin" / "python3"),
                *argv[1 : argv.index("--runtime-root") + 1],
                str(stub),
                *argv[argv.index("--runtime-root") + 2 :],
            ],
        )
    assert runtime.exists()


def test_second_signal_during_the_group_kill_cannot_cut_it_short(
    tmp_path: Path, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A second SIGTERM lands exactly as the group kill starts. It must only be
    # recorded: the kill completes and no launcher child survives.
    import signal

    repo = _repository(tmp_path)
    sync.apply(home)
    real_popen, real_kill = subprocess.Popen, sync._kill_group

    def popen_with_signal(argv, *args, **kwargs):
        process = real_popen(argv, *args, **kwargs)
        if "key-scheme" in argv:
            os.kill(os.getpid(), signal.SIGTERM)
        return process

    def kill_with_second_signal(process):
        os.kill(os.getpid(), signal.SIGTERM)
        real_kill(process)

    monkeypatch.setattr(sync.subprocess, "Popen", popen_with_signal)
    monkeypatch.setattr(sync, "_kill_group", kill_with_second_signal)
    with pytest.raises(sync.ActivationInterrupted, match="SIGTERM"):
        sync.activate(home, repo, _argv(_launcher(tmp_path, "hang"), repo, home))
    time.sleep(9)
    assert not _marker(home)
