"""The opt-in runtime audit must expose drift without executing inspected code."""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from click import unstyle
from typer.testing import CliRunner

from agentic_task import runtime_doctor as rd
from agentic_task.cli import app
from scripts import sync_multimodel_continuity as sync

CLI_MODULES = (
    "cli.py", "coordinator_comment.py", "pull_integration.py", "comms_protocol.py",
    "github_app.py", "github_integration.py", "http_worker.py",
)


@pytest.fixture
def installation(tmp_path, monkeypatch):
    home = tmp_path / "personal home"
    reference = tmp_path / "source"
    reference.mkdir()
    for name in {*rd._PAYLOADS, *CLI_MODULES}:
        (reference / name).write_text(f"# reference {name}\n")
    (home / ".agents/lib").mkdir(parents=True)
    for source, target in rd._PAYLOADS.items():
        shutil.copyfile(reference / source, home / ".agents/lib" / target)
    launcher = home / ".agents/bin/agentic-continuity"
    launcher.parent.mkdir()
    python = shlex.quote(sys.executable)
    payload = shlex.quote(str(home / ".agents/lib/agentic-continuity.py"))
    launcher.write_text(f'#!/bin/sh\nexec {python} -I {payload} "$@"\n')
    launcher.chmod(0o700)
    for runtime in ("claude", "codex"):
        config = home / (".codex/hooks.json" if runtime == "codex" else ".claude/settings.json")
        config.parent.mkdir()
        gate = shlex.quote(str(home / ".agents/lib/agentic-comms-protocol.py"))
        config.write_text(
            json.dumps(
                {
                    "hooks": {
                        "PreToolUse": [
                            {
                                "matcher": "Bash",
                                "hooks": [
                                    {
                                        "type": "command",
                                        "command": f"{python} -I {gate} --hook-runtime {runtime}",
                                    }
                                ],
                            }
                        ]
                    }
                }
            )
        )
        # Use the actual installer output, so the diagnostic is checked against
        # its first producer rather than a second copy of its own assumptions.
        value = json.loads(config.read_text())
        sync._normalize_hooks(value, home, runtime)
        config.write_text(json.dumps(value))
    venv = tmp_path / "cli-venv"
    interpreter = venv / "bin/python"
    interpreter.parent.mkdir(parents=True)
    # Even this executable must not be invoked by the audit.
    marker = tmp_path / "executed"
    interpreter.write_text(f"#!/bin/sh\ntouch '{marker}'\n")
    interpreter.chmod(0o700)
    (venv / "pyvenv.cfg").write_text("include-system-site-packages = false\n")
    package = venv / "lib/python3.12/site-packages/agentic_task"
    package.mkdir(parents=True)
    for name in CLI_MODULES:
        shutil.copyfile(reference / name, package / name)
    entry = venv / "bin/agentic-task"
    entry.write_text(
        f"#!{interpreter}\nimport sys\nfrom agentic_task.cli import main\n"
        "if __name__ == '__main__':\n    sys.exit(main())\n"
    )
    entry.chmod(0o700)
    monkeypatch.setattr(rd.shutil, "which", lambda name: str(entry))
    return home, reference, package, entry, marker


def codes(installation):
    home, reference, *_ = installation
    return {f.code for f in rd.inspect_runtime(home, reference)}


def test_matching_files_leave_release_and_native_evidence_unverified(installation):
    assert codes(installation) == {
        "runtime-release-unverified",
        "runtime-native-unverified",
        "runtime-scope-limited",
    }
    assert not installation[-1].exists()


def test_drift_is_against_loaded_source_not_a_receipt(installation):
    home, reference, *_ = installation
    payload = home / ".agents/lib/agentic-comms-protocol.py"
    payload.write_text("# outdated gate\n")
    findings = rd.inspect_runtime(home, reference)
    finding = next(f for f in findings if f.code == "runtime-file-drift")
    assert finding.severity == "error"
    assert rd._digest(payload) in finding.message
    assert rd._digest(reference / "comms_protocol.py") in finding.message


