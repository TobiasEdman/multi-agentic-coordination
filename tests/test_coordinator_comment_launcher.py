from __future__ import annotations

import hashlib
import errno
import json
import os
from pathlib import Path
import subprocess

import pytest

from agentic_task import coordinator_comment as command, verified_toolchain as toolchain
from agentic_task.verified_context import VerifiedContextError
from tests.test_coordinator_comment import BODY, KEY, intent, target
from tests.test_installed_review_resources import (
    _activate_verified_environment, _git, _repository, _verified_environment,
)


@pytest.fixture
def context(tmp_path, monkeypatch):
    repo = _repository(tmp_path / "repo")
    _git(repo, "remote", "add", "origin", "https://github.com/owner/repo.git")
    environment = _verified_environment(repo)
    roots = [str(repo), environment["AGENTIC_VERIFIED_OPERATOR_PREFIX"],
             environment["AGENTIC_VERIFIED_RUNTIME_ROOT"], environment["AGENTIC_VERIFIED_RELEASE_ROOT"],
             environment["AGENTIC_VERIFIED_GIT_DIR"], environment["AGENTIC_VERIFIED_GIT_COMMON_DIR"]]
    environment["AGENTIC_VERIFIED_COMMENT_ROOTS"] = json.dumps(roots)
    _activate_verified_environment(monkeypatch, environment)
    data, credentials = tmp_path / "data", tmp_path / "credentials"
    data.mkdir(mode=0o700)
    credentials.mkdir(mode=0o700)
    body, record, key = data / "body.md", data / "intent.json", credentials / "app.pem"
    body.write_text(BODY)
    record.write_text(json.dumps(intent()))
    key.write_bytes(KEY)
    key.chmod(0o600)
    args = ["publish", "--repo", str(repo), "--intent-file", str(record), "--intent-sha256",
            hashlib.sha256(record.read_bytes()).hexdigest(), "--body-file", str(body),
            "--key-file", str(key)]
    return {"repo": repo, "environment": environment, "roots": roots, "body": body,
            "record": record, "key": key, "args": args}


def test_production_input_binding_reads_exact_body_and_key(context):
    values = toolchain._coordinator_comment_arguments(context["args"])
    assert toolchain._require_bound_repo("agentic-coordinator-comment", context["args"],
                                        context["repo"]) is False
    assert command._inputs(values) == (target(), BODY, KEY)


@pytest.mark.parametrize("change", ["extra", "duplicate", "abbreviation", "positional", "mixed_help",
                                    "missing", "relative", "observe_missing_id", "publish_with_id"])
def test_strict_grammar_rejects_without_running_child(context, monkeypatch, change):
    args = context["args"].copy()
    if change == "extra":
        args += ["--token", "secret"]
    elif change == "duplicate":
        args[args.index("--body-file")] = "--key-file"
    elif change == "abbreviation":
        args[args.index("--intent-file")] = "--intent"
    elif change == "positional":
        args += ["extra"]
    elif change == "mixed_help":
        args = ["--help", *args]
    elif change == "missing":
        args = args[:-2]
    elif change == "relative":
        args[args.index("--body-file") + 1] = "body.md"
    elif change == "observe_missing_id":
        args[0] = "observe"
    else:
        args += ["--comment-id", "99"]
    with pytest.raises(toolchain.VerificationError, match="comment"):
        toolchain._require_bound_repo("agentic-coordinator-comment", args, context["repo"])


def test_wrong_repo_and_profile_fail_at_launcher_boundary(context):
    with pytest.raises(toolchain.VerificationError, match="repository differs"):
        toolchain._require_bound_repo("agentic-coordinator-comment", context["args"], Path("/other"))
    for profile in ("coordination", "service", "worker"):
        with pytest.raises(toolchain.VerificationError, match="requires the operator"):
            toolchain._require_tool_install_profile("agentic-coordinator-comment", profile)
    toolchain._require_tool_install_profile("agentic-coordinator-comment", "operator")


