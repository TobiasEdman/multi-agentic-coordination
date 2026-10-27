"""Actual built-wheel source acceptance through the verified launcher.

The copied candidate source and pyproject metadata are built by the declared
setuptools backend. Wheel/RECORD/package/dependency/private-runtime verification,
launcher grammar/maps, isolated child bootstrap, verified_context, workflow,
canonical gate and bounded transports run unchanged.

Disclosed fixture-only seams: candidate_launcher's host startup/bin/profile/tool
setup (not its verification bodies); locally copied dependency bytes with
recomputed RECORDs; synthetic release/profile provenance; and the copied
workflow's final __main__ guard calls a wheel-contained offline harness. Every
production function/class AST is identical. That harness supplies only the
existing instance-scoped sender/clocks and synthetic keys, denies network and
non-local-Git subprocesses, and never supplies a gate result. These tests do
not authenticate a published release, installed consumer or native reviewer.
"""
from __future__ import annotations

import ast
import base64
from copy import deepcopy
from dataclasses import asdict
import hashlib
from importlib import metadata
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tomllib
from types import SimpleNamespace
import zipfile

import pytest
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

from agentic_task import verified_toolchain as toolchain
from tests.test_installed_review_resources import (
    REPO_ROOT, _git, candidate_launcher as candidate_launcher,
)
from tests import test_review_workflow_reads as read_fixtures
from tests.test_review_workflow_reads import pem as pem


FIXTURE_ONLY_MODULES = {
    "_workflow_packaged_harness.py", "_workflow_packaged_gate.py",
    "_workflow_packaged_reads.py", "_workflow_packaged_peer.py",
}
FORBIDDEN_AMBIENT = (
    "GH_TOKEN", "GITHUB_TOKEN", "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "HTTP_PROXY",
    "HTTPS_PROXY", "ALL_PROXY", "SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "PYTHONPATH",
    "AGENTIC_GITHUB_TOKEN", "AGENTIC_CLAIM_AUTHORITY_TOKEN", "AGENTIC_HUMAN_APPROVAL",
)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def _extract(path, names, imports):
    source = path.read_text()
    nodes = ast.parse(source).body
    selected = []
    found = set()
    for node in nodes:
        if isinstance(node, (ast.FunctionDef, ast.ClassDef)) and node.name in names:
            assert not getattr(node, "decorator_list", []), node.name
            selected.append(ast.get_source_segment(source, node))
            found.add(node.name)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            identifiers = {item.id for target in targets for item in ast.walk(target) if isinstance(item, ast.Name)}
            if identifiers & names:
                selected.append(ast.get_source_segment(source, node))
                found.update(identifiers & names)
    assert found == names, names - found
    return imports + "\n\n" + "\n\n".join(selected) + "\n"


