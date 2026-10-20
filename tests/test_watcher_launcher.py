"""Exercise the verified watcher dispatch boundary without live pilot credentials."""

from __future__ import annotations

import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
from typing import Any

import pytest

from agentic_task import verified_toolchain as toolchain


@pytest.fixture
def launch(tmp_path: Path) -> dict[str, Any]:
    paths = {
        key: tmp_path / key
        for key in ("repo", "runtime", "prefix", "release", "credentials", "journal", "tmp")
    }
    for path in paths.values():
        path.mkdir(mode=0o700)
    (paths["repo"] / ".git").mkdir(mode=0o700)
    token = paths["credentials"] / "governance.token"
    token.write_text("not-a-live-credential\n")
    token.chmod(0o600)
    origin = paths["credentials"] / "origin.txt"
    origin.write_text("https://governance.example.invalid\n")
    origin.chmod(0o600)
    environment = {
        "AGENTIC_GOVERNANCE_URL": "https://governance.example.invalid",
        "AGENTIC_GOVERNANCE_TOKEN_FILE": str(token),
        "AGENTIC_VERIFIED_GIT_DIR": str(paths["repo"] / ".git"),
        "AGENTIC_VERIFIED_GIT_COMMON_DIR": str(paths["repo"] / ".git"),
        "AGENTIC_VERIFIED_GOVERNANCE_CREDENTIAL_ROOT": str(paths["credentials"]),
        "AGENTIC_VERIFIED_GOVERNANCE_CREDENTIAL_ROOT_IDENTITY": toolchain._mutable_directory_identity(
            paths["credentials"], "test credential root"
        ),
        "GIT_AUTHOR_NAME": "codex-agent",
        "GIT_AUTHOR_EMAIL": "noreply@openai.com",
        "TMPDIR": str(paths["tmp"]),
        "HOME": str(tmp_path),
        "AGENT_ID": "ambient-agent",
    }
    values = {
        "AGENTIC_GOVERNANCE_URL": environment["AGENTIC_GOVERNANCE_URL"],
        "AGENTIC_GOVERNANCE_TOKEN_FILE": str(token),
        "AGENTIC_WORKER_REPOSITORY": str(paths["repo"]),
        "AGENTIC_WORKER_AUTHOR_NAME": environment["GIT_AUTHOR_NAME"],
        "AGENTIC_WORKER_AUTHOR_EMAIL": environment["GIT_AUTHOR_EMAIL"],
        "AGENTIC_WATCHER_PROJECT_ID": "project-fixture",
        "AGENTIC_WATCHER_CLONE_ID": "clone-fixture",
        "AGENTIC_WATCHER_WORKTREE_ID": "main",
        "AGENTIC_WATCHER_ROLE": "monitor",
        "AGENTIC_WATCHER_RUNTIME": "codex",
        "AGENTIC_WATCHER_MODEL": "fixture-model",
        "AGENTIC_WATCHER_JOURNAL_ROOT": str(paths["journal"]),
        "AGENTIC_WATCHER_WAKE_COMMAND_JSON": '["/usr/bin/true"]',
    }
    env_file = paths["credentials"] / "watcher.env"

    def write(overrides: dict[str, str] | None = None, suffix: str = "") -> None:
        env_file.write_text(
            "".join(f"{k}={v}\n" for k, v in {**values, **(overrides or {})}.items()) + suffix
        )
        env_file.chmod(0o600)

    def configure() -> dict[str, str]:
        result = dict(environment)
        toolchain._configure_watcher_environment(
            ["--environment-file", str(env_file)],
            repo=paths["repo"],
            runtime_root=paths["runtime"],
            operator_prefix=paths["prefix"],
            trust_root=paths["release"],
            environment=result,
        )
        return result

    write()
    return {
        **paths,
        "environment": environment,
        "values": values,
        "file": env_file,
        "write": write,
        "configure": configure,
        "origin": origin,
    }