@pytest.mark.parametrize("change", ["missing", "changed"])
def test_commit_trailer_payload_is_compared(installation, change):
    home, reference, *_ = installation
    payload = home / ".agents/lib/agentic-commit-trailers.py"
    if change == "missing":
        payload.unlink()
    else:
        payload.write_text("# per-runtime copy that drifted\n")
    code = "runtime-file-unreadable" if change == "missing" else "runtime-file-drift"
    assert any(f.code == code and str(payload) in f.message
               for f in rd.inspect_runtime(home, reference))


def test_missing_publisher_is_not_hidden_by_matching_version(installation):
    installation[2].joinpath("coordinator_comment.py").unlink()
    assert "runtime-file-unreadable" in codes(installation)


def test_old_cli_is_detected_separately_from_matching_hook_payload(installation):
    installation[2].joinpath("cli.py").write_text("# old release without author\n")
    assert "runtime-file-drift" in codes(installation)


@pytest.mark.parametrize("name", [
    "pull_integration.py", "comms_protocol.py", "github_app.py",
    "github_integration.py", "http_worker.py",
])
@pytest.mark.parametrize("change", ["missing", "changed"])
def test_integration_dependencies_are_compared_without_loading_them(installation, name, change):
    home, reference, package, _, marker = installation
    if change == "missing":
        (package / name).unlink()
    else:
        (package / name).write_text(f"import pathlib; pathlib.Path({str(marker)!r}).touch()\n")
    findings = rd.inspect_runtime(home, reference)
    code = "runtime-file-unreadable" if change == "missing" else "runtime-file-drift"
    assert any(f.code == code and str(package / name) in f.message for f in findings)
    assert not marker.exists()



def test_compared_modules_exist_in_the_executing_package():
    package = Path(rd.__file__).parent
    assert [name for name in rd._CLI_FILES if not (package / name).is_file()] == []


@pytest.mark.parametrize("side", ["reference", "installed"])
def test_unreadable_comparison_names_both_paths(installation, side):
    home, reference, package, _, marker = installation
    name = "http_worker.py"
    (reference if side == "reference" else package).joinpath(name).unlink()
    findings = rd.inspect_runtime(home, reference)
    finding = next(f for f in findings
                   if f.code == "runtime-file-unreadable" and name in f.message)
    assert str(reference / name) in finding.message
    assert str(package / name) in finding.message
    assert not marker.exists()


@pytest.mark.parametrize("runtime", ["claude", "codex"])
def test_unparseable_unrelated_command_names_its_event(installation, runtime):
    home, reference, _, _, marker = installation
    path = home / (".codex/hooks.json" if runtime == "codex" else ".claude/settings.json")
    config = json.loads(path.read_text())
    config["hooks"]["PostToolUse"] = [{"hooks": [
        {"type": "command", "command": 'echo "private-argument'},
    ]}]
    path.write_text(json.dumps(config))
    finding = next(f for f in rd.inspect_runtime(home, reference)
                   if f.code == "runtime-inbox-config-unverified" and runtime in f.message)
    assert "PostToolUse" in finding.message
    assert "unparseable" in finding.message.lower()
    assert "private-argument" not in finding.message
    assert not marker.exists()


def _inbox_route(home, runtime, event, operation):
    path = home / (".codex/hooks.json" if runtime == "codex" else ".claude/settings.json")
    config = json.loads(path.read_text())
    for group in config["hooks"][event]:
        for hook in group["hooks"]:
            if shlex.split(hook["command"])[-1] == operation:
                return path, config, group, hook
    raise AssertionError("fixture lacks managed inbox route")


