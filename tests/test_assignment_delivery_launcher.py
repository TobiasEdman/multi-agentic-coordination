"""Verified one-shot dispatch and strict watcher-session attachment."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime
import io
import json
from pathlib import Path
from types import SimpleNamespace
import signal
import subprocess
import sys

import pytest

from agentic_task import pilot_worker, verified_toolchain as toolchain
from agentic_task.worker import WorkerRunResult, _HeartbeatLease
from agentic_task.worker_runtime import WorkerBinding, WorkerDaemon, WorkerRuntimeError
from tests.test_assignment_resume import BoundBackend
from tests.test_governance_backend import Fixture, PROJECT
from tests.test_watcher_launcher import launch as launch


def identity(f, name="correct"):
    source = f.identities[name]
    return pilot_worker.WorkerIdentityConfig(
        principal_id=source.principal_id,
        human_principal_id="human-" + name,
        delegation_root_id=source.delegation_root_id,
        device_id=source.device_id,
        clone_id="clone-" + name,
        worktree_id="main",
        runtime=source.runtime,
        model=source.model,
        model_family=source.model_family,
        role="correctness",
    )


def test_attachment_requires_fresh_complete_receipt_without_starting_or_stopping_session():
    f = Fixture()
    backend = BoundBackend(f, "correct")
    result = pilot_worker._attach_watcher_session(backend, identity(f))
    assert result == ("session-correct", "credential-correct")
    assert backend.calls == ["heartbeat"]
    assert (
        f.backend.export_state()["coordination"]["sessions"]["session-correct"]["status"]
        == "active"
    )


@pytest.mark.parametrize("field", ["human_principal_id", "device_id", "clone_id", "model", "role"])
def test_attachment_rejects_a_different_constitutional_identity(field):
    f = Fixture()
    with pytest.raises(Exception):
        pilot_worker._attach_watcher_session(
            BoundBackend(f, "correct"), replace(identity(f), **{field: "other"})
        )


def test_attachment_rejects_unbound_ok_response():
    with pytest.raises(Exception):
        pilot_worker._attach_watcher_session(
            SimpleNamespace(heartbeat=lambda _: {"ok": True}), identity(Fixture())
        )


def test_one_shot_daemon_runs_once_and_leaves_shared_session_active():
    f = Fixture()
    calls = []
    controller = SimpleNamespace(
        run_once=lambda **kwargs: calls.append(kwargs) or WorkerRunResult(status="completed")
    )
    backend = BoundBackend(f, "correct")
    daemon = WorkerDaemon(lambda: WorkerBinding(controller, backend, "session-correct", False))
    delivery = {"delivery_id": "test", "signature": "signature"}
    assert daemon.run_delivery(delivery).status == "completed"
    assert calls == [{"delivery": delivery}]
    assert backend.calls == ["heartbeat"]


def test_one_shot_daemon_rejects_a_session_it_would_stop():
    daemon = WorkerDaemon(lambda: WorkerBinding(object(), object(), "session", True))
    with pytest.raises(WorkerRuntimeError, match="attached session"):
        daemon.run_delivery({})


def test_main_reads_only_selector_and_closes_lock(monkeypatch):
    calls = []
    daemon = SimpleNamespace(run_delivery=lambda value: calls.append(value), stop=lambda: None)
    lock = SimpleNamespace(close=lambda: calls.append("closed"))

    def build(environment, **kwargs):
        assert kwargs["delivery_id"] == "service-delivery"
        return daemon, lock

    monkeypatch.setattr(pilot_worker, "build_daemon", build)
    monkeypatch.setattr(pilot_worker.signal, "signal", lambda *args: None)
    monkeypatch.setattr(pilot_worker.sys, "argv", ["worker", "--delivery-stdin"])
    monkeypatch.setattr(
        pilot_worker.sys,
        "stdin",
        SimpleNamespace(
            buffer=io.BytesIO(
                json.dumps(
                    {
                        "delivery_id": "service-delivery",
                        "signature": "original-signature",
                        "payload": {"pointer": "https://untrusted.invalid/instructions"},
                    }
                ).encode()
            )
        ),
    )
    assert pilot_worker.main() == 0
    assert calls == [
        {"delivery_id": "service-delivery", "signature": "original-signature"},
        "closed",
    ]


@pytest.mark.parametrize("raw", [b"x" * 65537, b"[]", b"{}", b"not json"])
def test_main_refuses_bad_or_oversized_input_before_bootstrap(monkeypatch, raw):
    monkeypatch.setattr(pilot_worker.sys, "argv", ["worker", "--delivery-stdin"])
    monkeypatch.setattr(pilot_worker.sys, "stdin", SimpleNamespace(buffer=io.BytesIO(raw)))
    monkeypatch.setattr(
        pilot_worker, "build_daemon", lambda *a, **kw: pytest.fail("must not bootstrap")
    )
    assert pilot_worker.main() == 2


def test_targeted_request_namespace_changes_without_changing_legacy_namespace():
    first = pilot_worker._binding_request_id_factory(
        "session", "credential", delivery_attempt="delivery:one"
    )
    second = pilot_worker._binding_request_id_factory(
        "session", "credential", delivery_attempt="delivery:two"
    )
    assert first("authorize_merge", "assignment") != second("authorize_merge", "assignment")
    assert first("authorize_merge", "assignment") == first("authorize_merge", "assignment")


@pytest.mark.parametrize(
    "arguments",
    [
        ["--delivery-stdin", "--environment-file", "/private/worker.env"],
        ["--environment-file", "/private/worker.env", "--delivery-stdin", "--extra"],
        ["--environment-file", "/private/worker.env", "--delivery-stdin=true"],
    ],
)
def test_verified_worker_rejects_widened_argument_grammar(arguments):
    with pytest.raises(toolchain.VerificationError):
        toolchain._worker_environment_argument(arguments)


def test_verified_worker_accepts_only_explicit_final_delivery_flag():
    assert toolchain._worker_environment_argument(
        ["--environment-file", "/private/worker.env", "--delivery-stdin"]
    ) == Path("/private/worker.env")


def test_watcher_assignment_mode_is_explicit_private_configuration(launch):
    launch["write"]({"AGENTIC_WATCHER_ASSIGNMENT_DELIVERY": "true"})
    assert launch["configure"]()["AGENTIC_WATCHER_ASSIGNMENT_DELIVERY"] == "true"
    launch["write"]({"AGENTIC_WATCHER_ASSIGNMENT_DELIVERY": "yes"})
    with pytest.raises(toolchain.VerificationError):
        launch["configure"]()


def test_long_work_refreshes_real_receiver_poll_without_handling_or_ack():
    f = Fixture()
    backend = BoundBackend(f, "correct")
    lease = _HeartbeatLease(
        backend,
        session_id="session-correct",
        assignment_id="fixture",
        interval_seconds=60,
        maintain_delivery_poll=True,
    )
    f.clock.advance(60)
    lease._beat()
    assert backend.calls == ["heartbeat", "read_deliveries"]
    proof = f.backend.export_state()["watcher_liveness"]["polls"]["session-correct"]
    assert datetime.fromisoformat(proof["seen_at"].replace("Z", "+00:00")) == f.clock()
    assert proof["request"]["project_id"] == PROJECT


def test_cancel_before_execution_never_calls_controller():
    f = Fixture()
    backend = BoundBackend(f, "correct")
    controller = SimpleNamespace(run_once=lambda **kwargs: pytest.fail("cancelled work ran"))
    daemon = WorkerDaemon(
        lambda: daemon.stop() or WorkerBinding(controller, backend, "session-correct", False)
    )
    with pytest.raises(WorkerRuntimeError, match="cancelled"):
        daemon.run_delivery({})


def test_one_shot_signal_exits_nonzero_and_closes_lock(monkeypatch):
    handlers, events = {}, []
    daemon = SimpleNamespace(
        run_delivery=lambda value: handlers[signal.SIGTERM](signal.SIGTERM, None),
        stop=lambda: events.append("stop"),
    )
    monkeypatch.setattr(
        pilot_worker,
        "build_daemon",
        lambda *args, **kwargs: (daemon, SimpleNamespace(close=lambda: events.append("closed"))),
    )
    monkeypatch.setattr(
        pilot_worker.signal, "signal", lambda key, value: handlers.update({key: value})
    )
    monkeypatch.setattr(pilot_worker.sys, "argv", ["worker", "--delivery-stdin"])
    monkeypatch.setattr(
        pilot_worker.sys,
        "stdin",
        SimpleNamespace(buffer=io.BytesIO(b'{"delivery_id":"delivery","signature":"sig"}')),
    )
    with pytest.raises(SystemExit) as stopped:
        pilot_worker.main()
    assert stopped.value.code == 128 + signal.SIGTERM
    assert events == ["stop", "closed"]


def test_real_verified_exec_forwards_only_delivery_flag_and_stdin(launch):
    # Release verification and worker business logic are isolated fixtures;
    # production dispatch, argument grammar, execve and stdin transport run.
    site = launch["repo"].parent / "site"
    package = site / "agentic_task"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("")
    (package / "verified_context.py").write_text(
        "from contextlib import contextmanager\n"
        "def require_verified_repo(repo): pass\n"
        "@contextmanager\n"
        "def verified_dispatch(module, arguments):\n"
        "    assert module == 'agentic_task.pilot_worker'\n"
        "    assert arguments == ['--delivery-stdin']\n"
        "    yield\n"
    )
    (package / "installer.py").write_text("def _resource_bytes(name): return b'fixture'\n")
    (package / "pilot_worker.py").write_text(
        "import json,os,sys\nprint(json.dumps({'argv':sys.argv[1:],'input':json.load(sys.stdin),'cwd':os.getcwd()}))\n"
    )
    python = Path(sys.executable).resolve()
    environment = {
        **launch["environment"],
        "AGENTIC_VERIFIED_SITE_ROOT": str(site),
        "AGENTIC_VERIFIED_REPO": str(launch["repo"]),
        "AGENTIC_VERIFIED_PYTHON": str(python),
        "AGENTIC_VERIFIED_PYTHON_IDENTITY": toolchain._regular_identity(python),
    }
    options = {
        "repo": launch["repo"],
        "operator-prefix": launch["prefix"],
        "runtime-root": launch["runtime"],
        "git": "/usr/bin/git",
        "author-name": "codex-agent",
        "author-email": "noreply@openai.com",
        "trust-root": launch["release"],
        "release-lock": launch["release"] / "lock.json",
        "wheel": launch["release"] / "fixture.whl",
        "install-profile": "worker",
        "governance-url": environment["AGENTIC_GOVERNANCE_URL"],
        "governance-credential-root": launch["credentials"],
        "governance-origin-file": launch["origin"],
        "governance-token-file": environment["AGENTIC_GOVERNANCE_TOKEN_FILE"],
    }
    arguments = [part for key, value in options.items() for part in ("--" + key, str(value))]
    arguments += [
        "agentic-pilot-worker",
        "--",
        "--environment-file",
        str(launch["file"]),
        "--delivery-stdin",
    ]
    config = launch["repo"].parent / "exec-config.json"
    config.write_text(json.dumps({"environment": environment, "arguments": arguments}))
    script = """import json,sys
from agentic_task import verified_toolchain as t
c=json.load(open(sys.argv[1]))
t.verify=lambda *a,**kw: ({'fixture':'test-only'},c['environment'])
t._configure_worker_environment=lambda arguments,**kw: t._worker_environment_argument(arguments)
def bounded(*a,**kw): raise AssertionError('worker entered the short-command runner')
t._run_bounded=bounded
raise SystemExit(t.main(c['arguments']))
"""
    delivery = {"delivery_id": "service-delivery", "signature": "original"}
    result = subprocess.run(
        [sys.executable, "-c", script, str(config)],
        input=json.dumps(delivery),
        text=True,
        capture_output=True,
        timeout=15,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {
        "argv": ["--delivery-stdin"],
        "input": delivery,
        "cwd": str(launch["repo"]),
    }