HARNESS = r'''
"""Explicitly test-only synthetic peer, authenticated as part of this fixture wheel."""
import json
import os
from pathlib import Path
import sys
from agentic_task._workflow_packaged_peer import WorkflowGitHub
from agentic_task import _workflow_packaged_reads as reads

SYNTHETIC_PEM = __SYNTHETIC_PEM__
SERVER_STATE = Path(__SERVER_STATE__)
FORBIDDEN = __FORBIDDEN__


def run_fixture(workflow_run, parse_arguments):
    assert workflow_run.__module__ == "__main__"
    assert sys.flags.isolated and sys.flags.no_site and sys.dont_write_bytecode
    assert not set(FORBIDDEN) & set(os.environ)
    assert os.environ["AGENTIC_VERIFIED_MODE"] == "1"
    import cryptography, jwt, psycopg, psycopg_binary
    operator_imports = [cryptography, jwt, psycopg, psycopg_binary]
    assert all(Path(module.__file__).is_relative_to(os.environ["AGENTIC_VERIFIED_SITE_ROOT"])
               for module in operator_imports)
    calls = []
    blocked = []
    trusted_git = os.environ["AGENTIC_GIT_EXECUTABLE"]
    def audit(event, arguments):
        if event in {"socket.connect", "socket.connect_ex", "socket.getaddrinfo", "os.system", "os.exec", "os.posix_spawn"}:
            blocked.append(event)
            raise RuntimeError("packaged-fixture-forbidden-io")
        if event == "subprocess.Popen":
            executable, argv = arguments[:2]
            if os.fsdecode(executable) != trusted_git or any(value in {"fetch", "push", "pull", "clone", "ls-remote"} for value in argv):
                blocked.append("subprocess")
                raise RuntimeError("packaged-fixture-forbidden-executable")
            calls.append(list(argv))
    sys.addaudithook(audit)
    values = parse_arguments(sys.argv[1:])
    request = json.loads(Path(values["--request-file"]).read_bytes())
    operation, runtime = values["operation"], request["runtime"]
    if operation == "observe":
        prior = json.loads(Path(request["payload"]["prior_receipt_file"]).read_bytes())
        prior_operation = prior["operation"]
        peer = reads.SyntheticWorkflowGitHub(SYNTHETIC_PEM, runtime=runtime,
                purpose="observe-publication" if prior_operation == "publish" else "observe-integration")
        state = json.loads(SERVER_STATE.read_bytes())
        if prior_operation == "publish":
            peer.comment = state["comment"]
        else:
            peer.merged()
    else:
        peer = WorkflowGitHub(SYNTHETIC_PEM, runtime=runtime, operation=operation)
        if operation == "integrate":
            state = json.loads(SERVER_STATE.read_bytes()) if SERVER_STATE.exists() else {}
            if state.get("comment"):
                peer.reader.histories = [[state["comment"]], [state["comment"]], [state["comment"]]]
            if state.get("block_ci"):
                peer.reader.rollup_pages[0][0]["conclusion"] = "FAILURE"
                peer.reader.run_pages[0][0]["conclusion"] = "failure"
            if state.get("human"):
                # Selection, declared gates, JIT snapshot and full-history rescan.
                peer.reader.histories = [[state["human"]] for _ in range(4)]
    result = workflow_run(values, sender=peer, clock=lambda: peer.clock, monotonic=lambda: peer.monotonic)
    state = json.loads(SERVER_STATE.read_bytes()) if SERVER_STATE.exists() else {}
    if operation == "publish" and peer.artifact is not None:
        state["comment"] = peer.artifact
    if operation == "integrate" and peer.pull["merged"]:
        state["merged"] = True
    SERVER_STATE.write_text(json.dumps(state))
    public_calls = peer.calls
    evidence = {"fixture_only": True, "operation": operation, "runtime": runtime,
                "verified_mode": os.environ["AGENTIC_VERIFIED_MODE"],
                "child_module": workflow_run.__module__, "executable": sys.executable,
                "isolated": bool(sys.flags.isolated), "no_site": bool(sys.flags.no_site),
                "bytecode_disabled": sys.dont_write_bytecode, "calls": public_calls,
                "subprocesses": calls, "blocked_io": blocked,
                "peer_errors": getattr(peer, "errors", []),
                "forbidden_ambient_present": sorted(set(FORBIDDEN) & set(os.environ)),
                "operator_imports": [module.__name__ for module in operator_imports]}
    print(json.dumps({"result": result, "fixture_evidence": evidence}, sort_keys=True))
    return 0 if result["success"] else 1
'''


