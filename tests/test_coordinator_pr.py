from __future__ import annotations

from copy import deepcopy
from dataclasses import asdict, replace
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path

import pytest

from agentic_task import coordinator_pr as command, verified_toolchain as toolchain
from agentic_task.github_app import (
    BoundedGitHubSender, GITHUB_API_ORIGIN, HTTPResponse, OPERATOR_PR_PERMISSIONS,
    OperatorPRTarget, OperatorPRTransport,
)
from agentic_task.github_integration import GitHubError
from agentic_task.verified_context import VerifiedContextError
from tests.test_installed_review_resources import (
    _activate_verified_environment, _git, _repository, _verified_environment,
)

NOW = 1_790_000_000.0
TOKEN = "ghs_synthetic-secret-never-print"
KEY = b"synthetic-private-key-never-print"
BODY = "Exact PR body: $(touch never-executed) `false`\nUnicode: å\n"


def target(**changes):
    return replace(OperatorPRTarget(
        owner="owner", repository="repo", repository_id=123, repository_node_id="REPO_123",
        head_ref="agent/te/codex/area-slug", head_sha="a" * 40, base_ref="main", base_sha="b" * 40,
        app_id=17, app_node_id="APP_017", app_slug="coordinator", installation_id=23,
        bot_id=29, bot_node_id="BOT_029", title="Exact title $(false)", draft=True,
    ), **changes)


def intent(t=None):
    return {**asdict(t or target()), "schema_version": "1", "remote": "origin",
            "body_sha256": hashlib.sha256(BODY.encode()).hexdigest()}


class Sender:
    """Synthetic HTTPS boundary: production request/response validation stays real."""
    def __init__(self, t=None):
        self.target = t or target()
        t = self.target
        self.calls, self.headers = [], []
        self.overrides = {}
        self.app = {"id": t.app_id, "node_id": t.app_node_id, "slug": t.app_slug}
        self.installation = {"id": t.installation_id, "app_id": t.app_id,
                             "app_slug": t.app_slug, "suspended_at": None}
        self.bot = {"id": t.bot_id, "node_id": t.bot_node_id, "login": t.bot_login, "type": "Bot"}
        self.repo = {"id": t.repository_id, "node_id": t.repository_node_id,
                     "full_name": "owner/repo", "default_branch": t.base_ref}
        self.head = {"ref": "refs/heads/" + t.head_ref,
                     "object": {"type": "commit", "sha": t.head_sha}}
        self.base = {"ref": "refs/heads/" + t.base_ref,
                     "object": {"type": "commit", "sha": t.base_sha}}
        self.envelope = {
            "token": TOKEN, "expires_at": datetime.fromtimestamp(NOW + 3600, timezone.utc).isoformat(),
            "permissions": dict(OPERATOR_PR_PERMISSIONS), "repositories": [self.repo.copy()],
            "repository_selection": "selected",
        }
        self.pr = {
            "number": 41, "id": 991, "node_id": "PR_041", "state": "open", "merged": False,
            "url": GITHUB_API_ORIGIN + t.prefix + "/pulls/41",
            "html_url": "https://github.com/owner/repo/pull/41", "user": self.bot.copy(),
            "title": t.title, "body": BODY, "draft": t.draft,
            "head": {"ref": t.head_ref, "sha": t.head_sha, "repo": self.repo.copy()},
            # Historical PR base SHA deliberately differs from the live branch.
            "base": {"ref": t.base_ref, "sha": "c" * 40, "repo": self.repo.copy()},
        }

    def __call__(self, method, url, headers, body, timeout, max_response_bytes):
        from urllib.parse import quote
        t = self.target
        path = url.removeprefix(GITHUB_API_ORIGIN)
        self.calls.append((method, path, json.loads(body) if body else None))
        self.headers.append(dict(headers))
        assert timeout == 5 and 1024 <= max_response_bytes <= 1024 * 1024
        routes = {
            ("GET", "/app"): self.app,
            ("GET", "/app/installations/23"): self.installation,
            ("POST", "/app/installations/23/access_tokens"): self.envelope,
            ("GET", "/users/coordinator%5Bbot%5D"): self.bot,
            ("GET", t.prefix): self.repo,
            ("GET", f"{t.prefix}/git/ref/heads/{quote(t.head_ref, safe='')}"): self.head,
            ("GET", f"{t.prefix}/git/ref/heads/{quote(t.base_ref, safe='')}"): self.base,
            ("POST", t.prefix + "/pulls"): self.pr,
            ("GET", t.prefix + "/pulls/41"): self.pr,
            ("DELETE", "/installation/token"): {},
        }
        value = self.overrides.get((method, path), routes.get((method, path)))
        if callable(value):
            value = value()
        if isinstance(value, Exception):
            raise value
        if isinstance(value, HTTPResponse):
            return value
        assert value is not None, (method, path)
        return HTTPResponse(200, {}, value if isinstance(value, bytes) else json.dumps(value).encode(), url)

    @property
    def posts(self):
        return [call for call in self.calls if call[:2] == ("POST", self.target.prefix + "/pulls")]

    @property
    def mints(self):
        return [call for call in self.calls if call[1].endswith("/access_tokens")]


