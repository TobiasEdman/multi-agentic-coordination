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