@pytest.mark.parametrize("runtime", ["claude", "codex"])
@pytest.mark.parametrize("event,operation", [
    ("SessionStart", "inbox"), ("PreToolUse", "inbox"),
    ("Stop", "inbox-ack"), ("SessionEnd", "inbox-ack"),
])
@pytest.mark.parametrize("change", [
    "missing", "duplicate", "wrong-event", "wrong-matcher", "wrong-runtime",
    "disabled", "group-disabled", "async", "rewake", "extra-command", "type",
])
def test_inbox_delivery_and_ack_routes_are_checked(installation, runtime, event, operation, change):
    home, reference, _, _, marker = installation
    path, config, group, hook = _inbox_route(home, runtime, event, operation)
    if change == "missing":
        group["hooks"].remove(hook)
    elif change == "duplicate":
        group["hooks"].append(dict(hook))
    elif change == "wrong-event":
        group["hooks"].remove(hook)
        config["hooks"].setdefault("UnexpectedEvent", []).append({"hooks": [hook]})
    elif change == "wrong-matcher":
        group["matcher"] = "Edit|Write"
    elif change == "wrong-runtime":
        hook["command"] = hook["command"].replace(f"--runtime {runtime}", "--runtime other")
    elif change == "group-disabled":
        group["disabled"] = True
    elif change in ("disabled", "async"):
        hook[change] = True
    elif change == "rewake":
        hook["asyncRewake"] = True
    elif change == "extra-command":
        hook["command"] += " ; touch " + shlex.quote(str(marker))
    else:
        hook["type"] = "prompt"
    path.write_text(json.dumps(config))
    findings = rd.inspect_runtime(home, reference)
    assert any(f.code == "runtime-inbox-config-unverified" and runtime in f.message for f in findings)
    assert not marker.exists()


@pytest.mark.parametrize("change", [
    "missing", "duplicate", "session-start", "synchronous", "async",
    "no-timeout", "short-timeout", "string-timeout", "shared-group", "disabled-all",
])
def test_claude_wake_requires_the_installed_stop_contract(installation, change):
    home, reference, _, _, marker = installation
    path, config, group, hook = _inbox_route(home, "claude", "Stop", "inbox-wake")
    if change == "missing":
        group["hooks"].remove(hook)
    elif change == "duplicate":
        config["hooks"]["Stop"].append({"hooks": [dict(hook)]})
    elif change == "session-start":
        config["hooks"]["Stop"].remove(group)
        config["hooks"]["SessionStart"].append(group)
    elif change == "synchronous":
        hook.pop("asyncRewake")
    elif change == "async":
        hook["async"] = True
    elif change == "no-timeout":
        hook.pop("timeout")
    elif change == "short-timeout":
        hook["timeout"] = 60
    elif change == "string-timeout":
        hook["timeout"] = "86400"
    elif change == "shared-group":
        group["hooks"].append({"type": "command", "command": "true"})
    else:
        config["disableAllHooks"] = True
    path.write_text(json.dumps(config))
    assert any(f.code == "runtime-inbox-config-unverified" for f in rd.inspect_runtime(home, reference))
    assert not marker.exists()


def test_claude_wake_is_not_a_codex_registration(installation):
    home, reference, *_ = installation
    path, config, _, _ = _inbox_route(home, "codex", "Stop", "inbox-ack")
    _, _, _, wake = _inbox_route(home, "claude", "Stop", "inbox-wake")
    config["hooks"]["Stop"].append({"hooks": [wake]})
    path.write_text(json.dumps(config))
    assert any(f.code == "runtime-inbox-config-unverified" and "codex" in f.message
               for f in rd.inspect_runtime(home, reference))


@pytest.mark.parametrize("hook_type", ["prompt", "agent"])
def test_unrelated_claude_hooks_do_not_invalidate_managed_inbox_routes(installation, hook_type):
    home, reference, _, _, marker = installation
    path = home / ".claude/settings.json"
    config = json.loads(path.read_text())
    config["hooks"]["Stop"].append({"hooks": [
        {"type": hook_type, "prompt": "Review pending work."},
    ]})
    sync._normalize_hooks(config, home, "claude")
    path.write_text(json.dumps(config))
    assert {f.code for f in rd.inspect_runtime(home, reference)} == {
        "runtime-release-unverified", "runtime-native-unverified", "runtime-scope-limited",
    }
    assert not marker.exists()


