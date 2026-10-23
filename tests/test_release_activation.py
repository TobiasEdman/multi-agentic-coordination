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
import stat
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from agentic_task import continuity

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
import json, sys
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
if MODE == "partial":
    def broken(*args, **kwargs):
        raise OSError("injected ledger failure")
    continuity._migrate_ledger_store = broken
    continuity.enable_forge_key_scheme(repo, root=root)
    sys.exit(1)
result = continuity.enable_forge_key_scheme(repo, root=root)
print(json.dumps({{"ok": True, "changed": result["changed"]}}))
"""


def _launcher(tmp_path: Path, mode: str = "enable") -> Path:
    script = tmp_path / f"launcher-{mode}.py"
    script.write_text(textwrap.dedent(_LAUNCHER.format(mode=mode)), encoding="utf-8")
    return script


def _argv(script: Path, repo: Path, home: Path) -> list[str]:
    root = home.resolve() / ".agents" / "continuity"
    return [
        sys.executable,
        str(script),
        "--repo",
        str(repo),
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
    text = installed.read_text(encoding="utf-8")
    drifted = text.replace("hexdigest()[:12]", "hexdigest()[:10]")
    assert drifted != text
    installed.write_text(drifted, encoding="utf-8")
    agreement = sync._status_key_agreement(home.resolve())
    assert not agreement["ok"]
    assert "forge_key" in agreement["states"]["path"]["mismatched"]


def test_library_agreement_detects_a_payload_newer_than_its_interpreter(home: Path) -> None:
    sync.apply(home)
    payload = home.resolve() / ".agents" / "lib" / "agentic-continuity.py"
    payload.write_bytes(payload.read_bytes() + b"\n# newer payload\n")
    agreement = sync._library_agreement(home.resolve())
    assert agreement == {"ok": False, "mismatched": ["continuity"]}


# --- Launcher request validation (before any write) --------------------------


@pytest.mark.parametrize(
    "mutate",
    [
        lambda argv: argv[:-1],  # missing --root value
        lambda argv: [*argv[:-1], "/elsewhere"],  # wrong root
        lambda argv: ["python3", *argv[1:]],  # relative interpreter
        lambda argv: [argv[0], "--", *argv[1:]],  # second separator
        lambda argv: [argv[0], "agentic-continuity", *argv[1:]],  # tool named twice
        lambda argv: [argv[0], argv[1], *argv[4:]],  # no outer --repo
        lambda argv: [argv[0], argv[1], "--repo", "/other", *argv[2:]],  # repeated --repo
        lambda argv: [*argv, "--extra"],  # trailing argument
        lambda argv: "not a list",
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
    real_run = subprocess.run

    def watched(argv, *args, **kwargs):
        if str(argv[1]).endswith("launcher-enable.py"):
            called.append("launcher")
        return real_run(argv, *args, **kwargs)

    monkeypatch.setattr(sync.subprocess, "run", watched)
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
    real_run = subprocess.run

    def interrupted(argv, *args, **kwargs):
        if str(argv[1]).endswith("launcher-enable.py"):
            continuity.enable_forge_key_scheme(None, root=home.resolve() / ".agents" / "continuity")
            raise KeyboardInterrupt
        return real_run(argv, *args, **kwargs)

    monkeypatch.setattr(sync.subprocess, "run", interrupted)
    with pytest.raises(KeyboardInterrupt):
        sync.activate(home, repo, _argv(_launcher(tmp_path), repo, home))
    names = _records(home)
    assert len(names) == 2 and names[0].endswith("-intent.json")
    outcome = json.loads(
        (home.resolve() / ".agents" / "continuity" / "migration" / "activations" / names[1])
        .read_text(encoding="utf-8")
    )
    assert outcome["launcher"]["error"] == "KeyboardInterrupt"
    assert outcome["marker"] and outcome["status"] in {"incomplete", "succeeded"}

    monkeypatch.setattr(sync.subprocess, "run", real_run)
    assert sync.activate(home, repo, _argv(_launcher(tmp_path), repo, home))["status"] == (
        "succeeded"
    )


def test_concurrent_activation_is_refused(tmp_path: Path, home: Path) -> None:
    repo = _repository(tmp_path)
    sync.apply(home)
    lock = home.resolve() / ".agents" / "continuity" / "migration" / "activation.lock"
    descriptor = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        with pytest.raises(sync.SyncError, match="another forge key-scheme activation"):
            sync.activate(home, repo, _argv(_launcher(tmp_path), repo, home))
    finally:
        os.close(descriptor)
    assert not _marker(home)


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