def transport(sender):
    return OperatorPRTransport(sender.target, BODY, private_key_pem=KEY, sender=sender,
                               jwt_encoder=lambda *_: "jwt-synthetic-secret", clock=lambda: NOW)


def activate(context, monkeypatch):
    environment = _verified_environment(context["repo"])
    roots = [environment[name] for name in command._ROOT_NAMES]
    environment["AGENTIC_VERIFIED_PR_ROOTS"] = json.dumps(roots)
    _activate_verified_environment(monkeypatch, environment)
    context.update(environment=environment, roots=roots)


@pytest.fixture
def context(tmp_path, monkeypatch):
    repo = _repository(tmp_path / "repo")
    sha = _git(repo, "rev-parse", "HEAD").stdout.strip()
    t = target(head_sha=sha)
    _git(repo, "branch", "-m", t.head_ref)
    _git(repo, "remote", "add", "origin", "https://github.com/owner/repo.git")
    data, credentials = tmp_path / "data", tmp_path / "credentials"
    data.mkdir(mode=0o700)
    credentials.mkdir(mode=0o700)
    body, record, key = data / "body.md", data / "intent.json", credentials / "app.pem"
    body.write_text(BODY)
    record.write_text(json.dumps(intent(t)))
    key.write_bytes(KEY)
    key.chmod(0o600)
    args = ["create", "--repo", str(repo), "--intent-file", str(record), "--intent-sha256",
            hashlib.sha256(record.read_bytes()).hexdigest(), "--body-file", str(body), "--key-file", str(key)]
    result = {"repo": repo, "target": t, "body": body, "record": record, "key": key, "args": args}
    activate(result, monkeypatch)
    return result


def approve_intent(context, record):
    context["record"].write_text(json.dumps(record))
    context["args"][context["args"].index("--intent-sha256") + 1] = hashlib.sha256(
        context["record"].read_bytes()).hexdigest()


def run_operator(context, monkeypatch, sender=None, *, observe=False):
    sender = sender or Sender(context["target"])
    instance = transport(sender)
    monkeypatch.setattr(command, "OperatorPRTransport", lambda *_a, **_kw: instance)
    args = context["args"].copy()
    if observe:
        args[0] = "observe"
        args += ["--pr-number", "41"]
    code, receipt = command.run(command.parse_arguments(args))
    assert len(sender.posts) <= 1 and len(sender.mints) <= 1
    serialized = json.dumps(receipt)
    for secret in (TOKEN, KEY.decode(), "jwt-synthetic-secret"):
        assert secret not in serialized
    return code, receipt, sender, instance


def test_real_inputs_verified_context_and_exact_transport_creation(context, monkeypatch):
    values = command.parse_arguments(context["args"])
    inputs = command._inputs(values)
    assert inputs.target == context["target"] and inputs.body == BODY and inputs.key.data == KEY
    code, receipt, sender, _ = run_operator(context, monkeypatch)
    assert code == 0
    assert (receipt["publication"], receipt["tuple"], receipt["cleanup"]) == ("confirmed", "current", "completed")
    assert receipt["observed_pr"] == {"number": 41, "id": 991, "node_id": "PR_041",
                                      "url": "https://github.com/owner/repo/pull/41"}
    assert receipt["creator_attribution"] == "this_invocation"
    assert sender.posts == [("POST", "/repos/owner/repo/pulls", {
        "head": context["target"].head_ref, "base": "main", "title": context["target"].title,
        "body": BODY, "draft": True, "maintainer_can_modify": False,
    })]
    assert sender.mints[0][2] == {"repository_ids": [123], "permissions": {
        "contents": "read", "metadata": "read", "pull_requests": "write",
    }}
    assert sender.calls[-1][:2] == ("DELETE", "/installation/token")
    assert sum(call[:2] == ("GET", "/repos/owner/repo/git/ref/heads/main") for call in sender.calls) == 2
    assert not (context["repo"] / "never-executed").exists()


def test_observe_real_inputs_without_local_head_matching_never_attributes_creation(context, monkeypatch):
    _git(context["repo"], "checkout", "--detach", "-q")
    code, receipt, sender, _ = run_operator(context, monkeypatch, observe=True)
    assert code == 0 and receipt["publication"] == "observed" and not sender.posts
    assert receipt["creator_attribution"] == "not_established"


@pytest.mark.parametrize("change", ["extra", "duplicate", "abbreviation", "equals", "positional",
                                    "mixed-help", "missing", "relative", "bad-digest", "observe-missing",
                                    "create-number", "zero-number", "negative-number", "leading-zero"])
