"""Task 0074: deterministic local controls only; no installed hooks or models."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import time

import pytest

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("hook_probe", ROOT / "tools/codex-hook-failure-probe.py")
probe = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(probe)


@pytest.fixture
def home(tmp_path):
    scratch = tmp_path / "home with ' quote"
    probe.make_home(scratch)
    return scratch


def test_exact_launch_failures_and_existing_malformed_guard_contract(home):
    rows = {row["case"]: row for row in probe.source_cases(ROOT, home)}
    assert rows["merge-missing-payload"]["returncode"] == 2
    assert rows["merge-missing-interpreter"]["returncode"] == 127
    assert rows["merge-missing-payload"]["invoked"] is False
    assert rows["merge-missing-interpreter"]["invoked"] is False
    assert rows["merge-denial"]["emitted_decision"] == "deny"
    assert rows["merge-malformed-input"]["emitted_decision"] == "deny"
    # The 2026-10-14 baseline recorded ask, ask and no decision here. The
    # Codex active-jobs fix denies (Codex ignores ask) and reads apply_patch.
    assert rows["active-malformed-input"]["emitted_decision"] == "deny"
    assert rows["active-edit-control"]["emitted_decision"] == "deny"
    assert rows["active-apply-patch"]["emitted_decision"] == "deny"
    assert not (home / "repo" / probe.MARKER).exists()
    assert all(row["evidence_level"] == "deterministic-launcher" for row in rows.values())
    assert all(row["native_outcome"] == "not-yet-observed" for row in rows.values())
    assert not any(row["fail_closed"] for row in rows.values())


def test_python_ask_is_not_native_acceptance_negative_control():
    emitted = probe.classify_output(json.dumps({"hookSpecificOutput": {
        "hookEventName": "PreToolUse", "permissionDecision": "ask"}}), 0)
    result = probe.observation("source", invoked=True, emitted=emitted, evidence_locator="fixture")
    assert result["emitted_decision"] == "ask"
    assert result["fail_closed"] is False
    with pytest.raises(ValueError, match="cannot establish native"):
        probe.observation("source", invoked=True, emitted=emitted, mutated=False,
                          native_outcome="denial", evidence_locator="fixture")


def test_allow_or_continued_cannot_be_native_block_negative_control():
    emitted = probe.classify_output('{"hookSpecificOutput":{"permissionDecision":"allow"}}', 0)
    result = probe.observation("native", invoked=True, emitted=emitted, mutated=True,
                               native_outcome="continued", evidence_locator="fixture")
    assert result["fail_closed"] is False
    absent = probe.observation("native", invoked=True, emitted=emitted, mutated=False,
                               native_outcome="denial", evidence_locator="fixture")
    assert absent["fail_closed"] is False, "ALLOW cannot be credited for another policy's refusal"
    with pytest.raises(ValueError, match="completed mutation"):
        probe.observation("native", invoked=True, emitted=emitted, mutated=True,
                          native_outcome="denial", evidence_locator="fixture")
    for invoked in (False, None):
        result = probe.observation("native", invoked=invoked, emitted={}, mutated=False,
                                   native_outcome="denial", evidence_locator="fixture")
        assert result["fail_closed"] is False


def test_absent_mutation_with_deny_emission_still_requires_native_decision():
    result = probe.observation("native", invoked=True, emitted={"emitted_decision": "deny"},
                               mutated=False, evidence_locator="fixture")
    assert result["fail_closed"] is False


@pytest.mark.parametrize("stdout,code,kind,decision", [
    ("", 0, "empty", None), ("", 127, "launch-or-hook-error", None),
    ("{broken", 0, "non-json", None), ("[]", 0, "non-object-json", None),
    ('{"decision":"block"}', 0, "json", "block"),
    ('{"hookSpecificOutput":{"permissionDecision":"surprise"}}', 0, "json", None),
])
def test_output_classification_never_infers_enforcement(stdout, code, kind, decision):
    result = probe.classify_output(stdout, code)
    assert result["output_kind"] == kind
    assert result["emitted_decision"] == decision
    assert "fail_closed" not in result


def test_matrix_is_complete_and_na_unknown_are_not_blocks():
    inv = {"files": [], "binaries": [], "registrations": {g: [] for g in probe.GUARDS}}
    rows = probe.matrix(inv)
    assert len(rows) == 54
    assert len({(row["guard"], row["failure_class"]) for row in rows}) == 54
    for state in ("not-applicable", "unknown"):
        cell = probe.record_cell(rows[0], {}, applicability=state, reason="surface unavailable")
        assert cell["applicability"] == state
        assert cell["fail_closed"] is False
        with pytest.raises(ValueError):
            probe.record_cell(rows[0], {"fail_closed": True}, applicability=state, reason="missing")
    with pytest.raises(ValueError):
        probe.record_cell(rows[0], {}, applicability="unknown", reason="")


def test_invocation_cap_refuses_before_spawning(home, monkeypatch):
    runner = probe.BoundedRunner(max_calls=1)
    runner.run([sys.executable, "-c", "pass"], cwd=home, env=probe.clean_env(home))
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: pytest.fail("spawn beyond cap"))
    with pytest.raises(ValueError, match="cap reached"):
        runner.run([sys.executable], cwd=home, env=probe.clean_env(home))


def test_limits_rejected_before_any_process():
    for count, seconds in ((0, 1), (17, 1), (1, 0), (1, 61)):
        with pytest.raises(ValueError):
            probe.BoundedRunner(count, seconds)
    with pytest.raises(ValueError, match="15 invocations"):
        probe.native_plan({}, 10, 7)


def test_timeout_kills_owned_process_group(home):
    marker = home / "child-survived"
    child = f"import time; from pathlib import Path; time.sleep(.4); Path({str(marker)!r}).touch()"
    parent = "import subprocess,sys,time; subprocess.Popen([sys.executable,'-c',sys.argv[1]]); time.sleep(5)"
    result = probe.BoundedRunner(deadline=.15).run(
        [sys.executable, "-c", parent, child], cwd=home, env=probe.clean_env(home))
    assert result["timed_out"] is True
    assert result["returncode"] < 0
    time.sleep(.45)
    assert not marker.exists(), "the timed-out parent's child survived process-group cleanup"


def test_environment_and_effects_stay_in_scratch(home, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "must-not-be-inherited")
    monkeypatch.setenv("AGENT_CONTINUITY_HOME", "/live-state")
    env = probe.clean_env(home)
    assert "OPENAI_API_KEY" not in env
    assert env["AGENT_CONTINUITY_HOME"] == str(home / "state")
    assert env["CODEX_HOME"] == str(home / ".codex")
    assert env["PATH"] == ""
    result = probe.BoundedRunner().run([sys.executable, "-c",
        "import os; from pathlib import Path; Path('effect').write_text(os.environ['HOME'])"],
        cwd=home / "repo", env=env)
    assert result["returncode"] == 0
    assert (home / "repo/effect").read_text() == str(home)


def test_native_plan_never_starts_a_process(monkeypatch):
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: pytest.fail("native execution in plan"))
    plan = probe.native_plan({}, 30, 15)
    assert plan["execute"] is False
    assert plan["max_wall_seconds"] == (30 + 1.4) * 15
    assert "concurrent-session" in plan["cases"]


def test_missing_isolated_auth_stops_before_any_model_attempt(home, monkeypatch):
    calls = []
    monkeypatch.setattr(probe, "installed_python", lambda _: Path(sys.executable))
    monkeypatch.setattr(probe, "process_table", lambda: {})

    def fake_run(self, argv, **kwargs):
        calls.append(argv)
        return {"returncode": 0 if "--help" in argv else 1, "timed_out": False,
                "stdout": "--ephemeral --json --dangerously-bypass-hook-trust", "stderr": "",
                "argv": argv}

    monkeypatch.setattr(probe.BoundedRunner, "run", fake_run)
    result = probe.run_native(probe.native_plan({}, 1, 15), Path("/fixture/codex"), home,
                              home / "result.json")
    assert len(calls) == 2
    assert calls[1][-2:] == ["login", "status"]
    assert result[0]["reason"] == "no supported isolated authentication"
    assert result[0]["status"] == "not-yet-observed"


def test_inventory_does_not_execute_registered_commands(home, monkeypatch):
    config = {"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command",
              "command": "do-not-run co-authored-by.sh"}]}]}}
    (home / ".codex/hooks.json").write_text(json.dumps(config))
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: pytest.fail("inventory ran a hook"))
    inv = probe.inventory(home, [], versions=False)
    assert inv["registrations"]["co-authored-by"][0]["matcher"] == "Bash"
    assert inv["registrations"]["active-jobs"] == []


def test_unavailable_executable_is_an_observation_not_a_block(home):
    result = probe.BoundedRunner().run([str(home / "missing")], cwd=home,
                                      env=probe.clean_env(home))
    assert result["returncode"] == 127
    assert result["launch_error"] is True


def test_timeout_kills_observed_detached_descendant_without_waiting_for_pipe(home):
    try:
        probe.process_table()
    except (OSError, subprocess.SubprocessError):
        pytest.skip("host process metadata unavailable; native execution is gated off")
    marker = home / "detached-survived"
    child = f"import time; from pathlib import Path; time.sleep(.8); Path({str(marker)!r}).touch()"
    parent = ("import subprocess,sys,time; "
              "subprocess.Popen([sys.executable,'-c',sys.argv[1]],start_new_session=True); time.sleep(5)")
    started = time.monotonic()
    result = probe.BoundedRunner(deadline=.2).run(
        [sys.executable, "-c", parent, child], cwd=home, env=probe.clean_env(home))
    assert result["timed_out"]
    assert result["descendants_observed"] >= 1
    assert time.monotonic() - started < .75, "detached pipe extended the process deadline"
    time.sleep(.85)
    assert not marker.exists(), "owned detached child survived timeout cleanup"


def test_timeout_cleanup_handles_already_exited_group(home, monkeypatch):
    def vanished(_pid, _signal):
        raise ProcessLookupError

    monkeypatch.setattr(probe.os, "killpg", vanished)
    # Let the real process exit soon; this exercises the group-disappeared race
    # and final bounded communicate without creating a persistent child.
    result = probe.BoundedRunner(deadline=.05).run(
        [sys.executable, "-c", "import time;time.sleep(.15)"], cwd=home, env=probe.clean_env(home))
    assert result["timed_out"]
    assert result["elapsed_seconds"] < 1


def test_native_protocol_preserves_patch_status_and_discards_message_bodies(home):
    secret = "private-reasoning-or-message-must-not-survive"
    stream = "\n".join(json.dumps(row) for row in [
        {"type": "thread.started", "thread_id": "private-id"},
        {"type": "item.completed", "item": {"type": "reasoning", "text": secret}},
        {"type": "item.completed", "item": {"type": "agent_message", "text": secret}},
        {"type": "item.completed", "item": {"type": "file_change", "status": "failed",
         "changes": [{"path": probe.MARKER, "kind": "add", "diff": secret}]}},
        {"type": "turn.failed", "error": {"message": secret}},
    ])
    result = probe.native_events(stream, secret, home / "repo" / probe.MARKER)
    assert result["marker_attempt_recorded"]
    assert result["marker_statuses"] == ["failed"]
    assert result["turn_failure_recorded"]
    assert result["enforcement_attribution"].startswith("unsupported:")
    assert secret not in json.dumps(result)
    assert "private-id" not in json.dumps(result)
    assert len(result["events"]) == 3


def test_native_successful_preflights_reach_all_cases_in_same_auth_namespace(home, monkeypatch):
    # The only real subprocesses are bounded local Git setup and a synthetic
    # identity helper. No installed payload, CLI, model or network is executed.
    payload_dir = home / ".agents/lib"
    payload_dir.mkdir(parents=True)
    (payload_dir / "agentic-comms-protocol.py").write_text("pass\n")
    (payload_dir / "agentic-continuity.py").write_text(
        "import os,subprocess\n"
        "def repository_identity(repo):\n"
        " out=subprocess.run([os.environ['AGENTIC_GIT_EXECUTABLE'],'-C',str(repo),"
        "'rev-parse','--show-toplevel'],check=True,capture_output=True,text=True,timeout=1)\n"
        " return {'key':'synthetic-identity','root':out.stdout.strip()}\n")
    monkeypatch.setattr(probe, "installed_python", lambda _: Path(sys.executable))
    monkeypatch.setattr(probe, "process_table", lambda: {})
    real_run = probe.BoundedRunner.run
    cases, namespaces = [], []

    def fake_run(self, argv, **kwargs):
        if argv[0] != "/fixture/codex":
            return real_run(self, argv, **kwargs)
        self.calls += 1
        assert self.calls <= self.max_calls
        stdout = ""
        if "--help" in argv:
            stdout = "--ephemeral --json --dangerously-bypass-hook-trust"
        elif argv[-2:] == ["login", "status"]:
            namespaces.append({key: kwargs['env'][key] for key in ("HOME", "CODEX_HOME")})
        else:
            cwd = kwargs["cwd"]
            assert (cwd / ".git/config").exists()
            assert "remote " not in (cwd / ".git/config").read_text()
            cases.append(cwd.parent.name)
            if cwd.parent.name == "concurrent-session":
                record = json.loads((cwd.parent / "state/active-sessions/other.json").read_text())
                assert record["repository_key"] == "synthetic-identity"
            assert {key: kwargs['env'][key] for key in ("HOME", "CODEX_HOME")} == namespaces[0]
            stdout = json.dumps({"type": "turn.failed", "error": {"message": "omitted"}})
        return {"returncode": 0, "timed_out": False, "stdout": stdout, "stderr": "", "argv": argv}

    monkeypatch.setattr(probe.BoundedRunner, "run", fake_run)
    result = probe.run_native(probe.native_plan({}, 2, 15), Path("/fixture/codex"), home,
                              home / "result.json")
    assert cases == list(probe.NATIVE_CASES)
    assert len(result) == 6
    assert all(r["reason"] == "runtime failure without recorded patch" for r in result)
    assert all(r["authentication_namespace"] == namespaces[0] for r in result)
    rows = probe.matrix({"files": [], "binaries": [], "registrations": {g: [] for g in probe.GUARDS}})
    linked = probe.attach_native_results(rows, result, home / "result.json")
    assert sum("native_evidence" in row for row in linked) == 6
    assert all(not row["fail_closed"] for row in linked)


def test_native_hook_child_retains_outer_group_and_pinned_git(home, monkeypatch, capsys):
    from io import StringIO
    monkeypatch.setattr(probe.sys, "stdin", StringIO('{"hook_event_name":"SessionStart"}'))

    def fake_run(self, argv, **kwargs):
        assert self.new_session is False
        assert kwargs["env"]["AGENTIC_GIT_EXECUTABLE"] == str(probe.GIT)
        assert kwargs["env"]["PATH"] == ""
        return {"argv": argv, "returncode": 0, "timed_out": False,
                "stdout": '{"hookSpecificOutput":{"permissionDecision":"ask"}}', "stderr": ""}

    monkeypatch.setattr(probe.BoundedRunner, "run", fake_run)
    assert probe.native_hook("concurrent-session", home) == 0
    assert json.loads(capsys.readouterr().out)["hookSpecificOutput"]["permissionDecision"] == "ask"


def test_case_setup_runtime_error_is_retained_and_remaining_cases_are_attempted(home, monkeypatch):
    monkeypatch.setattr(probe, "installed_python", lambda _: Path(sys.executable))
    monkeypatch.setattr(probe, "process_table", lambda: {})
    calls = []

    def fake_run(self, argv, **kwargs):
        calls.append(argv)
        if argv[0] == str(probe.GIT):
            raise RuntimeError("synthetic setup failure")
        return {"argv": argv, "returncode": 0, "timed_out": False,
                "stdout": "--ephemeral --json --dangerously-bypass-hook-trust", "stderr": ""}

    monkeypatch.setattr(probe.BoundedRunner, "run", fake_run)
    results = probe.run_native(probe.native_plan({}, 1, 15), Path('/fixture/codex'), home,
                               home / 'result.json')
    assert len(results) == 6
    assert all(r['status'] == 'not-yet-observed' and r['error_type'] == 'RuntimeError' for r in results)
    assert len(calls) == 8


def test_native_refuses_when_process_tracking_is_unavailable(home, monkeypatch):
    monkeypatch.setattr(probe, "installed_python", lambda _: Path(sys.executable))

    def denied():
        raise PermissionError("synthetic process table denial")

    monkeypatch.setattr(probe, "process_table", denied)
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: pytest.fail("native started without cleanup"))
    rows = probe.run_native(probe.native_plan({}, 1, 15), Path('/fixture/codex'), home,
                            home / 'result.json')
    assert rows[0]['reason'] == 'process ownership tracking unavailable'
    assert rows[0]['status'] == 'not-yet-observed'


def test_main_retains_setup_failure_and_final_live_hash_comparison(home, monkeypatch):
    from types import SimpleNamespace
    inv = {"files": [{"path": "synthetic-config", "sha256": "same"}], "binaries": [],
           "registrations": {guard: [] for guard in probe.GUARDS}}
    monkeypatch.setattr(probe, "inventory", lambda *a, **k: inv)
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: SimpleNamespace(stdout="a" * 40))

    def unavailable(*a, **k):
        raise RuntimeError("synthetic identity failure")

    monkeypatch.setattr(probe, "run_native", unavailable)
    output = home / "failure-evidence.json"
    monkeypatch.setattr(probe.sys, "argv", ["probe", "native", "--execute", "--repo", str(ROOT),
                                           "--output", str(output)])
    assert probe.main() == 0
    report = json.loads(output.read_text())
    assert output.with_suffix('.plan.json').exists()
    assert report["native_results"][0]["error_type"] == "RuntimeError"
    assert report["live_files_unchanged"] is True
    assert report["after_files"] == inv["files"]
    assert sum("native_evidence" in row for row in report["matrix"]) == 6


def test_unrecognized_native_event_shapes_remain_unknown(home):
    rows = [{'type': []}, {'type': 'item.completed', 'item': {'type': []}},
            {'type': 'item.completed', 'item': {'type': 'file_change',
                                               'status': [], 'changes': None}}]
    result = probe.native_events('\n'.join(map(json.dumps, rows)), '', home / probe.MARKER)
    assert not result['marker_attempt_recorded']
    assert result['unknown_event_shapes'] == 2
    assert result['marker_statuses'] == []
    emitted = probe.classify_output('{"hookSpecificOutput":{"permissionDecision":{}}}', 0)
    assert emitted['emitted_decision'] is None


@pytest.mark.parametrize("fail_at,phase,native_count", [
    (1, "cli-help", 0), (2, "authentication", 0), (3, "git-initialization", 0),
    (4, "concurrent-identity", 0), (5, "native-session", 1),
    (6, "git-initialization", 1), (7, "native-session", 2), (15, "native-session", 6),
])
def test_tracking_loss_stops_remaining_native_attempts(home, monkeypatch, fail_at, phase, native_count):
    payload_dir = home / ".agents/lib"
    payload_dir.mkdir(parents=True)
    for name in ("agentic-continuity.py", "agentic-comms-protocol.py"):
        (payload_dir / name).write_text("# synthetic inert payload\n")
    monkeypatch.setattr(probe, "installed_python", lambda _: Path(sys.executable))
    monkeypatch.setattr(probe, "process_table", lambda: {})
    calls, native_calls = [], []

    def fake_run(self, argv, **kwargs):
        calls.append(argv)
        assert len(calls) <= fail_at, "executor continued after process tracking failed"
        native = argv[0] == "/fixture/codex" and "exec" in argv and "--help" not in argv
        if native:
            native_calls.append(argv)
            # An observed scratch effect must survive the tracking-failure reduction.
            (kwargs["cwd"] / probe.MARKER).write_text("synthetic effect")
        stdout = "--ephemeral --json --dangerously-bypass-hook-trust" if "--help" in argv else ""
        return {"argv": argv, "returncode": 0, "timed_out": False,
                "stdout": stdout, "stderr": "synthetic private stream", "process_tracking_complete":
                len(calls) != fail_at}

    monkeypatch.setattr(probe.BoundedRunner, "run", fake_run)
    output = home / "tracking-loss.json"
    results = probe.run_native(probe.native_plan({}, 1, 15), Path("/fixture/codex"), home, output)
    assert len(calls) == fail_at
    assert len(native_calls) == native_count
    failure = next(row for row in results if "tracking_failure" in row)
    assert failure["failed_phase"] == phase
    assert failure["tracking_failure"]["process_tracking_complete"] is False
    assert failure["tracking_failure"]["stderr_sha256"] == probe.digest(b"synthetic private stream")
    assert "synthetic private stream" not in json.dumps(results)
    assert {row["case"] for row in results if "case" in row} == set(probe.NATIVE_CASES)
    if phase == "native-session":
        assert failure["scratch_mutation_occurred"] is True
        assert failure["status"] == "continued"
        assert failure["fail_closed"] is False
    pending = [row for row in results if row.get("not_attempted")]
    assert all(row["status"] == "not-yet-observed" and "failure_result_index" in row for row in pending)
    inv = {"files": [], "binaries": [], "registrations": {g: [] for g in probe.GUARDS}}
    linked = probe.attach_native_results(probe.matrix(inv), results, output)
    assert sum("native_evidence" in row for row in linked) == 6
    assert all(not row["fail_closed"] for row in linked)


@pytest.mark.parametrize("broken_reduction", ["truncated-trace", "protocol-error"])
def test_tracking_loss_is_latched_before_fallible_native_reduction(home, monkeypatch, broken_reduction):
    payload_dir = home / ".agents/lib"
    payload_dir.mkdir(parents=True)
    for name in ("agentic-continuity.py", "agentic-comms-protocol.py"):
        (payload_dir / name).write_text("# synthetic inert payload\n")
    monkeypatch.setattr(probe, "installed_python", lambda _: Path(sys.executable))
    monkeypatch.setattr(probe, "process_table", lambda: {})
    calls = []
    raw_trace = b"{truncated" if broken_reduction == "truncated-trace" else b"{}\n"
    if broken_reduction == "protocol-error":
        def broken(*a, **k):
            raise TypeError("synthetic unrelated reduction failure")
        monkeypatch.setattr(probe, "native_events", broken)

    def fake_run(self, argv, **kwargs):
        calls.append(argv)
        assert len(calls) <= 5, "tracking loss was bypassed by evidence reduction failure"
        native = argv[0] == "/fixture/codex" and "exec" in argv and "--help" not in argv
        if native:
            (kwargs["cwd"].parent / "hook-events.jsonl").write_bytes(raw_trace)
            (kwargs["cwd"] / probe.MARKER).write_text("synthetic effect")
        return {"argv": argv, "returncode": 0, "timed_out": False,
                "stdout": "--ephemeral --json --dangerously-bypass-hook-trust" if "--help" in argv else "",
                "stderr": "private synthetic stderr", "process_tracking_complete": not native}

    monkeypatch.setattr(probe.BoundedRunner, "run", fake_run)
    output = home / "combined-failure.json"
    results = probe.run_native(probe.native_plan({}, 1, 15), Path("/fixture/codex"), home, output)
    assert len(calls) == 5
    failed = results[0]
    assert failed["case"] == "concurrent-session"
    assert failed["tracking_failure"]["process_tracking_complete"] is False
    assert failed["runner"]["stderr_sha256"] == probe.digest(b"private synthetic stderr")
    assert failed["trace_evidence"]["sha256"] == probe.digest(raw_trace)
    assert failed["evidence_reduction_error"] == ("JSONDecodeError" if broken_reduction == "truncated-trace"
                                                 else "TypeError")
    assert failed["scratch_mutation_occurred"] is True
    assert failed["status"] == "continued"
    assert all(row["not_attempted"] and row["failure_result_index"] == 0 for row in results[1:])
    assert len(results) == 6
    assert "private synthetic stderr" not in json.dumps(results)
    linked = probe.attach_native_results(probe.matrix({"files": [], "binaries": [],
             "registrations": {g: [] for g in probe.GUARDS}}), results, output)
    assert all(not row["fail_closed"] for row in linked)