@pytest.mark.parametrize(
    "mutation",
    [
        "duplicate",
        "async",
        "disabled",
        "wrong-runtime",
        "malformed",
        "matcher",
        "type",
        "rewake",
        "hook-disabled",
        "missing-interpreter",
        "malformed-entry",
        "malformed-hook",
    ],
)
@pytest.mark.parametrize("runtime", ["claude", "codex"])
def test_gate_route_changes_are_visible(installation, mutation, runtime):
    home = installation[0]
    path = home / (".codex/hooks.json" if runtime == "codex" else ".claude/settings.json")
    value = json.loads(path.read_text())
    entry, hook = next(
        (group, command)
        for group in value["hooks"]["PreToolUse"]
        for command in group["hooks"]
        if "agentic-comms-protocol.py" in command["command"]
    )
    if mutation == "malformed-hook":
        entry["hooks"] = ["not a hook object"]
    elif mutation == "duplicate":
        entry["hooks"].append(dict(hook))
    elif mutation == "async":
        hook["async"] = True
    elif mutation == "disabled":
        value["disableAllHooks"] = True
    elif mutation == "wrong-runtime":
        hook["command"] += "-other"
    elif mutation == "matcher":
        entry["matcher"] = "Edit|Write"
    elif mutation == "type":
        hook["type"] = "prompt"
    elif mutation == "rewake":
        hook["asyncRewake"] = True
    elif mutation == "hook-disabled":
        hook["disabled"] = True
    elif mutation == "missing-interpreter":
        words = shlex.split(hook["command"])
        words[0] = "/nonexistent/python"
        hook["command"] = shlex.join(words)
    elif mutation == "malformed-entry":
        value["hooks"]["PreToolUse"].append("invalid")
    else:
        value["hooks"] = []
    path.write_text(json.dumps(value))
    assert "runtime-gate-config-unverified" in codes(installation)


def test_unfamiliar_shell_launcher_is_not_executed(installation):
    home, _, _, _, marker = installation
    (home / ".agents/bin/agentic-continuity").write_text(f"#!/bin/sh\ntouch '{marker}'\n")
    assert "runtime-launcher-unverified" in codes(installation)
    assert not marker.exists()


def test_missing_bound_interpreter_is_detected(installation):
    home = installation[0]
    (home / ".agents/bin/agentic-continuity").write_text(
        '#!/bin/sh\nexec /nonexistent/python -I /nonexistent/payload "$@"\n'
    )
    assert "runtime-launcher-unverified" in codes(installation)


def test_editable_package_remains_unverified_without_loading_pth(installation):
    _, _, package, entry, marker = installation
    shutil.rmtree(package)
    (package.parent / "editable.pth").write_text(
        f"import pathlib; pathlib.Path('{marker}').touch()"
    )
    assert "runtime-cli-unverified" in codes(installation)
    finding = next(
        f
        for f in rd.inspect_runtime(installation[0], installation[1])
        if f.code == "runtime-cli-unverified"
    )
    assert finding.severity == "error"
    assert entry.exists() and not marker.exists()


@pytest.mark.parametrize("kind", ["fifo", "symlink"])
def test_non_regular_payload_is_unreadable(installation, kind):
    home = installation[0]
    payload = home / ".agents/lib/agentic-continuity.py"
    payload.unlink()
    if kind == "fifo":
        os.mkfifo(payload)
    else:
        payload.symlink_to(installation[1] / "continuity.py")
    # A missing O_NONBLOCK must fail this test, not hang the entire suite.
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import json, sys; from pathlib import Path; "
            "from agentic_task.runtime_doctor import inspect_runtime; "
            "print(json.dumps([(f.code, f.message) for f in inspect_runtime("
            "Path(sys.argv[1]), Path(sys.argv[2]), runtime_cli=Path(sys.argv[3]))]))",
            str(home),
            str(installation[1]),
            str(installation[3]),
        ],
        capture_output=True,
        text=True,
        timeout=5,
        check=True,
    )
    unreadable = [
        message for code, message in json.loads(result.stdout) if code == "runtime-file-unreadable"
    ]
    assert len(unreadable) == 1 and str(payload) in unreadable[0]


def test_runtime_json_keeps_findings_array_and_incomplete_exit(installation, monkeypatch, tmp_path):
    import agentic_task.cli as cli

    home = installation[0]
    monkeypatch.setattr(cli, "run_doctor", lambda repo: [])
    original = rd.inspect_runtime
    monkeypatch.setattr(rd, "inspect_runtime", lambda home: original(home, installation[1]))
    result = CliRunner().invoke(
        app, ["doctor", str(tmp_path), "--json", "--runtime-home", str(home)]
    )
    assert result.exit_code == 3, result.output
    output = json.loads(result.output)
    assert {f["code"] for f in output} == {
        "runtime-release-unverified",
        "runtime-native-unverified",
        "runtime-scope-limited",
    }
    assert all(set(f) == {"severity", "code", "message"} for f in output)
    # The legacy repository-only command does not inspect personal state.
    result = CliRunner().invoke(app, ["doctor", str(tmp_path), "--json"])
    assert result.exit_code == 0 and json.loads(result.output) == []