def test_strict_grammar(context, change):
    args = context["args"].copy()
    if change == "extra":
        args += ["--token", "secret"]
    elif change == "duplicate":
        args[args.index("--body-file")] = "--key-file"
    elif change == "abbreviation":
        args[args.index("--intent-file")] = "--intent"
    elif change == "equals":
        index = args.index("--repo")
        args[index:index + 2] = ["--repo=" + args[index + 1]]
    elif change == "positional":
        args += ["more"]
    elif change == "mixed-help":
        args[0] = "--help"
    elif change == "missing":
        args.pop()
    elif change == "relative":
        args[args.index("--body-file") + 1] = "relative"
    elif change == "bad-digest":
        args[args.index("--intent-sha256") + 1] = "A" * 64
    elif change == "observe-missing":
        args[0] = "observe"
    elif change == "create-number":
        args += ["--pr-number", "41"]
    else:
        args[0] = "observe"
        args += ["--pr-number", {"zero-number": "0", "negative-number": "-1", "leading-zero": "041"}[change]]
    with pytest.raises(toolchain.VerificationError):
        command.parse_arguments(args)


def test_help_and_invalid_cli_do_not_read_credentials(monkeypatch, capsys):
    monkeypatch.setattr(command, "_inputs", lambda *_: pytest.fail("input access"))
    assert command.main(["--help"]) == 0
    assert "create|observe" in capsys.readouterr().out
    assert command.main(["create", "--help"]) == 2
    assert json.loads(capsys.readouterr().out)["publication"] == "not_attempted"


@pytest.mark.parametrize("name,value", [
    ("AGENTIC_VERIFIED_MODE", None), ("AGENTIC_VERIFIED_MODE", "0"),
    ("AGENTIC_VERIFIED_REPO", None), ("AGENTIC_VERIFIED_REPO", "/other"),
    ("AGENTIC_VERIFIED_PR_ROOTS", "[]"), ("AGENTIC_VERIFIED_PR_ROOTS", "{}"),
])
def test_real_verified_binding_required_before_authentication(context, monkeypatch, name, value):
    if value is None:
        monkeypatch.delenv(name)
    else:
        monkeypatch.setenv(name, value)
    code, receipt, sender, _ = run_operator(context, monkeypatch)
    assert code == 1 and receipt["publication"] == "not_attempted" and sender.calls == []


@pytest.mark.parametrize("root_index", range(6))
def test_each_of_six_roots_must_match_verified_envelope(context, monkeypatch, root_index):
    roots = context["roots"].copy()
    roots[root_index] = str(context["body"].parent)
    monkeypatch.setenv("AGENTIC_VERIFIED_PR_ROOTS", json.dumps(roots))
    code, _, sender, _ = run_operator(context, monkeypatch)
    assert code == 1 and not sender.calls


@pytest.mark.parametrize("change", ["configuration", "head-branch", "head-sha", "detached", "git-identity",
                                    "release-lock", "python-identity"])
def test_real_git_and_runtime_context_cannot_drift(context, monkeypatch, change):
    if change == "configuration":
        _git(context["repo"], "config", "url.https://attacker.invalid/.insteadOf", "https://github.com/")
    elif change == "head-branch":
        _git(context["repo"], "branch", "-m", "agent/te/codex/other-branch")
    elif change == "head-sha":
        _git(context["repo"], "commit", "--allow-empty", "-qm", "moved")
    elif change == "detached":
        _git(context["repo"], "checkout", "--detach", "-q")
    elif change == "git-identity":
        monkeypatch.setenv("AGENTIC_VERIFIED_GIT_EXECUTABLE_IDENTITY", "changed")
    elif change == "python-identity":
        monkeypatch.setenv("AGENTIC_VERIFIED_PYTHON_IDENTITY", "changed")
    else:
        Path(context["environment"]["AGENTIC_VERIFIED_RELEASE_ROOT"]).joinpath("toolchain-lock.json").write_text("changed")
    code, receipt, sender, _ = run_operator(context, monkeypatch)
    assert code == 1 and receipt["publication"] == "not_attempted" and not sender.calls


@pytest.mark.parametrize("change", ["url", "extra-url", "pushurl", "extra-pushurl", "secondary", "unsafe-url"])
def test_all_selected_remote_values_bound_to_intent(context, monkeypatch, change):
    repo = context["repo"]
    if change in {"url", "unsafe-url"}:
        _git(repo, "remote", "set-url", "origin", "https://github.com/owner/other.git" if change == "url"
             else "https://attacker.invalid/owner/repo.git")
    elif change == "secondary":
        _git(repo, "remote", "add", "upstream", "https://github.com/other/target.git")
        approve_intent(context, intent(context["target"]) | {"remote": "upstream"})
    else:
        key = "remote.origin.url" if change == "extra-url" else "remote.origin.pushurl"
        if change == "extra-pushurl":
            _git(repo, "config", "--add", key, "https://github.com/owner/repo")
        _git(repo, "config", "--add", key, "https://github.com/owner/other.git")
    activate(context, monkeypatch)  # Legitimate context binding, wrong intent destination.
    code, _, sender, _ = run_operator(context, monkeypatch)
    assert code == 1 and not sender.calls