def _fixture_modules(source, pem, server_state):
    common = ("from __future__ import annotations\nfrom copy import deepcopy\n"
              "from datetime import datetime, timezone\nimport json\n"
              "from urllib.parse import urlsplit, parse_qs\n")
    gate = _extract(REPO_ROOT / "tests/test_review_gate_reader.py",
                    {"HEAD", "BASE", "LIVE", "MERGE", "NOW", "REPO", "WO", "STAMP", "PREFIX",
                     "comment", "check", "SyntheticGitHub"},
                    common + "from agentic_task import comms_protocol as cp\n"
                    "from agentic_task.github_app import HTTPResponse\n"
                    "from agentic_task.review_gate_reader import AppIdentity, ReviewTarget, VerifiedGateReader, READ_PERMISSIONS, Q01, Q02\n")
    reads = _extract(REPO_ROOT / "tests/test_review_workflow_reads.py",
                     {"HEAD", "BASE", "MERGE", "LATER", "NOW", "STAMP", "PREFIX", "PULL", "COMMENT", "MINT", "APP",
                      "target", "coordinator", "actor", "commit", "SyntheticWorkflowGitHub"},
                     common + "import hashlib\nfrom agentic_task import comms_protocol as canonical\n"
                     "from agentic_task.github_app import HTTPResponse\n"
                     "from agentic_task.review_gate_reader import AppIdentity\n"
                     "from agentic_task.review_workflow_reads import CoordinatorIdentity, WorkflowReadSession, WorkflowTarget, WORKFLOW_READ_PERMISSIONS\n")
    peer = _extract(REPO_ROOT / "tests/test_review_workflow.py", {"WorkflowGitHub"},
                    common + "from agentic_task import comms_protocol as canonical\n"
                    "from agentic_task import _workflow_packaged_reads as read_fixtures\n"
                    "from agentic_task import _workflow_packaged_gate as gate_fixtures\n")
    harness = HARNESS.replace("__SYNTHETIC_PEM__", repr(pem)).replace("__SERVER_STATE__", repr(str(server_state)))
    harness = harness.replace("__FORBIDDEN__", repr(FORBIDDEN_AMBIENT))
    for name, content in {"_workflow_packaged_gate.py": gate, "_workflow_packaged_reads.py": reads,
                          "_workflow_packaged_peer.py": peer, "_workflow_packaged_harness.py": harness}.items():
        (source / name).write_text(content)
    workflow_path = source / "review_workflow.py"
    original = workflow_path.read_text()
    tree = ast.parse(original)
    guards = [node for node in tree.body if isinstance(node, ast.If) and ast.unparse(node.test) == "__name__ == '__main__'"]
    assert len(guards) == 1 and guards[0] is tree.body[-1]
    guard = guards[0]
    modified = "\n".join(original.splitlines()[:guard.lineno - 1]) + '''\nif __name__ == "__main__":
    from agentic_task._workflow_packaged_harness import run_fixture
    raise SystemExit(run_fixture(run, parse_arguments))
'''
    before_definitions = [ast.dump(node, include_attributes=False) for node in tree.body[:-1]]
    after_definitions = [ast.dump(node, include_attributes=False) for node in ast.parse(modified).body[:-1]]
    assert before_definitions == after_definitions
    workflow_path.write_text(modified)
    return sha(original.encode()), sha(modified.encode())


def _dependency_closure(project):
    pending = [Requirement(text) for text in project["dependencies"] + project["optional-dependencies"]["operator"]]
    visited = set()
    result = set()
    while pending:
        request = pending.pop()
        name = canonicalize_name(request.name)
        extras = frozenset(request.extras)
        if (name, extras) in visited:
            continue
        visited.add((name, extras))
        distribution = metadata.distribution(name)
        assert distribution.version in request.specifier
        result.add(name)
        for text in distribution.requires or ():
            requirement = Requirement(text)
            if requirement.marker is None or any(requirement.marker.evaluate({"extra": extra}) for extra in {"", *extras}):
                pending.append(requirement)
    return result


def _copy_distribution(site, name):
    distribution = metadata.distribution(name)
    copied = {}
    for entry in distribution.files or ():
        relative = toolchain._distribution_relative_path(site, str(entry))
        if relative is None or "__pycache__" in Path(relative).parts or relative.endswith(".pyc"):
            continue
        original = Path(distribution.locate_file(entry))
        if original.is_file():
            copied[relative] = original.read_bytes()
            destination = site / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(copied[relative])
    record = next(name for name in copied if name.endswith(".dist-info/RECORD"))
    rows = []
    for relative, content in sorted(copied.items()):
        if relative != record:
            digest = base64.urlsafe_b64encode(hashlib.sha256(content).digest()).rstrip(b"=").decode()
            rows.append(f"{relative},sha256={digest},{len(content)}")
    (site / record).write_text("\n".join([*rows, f"{record},,"]) + "\n")
    wheel_tag = next(line.removeprefix("Tag: ") for line in distribution.read_text("WHEEL").splitlines() if line.startswith("Tag: "))
    return {"version": distribution.version,
            "artifact": {"filename": f"{name.replace('-', '_')}-{distribution.version}-{wheel_tag}.whl", "sha256": "b" * 64},
            "tree_sha256": "b" * 64}


def _build(build_root, output):
    output.mkdir(exist_ok=True)
    command = [sys.executable, "-I", "-B", "-c",
               "import setuptools.build_meta; setuptools.build_meta.build_wheel(" + repr(str(output)) + ")"]
    result = subprocess.run(command, cwd=build_root, capture_output=True, text=True, timeout=90)
    assert result.returncode == 0, result.stdout + result.stderr
    wheels = list(output.glob("*.whl"))
    assert len(wheels) == 1
    return wheels[0]


