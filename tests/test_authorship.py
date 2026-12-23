"""Tests for the `agentic-task author` commands (task 0010).

The transport itself is covered in test_github_app.py; these tests pin the
CLI contract: environment credential resolution, body sourcing, the exact
request the command issues, and that failures exit non-zero with JSON on
stderr. GitHubAppTransport is stubbed — no network.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Mapping

import pytest
from typer.testing import CliRunner

import agentic_task.authorship as authorship
from agentic_task.cli import app
from agentic_task.github_integration import GitHubError

runner = CliRunner()


class StubTransport:
    instances: list["StubTransport"] = []

    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs
        self.requests: list[tuple[str, str, Mapping[str, Any] | None]] = []
        StubTransport.instances.append(self)

    def request(
        self, method: str, path: str, *, body: Mapping[str, Any] | None = None
    ) -> Mapping[str, Any]:
        self.requests.append((method, path, body))
        if path.endswith("/pulls"):
            return {"number": 24, "html_url": "https://example.invalid/pr/24"}
        return {"id": 9, "html_url": "https://example.invalid/c/9"}


@pytest.fixture()
def app_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    key = tmp_path / "coordinator.pem"
    key.write_text("-----BEGIN PRIVATE KEY-----\nstub\n-----END PRIVATE KEY-----\n")
    monkeypatch.setenv("AGENTIC_GITHUB_APP_ID", "4761928")
    monkeypatch.setenv("AGENTIC_GITHUB_APP_PRIVATE_KEY_FILE", str(key))
    monkeypatch.setenv("AGENTIC_GITHUB_INSTALLATION_ID", "157524445")
    monkeypatch.setattr(authorship, "GitHubAppTransport", StubTransport)
    StubTransport.instances.clear()
    return key


def _pr_args(*extra: str) -> list[str]:
    return [
        "author",
        "pr",
        "--owner",
        "TobiasEdman",
        "--repo",
        "multi-agentic",
        "--repo-id",
        "1042",
        "--title",
        "task 0010: completed",
        "--head",
        "agent/te/claude/coordination-author",
        *extra,
    ]


def test_author_pr_posts_exact_body(app_env: Path) -> None:
    result = runner.invoke(app, _pr_args("--body", "Ledger reconciliation."))
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == {
        "number": 24,
        "url": "https://example.invalid/pr/24",
    }
    (transport,) = StubTransport.instances
    assert transport.kwargs["access_profile"] == "coordination-author"
    assert transport.kwargs["installation_id"] == 157524445
    assert transport.kwargs["protected_branch"] == "main"
    assert transport.requests == [
        (
            "POST",
            "/repos/TobiasEdman/multi-agentic/pulls",
            {
                "title": "task 0010: completed",
                "head": "agent/te/claude/coordination-author",
                "base": "main",
                "body": "Ledger reconciliation.",
            },
        )
    ]


def test_author_pr_reads_body_file(app_env: Path, tmp_path: Path) -> None:
    body_file = tmp_path / "body.md"
    body_file.write_text("From a file.", encoding="utf-8")
    result = runner.invoke(app, _pr_args("--body-file", str(body_file)))
    assert result.exit_code == 0, result.output
    (transport,) = StubTransport.instances
    assert transport.requests[0][2]["body"] == "From a file."


def test_author_pr_requires_exactly_one_body_source(app_env: Path, tmp_path: Path) -> None:
    body_file = tmp_path / "body.md"
    body_file.write_text("x", encoding="utf-8")
    both = runner.invoke(app, _pr_args("--body", "x", "--body-file", str(body_file)))
    neither = runner.invoke(app, _pr_args())
    assert both.exit_code == 2
    assert neither.exit_code == 2
    assert "exactly one" in both.output
    assert StubTransport.instances == []


def test_author_pr_missing_environment_lists_names(
    app_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("AGENTIC_GITHUB_APP_ID")
    monkeypatch.delenv("AGENTIC_GITHUB_INSTALLATION_ID")
    result = runner.invoke(app, _pr_args("--body", "x"))
    assert result.exit_code == 2
    payload = json.loads(result.output.strip().splitlines()[-1])
    assert payload["missing"] == [
        "AGENTIC_GITHUB_APP_ID",
        "AGENTIC_GITHUB_INSTALLATION_ID",
    ]


def test_author_pr_transport_error_exits_one(app_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    class RefusingTransport(StubTransport):
        def request(self, *args: Any, **kwargs: Any) -> Mapping[str, Any]:
            raise GitHubError("github_request_not_allowed")

    monkeypatch.setattr(authorship, "GitHubAppTransport", RefusingTransport)
    result = runner.invoke(app, _pr_args("--body", "x"))
    assert result.exit_code == 1
    assert "github_request_not_allowed" in result.output


def test_author_comment_posts_to_issue(app_env: Path) -> None:
    result = runner.invoke(
        app,
        [
            "author",
            "comment",
            "--owner",
            "TobiasEdman",
            "--repo",
            "multi-agentic",
            "--repo-id",
            "1042",
            "--issue",
            "24",
            "--body",
            "Coordination note.",
        ],
    )
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == {"id": 9, "url": "https://example.invalid/c/9"}
    (transport,) = StubTransport.instances
    assert transport.requests == [
        (
            "POST",
            "/repos/TobiasEdman/multi-agentic/issues/24/comments",
            {"body": "Coordination note."},
        )
    ]


# --- author update-branch (task 0081) --------------------------------------

import agentic_task.pull_integration as pull_integration  # noqa: E402
from agentic_task.github_app import PullBranchUpdateTransport  # noqa: E402
from test_coordinator_comment import NOW  # noqa: E402
from test_pull_branch_update import (  # noqa: E402
    BASE, HEAD, NEW_HEAD, PUT_PATH, PollClock, Sender,
)


def _gh_responses() -> dict[str, Any]:
    return {
        "api repos/owner/repo --jq": {"id": 123, "node_id": "REPO_123"},
        "pr view 41": {
            "id": "PR_041", "number": 41, "headRefName": "agent/te/codex/comment",
            "headRefOid": HEAD, "baseRefName": "main", "state": "OPEN",
        },
        "api repos/owner/repo/git/ref/heads/main": {"type": "commit", "sha": BASE},
        "api users/coordinator[bot]": {"id": 29, "node_id": "BOT_029"},
        "app_comments": [
            {"id": 17, "node_id": "APP_017", "slug": "coordinator"},
        ],
    }


@pytest.fixture()
def update_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    key = tmp_path / "coordinator.pem"
    key.write_text("synthetic\n")
    monkeypatch.setenv("AGENTIC_GITHUB_APP_ID", "17")
    monkeypatch.setenv("AGENTIC_GITHUB_APP_PRIVATE_KEY_FILE", str(key))
    monkeypatch.setenv("AGENTIC_GITHUB_INSTALLATION_ID", "23")
    monkeypatch.setattr(pull_integration, "_COORDINATOR_SLUG", "coordinator")
    monkeypatch.setattr(pull_integration, "_BOT_LOGIN", "coordinator[bot]")
    responses = _gh_responses()
    reads: list[list[str]] = []

    def gh_read(args: list[str], *, timeout: int = 30) -> Any:
        reads.append(args)
        joined = " ".join(args)
        assert "/comments" not in joined, "comments are read with every page, not here"
        for prefix, value in responses.items():
            if joined.startswith(prefix):
                return value
        raise AssertionError(f"unexpected gh read: {joined}")

    def comments(path: str) -> list[dict[str, Any]]:
        assert path == "repos/owner/repo/issues/41/comments", path
        return [{"performed_via_github_app": entry}
                for entry in responses["app_comments"]]

    monkeypatch.setattr(pull_integration, "_gh_read", gh_read)
    monkeypatch.setattr(pull_integration.cp, "_gh_json_all", comments)
    sender = Sender()
    clock = PollClock()
    built: list[PullBranchUpdateTransport] = []

    def factory(target: Any, *, private_key_pem: bytes) -> PullBranchUpdateTransport:
        assert private_key_pem == b"synthetic\n"
        transport = PullBranchUpdateTransport(
            target, private_key_pem=private_key_pem, sender=sender,
            jwt_encoder=lambda *_: "jwt-test", clock=lambda: NOW,
            poll_clock=clock, sleep=clock.sleep,
        )
        built.append(transport)
        return transport

    monkeypatch.setattr(authorship, "PullBranchUpdateTransport", factory)
    return {"sender": sender, "responses": responses, "reads": reads, "built": built,
            "clock": clock}


def _update_args(*extra: str) -> list[str]:
    return ["author", "update-branch", "--owner", "owner", "--repo", "repo",
            "--repo-id", "123", "--pull", "41", "--expected-head", HEAD, *extra]


def _line(result: Any) -> dict[str, Any]:
    lines = result.stdout.strip().splitlines()
    assert len(lines) == 1, result.stdout
    return json.loads(lines[0])


def test_update_branch_confirmed_prints_one_json_line_and_exits_zero(update_env) -> None:
    result = runner.invoke(app, _update_args())
    assert result.exit_code == 0, result.output
    assert _line(result) == {
        "outcome": "confirmed", "pull": 41, "expected_head": HEAD, "new_head": NEW_HEAD,
        "parents": [HEAD, BASE], "cleanup_state": "completed", "reason": None,
    }
    sender = update_env["sender"]
    assert sender.puts == [("PUT", PUT_PATH, {"expected_head_sha": HEAD})]
    assert sender.calls[-1] == ("DELETE", "/installation/token", None)
    (transport,) = update_env["built"]
    assert transport.target.base_sha == BASE and transport.target.app_node_id == "APP_017"
    assert "ghs_" not in result.output


@pytest.mark.parametrize("mutate,outcome,reason", [
    (lambda s: s.overrides.update({("PUT", PUT_PATH): (422, {"message": "mismatch"})}),
     "refused", "pull_branch_update_rejected_422"),
    (lambda s: s.branch.update(protected=False), "refused", "pull_branch_update_base_unprotected"),
    (lambda s: setattr(s, "lag", 10_000), "uncertain",
     "pull_branch_update_deadline_without_head_change"),
    (lambda s: s.commit.update(parents=[{"sha": BASE}, {"sha": HEAD}]), "uncertain",
     "pull_branch_update_parents_unexpected"),
    (lambda s: s.app.update(node_id="WRONG"), "refused", "pull_branch_update_app_mismatch"),
    (lambda s: s.overrides.update({("POST", "/app/installations/23/access_tokens"): (422, {})}),
     "refused", "pull_branch_update_permission_unavailable"),
    (lambda s: s.overrides.update({("PUT", PUT_PATH): TimeoutError("lost")}),
     "uncertain", "github_transport_failed"),
])
def test_update_branch_refusal_and_uncertainty_exit_one(update_env, mutate, outcome, reason) -> None:
    sender = update_env["sender"]
    mutate(sender)
    result = runner.invoke(app, _update_args())
    assert result.exit_code == 1, result.output
    line = _line(result)
    assert line["outcome"] == outcome and line["reason"] == reason
    assert len(sender.puts) <= 1
    minted = any(c[1].endswith("/access_tokens") and c[0] == "POST" for c in sender.calls)
    if minted and reason != "pull_branch_update_permission_unavailable":
        assert line["cleanup_state"] == "completed"
        assert sender.calls[-1] == ("DELETE", "/installation/token", None)


@pytest.mark.parametrize("key,field,value,reason", [
    ("pr view 41", "headRefOid", "e" * 40, "live head differs from --expected-head"),
    ("pr view 41", "state", "CLOSED", "pull request is not open"),
    ("pr view 41", "baseRefName", "develop", "live base branch differs from --base"),
    ("api repos/owner/repo --jq", "id", 999, "--repo-id does not match the repository"),
    ("pr view 41", "headRefName", "feature/x", "target binding failed: ValueError"),
])
def test_update_branch_discovery_refusal_mints_nothing(update_env, key, field, value, reason) -> None:
    update_env["responses"][key][field] = value
    result = runner.invoke(app, _update_args())
    assert result.exit_code == 1, result.output
    line = _line(result)
    assert line["outcome"] == "refused" and line["reason"].startswith(reason)
    assert line["cleanup_state"] == "not_needed"
    assert update_env["built"] == [] and update_env["sender"].calls == []


def test_update_branch_without_app_comment_refuses(update_env) -> None:
    update_env["responses"]["app_comments"] = []
    result = runner.invoke(app, _update_args())
    assert result.exit_code == 1
    assert _line(result)["outcome"] == "refused"
    assert update_env["sender"].calls == []


@pytest.mark.parametrize("args", [
    ["--expected-head", "abc"], ["--expected-head", HEAD.upper()], ["--pull", "0"],
])
def test_update_branch_usage_errors_exit_two(update_env, args) -> None:
    base = _update_args()
    for flag, value in zip(args[::2], args[1::2]):
        base[base.index(flag) + 1] = value
    result = runner.invoke(app, base)
    assert result.exit_code == 2
    assert update_env["sender"].calls == [] and update_env["reads"] == []


@pytest.mark.parametrize("name,value", [
    ("AGENTIC_GITHUB_APP_ID", None), ("AGENTIC_GITHUB_INSTALLATION_ID", None),
    ("AGENTIC_GITHUB_APP_PRIVATE_KEY_FILE", None),
    ("AGENTIC_GITHUB_APP_ID", "abc"), ("AGENTIC_GITHUB_INSTALLATION_ID", "x1"),
    ("AGENTIC_GITHUB_APP_PRIVATE_KEY_FILE", "/nonexistent/key.pem"),
])
def test_update_branch_configuration_errors_exit_two(
    update_env, monkeypatch: pytest.MonkeyPatch, name: str, value: str | None,
) -> None:
    if value is None:
        monkeypatch.delenv(name)
    else:
        monkeypatch.setenv(name, value)
    result = runner.invoke(app, _update_args())
    assert result.exit_code == 2
    assert update_env["sender"].calls == [] and update_env["reads"] == []


def test_update_branch_closes_transport_when_update_raises(
    update_env, monkeypatch: pytest.MonkeyPatch,
) -> None:
    closed: list[bool] = []

    class Raising:
        update_attempted = False
        cleanup_state = "not_needed"

        def __init__(self, target: Any, *, private_key_pem: bytes) -> None:
            pass

        def open_publisher(self) -> None:
            self.cleanup_state = "pending"

        def update(self) -> Any:
            self.update_attempted = True
            raise GitHubError("github_transport_failed")

        def close_publisher(self) -> None:
            closed.append(True)
            self.cleanup_state = "uncertain"
            raise GitHubError("github_transport_failed")

    monkeypatch.setattr(authorship, "PullBranchUpdateTransport", Raising)
    result = runner.invoke(app, _update_args())
    assert result.exit_code == 1
    assert closed == [True]
    line = _line(result)
    assert line["outcome"] == "uncertain" and line["cleanup_state"] == "uncertain"