def test_multiple_consistent_remote_urls_are_each_validated(context, monkeypatch):
    _git(context["repo"], "config", "--add", "remote.origin.url", "https://github.com/owner/repo")
    _git(context["repo"], "config", "--add", "remote.origin.pushurl", "https://github.com/owner/repo.git")
    activate(context, monkeypatch)
    assert run_operator(context, monkeypatch)[0] == 0


@pytest.mark.parametrize("change", ["intent-digest", "body-digest", "duplicate", "extra", "nonfinite",
                                    "body-utf8", "body-null", "body-empty", "body-oversize", "intent-oversize",
                                    "title-utf8", "draft-integer", "numeric-bool", "schema-integer"])
def test_input_bytes_and_closed_intent_schema_before_key_read(context, monkeypatch, change):
    record = intent(context["target"])
    if change == "intent-digest":
        context["record"].write_text(json.dumps(record | {"title": "changed"}))
    elif change == "body-digest":
        context["body"].write_text("changed")
    elif change in {"duplicate", "nonfinite"}:
        raw = json.dumps(record)[:-1] + (',"owner":"owner"}' if change == "duplicate" else ',"extra":NaN}')
        context["record"].write_text(raw)
        context["args"][context["args"].index("--intent-sha256") + 1] = hashlib.sha256(raw.encode()).hexdigest()
    elif change.startswith("body-"):
        raw = {"body-utf8": b"\xff", "body-null": b"a\x00b", "body-empty": b" ", "body-oversize": b"x" * 48001}[change]
        context["body"].write_bytes(raw)
        approve_intent(context, record | {"body_sha256": hashlib.sha256(raw).hexdigest()})
    elif change == "intent-oversize":
        context["record"].write_bytes(b" " * (16 * 1024 + 1))
    else:
        field, value = {"extra": ("extra", True), "title-utf8": ("title", "\ud800"),
                        "draft-integer": ("draft", 1), "numeric-bool": ("repository_id", True),
                        "schema-integer": ("schema_version", 1)}[change]
        approve_intent(context, record | {field: value})
    original = command._read_input
    key_reads = []
    def guarded(path, **kwargs):
        if path == context["key"]:
            key_reads.append(path)
        return original(path, **kwargs)
    monkeypatch.setattr(command, "_read_input", guarded)
    code, receipt, sender, _ = run_operator(context, monkeypatch)
    assert code == 1 and receipt["publication"] == "not_attempted" and not sender.calls
    assert key_reads == []


@pytest.mark.parametrize("which", ["record", "body", "key"])
@pytest.mark.parametrize("attack", ["symlink", "hardlink", "acl", "foreign-owner", "metadata-race"])
def test_each_snapshot_rejects_unsafe_file(context, monkeypatch, which, attack):
    path = context[which]
    if attack == "symlink":
        original = path.with_name(path.name + ".original")
        path.rename(original)
        path.symlink_to(original)
    elif attack == "hardlink":
        os.link(path, path.with_name(path.name + ".linked"))
    elif attack == "acl":
        original = toolchain._reject_fd_access_controls
        def reject(descriptor, display):
            if display == path:
                raise toolchain.VerificationError("synthetic ACL rejection")
            return original(descriptor, display)
        monkeypatch.setattr(toolchain, "_reject_fd_access_controls", reject)
    elif attack == "foreign-owner":
        monkeypatch.setattr(command.os, "getuid", lambda: path.stat().st_uid + 1)
    else:
        original = toolchain._read_regular_at
        def race(directory, name, display, **kwargs):
            data = original(directory, name, display, **kwargs)
            if display == path:
                os.utime(path, ns=(path.stat().st_atime_ns, path.stat().st_mtime_ns + 1))
            return data
        monkeypatch.setattr(toolchain, "_read_regular_at", race)
    code, _, sender, _ = run_operator(context, monkeypatch)
    assert code == 1 and not sender.calls


@pytest.mark.parametrize("change", ["file-mode", "parent-mode", "repo", "git", "runtime", "prefix", "release", "input"])
def test_external_owner_only_key_boundary(context, monkeypatch, change):
    if change == "file-mode":
        context["key"].chmod(0o644)
    elif change == "parent-mode":
        context["key"].parent.chmod(0o750)
    else:
        root = {"repo": context["repo"], "git": Path(context["roots"][4]),
                "runtime": Path(context["roots"][2]), "prefix": Path(context["roots"][1]),
                "release": Path(context["roots"][3]), "input": context["body"].parent}[change]
        directory = root / "credentials"
        directory.mkdir(mode=0o700)
        key = directory / "app.pem"
        key.write_bytes(KEY)
        key.chmod(0o600)
        context["args"][context["args"].index("--key-file") + 1] = str(key)
    code, _, sender, _ = run_operator(context, monkeypatch)
    assert code == 1 and not sender.calls