def test_explicit_private_configuration_survives_environment_scrubbing(launch, monkeypatch):
    monkeypatch.setenv("AGENTIC_WATCHER_PROJECT_ID", "ambient-project")
    clean = toolchain._trusted_environment(
        launch["repo"], Path("/usr/bin/git"), "agent", "agent@example.invalid"
    )
    assert "AGENTIC_WATCHER_PROJECT_ID" not in clean
    result = launch["configure"]()
    assert result["AGENTIC_WATCHER_PROJECT_ID"] == "project-fixture"
    assert (
        result["AGENTIC_GOVERNANCE_TOKEN_FILE"] == launch["values"]["AGENTIC_GOVERNANCE_TOKEN_FILE"]
    )
    assert "HOME" not in result and "AGENT_ID" not in result


@pytest.mark.parametrize(
    "arguments",
    [
        [],
        ["--environment-file", "relative.env"],
        ["--environment-file=/private/watcher.env"],
        ["--environment-file", "/private/watcher.env", "extra"],
    ],
)
def test_watcher_dispatch_rejects_ambiguous_or_implicit_configuration(arguments):
    with pytest.raises(toolchain.VerificationError):
        toolchain._require_bound_repo("agentic-pilot-watcher", arguments, Path("/private/repo"))


@pytest.mark.parametrize(
    "key,value",
    [
        ("AGENTIC_GOVERNANCE_URL", "https://another.example.invalid"),
        ("AGENTIC_GOVERNANCE_TOKEN_FILE", "/private/another.token"),
        ("AGENTIC_WORKER_REPOSITORY", "/private/another-repo"),
        ("AGENTIC_WORKER_AUTHOR_NAME", "another-agent"),
        ("AGENTIC_WORKER_AUTHOR_EMAIL", "another@example.invalid"),
        ("AGENTIC_WATCHER_RUNTIME", "unknown"),
        ("AGENTIC_WATCHER_POLL_SECONDS", "301"),
        ("AGENTIC_WATCHER_POLL_SECONDS", "nan"),
        ("AGENTIC_WATCHER_WAKE_TIMEOUT_SECONDS", "0"),
        ("AGENTIC_WATCHER_WAKE_COMMAND_JSON", "not-json"),
        ("AGENTIC_WATCHER_WAKE_COMMAND_JSON", '["relative"]'),
        ("AGENTIC_WATCHER_WAKE_COMMAND_JSON", '["/usr/bin/true", "\\u0000"]'),
    ],
)
def test_unbound_or_invalid_watcher_settings_are_rejected(launch, key, value):
    launch["write"]({key: value})
    with pytest.raises(toolchain.VerificationError):
        launch["configure"]()


@pytest.mark.parametrize(
    "suffix",
    [
        "AGENTIC_VERIFIED_MODE=1\n",
        "AGENTIC_GOVERNANCE_TOKEN=secret\n",
        "PYTHONPATH=/untrusted\n",
        "AGENTIC_WATCHER_MODEL=duplicate\n",
        "export HOME=/tmp\n",
        "bad line\n",
        "AGENTIC_WATCHER_MODEL=trailing \n",
    ],
)
def test_environment_file_is_data_with_no_extra_authority(launch, suffix):
    launch["write"](suffix=suffix)
    with pytest.raises(toolchain.VerificationError):
        launch["configure"]()


@pytest.mark.parametrize("mode", [0o644, 0o640, 0o666])
def test_environment_file_must_be_private(launch, mode):
    launch["file"].chmod(mode)
    with pytest.raises(toolchain.VerificationError, match="0600"):
        launch["configure"]()


@pytest.mark.parametrize("link", ["symlink", "hardlink"])
def test_environment_file_rejects_link_aliases(launch, link):
    original = launch["credentials"] / "original.env"
    launch["file"].rename(original)
    if link == "symlink":
        launch["file"].symlink_to(original)
    else:
        os.link(original, launch["file"])
    with pytest.raises(toolchain.VerificationError):
        launch["configure"]()