def test_runtime_drift_exit_is_error_not_incomplete(installation, monkeypatch, tmp_path):
    import agentic_task.cli as cli

    monkeypatch.setattr(cli, "run_doctor", lambda repo: [])
    installation[0].joinpath(".agents/lib/agentic-comms-protocol.py").unlink()
    original = rd.inspect_runtime
    monkeypatch.setattr(rd, "inspect_runtime", lambda home: original(home, installation[1]))
    result = CliRunner().invoke(
        app, ["doctor", str(tmp_path), "--json", "--runtime-home", str(installation[0])]
    )
    assert result.exit_code == 1, result.output
    assert "runtime-file-unreadable" in {f["code"] for f in json.loads(result.output)}


@pytest.mark.parametrize("forwarding", ["'$@'", "$@"])
def test_invalid_shell_argument_forwarding_is_unverified(installation, forwarding):
    path = installation[0] / ".agents/bin/agentic-continuity"
    path.write_text(path.read_text().replace('"$@"', forwarding))
    assert "runtime-launcher-unverified" in codes(installation)


@pytest.mark.parametrize(
    "injected",
    [
        'raise SystemExit("disabled launcher")\n',
        "main = lambda: None\n",
    ],
)
def test_python_import_line_does_not_prove_entry_point(installation, injected):
    path = installation[3]
    script = path.read_text()
    path.write_text(script.replace("if __name__", injected + "if __name__"))
    assert "runtime-cli-unverified" in codes(installation)
    assert not installation[-1].exists()


def test_deep_json_produces_cli_findings_not_traceback(installation, monkeypatch, tmp_path):
    import agentic_task.cli as cli

    home = installation[0]
    (home / ".codex/hooks.json").write_text('{"hooks":' + "[" * 20000 + "]" * 20000 + "}")
    monkeypatch.setattr(cli, "run_doctor", lambda repo: [])
    original = rd.inspect_runtime
    monkeypatch.setattr(rd, "inspect_runtime", lambda home: original(home, installation[1]))
    result = CliRunner().invoke(
        app, ["doctor", str(tmp_path), "--json", "--runtime-home", str(home)]
    )
    assert result.exit_code == 1
    assert "runtime-gate-config-unverified" in {f["code"] for f in json.loads(result.output)}


def test_shebang_with_whitespace_is_not_a_valid_python_route(installation):
    path = installation[3]
    old = path.read_text().splitlines()[0][2:]
    spaced = path.parent / "python with space"
    shutil.copyfile(old, spaced)
    spaced.chmod(0o700)
    path.write_text(path.read_text().replace(old, str(spaced)))
    assert "runtime-cli-unverified" in codes(installation)


@pytest.mark.parametrize(
    "mutation",
    ["relative-python", "nonexec-python", "nonexec-launcher", "extra-command", "wrong-shebang"],
)
def test_launcher_each_required_route_property_is_checked(installation, mutation, monkeypatch):
    home, _, _, _, marker = installation
    path = home / ".agents/bin/agentic-continuity"
    interpreter = path.parent / "private-python"
    interpreter.write_text(f"#!/bin/sh\ntouch '{marker}'\n")
    interpreter.chmod(0o700)
    # A local executable named python makes a relative route appear usable
    # to is_file/X_OK, so only the absolute-path check rejects it.
    if mutation == "relative-python":
        interpreter = path.parent / "python"
        interpreter.write_text("#!/bin/sh\nexit 0\n")
        interpreter.chmod(0o700)
        monkeypatch.chdir(path.parent)
        payload = shlex.quote(str(home / ".agents/lib/agentic-continuity.py"))
        path.write_text(f'#!/bin/sh\nexec python -I {payload} "$@"\n')
        assert not rd._python_exists("python")
        assert "runtime-launcher-unverified" in codes(installation)
        return
    payload = shlex.quote(str(home / ".agents/lib/agentic-continuity.py"))
    path.write_text(f'#!/bin/sh\nexec {shlex.quote(str(interpreter))} -I {payload} "$@"\n')
    if mutation == "nonexec-python":
        interpreter.chmod(0o600)
    elif mutation == "nonexec-launcher":
        path.chmod(0o600)
    elif mutation == "extra-command":
        path.write_text(path.read_text() + f"touch '{marker}'\n")
    else:
        path.write_text(path.read_text().replace("#!/bin/sh", "#!/bin/bash"))
    assert "runtime-launcher-unverified" in codes(installation)
    assert not marker.exists()