@pytest.fixture
def packaged_workflow(candidate_launcher, tmp_path, pem, monkeypatch):
    fixture = candidate_launcher
    build_root = tmp_path / "source-build"
    build_root.mkdir(mode=0o700)
    shutil.copy2(REPO_ROOT / "pyproject.toml", build_root / "pyproject.toml")
    shutil.copy2(REPO_ROOT / "LICENSE", build_root / "LICENSE")
    shutil.copytree(REPO_ROOT / "src/agentic_task", build_root / "src/agentic_task",
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    source = build_root / "src/agentic_task"
    original_files = {path.relative_to(source).as_posix(): path.read_bytes() for path in source.rglob("*") if path.is_file()}
    workflow_original, workflow_fixture = _fixture_modules(source, pem, tmp_path / "synthetic-server-state.json")
    project = tomllib.loads((build_root / "pyproject.toml").read_text())["project"]
    assert project["scripts"] == toolchain._EXPECTED_CONSOLE_SCRIPTS
    assert metadata.version("setuptools") == "84.0.0"
    lock = deepcopy(fixture.lock)
    profile = fixture.candidate._runtime_profile(lock)
    common = profile["distributions"]
    additional = {}
    for name in sorted(_dependency_closure(project) - set(common)):
        additional[name] = _copy_distribution(fixture.site, name)
    profile["install_profiles"]["operator"]["additional_distributions"] = additional
    first = _build(build_root, tmp_path / "wheel-first")
    assert first.name == lock["package"]["wheel"]["filename"]
    package_files = fixture.candidate._package_files(source)
    lock["package_file_count"] = len(package_files) - 1
    lock["package_tree_sha256"] = fixture.candidate._tree_digest(package_files)
    lock["package"]["preflight"]["sha256"] = sha(package_files["agentic_task/verified_toolchain.py"])
    lock["package"]["wheel"]["metadata_sha256"] = fixture.candidate._wheel_release_inventory(first)[1]
    embedded = toolchain._canonical_lock_bytes(toolchain._lock_contract(lock))
    (source / "resources/toolchain-lock.json").write_bytes(embedded)
    wheel = _build(build_root, tmp_path / "wheel-final")
    shutil.copyfile(wheel, fixture.wheel)
    lock["package"]["wheel"]["sha256"] = sha(fixture.wheel.read_bytes())
    lock["package"]["wheel"]["embedded_lock_sha256"] = sha(embedded)
    for declared in lock["runtime_profiles"].values():
        declared["distributions"]["multi-agentic"]["artifact"]["sha256"] = lock["package"]["wheel"]["sha256"]
    common["multi-agentic"].update(version=project["version"], artifact={"filename": fixture.wheel.name,
                                  "sha256": lock["package"]["wheel"]["sha256"]}, tree_sha256="b" * 64)
    for path in fixture.site.glob("multi_agentic-*.dist-info"):
        shutil.rmtree(path)
    shutil.rmtree(fixture.package)
    with zipfile.ZipFile(fixture.wheel) as archive:
        archive.extractall(fixture.site)
    for relative, content in original_files.items():
        if relative not in {"review_workflow.py", "resources/toolchain-lock.json"}:
            assert (fixture.package / relative).read_bytes() == content
    expected_files = set(original_files) | FIXTURE_ONLY_MODULES
    assert {path.relative_to(fixture.package).as_posix() for path in fixture.package.rglob("*") if path.is_file()} == expected_files
    observed = fixture.candidate._verify_distributions(lock, fixture.site, fixture.candidate._site_files(fixture.site),
                   installed_wheel=fixture.wheel, install_profile="operator", verify_tree_digests=False)
    for name, digest in observed.items():
        (common if name in common else additional)[name]["tree_sha256"] = digest
    fixture.candidate._verify_wheel(fixture.wheel, lock)
    fixture.kwargs["release_lock"].write_bytes(toolchain._canonical_lock_bytes(lock))
    agents = fixture.repo / ".agents"
    agents.mkdir(mode=0o700)
    (agents / "toolchain-lock.json").write_bytes(toolchain._canonical_lock_bytes(lock))
    _git(fixture.repo, "remote", "add", "origin", "https://github.com/fixture/repository.git")
    fixture.kwargs.update(install_profile="operator", bootstrap=False)
    fixture.lock = lock
    roots = {name: tmp_path / ("workflow-" + name) for name in ("keys", "inputs", "artifacts", "receipts", "home", "bin")}
    for path in roots.values():
        path.mkdir(mode=0o700)
    for role in ("reviewer", "reader", "coordinator"):
        path = roots["keys"] / (role + ".pem")
        path.write_bytes(pem)
        path.chmod(0o600)
    marker = tmp_path / "forbidden-executable-ran"
    for name in ("gh", "agentic-review-workflow"):
        path = roots["bin"] / name
        path.write_text("#!/bin/sh\necho invoked > " + str(marker) + "\nexit 99\n")
        path.chmod(0o700)
    operator_bin = fixture.kwargs["operator_prefix"] / "bin"
    operator_bin.mkdir(exist_ok=True)
    shutil.copy2(roots["bin"] / "agentic-review-workflow", operator_bin / "agentic-review-workflow")
    monkeypatch.setenv("PATH", str(roots["bin"]))
    monkeypatch.setenv("HOME", str(roots["home"]))
    for name in FORBIDDEN_AMBIENT:
        monkeypatch.setenv(name, "synthetic-ambient-must-not-reach-child")
    monkeypatch.setenv("AGENTIC_VERIFIED_WORKFLOW_ROOTS", "ambient-forged-roots")
    proof = {"wheel_sha256": sha(fixture.wheel.read_bytes()), "workflow_original_sha256": workflow_original,
             "workflow_fixture_sha256": workflow_fixture, "production_definitions_identical": True,
             "complete_candidate_source": True, "dependencies": sorted(observed),
             "fixture_modules": sorted(FIXTURE_ONLY_MODULES), "native_acceptance": False,
             "fixture_only_seams": [
                 "Parent candidate.sys/sysconfig represent the actual copied private runtime.",
                 "Parent _verified_startup_problem bypassed; child isolation/no-site/bytecode flags are real and asserted.",
                 "_verified_pyvenv_snapshot reads a synthetic owned pyvenv.cfg; no published runtime claim.",
                 "_verify_operator_bin bypassed; fake console sentinel proves module dispatch instead.",
                 "Parent _smoke_install_profile bypassed; child imports all four operator probe modules from the verified site.",
                 "_profile_tool selects /usr/bin/git; public tool provenance is not established.",
                 "_runtime_profile selects observed host version and copied dependency trees, with synthetic release provenance.",
                 "Dependency bytes are copied from the test environment and RECORDs regenerated; their inventory/hash checks are real.",
                 "Only copied workflow __main__ guard enters the fixture harness; all production definitions remain identical.",
                 "Packaged fixture HTTP peers, synthetic key and clocks are injected through run's existing instance seam.",
             ]}
    (tmp_path / "packaged-source-proof.json").write_text(json.dumps(proof, indent=2))
    return SimpleNamespace(base=fixture, roots=roots, proof=proof, marker=marker,
                           server_state=tmp_path / "synthetic-server-state.json", captures=tmp_path)


def request_for(fixture, runtime, operation, *, prior=None, human=None, receipt=None):
    roots = fixture.roots
    target = asdict(read_fixtures.target())
    for old, new in (("number", "pr_number"), ("pull_id", "pr_id"), ("pull_node_id", "pr_node_id")):
        target[new] = target.pop(old)
    payload = {}
    if operation == "prepare":
        payload = {"decision": "PASS", "author_runtime": "claude" if runtime == "codex" else "codex",
                   "body_file": str(roots["artifacts"] / "body.txt"), "intent_file": str(roots["artifacts"] / "intent.json")}
    elif operation == "publish":
        body, intent = roots["artifacts"] / "body.txt", roots["artifacts"] / "intent.json"
        payload = {"body_file": str(body), "body_sha256": sha(body.read_bytes()),
                   "intent_file": str(intent), "intent_sha256": sha(intent.read_bytes())}
    elif operation == "observe":
        payload = {"prior_receipt_file": str(prior), "prior_receipt_sha256": sha(prior.read_bytes())}
    elif human is not None:
        payload = {"human_approval_ref": human}
    record = {"schema_version": "1", "operation": operation, "remote": "origin", "runtime": runtime,
              "target": target, "reviewer": {"app_id": 11, "node_id": "reviewer-node",
              "slug": "multi-agentic-reviewer-" + runtime},
              "reader": {"app_id": 12, "node_id": "read-node", "slug": "reader-app", "installation_id": 13},
              "coordinator": asdict(read_fixtures.coordinator()), "payload": payload}
    path = roots["inputs"] / ((receipt or operation) + ".json")
    path.write_text(json.dumps(record))
    path.chmod(0o600)
    roles = ("reader",) if operation == "observe" else ("reviewer", "reader") if operation == "prepare" else ("reviewer", "reader", "coordinator")
    arguments = [operation, "--repo", str(fixture.base.repo), "--request-file", str(path),
                 "--request-sha256", sha(path.read_bytes()), "--receipt", str(roots["receipts"] / (receipt or operation))]
    for role in roles:
        arguments += ["--" + role + "-key-file", str(roots["keys"] / (role + ".pem"))]
    return arguments


def invoke(fixture, arguments, capsys, *, profile="operator"):
    values = {**fixture.base.kwargs, "install_profile": profile}
    options = [part for key, value in values.items() if key != "bootstrap"
               for part in ("--" + key.replace("_", "-"), str(value))]
    candidate = fixture.base.candidate
    candidate.sys.stdout, candidate.sys.stderr = sys.stdout, sys.stderr
    status = candidate.main([*options, "agentic-review-workflow", "--", *arguments])
    captured = capsys.readouterr()
    (fixture.captures / (arguments[0] + "-stdout.json")).write_text(captured.out)
    (fixture.captures / (arguments[0] + "-stderr.txt")).write_text(captured.err)
    assert not fixture.marker.exists()
    return status, captured


def output(fixture, arguments, capsys, *, success=True):
    status, captured = invoke(fixture, arguments, capsys)
    assert status == (0 if success else 1), captured.err + captured.out
    assert captured.out, captured.err
    value = json.loads(captured.out)
    assert value["result"]["success"] is success, value
    evidence = value["fixture_evidence"]
    assert evidence["verified_mode"] == "1" and evidence["child_module"] == "__main__"
    assert evidence["isolated"] and evidence["no_site"] and evidence["bytecode_disabled"]
    assert evidence["executable"] == str(fixture.base.private_runtime.python)
    assert evidence["operator_imports"] == ["cryptography", "jwt", "psycopg", "psycopg_binary"]
    assert not evidence["blocked_io"] and not evidence["peer_errors"] and not evidence["forbidden_ambient_present"]
    assert all(command[0] == "/usr/bin/git" for command in evidence["subprocesses"])
    assert "PRIVATE KEY" not in captured.out and "synthetic-fixture-token" not in captured.out
    assert "synthetic-coordinator-token" not in captured.out
    return value


@pytest.mark.parametrize("runtime", ["claude", "codex"])
def test_actual_built_wheel_runs_full_workflow_both_directions(packaged_workflow, capsys, runtime):
    fixture = packaged_workflow
    assert {"pyjwt", "cryptography", "psycopg", "psycopg-binary"}.issubset(fixture.proof["dependencies"])
    for operation in ("prepare", "publish", "integrate", "observe"):
        prior = fixture.roots["receipts"] / "integrate/receipt.json" if operation == "observe" else None
        value = output(fixture, request_for(fixture, runtime, operation, prior=prior), capsys)
        result, evidence = value["result"], value["fixture_evidence"]
        assert result["effect"] == "confirmed" and result["reader_cleanup"] == "completed"
        if operation == "publish":
            assert sum(call[1] == "POST" and call[2].endswith("/comments") for call in evidence["calls"]) == 1
            assert result["writer_cleanup"] == "completed" and result["comment_id"] == 19
        elif operation == "integrate":
            assert sum(call[1] == "PUT" for call in evidence["calls"]) == 1
            assert any(call[2] == "/graphql" for call in evidence["calls"])
            assert result["selected_digest_kind"] == "normalized-selected-verdict-v1"
            assert result["merge_sha"] == read_fixtures.MERGE and result["parents"] == [read_fixtures.BASE, read_fixtures.HEAD]
            assert result["writer_cleanup"] == "completed"
        elif operation == "observe":
            assert result["writer_cleanup"] == "not-attempted"
            assert all(call[0] in {"GET", "POST", "DELETE"} for call in evidence["calls"])
            assert result["causality"] == "matching-primary-effect-does-not-identify-the-causing-invocation"


def test_packaged_gate_refusal_never_mints_writer_or_uses_fallback(packaged_workflow, capsys):
    fixture = packaged_workflow
    fixture.server_state.write_text(json.dumps({"block_ci": True}))
    value = output(fixture, request_for(fixture, "codex", "integrate"), capsys, success=False)
    assert value["result"]["effect"] == "refused" and value["result"]["error_code"] == "gate-refused"
    assert value["result"]["reader_cleanup"] == "completed"
    assert all(call[0] == "reader" for call in value["fixture_evidence"]["calls"])
    assert not any(call[1] == "PUT" for call in value["fixture_evidence"]["calls"])


def test_packaged_verifier_refuses_tamper_and_wrong_profile_before_child(packaged_workflow, capsys):
    fixture = packaged_workflow
    arguments = request_for(fixture, "codex", "prepare")
    status, captured = invoke(fixture, arguments, capsys, profile="coordination")
    assert status == 1 and "requires the operator" in captured.err and not captured.out
    original = fixture.base.wheel.read_bytes()
    fixture.base.wheel.write_bytes(original + b"tamper")
    status, captured = invoke(fixture, arguments, capsys)
    assert status == 1 and "wheel differs" in captured.err and not captured.out
    assert not (fixture.roots["receipts"] / "prepare").exists()


HUMAN_REF = "https://github.com/fixture/repository/pull/7#issuecomment-10"


def principal_approval(runtime):
    return {"id": 10, "html_url": HUMAN_REF,
            "issue_url": "https://api.github.com/repos/fixture/repository/issues/7",
            "user": {"login": "TobiasEdman", "type": "User"}, "performed_via_github_app": None,
            "created_at": read_fixtures.STAMP, "updated_at": read_fixtures.STAMP,
            "body": f"VERDICT PASS fixture/repository#7 head={read_fixtures.HEAD} baseRefName=main "
                    f"base={read_fixtures.BASE} reviewer=human author={runtime}"}


@pytest.mark.parametrize("runtime", ["claude", "codex"])
def test_actual_built_wheel_executes_human_approval_only_when_requested(packaged_workflow, capsys, runtime):
    """Task 0095, end to end without gh, a shell, PATH or ambient credentials."""
    fixture = packaged_workflow
    fixture.server_state.write_text(json.dumps({"human": principal_approval(runtime)}))
    # The ordinary mode never reaches the principal's comment, even when it is the only PASS.
    value = output(fixture, request_for(fixture, runtime, "integrate", receipt="ordinary"), capsys, success=False)
    result, evidence = value["result"], value["fixture_evidence"]
    assert result["effect"] == "refused" and result["error_code"] == "gate-refused"
    assert "approval_mode" not in result and "human_approval_ref" not in result
    assert all(call[0] == "reader" for call in evidence["calls"])
    value = output(fixture, request_for(fixture, runtime, "integrate", human=HUMAN_REF), capsys)
    result, evidence = value["result"], value["fixture_evidence"]
    assert result["effect"] == "confirmed" and result["reader_cleanup"] == result["writer_cleanup"] == "completed"
    assert result["approval_mode"] == "human" and result["human_approval_ref"] == result["selected_carrier"] == HUMAN_REF
    assert result["reviewer_runtime"] == "human" and result["executing_runtime"] == runtime
    assert result["cross_runtime_review_replaced"] is True
    assert result["merge_sha"] == read_fixtures.MERGE and result["parents"] == [read_fixtures.BASE, read_fixtures.HEAD]
    [put] = [call for call in evidence["calls"] if call[1] == "PUT"]
    assert put[3]["commit_message"].startswith(f"Human approval replaced cross-runtime review: {HUMAN_REF}\n")
    assert sum(call[2] == "/repos/fixture/repository/issues/comments/10" for call in evidence["calls"]) == 1
    prior = fixture.roots["receipts"] / "integrate/receipt.json"
    value = output(fixture, request_for(fixture, runtime, "observe", prior=prior), capsys)
    assert value["result"]["effect"] == "confirmed" and value["result"]["writer_cleanup"] == "not-attempted"