@pytest.mark.parametrize("branch", ["agent/te/area-slug", "agent/te/unknown/area-slug", "agent/TE/codex/area-slug",
                                    "agent/te/codex/slug", "agent/te/codex/area--slug", "agent/te/codex/area-slug/extra",
                                    "agent/te/codex/area_slug", "agent/te/codex/area-Slug", "agent/te/codex/a-" + "b" * 99,
                                    "agent/" + "a" * 17 + "/codex/area-slug"],
                         ids=["missing-runtime", "wrong-runtime", "upper-initials", "missing-area", "double-hyphen",
                              "extra-segment", "underscore", "upper-final", "long-final", "long-initials"])
def test_agent_branch_grammar_is_strict(branch):
    with pytest.raises(ValueError, match="agent branch"):
        target(head_ref=branch)


@pytest.mark.parametrize("runtime", ["claude", "codex", "mistral"])
def test_exact_runtime_branches_and_maximum_final_segment(runtime):
    assert target(head_ref=f"agent/a0/{runtime}/a-" + "b" * 98).head_ref.endswith("b" * 98)


@pytest.mark.parametrize("base", [".hidden", "main.lock", "part/.hidden", "part/main.lock", "a..b", "a//b", "a/", "a."])
def test_git_invalid_base_refs_rejected_without_transport(base):
    with pytest.raises(ValueError):
        target(base_ref=base)


@pytest.mark.parametrize("object_name,field,value", [
    ("app", "id", 18), ("app", "node_id", "WRONG_APP"), ("app", "slug", "other"),
    ("installation", "id", 24), ("installation", "app_id", 18),
    ("installation", "suspended_at", "today"), ("installation", "app_slug", "other"),
    ("bot", "id", 30), ("bot", "node_id", "WRONG_BOT"), ("bot", "login", "other[bot]"),
    ("bot", "type", "User"), ("repo", "id", 124), ("repo", "node_id", "WRONG_REPO"),
    ("repo", "full_name", "other/repo"), ("repo", "default_branch", "other"),
    ("head", "ref", "refs/heads/other"), ("base", "object", {"type": "tag", "sha": "b" * 40}),
])
def test_authenticated_destination_and_producer_before_post(object_name, field, value):
    sender = Sender()
    getattr(sender, object_name)[field] = value
    client = transport(sender)
    try:
        with pytest.raises(GitHubError):
            client.open_publisher()
            client.create(before_publish=lambda: None)
        assert not sender.posts and len(sender.mints) <= 1
    finally:
        client.close_publisher()


@pytest.mark.parametrize("change", ["overprivileged", "missing", "repositories", "repository-id", "repository-bool",
                                    "repository-node", "selection", "expiry", "malformed-token"])
def test_rejected_token_is_retained_for_revocation(change):
    sender = Sender()
    if change == "overprivileged":
        sender.envelope["permissions"]["contents"] = "write"
    elif change == "missing":
        del sender.envelope["permissions"]["pull_requests"]
    elif change == "repositories":
        sender.envelope["repositories"].append(sender.repo.copy())
    elif change.startswith("repository-"):
        field, value = {"repository-id": ("id", 124), "repository-bool": ("id", True),
                        "repository-node": ("node_id", "WRONG_REPO")}[change]
        sender.envelope["repositories"][0][field] = value
    elif change == "selection":
        sender.envelope["repository_selection"] = "all"
    elif change == "expiry":
        sender.envelope["expires_at"] = "yesterday"
    else:
        sender.envelope["token"] = "bad\ntoken"
    client = transport(sender)
    with pytest.raises(GitHubError):
        client.open_publisher()
    client.close_publisher()
    assert not sender.posts and len(sender.mints) == 1
    assert client.cleanup_state == ("uncertain" if change == "malformed-token" else "completed")
    if change != "malformed-token":
        assert sender.calls[-1][:2] == ("DELETE", "/installation/token")


@pytest.mark.parametrize("change", ["intent", "body", "key", "identical-replacement", "local-head", "remote-config", "parent-metadata"])
def test_prepost_reread_rejects_authentication_time_changes(context, monkeypatch, change):
    sender = Sender(context["target"])
    def during_authentication():
        if change in {"intent", "body", "key"}:
            path = context[{"intent": "record", "body": "body", "key": "key"}[change]]
            path.write_bytes(path.read_bytes() + b" ")
        elif change == "identical-replacement":
            path = context["body"]
            data = path.read_bytes()
            path.unlink()
            path.write_bytes(data)
        elif change == "local-head":
            _git(context["repo"], "commit", "--allow-empty", "-qm", "move")
        elif change == "remote-config":
            _git(context["repo"], "remote", "set-url", "origin", "https://github.com/other/repo.git")
        else:
            context["body"].parent.chmod(0o750)
        return sender.bot
    sender.overrides[("GET", "/users/coordinator%5Bbot%5D")] = during_authentication
    code, receipt, sender, _ = run_operator(context, monkeypatch, sender)
    assert code == 1 and receipt["publication"] == "not_attempted" and not sender.posts
    assert receipt["cleanup"] == "completed"