def test_same_package_reference_is_not_an_independent_cli_comparison(installation):
    _, _, package, entry, _ = installation
    findings = rd._cli_package(entry, package)
    assert [(f.severity, f.code) for f in findings] == [("error", "runtime-reference-is-installed")]


def test_explicit_cli_overrides_uv_modified_path(installation, monkeypatch):
    home, reference, package, entry, _ = installation
    package.joinpath("cli.py").write_text("# old installed CLI")
    monkeypatch.setattr(rd.shutil, "which", lambda name: "/not/the/intended/cli")
    findings = rd.inspect_runtime(home, reference, runtime_cli=entry)
    assert "runtime-file-drift" in {f.code for f in findings}
    assert "runtime-cli-unverified" not in {f.code for f in findings}


@pytest.mark.parametrize(
    "mutation",
    [
        "no-venv",
        "multiple-packages",
        "missing-python",
        "interpreter-directory",
        "nonexec-entry",
        "broken-entry-link",
    ],
)
def test_cli_route_failures_are_errors(installation, mutation):
    home, reference, package, entry, _ = installation
    if mutation == "no-venv":
        (entry.parent.parent / "pyvenv.cfg").unlink()
    elif mutation == "multiple-packages":
        other = package.parents[2] / "python3.13/site-packages/agentic_task"
        other.mkdir(parents=True)
    elif mutation == "missing-python":
        entry.parent.joinpath("python").unlink()
    elif mutation == "interpreter-directory":
        interpreter = entry.parent / "python"
        interpreter.unlink()
        interpreter.mkdir()
    elif mutation == "nonexec-entry":
        entry.chmod(0o600)
    else:
        entry.unlink()
        entry.symlink_to(entry.parent / "missing")
    findings = rd.inspect_runtime(home, reference)
    assert ("error", "runtime-cli-unverified") in {(f.severity, f.code) for f in findings}


@pytest.mark.parametrize("color", [False, True])
def test_runtime_cli_requires_runtime_home(installation, tmp_path, color):
    result = CliRunner().invoke(
        app, ["doctor", str(tmp_path), "--runtime-cli", str(installation[3])], color=color
    )
    assert result.exit_code == 2
    assert "requires --runtime-home" in unstyle(result.output)


@pytest.mark.parametrize("color", [False, True])
def test_bad_home_is_usage_error_not_incomplete_audit(tmp_path, color):
    result = CliRunner().invoke(
        app,
        ["doctor", str(tmp_path), "--runtime-home", str(tmp_path / "missing"), "--json"],
        color=color,
    )
    assert result.exit_code == 2
    assert "does not exist" in unstyle(result.output)


def test_growing_file_is_bounded_after_metadata_check(tmp_path, monkeypatch):
    path = tmp_path / "growing"
    path.write_bytes(b"a" * 32)
    monkeypatch.setattr(rd, "_MAX_BYTES", 64)
    original = rd.os.fstat

    def before_growth(fd):
        metadata = original(fd)
        with path.open("ab") as stream:
            stream.write(b"b" * 64)
        return metadata

    monkeypatch.setattr(rd.os, "fstat", before_growth)
    with pytest.raises(ValueError, match="file exceeds read limit"):
        rd._read(path)