@pytest.mark.parametrize("change,error,message", [
    ("body_digest", ValueError, "comment body digest mismatch"),
    ("intent_digest", ValueError, "comment intent digest mismatch"),
    ("body_oversize", toolchain.VerificationError, "trusted file is too large"),
    ("key_mode", ValueError, "comment key requires owner-only"),
    ("key_hardlink", toolchain.VerificationError, "unsafe trusted file"),
    ("key_symlink", ValueError, "comment key requires owner-only"),
    ("body_symlink", OSError, None),
    ("intent_duplicate", ValueError, "duplicate JSON key"),
    ("intent_extra", ValueError, "comment intent schema mismatch"),
])
def test_inputs_refuse_before_authentication(context, change, error, message):
    args = context["args"].copy()
    if change == "body_digest":
        context["body"].write_text("changed")
    elif change == "intent_digest":
        # Valid, schema-correct JSON: only the operator's original digest
        # prevents swapping the destination to another PR in the same repo.
        context["record"].write_text(json.dumps(intent() | {
            "pr_number": 99, "pr_node_id": "PR_099",
        }))
    elif change == "body_oversize":
        context["body"].write_bytes(b"x" * 48001)
    elif change == "key_mode":
        context["key"].chmod(0o644)
    elif change == "key_hardlink":
        os.link(context["key"], context["key"].with_name("other.pem"))
    elif change in {"key_symlink", "body_symlink"}:
        file = context["key"] if change == "key_symlink" else context["body"]
        other = file.with_name("original")
        file.rename(other)
        file.symlink_to(other)
    elif change in {"intent_duplicate", "intent_extra"}:
        raw = context["record"].read_text()
        context["record"].write_text(raw[:-1] + (',"owner":"owner"}' if change == "intent_duplicate"
                                                else ',"unknown":true}'))
        args[args.index("--intent-sha256") + 1] = hashlib.sha256(context["record"].read_bytes()).hexdigest()
    with pytest.raises(error, match=message) as failure:
        command._inputs(toolchain._coordinator_comment_arguments(args))
    if change == "body_symlink":
        assert failure.value.errno == errno.ELOOP


@pytest.mark.parametrize("mode", [None, "0", "true"])
def test_operator_inputs_require_explicit_verified_mode(context, monkeypatch, mode):
    if mode is None:
        monkeypatch.delenv("AGENTIC_VERIFIED_MODE")
    else:
        monkeypatch.setenv("AGENTIC_VERIFIED_MODE", mode)
    with pytest.raises(ValueError, match="verified operator dispatch required"):
        command._inputs(toolchain._coordinator_comment_arguments(context["args"]))


@pytest.mark.parametrize("change", ["short", "long", "wrong_repository"])
def test_operator_inputs_require_exact_six_root_envelope(context, monkeypatch, change):
    roots = context["roots"].copy()
    if change == "short":
        roots.pop()
    elif change == "long":
        roots.append(roots[-1])
    else:
        # Another existing, safe root. The key remains disjoint, so removing
        # the envelope check cannot accidentally trip a filesystem guard.
        roots[0] = roots[1]
    monkeypatch.setenv("AGENTIC_VERIFIED_COMMENT_ROOTS", json.dumps(roots))
    with pytest.raises(ValueError, match="verified operator roots missing"):
        command._inputs(toolchain._coordinator_comment_arguments(context["args"]))


@pytest.mark.parametrize("changed", ["file", "parent"])
def test_input_metadata_change_after_read_refuses_exact_bytes(context, monkeypatch, changed):
    original = toolchain._read_regular_at
    observed = []

    def read_then_change(directory, name, display, **kwargs):
        data = original(directory, name, display, **kwargs)
        if display == context["body"]:
            observed.append(display)
            # Bytes and digests stay valid; only the post-read metadata
            # comparison detects the change after the bounded reader returns.
            if changed == "file":
                display.chmod(0o600)
            else:
                display.parent.chmod(0o750)
        return data

    monkeypatch.setattr(toolchain, "_read_regular_at", read_then_change)
    with pytest.raises(ValueError, match="comment input changed while reading"):
        command._inputs(toolchain._coordinator_comment_arguments(context["args"]))
    assert observed == [context["body"]]


def test_invalid_utf8_reaches_decoding_after_both_hashes_pass(context):
    args = context["args"].copy()
    raw = b"\xff"
    context["body"].write_bytes(raw)
    record = intent()
    record["body_sha256"] = hashlib.sha256(raw).hexdigest()
    context["record"].write_text(json.dumps(record))
    args[args.index("--intent-sha256") + 1] = hashlib.sha256(context["record"].read_bytes()).hexdigest()
    with pytest.raises(UnicodeDecodeError):
        command._inputs(toolchain._coordinator_comment_arguments(args))


def test_otherwise_valid_repository_key_is_rejected_for_root_overlap(context):
    directory = context["repo"] / "credentials"
    directory.mkdir(mode=0o700)
    key = directory / "app.pem"
    key.write_bytes(KEY)
    key.chmod(0o600)
    args = context["args"].copy()
    args[args.index("--key-file") + 1] = str(key)
    with pytest.raises(toolchain.VerificationError, match="disjoint"):
        command._inputs(toolchain._coordinator_comment_arguments(args))


def test_unsafe_config_change_is_caught_by_real_verified_context(context):
    _git(context["repo"], "config", "url.https://attacker.invalid/.insteadOf", "https://github.com/")
    with pytest.raises(VerifiedContextError, match="configuration changed"):
        command._inputs(toolchain._coordinator_comment_arguments(context["args"]))