def test_environment_file_must_stay_in_the_verified_credential_root(launch):
    with pytest.raises(toolchain.VerificationError, match="direct"):
        toolchain._read_daemon_environment(
            launch["repo"] / "watcher.env",
            launch["credentials"],
            label="pilot watcher",
            keys=toolchain._WATCHER_ENVIRONMENT_KEYS,
            optional_keys=toolchain._OPTIONAL_WATCHER_ENVIRONMENT_KEYS,
        )
    launch["credentials"].rename(launch["credentials"].with_name("old-credentials"))
    launch["credentials"].mkdir(mode=0o700)
    launch["write"]()
    with pytest.raises(toolchain.VerificationError, match="root changed"):
        launch["configure"]()


def test_file_replacement_during_read_is_rejected(launch, monkeypatch):
    original = toolchain._read_regular_at

    def swap(*args, **kwargs):
        content = original(*args, **kwargs)
        replacement = launch["credentials"] / "replacement.env"
        replacement.write_bytes(content)
        replacement.chmod(0o644)
        replacement.replace(launch["file"])
        return content

    monkeypatch.setattr(toolchain, "_read_regular_at", swap)
    with pytest.raises(toolchain.VerificationError, match="changed while reading"):
        launch["configure"]()


@pytest.mark.parametrize(
    "destination", ["repo", "runtime", "prefix", "release", "credentials", "tmp"]
)
def test_journal_cannot_overlap_authority_or_temporary_roots(launch, destination):
    launch["write"]({"AGENTIC_WATCHER_JOURNAL_ROOT": str(launch[destination])})
    with pytest.raises(toolchain.VerificationError, match="disjoint"):
        launch["configure"]()


@pytest.mark.parametrize("kind", ["journal", "tmp"])
def test_mutable_directories_must_be_private_and_not_symlinked(launch, kind):
    launch[kind].chmod(0o755)
    with pytest.raises(toolchain.VerificationError, match="0700"):
        launch["configure"]()
    launch[kind].chmod(0o700)
    other = launch[kind].with_name(kind + "-target")
    launch[kind].rename(other)
    launch[kind].symlink_to(other)
    with pytest.raises(toolchain.VerificationError, match="symlinked"):
        launch["configure"]()


