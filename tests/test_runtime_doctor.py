"""The opt-in runtime audit must expose drift without executing inspected code."""

from __future__ import annotations

import json
import os
import shlex
import shutil
import sys

import pytest
from typer.testing import CliRunner

from agentic_task import runtime_doctor as rd
from agentic_task.cli import app


@pytest.fixture
def installation(tmp_path, monkeypatch):
    home = tmp_path / "personal home"
    reference = tmp_path / "source"
    reference.mkdir()
    for name in ("continuity.py", "comms_protocol.py", "cli.py", "coordinator_comment.py"):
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
    for name in ("cli.py", "coordinator_comment.py"):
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
    assert codes(installation) == {"runtime-release-unverified", "runtime-native-unverified"}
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


def test_missing_publisher_is_not_hidden_by_matching_version(installation):
    installation[2].joinpath("coordinator_comment.py").unlink()
    assert "runtime-file-unreadable" in codes(installation)


def test_old_cli_is_detected_separately_from_matching_hook_payload(installation):
    installation[2].joinpath("cli.py").write_text("# old release without author\n")
    assert "runtime-file-drift" in codes(installation)


@pytest.mark.parametrize(
    "mutation", ["duplicate", "async", "disabled", "wrong-runtime", "malformed"]
)
@pytest.mark.parametrize("runtime", ["claude", "codex"])
def test_gate_route_changes_are_visible(installation, mutation, runtime):
    home = installation[0]
    path = home / (".codex/hooks.json" if runtime == "codex" else ".claude/settings.json")
    value = json.loads(path.read_text())
    entry = value["hooks"]["PreToolUse"][0]
    hook = entry["hooks"][0]
    if mutation == "duplicate":
        entry["hooks"].append(dict(hook))
    elif mutation == "async":
        hook["async"] = True
    elif mutation == "disabled":
        value["disableAllHooks"] = True
    elif mutation == "wrong-runtime":
        hook["command"] += "-other"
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
    assert entry.exists() and not marker.exists()


def test_fifo_and_symlink_payloads_do_not_hang_or_follow(installation):
    home = installation[0]
    first = home / ".agents/lib/agentic-continuity.py"
    second = home / ".agents/lib/agentic-comms-protocol.py"
    first.unlink()
    os.mkfifo(first)
    second.unlink()
    second.symlink_to(installation[1] / "comms_protocol.py")
    assert "runtime-file-unreadable" in codes(installation)


def test_oversized_config_is_diagnostic(installation):
    path = installation[0] / ".codex/hooks.json"
    with path.open("wb") as out:
        out.truncate(rd._MAX_BYTES + 1)
    assert "runtime-gate-config-unverified" in codes(installation)


def test_runtime_json_keeps_findings_array_and_incomplete_exit(installation, monkeypatch, tmp_path):
    import agentic_task.cli as cli

    home = installation[0]
    monkeypatch.setattr(cli, "run_doctor", lambda repo: [])
    original = rd.inspect_runtime
    monkeypatch.setattr(rd, "inspect_runtime", lambda home: original(home, installation[1]))
    result = CliRunner().invoke(
        app, ["doctor", str(tmp_path), "--json", "--runtime-home", str(home)]
    )
    assert result.exit_code == 2, result.output
    output = json.loads(result.output)
    assert {f["code"] for f in output} == {
        "runtime-release-unverified",
        "runtime-native-unverified",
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