@pytest.mark.parametrize("which", ["head", "base"])
def test_remote_movement_before_creation_makes_zero_posts(which):
    sender = Sender()
    getattr(sender, which)["object"]["sha"] = "d" * 40
    client = transport(sender)
    try:
        client.open_publisher()
        with pytest.raises(GitHubError, match="target_moved"):
            client.create(before_publish=lambda: pytest.fail("must refuse first"))
        assert client.tuple_state == "stale" and not sender.posts
    finally:
        client.close_publisher()


@pytest.mark.parametrize("which", ["head", "base"])
def test_remote_movement_after_post_preserves_confirmed_identity(context, monkeypatch, which):
    sender = Sender(context["target"])
    def post():
        getattr(sender, which)["object"]["sha"] = "d" * 40
        return sender.pr
    sender.overrides[("POST", "/repos/owner/repo/pulls")] = post
    code, receipt, sender, _ = run_operator(context, monkeypatch, sender)
    assert code == 1 and receipt["publication"] == "confirmed" and receipt["tuple"] == "stale"
    assert receipt["observed_pr"]["number"] == 41 and len(sender.posts) == 1


def test_transient_creation_time_move_then_restore_fails_post_head_check(context, monkeypatch):
    sender = Sender(context["target"])
    wrong_creation = deepcopy(sender.pr)
    wrong_creation["head"]["sha"] = "d" * 40
    sender.overrides[("POST", "/repos/owner/repo/pulls")] = wrong_creation
    # The readback and both live refs are already restored. Only the POST head
    # check distinguishes this PR, which was created against the wrong commit.
    code, receipt, sender, _ = run_operator(context, monkeypatch, sender)
    assert code == 1 and receipt["publication"] == "uncertain" and receipt["tuple"] == "stale"
    assert receipt["observed_pr"]["number"] == 41 and len(sender.posts) == 1


@pytest.mark.parametrize("stage", ["post", "readback"])
@pytest.mark.parametrize("field,value", [
    ("title", "different"), ("body", "different"), ("draft", False), ("draft", 1),
    ("id", True), ("number", 42), ("node_id", "WRONG_NODE"),
    ("url", "https://attacker.invalid"), ("html_url", "https://attacker.invalid"),
    ("user", {"id": 29, "node_id": "BOT_029", "login": "coordinator[bot]", "type": "User"}),
    ("head", None),
])
def test_post_and_readback_validate_identity_producer_and_content(stage, field, value):
    sender = Sender()
    wrong = deepcopy(sender.pr)
    wrong[field] = value
    if stage == "post" and field == "node_id":
        # Initial POST node identity is learned, then must agree with readback.
        assert wrong["node_id"] != sender.pr["node_id"]
    route = ("POST", "/repos/owner/repo/pulls") if stage == "post" else ("GET", "/repos/owner/repo/pulls/41")
    sender.overrides[route] = wrong
    client = transport(sender)
    try:
        client.open_publisher()
        with pytest.raises(GitHubError):
            client.create(before_publish=lambda: None)
        assert client.publication_state == "uncertain" and len(sender.posts) == 1
        if stage == "readback":
            assert client.observed_pr["number"] == 41 and client.observed_pr["id"] == 991
    finally:
        client.close_publisher()


@pytest.mark.parametrize("side,field,value", [
    ("head", "repo", {"id": 999, "node_id": "FORK_999", "full_name": "fork/repo"}),
    ("base", "repo", {"id": 999, "node_id": "OTHER_999", "full_name": "other/repo"}),
    ("head", "ref", "agent/te/codex/other-head"), ("head", "sha", "d" * 40),
    ("base", "ref", "other"),
])
def test_forks_and_changed_pr_refs_cannot_confirm(side, field, value):
    sender = Sender()
    wrong = deepcopy(sender.pr)
    wrong[side][field] = value
    sender.overrides[("GET", "/repos/owner/repo/pulls/41")] = wrong
    client = transport(sender)
    try:
        client.open_publisher()
        with pytest.raises(GitHubError):
            client.create(before_publish=lambda: None)
        assert client.publication_state == "uncertain" and len(sender.posts) == 1
    finally:
        client.close_publisher()


@pytest.mark.parametrize("response", [TimeoutError(TOKEN), b"{broken", {}, b"[]"],
                         ids=["timeout", "broken-json", "missing-fields", "nonobject"])
def test_lost_post_response_is_uncertain_never_retried(context, monkeypatch, response):
    sender = Sender(context["target"])
    sender.overrides[("POST", "/repos/owner/repo/pulls")] = response
    code, receipt, sender, client = run_operator(context, monkeypatch, sender)
    assert code == 1 and receipt["publication"] == "uncertain" and len(sender.posts) == 1
    with pytest.raises(GitHubError, match="already_attempted"):
        client.create(before_publish=lambda: None)
    assert len(sender.posts) == 1 and len(sender.mints) == 1