def test_real_exec_preserves_pid_and_signal_delivery_without_bounded_runner(launch):
    """Fixture package isolates dispatch; release verification is separately tested.

    The real main, credential binding, private config parser and execve execute.
    Only the signed release/runtime verification and receiver implementation
    are replaced with explicit fixtures. No authenticated network call occurs.
    """
    root = launch["repo"].parent
    site = root / "site"
    package = site / "agentic_task"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("")
    (package / "verified_context.py").write_text(
        "from contextlib import contextmanager\n"
        "def require_verified_repo(repo): pass\n"
        "@contextmanager\n"
        "def verified_dispatch(module, arguments):\n"
        "    assert module == 'agentic_task.pilot_watcher'\n"
        "    assert arguments == []\n"
        "    yield\n"
    )
    (package / "installer.py").write_text("def _resource_bytes(name): return b'fixture'\n")
    (package / "pilot_watcher.py").write_text("""import json,os,pathlib,signal,sys,time
root=pathlib.Path(os.environ['AGENTIC_WATCHER_JOURNAL_ROOT'])
(root/'started.json').write_text(json.dumps({'pid':os.getpid(),'project':os.environ['AGENTIC_WATCHER_PROJECT_ID'],'cwd':os.getcwd(),'argv':sys.argv[1:]}))
def stop(*_):
    (root/'stopped').write_text('SIGTERM')
    raise SystemExit(0)
signal.signal(signal.SIGTERM,stop)
while True: time.sleep(.02)
""")
    base_python = Path(sys.executable).resolve()
    environment = {
        **launch["environment"],
        "AGENTIC_VERIFIED_SITE_ROOT": str(site),
        "AGENTIC_VERIFIED_REPO": str(launch["repo"]),
        "AGENTIC_VERIFIED_PYTHON": str(base_python),
        "AGENTIC_VERIFIED_PYTHON_IDENTITY": toolchain._regular_identity(base_python),
    }
    args = [
        "--repo",
        str(launch["repo"]),
        "--operator-prefix",
        str(launch["prefix"]),
        "--runtime-root",
        str(launch["runtime"]),
        "--git",
        "/usr/bin/git",
        "--author-name",
        "codex-agent",
        "--author-email",
        "noreply@openai.com",
        "--trust-root",
        str(launch["release"]),
        "--release-lock",
        str(launch["release"] / "lock.json"),
        "--wheel",
        str(launch["release"] / "fixture.whl"),
        "--install-profile",
        "worker",
        "--governance-url",
        environment["AGENTIC_GOVERNANCE_URL"],
        "--governance-credential-root",
        str(launch["credentials"]),
        "--governance-origin-file",
        str(launch["origin"]),
        "--governance-token-file",
        environment["AGENTIC_GOVERNANCE_TOKEN_FILE"],
        "agentic-pilot-watcher",
        "--",
        "--environment-file",
        str(launch["file"]),
    ]
    config = root / "dispatch-fixture.json"
    config.write_text(json.dumps({"environment": environment, "args": args}))
    script = """import json,sys
from agentic_task import verified_toolchain as t
c=json.load(open(sys.argv[1]))
t.verify=lambda *a,**kw: ({'fixture':'unsigned-test-only'},c['environment'])
def bounded(*a,**kw): raise AssertionError('watcher entered the short-command runner')
t._run_bounded=bounded
raise SystemExit(t.main(c['args']))
"""
    process = subprocess.Popen(
        [sys.executable, "-c", script, str(config)], stdout=subprocess.PIPE, stderr=subprocess.PIPE
    )
    started = launch["journal"] / "started.json"
    try:
        deadline = time.monotonic() + 10
        while not started.exists() and process.poll() is None and time.monotonic() < deadline:
            time.sleep(0.01)
        if not started.exists():
            process.kill() if process.poll() is None else None
            stdout, stderr = process.communicate(timeout=5)
            pytest.fail(f"fixture watcher failed to start: {stdout!r} {stderr!r}")
        observed = json.loads(started.read_text())
        assert observed == {
            "pid": process.pid,
            "project": "project-fixture",
            "cwd": str(launch["repo"]),
            "argv": [],
        }
        time.sleep(0.1)
        assert process.poll() is None
        process.send_signal(signal.SIGTERM)
        process.communicate(timeout=5)
        assert process.returncode == 0
        assert (launch["journal"] / "stopped").read_text() == "SIGTERM"
    finally:
        if process.poll() is None:
            process.kill()
            process.communicate(timeout=5)


def test_systemd_uses_the_same_private_configuration_contract(launch):
    root = Path(__file__).parents[1]
    launch["file"].write_bytes((root / "deploy/watcher.env.example").read_bytes())
    values = toolchain._read_daemon_environment(
        launch["file"],
        launch["credentials"],
        label="pilot watcher",
        keys=toolchain._WATCHER_ENVIRONMENT_KEYS,
        optional_keys=toolchain._OPTIONAL_WATCHER_ENVIRONMENT_KEYS,
    )
    assert set(values) == toolchain._WATCHER_ENVIRONMENT_KEYS
    unit = (root / "deploy/systemd/multi-agentic-runtime-watcher@.service").read_text()
    assert (
        "agentic-pilot-watcher -- --environment-file /etc/multi-agentic/watchers/%i/watcher.env"
        in unit
    )
    assert "EnvironmentFile=/etc/multi-agentic/watchers/%i/watcher.env" in unit