def test_known_oversized_file_refused_without_reading(tmp_path, monkeypatch):
    path = tmp_path / "oversized"
    path.write_bytes(b"a" * 65)
    monkeypatch.setattr(rd, "_MAX_BYTES", 64)

    def unexpected_read(*args, **kwargs):
        pytest.fail("Known oversized file should be rejected before allocating a stream")

    monkeypatch.setattr(rd.os, "fdopen", unexpected_read)
    with pytest.raises(ValueError, match="not a bounded regular file"):
        rd._read(path)


def test_cli_argument_reaches_inspection(installation, monkeypatch, tmp_path):
    import agentic_task.cli as cli

    monkeypatch.setattr(cli, "run_doctor", lambda repo: [])
    received = []

    def inspect(home, *, runtime_cli):
        received.append((home, runtime_cli))
        return []

    monkeypatch.setattr(rd, "inspect_runtime", inspect)
    home, _, _, entry, _ = installation
    result = CliRunner().invoke(
        app,
        [
            "doctor",
            str(tmp_path),
            "--runtime-home",
            str(home),
            "--runtime-cli",
            str(entry),
            "--json",
        ],
    )
    assert result.exit_code == 3 and json.loads(result.output) == []
    assert received == [(home.resolve(), entry)]


def test_same_package_reference_skips_all_byte_comparisons(installation, monkeypatch):
    home, _, package, entry, marker = installation

    def invalid_comparison(*args):
        pytest.fail("A self-reference cannot establish any payload's currentness")

    monkeypatch.setattr(rd, "_compare", invalid_comparison)
    findings = rd.inspect_runtime(home, package, runtime_cli=entry)
    assert {f.code for f in findings} == {
        "runtime-reference-is-installed",
        "runtime-release-unverified",
        "runtime-native-unverified",
        "runtime-scope-limited",
    }
    assert not marker.exists()


@pytest.mark.parametrize("modified", [False, True])
def test_pip_console_script_is_inspected_without_execution(installation, modified):
    home, reference, package, entry, marker = installation
    # Stock pip 26.1 launcher observed by the independent reviewer.
    entry.write_text(
        f"#!{entry.parent / 'python'}\nimport sys\nfrom agentic_task.cli import main\n"
        "if __name__ == '__main__':\n"
        "    sys.argv[0] = sys.argv[0].removesuffix('.exe')\n"
        "    sys.exit(main())\n" + (f"open({str(marker)!r}, 'w').close()\n" if modified else "")
    )
    findings = rd.inspect_runtime(home, reference, runtime_cli=entry)
    assert ("runtime-cli-unverified" in {f.code for f in findings}) == modified
    if not modified:
        assert "runtime-reference-is-installed" in {
            f.code for f in rd.inspect_runtime(home, package, runtime_cli=entry)
        }
    assert not marker.exists()


@pytest.mark.parametrize(
    "body",
    [
        "import sys\nfrom agentic_task.cli import main\nif __name__ == '__main__':\n"
        "    if sys.argv[0].endswith('.exe'):\n        sys.argv[0] = sys.argv[0][:-4]\n"
        "    sys.exit(main())\n",
        "raise RuntimeError('unfamiliar installer syntax')\n",
        "this is deliberately invalid Python!\n",
        b"# coding: latin-1\n# non-UTF-8: \xe5\n",
    ],
)
def test_self_reference_refused_before_launcher_syntax(installation, monkeypatch, body):
    home, _, package, entry, marker = installation
    entry.write_bytes(
        f"#!{entry.parent / 'python'}\n".encode()
        + (body if isinstance(body, bytes) else body.encode())
    )

    def unexpected(*args):
        pytest.fail("Self-reference rejection must precede body recognition and all comparisons")

    monkeypatch.setattr(rd, "_console_script_ok", unexpected)
    monkeypatch.setattr(rd, "_compare", unexpected)
    findings = rd.inspect_runtime(home, package, runtime_cli=entry)
    assert "runtime-reference-is-installed" in {f.code for f in findings}
    assert not marker.exists()


