"""Coordination authorship — post ledger PRs and comments as the Coordinator app.

Task 0010.  Agent sessions historically posted coordination pull requests and
comments through the human's ``gh`` OAuth token, so GitHub recorded the human
as author.  That misattributes agent work (Co-Authored-By trailers only exist
for commits) and blocks the human from using GitHub's Approve button on PRs
they nominally authored — the root of the SHA-comment approval fallback.

These commands route the two authorship operations through the
``coordination-author`` access profile of :class:`GitHubAppTransport`, whose
endpoint allowlist permits exactly ``POST …/pulls`` (head restricted to
``agent/*`` branches, base restricted to the protected branch) and
``POST …/issues/{n}/comments``.  The app credential is read from the same
environment contract as ``app-ids.env``:

- ``AGENTIC_GITHUB_APP_ID``
- ``AGENTIC_GITHUB_APP_PRIVATE_KEY_FILE``
- ``AGENTIC_GITHUB_INSTALLATION_ID``

The transport's boundary is preserved: no caller obtains the token, and this
profile can say things — never merge, approve, or change git state.

Task 0081 adds ``author update-branch``, which brings an agent PR current with
its protected base through GitHub's update-branch endpoint under the separate
``pull-branch-update`` profile. The update commit is authored by the
Coordinator bot, so it adds no vendor attribution and leaves the other runtime
eligible as the cross-vendor reviewer. See ``docs/pr-branch-update.md``.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import quote

import typer

from agentic_task import pull_integration as _integration
from agentic_task.github_app import (
    GitHubAppTransport, PullBranchUpdateResult, PullBranchUpdateTarget,
    PullBranchUpdateTransport,
)
from agentic_task.github_integration import GitHubError

authorship_app = typer.Typer(
    name="author",
    help=(
        "Post coordination pull requests and comments as the Coordinator "
        "GitHub App instead of the human's CLI token."
    ),
    no_args_is_help=True,
    add_completion=False,
)


def _credentials() -> tuple[str, int, bytes]:
    app_id = os.environ.get("AGENTIC_GITHUB_APP_ID", "")
    key_file = os.environ.get("AGENTIC_GITHUB_APP_PRIVATE_KEY_FILE", "")
    installation = os.environ.get("AGENTIC_GITHUB_INSTALLATION_ID", "")
    missing = [
        name
        for name, value in (
            ("AGENTIC_GITHUB_APP_ID", app_id),
            ("AGENTIC_GITHUB_APP_PRIVATE_KEY_FILE", key_file),
            ("AGENTIC_GITHUB_INSTALLATION_ID", installation),
        )
        if not value
    ]
    if missing:
        typer.echo(
            json.dumps({"error": "missing coordination credential environment", "missing": missing}),
            err=True,
        )
        raise typer.Exit(2)
    if not installation.isdecimal():
        typer.echo(json.dumps({"error": "AGENTIC_GITHUB_INSTALLATION_ID must be decimal"}), err=True)
        raise typer.Exit(2)
    try:
        private_key = Path(key_file).read_bytes()
    except OSError as exc:
        typer.echo(json.dumps({"error": f"cannot read private key file: {exc}"}), err=True)
        raise typer.Exit(2) from exc
    return app_id, int(installation), private_key


def _transport(owner: str, repository: str, repository_id: int, base: str) -> GitHubAppTransport:
    app_id, installation, private_key = _credentials()
    return GitHubAppTransport(
        owner=owner,
        repository=repository,
        repository_id=repository_id,
        protected_branch=base,
        app_id=app_id,
        installation_id=int(installation),
        private_key_pem=private_key,
        access_profile="coordination-author",
    )


def _read_body(body: str | None, body_file: Path | None) -> str:
    if (body is None) == (body_file is None):
        typer.echo(json.dumps({"error": "provide exactly one of --body or --body-file"}), err=True)
        raise typer.Exit(2)
    if body is not None:
        return body
    assert body_file is not None
    return body_file.read_text(encoding="utf-8")


@authorship_app.command("pr")
def author_pull_request(
    owner: str = typer.Option(..., "--owner", help="Repository owner."),
    repository: str = typer.Option(..., "--repo", help="Repository name."),
    repository_id: int = typer.Option(
        ..., "--repo-id", help="Numeric repository id the installation token is bound to."
    ),
    title: str = typer.Option(..., "--title", help="Pull request title."),
    head: str = typer.Option(..., "--head", help="Head branch; must be an agent/* branch."),
    base: str = typer.Option("main", "--base", help="Base (protected) branch."),
    body: str | None = typer.Option(None, "--body", help="Pull request body text."),
    body_file: Path | None = typer.Option(
        None, "--body-file", exists=True, dir_okay=False, help="Read the body from a file."
    ),
) -> None:
    """Open a coordination pull request authored by the Coordinator app."""
    text = _read_body(body, body_file)
    transport = _transport(owner, repository, repository_id, base)
    try:
        response = transport.request(
            "POST",
            f"/repos/{owner}/{repository}/pulls",
            body={"title": title, "head": head, "base": base, "body": text},
        )
    except GitHubError as exc:
        typer.echo(json.dumps({"error": str(exc)}), err=True)
        raise typer.Exit(1) from exc
    typer.echo(
        json.dumps(
            {"number": response.get("number"), "url": response.get("html_url")},
            sort_keys=True,
        )
    )


@authorship_app.command("comment")
def author_comment(
    owner: str = typer.Option(..., "--owner", help="Repository owner."),
    repository: str = typer.Option(..., "--repo", help="Repository name."),
    repository_id: int = typer.Option(
        ..., "--repo-id", help="Numeric repository id the installation token is bound to."
    ),
    issue: int = typer.Option(..., "--issue", min=1, help="Issue or pull request number."),
    base: str = typer.Option("main", "--base", help="Base (protected) branch."),
    body: str | None = typer.Option(None, "--body", help="Comment body text."),
    body_file: Path | None = typer.Option(
        None, "--body-file", exists=True, dir_okay=False, help="Read the body from a file."
    ),
) -> None:
    """Post an issue or PR comment authored by the Coordinator app."""
    text = _read_body(body, body_file)
    transport = _transport(owner, repository, repository_id, base)
    try:
        response = transport.request(
            "POST",
            f"/repos/{owner}/{repository}/issues/{issue}/comments",
            body={"body": text},
        )
    except GitHubError as exc:
        typer.echo(json.dumps({"error": str(exc)}), err=True)
        raise typer.Exit(1) from exc
    typer.echo(json.dumps({"id": response.get("id"), "url": response.get("html_url")}, sort_keys=True))


_SHA = re.compile(r"[0-9a-f]{40}")


def _branch_update_target(
    owner: str, repository: str, repository_id: int, pull: int, expected_head: str,
    base: str, app_id: int, installation_id: int,
) -> PullBranchUpdateTarget:
    """Bind the operator's tuple to live identities, as ``integrate`` does.

    These read-only ``gh`` reads are plumbing, not authority. The transport
    re-verifies every identifier, the live head and base, the default branch
    and its protection under App authentication before its single write.
    """
    require = _integration._require
    slug = f"{owner}/{repository}"
    repo = _integration._gh_read(["api", f"repos/{slug}", "--jq", "{id:.id,node_id:.node_id}"])
    require(isinstance(repo, Mapping) and repo.get("id") == repository_id,
            "--repo-id does not match the repository")
    pr = _integration._gh_read([
        "pr", "view", str(pull), "--repo", slug, "--json",
        "id,number,headRefName,headRefOid,baseRefName,state",
    ])
    require(isinstance(pr, Mapping) and pr.get("number") == pull,
            "pull request read did not return the requested number")
    require(pr.get("state") == "OPEN", "pull request is not open")
    require(pr.get("headRefOid") == expected_head, "live head differs from --expected-head")
    require(pr.get("baseRefName") == base, "live base branch differs from --base")
    ref = _integration._gh_read([
        "api", f"repos/{slug}/git/ref/heads/{quote(base, safe='')}",
        "--jq", "{type:.object.type,sha:.object.sha}",
    ])
    require(isinstance(ref, Mapping) and ref.get("type") == "commit"
            and isinstance(ref.get("sha"), str) and _SHA.fullmatch(ref["sha"]),
            "base branch did not resolve to a commit")
    bot = _integration._gh_read([
        "api", f"users/{_integration._BOT_LOGIN}", "--jq", "{id:.id,node_id:.node_id}",
    ])
    require(isinstance(bot, Mapping), "Coordinator bot user is unreadable")
    # GET /app needs the App JWT; a comment the App authored on this PR carries
    # the same identity, and the transport re-verifies it against GET /app.
    app = _integration._app_from_comments(slug, pull, app_id)
    return PullBranchUpdateTarget(
        owner=owner, repository=repository,
        repository_id=repository_id, repository_node_id=str(repo["node_id"]),
        pr_number=pull, pr_node_id=str(pr["id"]),
        head_ref=str(pr["headRefName"]), head_sha=expected_head,
        base_ref=base, base_sha=str(ref["sha"]),
        app_id=app_id, app_node_id=str(app["node_id"]),
        app_slug=_integration._COORDINATOR_SLUG, installation_id=installation_id,
        bot_id=int(bot["id"]), bot_node_id=str(bot["node_id"]),
    )


def _emit_update(pull: int, expected_head: str, result: PullBranchUpdateResult,
                 cleanup_state: str) -> None:
    payload: dict[str, Any] = {
        "outcome": result.outcome, "pull": pull, "expected_head": expected_head,
        "new_head": result.new_head_sha,
        "parents": list(result.parents) if result.parents is not None else None,
        "cleanup_state": cleanup_state, "reason": result.reason,
    }
    typer.echo(json.dumps(payload, sort_keys=True))
    raise typer.Exit(0 if result.outcome == "confirmed" else 1)


@authorship_app.command("update-branch")
def author_update_branch(
    owner: str = typer.Option(..., "--owner", help="Repository owner."),
    repository: str = typer.Option(..., "--repo", help="Repository name."),
    repository_id: int = typer.Option(
        ..., "--repo-id", help="Numeric repository id the installation token is bound to."
    ),
    pull: int = typer.Option(..., "--pull", min=1, help="Pull request number."),
    expected_head: str = typer.Option(
        ..., "--expected-head", help="Full 40-hex head SHA the update must start from."
    ),
    base: str = typer.Option("main", "--base", help="Protected default branch to follow."),
) -> None:
    """Bring an agent PR current with its base as the Coordinator app.

    Prints one JSON line. Exits 0 only when the update commit is confirmed
    (parents are the expected head and live base, author is the bot); 1 when
    refused or uncertain; 2 on usage or configuration errors.
    """
    if not _SHA.fullmatch(expected_head):
        typer.echo(json.dumps({"error": "--expected-head must be a full 40-hex SHA"}), err=True)
        raise typer.Exit(2)
    app_id, installation, private_key = _credentials()
    if not app_id.isdecimal():
        typer.echo(json.dumps({"error": "AGENTIC_GITHUB_APP_ID must be decimal"}), err=True)
        raise typer.Exit(2)
    try:
        target = _branch_update_target(
            owner, repository, repository_id, pull, expected_head, base,
            int(app_id), installation,
        )
    except _integration.IntegrationRefused as error:
        _emit_update(pull, expected_head,
                     PullBranchUpdateResult("refused", None, None, str(error)), "not_needed")
    except (ValueError, KeyError, TypeError, OSError) as error:
        _emit_update(pull, expected_head, PullBranchUpdateResult(
            "refused", None, None, f"target binding failed: {type(error).__name__}: {error}",
        ), "not_needed")
    transport = PullBranchUpdateTransport(target, private_key_pem=private_key)
    result = PullBranchUpdateResult("refused", None, None, "not_started")
    try:
        transport.open_publisher()
        result = transport.update()
    except GitHubError as error:
        result = PullBranchUpdateResult(
            "uncertain" if transport.update_attempted else "refused", None, None, error.code,
        )
    finally:
        try:
            transport.close_publisher()
        except Exception:  # noqa: BLE001 - cleanup_state records the failure
            pass
    _emit_update(pull, expected_head, result, transport.cleanup_state)