def test_lost_mint_response_never_reports_completed_cleanup(context, monkeypatch):
    sender = Sender(context["target"])
    sender.overrides[("POST", "/app/installations/23/access_tokens")] = TimeoutError(TOKEN)
    code, receipt, sender, _ = run_operator(context, monkeypatch, sender)
    assert code == 1 and receipt["publication"] == "not_attempted" and receipt["cleanup"] == "uncertain"
    assert not sender.posts and len(sender.mints) == 1


@pytest.mark.parametrize("error,expected", [(TimeoutError(TOKEN), "uncertain"),
                                          (GitHubError("github_permission_denied"), "failed")])
def test_cleanup_failure_cannot_erase_confirmed_publication(context, monkeypatch, error, expected):
    sender = Sender(context["target"])
    sender.overrides[("DELETE", "/installation/token")] = error
    code, receipt, sender, _ = run_operator(context, monkeypatch, sender)
    assert code == 1 and receipt["publication"] == "confirmed" and receipt["tuple"] == "current"
    assert receipt["cleanup"] == expected and receipt["observed_pr"]["number"] == 41
    assert len(sender.posts) == 1


def test_observe_moved_tuple_has_identity_but_no_attribution_or_post(context, monkeypatch):
    sender = Sender(context["target"])
    sender.base["object"]["sha"] = "d" * 40
    code, receipt, sender, _ = run_operator(context, monkeypatch, sender, observe=True)
    assert code == 1 and receipt["publication"] == "observed" and receipt["tuple"] == "stale"
    assert receipt["creator_attribution"] == "not_established" and not sender.posts


@pytest.mark.parametrize("method,path,body", [
    ("GET", "/repos/owner/repo", None), ("POST", "/repos/owner/repo/pulls", {"issue": 1}),
    ("POST", "/repos/owner/repo/issues/41/comments", {"body": "wrong"}),
    ("PATCH", "/repos/owner/repo/pulls/41", {"title": "wrong"}),
    ("POST", "/repos/owner/repo/pulls/41/reviews", {}),
    ("POST", "/repos/owner/repo/issues/41/labels", {}),
    ("POST", "/repos/owner/repo/check-runs", {}), ("POST", "/repos/owner/repo/git/refs", {}),
    ("POST", "/repos/owner/repo/actions/workflows/test/dispatches", {}),
    ("PUT", "/repos/owner/repo/pulls/41/merge", {}),
])
def test_generic_requests_and_mutations_denied_before_network(method, path, body):
    sender = Sender()
    client = transport(sender)
    with pytest.raises(GitHubError, match="not_allowed"):
        client.request(method, path, body=body)
    assert sender.calls == []


@pytest.mark.parametrize("method,path,body", [
    ("GET", "/repos/owner/repo/git/ref/heads/main", None),
    ("GET", "/repos/owner/repo/git/commits/" + "a" * 40, None),
    ("POST", "/repos/owner/repo/git/refs", {
        "ref": "refs/heads/agentic-integration/probe", "sha": "a" * 40,
    }),
])
def test_open_publisher_cannot_use_integration_allowlist(method, path, body):
    # Valid integration requests must be rejected by the PR profile guard,
    # not merely by a later path/body check that also rejects malformed input.
    sender = Sender()
    client = transport(sender)
    client.open_publisher()
    before = list(sender.calls)
    try:
        with pytest.raises(GitHubError, match="not_allowed"):
            client.request(method, path, body=body)
        assert sender.calls == before
    finally:
        client.close_publisher()


def test_inherited_authority_and_refresh_denied_before_network():
    sender = Sender()
    client = transport(sender)
    operations = [
        lambda: client.mint_claim_authority_token(),
        lambda: client._installation_credentials(),
        lambda: client._exchange_installation_token(NOW),
        lambda: client.compare_and_swap_protected_ref(before_sha="a" * 40, after_sha="b" * 40),
        lambda: client.effect_comment_page(41, 1),
        lambda: client.require_effect_binding(owner="owner", repository="repo", repository_id=123,
                                              repository_node_id="REPO_123", publisher_app_id=17),
    ]
    for operation in operations:
        with pytest.raises(GitHubError):
            operation()
    assert sender.calls == []


@pytest.mark.parametrize("path", ["/app", "/repos/other/repo", "/repos/owner/repo/pulls/41",
                                  "/repos/owner/repo/git/ref/heads/other", "/repos/owner/repo?x=1"])
def test_fixed_read_allowlist_refuses_arbitrary_paths(path):
    sender = Sender()
    client = transport(sender)
    with pytest.raises(GitHubError, match="not_allowed"):
        client._pr_get(path)
    assert sender.calls == []