def test_wrong_remote_is_rejected_even_when_current_config_is_verified(context, monkeypatch):
    _git(context["repo"], "remote", "set-url", "origin", "https://github.com/owner/other.git")
    environment = _verified_environment(context["repo"])
    environment["AGENTIC_VERIFIED_COMMENT_ROOTS"] = json.dumps(context["roots"])
    _activate_verified_environment(monkeypatch, environment)
    with pytest.raises(ValueError, match="canonical remote differs"):
        command._inputs(toolchain._coordinator_comment_arguments(context["args"]))


def test_selected_secondary_remote_cannot_replace_the_approved_intent(context, monkeypatch):
    _git(context["repo"], "remote", "add", "upstream", "https://github.com/other/target.git")
    environment = _verified_environment(context["repo"])
    environment["AGENTIC_VERIFIED_COMMENT_ROOTS"] = json.dumps(context["roots"])
    _activate_verified_environment(monkeypatch, environment)
    record = intent() | {"remote": "upstream", "owner": "other", "repository": "target",
                         "repository_id": 124, "repository_node_id": "REPO_124"}
    context["record"].write_text(json.dumps(record))
    args = context["args"].copy()
    with pytest.raises(ValueError, match="comment intent digest mismatch"):
        command._inputs(toolchain._coordinator_comment_arguments(args))
    # Selecting another destination is a new operator-approved intent, not an
    # inferred repository identity or a fallback from the old authorization.
    args[args.index("--intent-sha256") + 1] = hashlib.sha256(context["record"].read_bytes()).hexdigest()
    selected, body, key = command._inputs(toolchain._coordinator_comment_arguments(args))
    assert (selected.owner, selected.repository, selected.repository_id) == ("other", "target", 124)
    assert body == BODY and key == KEY


def test_repository_resident_inputs_cannot_retarget_approved_bytes(context):
    data = context["repo"] / "operator-data"
    data.mkdir(mode=0o700)
    record, body = data / "intent.json", data / "body.md"
    record.write_bytes(context["record"].read_bytes())
    body.write_bytes(context["body"].read_bytes())
    args = context["args"].copy()
    args[args.index("--intent-file") + 1] = str(record)
    args[args.index("--body-file") + 1] = str(body)
    assert command._inputs(toolchain._coordinator_comment_arguments(args)) == (target(), BODY, KEY)
    record.write_text(json.dumps(intent() | {"pr_number": 99, "pr_node_id": "PR_099"}))
    with pytest.raises(ValueError, match="comment intent digest mismatch"):
        command._inputs(toolchain._coordinator_comment_arguments(args))


def test_source_environment_cannot_supply_publisher_authority(context, monkeypatch):
    for name in ("AGENTIC_VERIFIED_COMMENT_ROOTS", "AGENTIC_GITHUB_APP_PRIVATE_KEY_FILE",
                 "AGENTIC_GITHUB_APP_ID", "GH_TOKEN", "GITHUB_TOKEN", "PYTHONPATH", "HTTPS_PROXY"):
        monkeypatch.setenv(name, "attacker-value")
    env = toolchain._trusted_environment(context["repo"], Path("/usr/bin/git"), "Codex", "noreply@openai.com")
    assert "AGENTIC_VERIFIED_COMMENT_ROOTS" not in env
    assert not any(value == "attacker-value" for value in env.values())


def test_actual_launcher_builds_only_operator_child_context(context, monkeypatch, capsys):
    environment = context["environment"].copy()
    environment.pop("AGENTIC_VERIFIED_COMMENT_ROOTS")
    monkeypatch.setattr(toolchain, "verify", lambda *_a, **_kw: ({"fixture": True}, environment.copy()))
    calls = []

    def child(argv, **kwargs):
        calls.append((argv, kwargs))
        return subprocess.CompletedProcess(argv, 0, b'{"publication":"confirmed"}\n', b"")

    monkeypatch.setattr(toolchain, "_run_bounded", child)
    args = ["--repo", str(context["repo"]), "--operator-prefix", context["roots"][1],
            "--runtime-root", context["roots"][2], "--trust-root", context["roots"][3],
            "--release-lock", str(Path(context["roots"][3]) / "toolchain-lock.json"),
            "--git", "/usr/bin/git", "--wheel", "/fixture.whl", "--install-profile", "operator",
            "--author-name", "Codex", "--author-email", "noreply@openai.com",
            "agentic-coordinator-comment", "--", *context["args"]]
    assert toolchain.main(args) == 0
    assert len(calls) == 1
    argv, kwargs = calls[0]
    assert "agentic_task.coordinator_comment" in argv
    assert "-I" in argv and "-S" in argv and "-B" in argv
    assert json.loads(kwargs["environment"]["AGENTIC_VERIFIED_COMMENT_ROOTS"]) == context["roots"]
    assert KEY.decode() not in str(calls) and KEY.decode() not in capsys.readouterr().out