@pytest.mark.parametrize("shape", ["pip25", "uv"])
def test_generated_launcher_and_valid_symlink_are_inspected(installation, shape):
    home, reference, _, entry, marker = installation
    exe = "    if sys.argv[0].endswith('.exe'):\n        sys.argv[0] = sys.argv[0][:-4]\n"
    if shape == "uv":
        exe = (
            "    if sys.argv[0].endswith('-script.pyw'):\n"
            "        sys.argv[0] = sys.argv[0][:-11]\n" + exe.replace("    if ", "    elif ", 1)
        )
    entry.write_text(
        f"#!{entry.parent / 'python'}\nimport sys\nfrom agentic_task.cli import main\n"
        "if __name__ == '__main__':\n" + exe + "    sys.exit(main())\n"
    )
    real_entry = entry.with_name("real-entry")
    entry.rename(real_entry)
    entry.symlink_to(real_entry)
    findings = rd.inspect_runtime(home, reference, runtime_cli=entry)
    assert not any(f.severity == "error" for f in findings)
    assert not marker.exists()


@pytest.mark.parametrize("route", ["missing", "wrapper"])
@pytest.mark.parametrize("drift", [False, True])
def test_unidentified_cli_keeps_error_and_available_payload_checks(
    installation,
    monkeypatch,
    tmp_path,
    route,
    drift,
):
    import agentic_task.cli as cli

    home, reference, _, entry, marker = installation
    if route == "missing":
        monkeypatch.setattr(rd.shutil, "which", lambda name: None)
    else:
        entry.write_text(f"#!/bin/sh\ntouch '{marker}'\n")
    if drift:
        (home / ".agents/lib/agentic-comms-protocol.py").write_text("# old payload\n")
    original = rd.inspect_runtime
    monkeypatch.setattr(cli, "run_doctor", lambda repo: [])
    monkeypatch.setattr(rd, "inspect_runtime", lambda home: original(home, reference))
    result = CliRunner().invoke(
        app, ["doctor", str(tmp_path), "--json", "--runtime-home", str(home)]
    )
    assert result.exit_code == 1, result.output
    findings = {item["code"] for item in json.loads(result.output)}
    assert ("runtime-cli-missing" if route == "missing" else "runtime-cli-unverified") in findings
    assert ("runtime-file-drift" in findings) is drift
    assert "runtime-release-unverified" in findings
    assert not marker.exists()


@pytest.mark.parametrize("runtime", ["claude", "codex"])
@pytest.mark.parametrize("junk", ["junk", None, [1, 2], {"command": 123}, {"type": "command"}])
@pytest.mark.parametrize("position", [0, 1])
def test_malformed_hook_beside_valid_gate_is_not_hidden(installation, runtime, junk, position):
    home = installation[0]
    path = home / (".codex/hooks.json" if runtime == "codex" else ".claude/settings.json")
    value = json.loads(path.read_text())
    value["hooks"]["PreToolUse"][0]["hooks"].insert(position, junk)
    path.write_text(json.dumps(value))
    assert "runtime-gate-config-unverified" in codes(installation)
    assert not installation[-1].exists()


@pytest.mark.parametrize("runtime", ["claude", "codex"])
def test_valid_unrelated_hook_does_not_mask_or_duplicate_managed_gate(installation, runtime):
    home = installation[0]
    path = home / (".codex/hooks.json" if runtime == "codex" else ".claude/settings.json")
    value = json.loads(path.read_text())
    value["hooks"]["PreToolUse"][0]["hooks"].append(
        {"type": "command", "command": "echo unrelated"}
    )
    path.write_text(json.dumps(value))
    assert "runtime-gate-config-unverified" not in codes(installation)
    assert not installation[-1].exists()


@pytest.mark.parametrize("runtime", ["claude", "codex"])
@pytest.mark.parametrize("junk", [
    {"type": "prompt"}, {"type": "agent", "prompt": 42},
    {"type": "prompt", "prompt": " "}, {"type": "mcp_tool", "server": "scanner"},
    {"type": "mcp_tool", "server": "", "tool": "scan"},
    {"type": "http"}, {"type": "http", "url": 42},
])
def test_malformed_noncommand_hook_is_not_hidden(installation, runtime, junk):
    home = installation[0]
    path = home / (".codex/hooks.json" if runtime == "codex" else ".claude/settings.json")
    value = json.loads(path.read_text())
    value["hooks"]["PreToolUse"][0]["hooks"].append(junk)
    path.write_text(json.dumps(value))
    assert "runtime-gate-config-unverified" in codes(installation)
    assert not installation[-1].exists()