def test_default_sender_ignores_ambient_network_environment(monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://attacker.invalid")
    monkeypatch.setenv("SSL_CERT_FILE", "/attacker.pem")
    client = OperatorPRTransport(target(), BODY, private_key_pem=KEY)
    try:
        assert isinstance(client._sender, BoundedGitHubSender)
        assert client._sender.inherit_network_environment is False
    finally:
        client.close()


def test_expired_token_and_reopen_do_not_refresh():
    sender = Sender()
    client = transport(sender)
    client.open_publisher()
    client._clock = lambda: NOW + 3601
    with pytest.raises(GitHubError, match="token_unavailable"):
        client.create(before_publish=lambda: None)
    with pytest.raises(GitHubError, match="already_started"):
        client.open_publisher()
    client.close_publisher()
    assert len(sender.mints) == 1 and not sender.posts


def test_real_verified_context_exception_not_silently_bypassed(context):
    _git(context["repo"], "config", "core.hooksPath", "/attacker")
    with pytest.raises(VerifiedContextError):
        command._inputs(command.parse_arguments(context["args"]))


def test_cli_success_uses_real_inputs_and_only_explicit_key(context, monkeypatch, capsys):
    sender = Sender(context["target"])
    client = transport(sender)
    captured = []
    def factory(selected, body, *, private_key_pem):
        captured.append((selected, body, private_key_pem))
        return client
    monkeypatch.setattr(command, "OperatorPRTransport", factory)
    for name, value in {"GH_TOKEN": "ambient-token", "GITHUB_TOKEN": "ambient-token",
                        "AGENTIC_GITHUB_APP_PRIVATE_KEY_FILE": "/ambient/key.pem",
                        "AGENTIC_GITHUB_APP_ID": "999"}.items():
        monkeypatch.setenv(name, value)
    assert command.main(context["args"]) == 0
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["publication"] == "confirmed"
    assert captured == [(context["target"], BODY, KEY)]
    assert all(header["Authorization"] in {"Bearer jwt-synthetic-secret", "Bearer " + TOKEN}
               for header in sender.headers)


@pytest.mark.parametrize("attack", ["redirect", "wrong-origin", "http-error", "oversize", "bad-headers"])
def test_http_envelope_failures_cannot_post_or_leak_secrets(attack):
    sender = Sender()
    url = GITHUB_API_ORIGIN + "/app"
    response = {
        "redirect": HTTPResponse(302, {"Location": "https://attacker.invalid"}, b"{}", url),
        "wrong-origin": HTTPResponse(200, {}, json.dumps(sender.app).encode(), "https://attacker.invalid/app"),
        "http-error": HTTPResponse(403, {}, TOKEN.encode(), url),
        "oversize": HTTPResponse(200, {}, b"x" * (1024 * 1024 + 1), url),
        "bad-headers": HTTPResponse(200, {"bad": 1}, b"{}", url),
    }[attack]
    sender.overrides[("GET", "/app")] = response
    client = transport(sender)
    with pytest.raises(GitHubError) as failure:
        client.open_publisher()
    assert TOKEN not in str(failure.value)
    assert not sender.posts and not sender.mints
    client.close_publisher()


def test_single_mint_and_post_after_success_even_if_object_reused():
    sender = Sender()
    client = transport(sender)
    try:
        client.open_publisher()
        client.create(before_publish=lambda: None)
        with pytest.raises(GitHubError):
            client.create(before_publish=lambda: None)
        with pytest.raises(GitHubError):
            client.observe(41)
        with pytest.raises(GitHubError):
            client.open_publisher()
        assert len(sender.mints) == len(sender.posts) == 1
    finally:
        client.close_publisher()


def test_generic_mutation_remains_denied_with_valid_token():
    sender = Sender()
    client = transport(sender)
    try:
        client.open_publisher()
        before = list(sender.calls)
        for method, path, body in [
            ("POST", "/repos/owner/repo/pulls", {"head": target().head_ref, "base": "main", "title": "wrong"}),
            ("PUT", "/repos/owner/repo/pulls/41/merge", {}),
            ("POST", "/repos/owner/repo/issues/41/comments", {"body": "wrong"}),
        ]:
            with pytest.raises(GitHubError, match="not_allowed"):
                client.request(method, path, body=body)
        assert sender.calls == before
    finally:
        client.close_publisher()


@pytest.mark.parametrize("field,value", [("id", True), ("number", True), ("draft", "true"),
                                       ("state", "unknown"), ("merged", 0)])
def test_observe_validates_response_schema_and_never_creates(field, value):
    sender = Sender()
    sender.pr[field] = value
    client = transport(sender)
    try:
        client.open_publisher()
        with pytest.raises(GitHubError):
            client.observe(41)
        assert not sender.posts
    finally:
        client.close_publisher()


def test_real_synthetic_rsa_key_signs_expected_app_claims():
    import jwt
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = private.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                               serialization.NoEncryption())
    sender = Sender()
    client = OperatorPRTransport(target(), BODY, private_key_pem=pem, sender=sender, clock=lambda: NOW)
    try:
        client.open_publisher()
        bearer = sender.headers[0]["Authorization"].removeprefix("Bearer ")
        claims = jwt.decode(bearer, private.public_key(), algorithms=["RS256"],
                            options={"verify_exp": False, "verify_iat": False})
        assert claims == {"iat": int(NOW) - 60, "exp": int(NOW) + 540, "iss": "17"}
        assert len(sender.mints) == 1
    finally:
        client.close_publisher()
