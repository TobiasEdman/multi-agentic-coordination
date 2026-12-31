"""Prepare and check reviewer VERDICT carriers for the comms merge gate.

A reviewer runtime (for example Codex reviewing a Claude-authored PR) needs
its verdict on the PR as a comment authored by the Coordinator App, carrying
exactly one canonical ``VERDICT`` line. Publication itself is the operator
capability ``agentic-coordinator-comment``; this module produces its inputs
and checks the result. It holds no key and makes no GitHub write.

Every rule comes from ``comms_protocol``: the line is built in the gate's own
field order, parsed back with the gate's parser, validated with
``validate_verdict`` and screened with the gate's hidden-BLOCK refusal, so a
body that this module emits is one the gate can read. ``verdict check`` runs
the gate's own ``verify_durable_verdict`` against the published comment.

What this does NOT establish: that the named reviewer actually reviewed the
head. The merge gate binds that separately, by requiring the merger to
authenticate with that reviewer runtime's own App key.
"""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
from typing import Any, Iterable
from urllib.parse import quote

import typer

from agentic_task import comms_protocol as cp

COORDINATOR_APP_SLUG = "multi-agentic-coordinator"
# Attribution conventions (AGENTS.md "Attribution names the true
# contributor"): the vendor is read from the author e-mail and from
# Co-Authored-By trailers, by domain.
VENDOR_DOMAINS = {
    "anthropic.com": "claude",
    "openai.com": "codex",
    "mistral.ai": "mistral",
}
_TRAILER_RE = re.compile(r"^co-authored-by:.*<[^@>\s]+@([^>\s]+)>\s*$", re.IGNORECASE | re.MULTILINE)
_EMAIL_RE = re.compile(r"@([^>\s]+)$")
_SHA_RE = re.compile(r"[0-9a-f]{40}")
# The publisher's OperatorCommentTarget bound for every numeric id: positive and
# below 10**10, in ASCII digits.
_GITHUB_ID_RE = re.compile(r"[1-9][0-9]{0,9}")
_GITHUB_ID_FORMAT = "a positive ASCII decimal below 10**10"
_GITHUB_ID_ROLES = {
    "AGENTIC_GITHUB_APP_ID": "the Coordinator App's id",
    "AGENTIC_GITHUB_INSTALLATION_ID": "the Coordinator App's installation id",
}
_APP_ID_REMEDY = "AGENTIC_GITHUB_APP_ID must be the Coordinator App's id"
MAX_PR_COMMITS = 250

verdict_app = typer.Typer(
    name="verdict",
    help=(
        "Prepare a reviewer VERDICT for publication by agentic-coordinator-comment, "
        "and check a published one with the merge gate's own verifier."
    ),
    no_args_is_help=True,
    add_completion=False,
)


class VerdictError(ValueError):
    """A refusal; nothing was written."""


def _vendor(domain: str) -> str | None:
    domain = domain.lower()
    for suffix, runtime in VENDOR_DOMAINS.items():
        if domain == suffix or domain.endswith("." + suffix):
            return runtime
    return None


def commit_runtimes(commits: Iterable[dict]) -> set[str]:
    """Vendors with authorship evidence on any PR commit.

    Commits without agent attribution are human work and add nothing: the
    cross-vendor rule only constrains reviewers relative to agent authors.
    """
    runtimes: set[str] = set()
    for commit in commits:
        detail = commit.get("commit") if isinstance(commit, dict) else None
        if not isinstance(detail, dict):
            raise VerdictError("unreadable PR commit record")
        author = detail.get("author") or {}
        domains = [m.group(1) for m in [_EMAIL_RE.search(str(author.get("email", "")))] if m]
        domains += _TRAILER_RE.findall(str(detail.get("message", "")))
        runtimes.update(r for r in map(_vendor, domains) if r)
    return runtimes


def select_author(runtimes: set[str], reviewer: str, requested: str | None) -> str:
    """The cross-vendor rule: the reviewer differs from every agent author.

    Hygiene, not an adversarial control: attribution is text the commit
    author writes, so an author who omits or forges it is not caught here.
    Without any vendor evidence nothing can be checked, so this refuses.
    """
    if reviewer in runtimes:
        raise VerdictError(
            f"reviewer {reviewer!r} also authored commits on this PR "
            f"(authors: {sorted(runtimes)}); cross-vendor review is required"
        )
    if not runtimes:
        raise VerdictError(
            "no agent-attributed commits on this PR, so independence cannot be "
            "checked; human-authored work uses the human approval path instead"
        )
    if requested is not None:
        if requested not in runtimes:
            raise VerdictError(
                f"--author {requested!r} has no authorship evidence on this PR "
                f"(authors: {sorted(runtimes)})"
            )
        return requested
    if len(runtimes) == 1:
        return next(iter(runtimes))
    raise VerdictError(f"several agent authors {sorted(runtimes)}; choose one with --author")


def verdict_body(verdict: dict) -> str:
    """Build the canonical line and prove the gate reads back the same tuple.

    The gate accepts a carrier only when the body is that one line
    (``comms_protocol._decision_lines``): explanations go in a separate,
    ordinary comment, never in the carrier.
    """
    cp.validate_verdict({**verdict, "durable_ref": "unpublished",
                         "durable_ts": datetime.now(timezone.utc).isoformat()})
    body = (
        "VERDICT {decision} {work_object} head={head_sha} baseRefName={base_ref_name}"
        " base={base_sha} reviewer={reviewer_runtime} author={author_runtime}\n"
    ).format(**verdict)
    lines = cp._verdict_lines(body)
    if len(lines) != 1 or cp._verdict_fields(lines[0]) != {
        name: verdict[name] for name in cp._VERDICT_FIELDS
    }:
        raise VerdictError("the merge gate does not read back this VERDICT")
    cp._refuse_hidden_block(body, lines, cp._expected_verdict_key(verdict))
    return body


def _bot_login(slug: str) -> str:
    return f"{slug}[bot]"


def _live_base(repo: str, base_ref: str) -> str:
    """The live tip of the base branch, read as strictly as the gate does."""
    if not base_ref:
        raise VerdictError("unreadable base branch name")
    live = cp._gh_json(["api", f"repos/{repo}/git/ref/heads/{quote(base_ref, safe='')}"])
    target = live.get("object") if isinstance(live, dict) else None
    if (
        not isinstance(target, dict)
        or live.get("ref") != f"refs/heads/{base_ref}"
        or target.get("type") != "commit"
        or not isinstance(target.get("sha"), str)
        or not _SHA_RE.fullmatch(target["sha"])
    ):
        raise VerdictError("unreadable live base")
    return target["sha"]


def _read_pull(repo: str, number: int) -> dict:
    pull = cp._gh_json(["api", f"repos/{repo}/pulls/{number}"])
    if not isinstance(pull, dict):
        raise VerdictError("unreadable pull request")
    return pull


def parse_github_id(value: str) -> int | None:
    """A numeric GitHub id (App or installation) within the publisher's bound, else None.

    ASCII digits only: ``str.isdecimal()`` and ``int()`` also take other scripts'
    digits, and ``int()`` takes ``"1_001"`` and surrounding whitespace.
    """
    return int(value) if isinstance(value, str) and _GITHUB_ID_RE.fullmatch(value) else None


def github_id_remedy(name: str) -> str:
    """Why the id in environment variable ``name`` is refused, and what to set instead."""
    return f"{name} must be {_GITHUB_ID_ROLES[name]}, {_GITHUB_ID_FORMAT} (set {name}=<id>)"


def _configured_app_id() -> int:
    """The Coordinator App id from the ``author`` credential environment (not secret)."""
    app_id = parse_github_id(os.environ.get("AGENTIC_GITHUB_APP_ID", ""))
    if app_id is None:
        raise VerdictError(github_id_remedy("AGENTIC_GITHUB_APP_ID"))
    return app_id


def _app_of(app: Any, app_id: int) -> tuple[int, str, str] | None:
    """(id, node_id, slug) when ``performed_via_github_app`` names App ``app_id``, else None."""
    if (
        isinstance(app, dict) and type(app.get("id")) is int and app["id"] == app_id
        and isinstance(app.get("node_id"), str) and app["node_id"].strip()
        and isinstance(app.get("slug"), str) and app["slug"].strip()
    ):
        return app["id"], app["node_id"], app["slug"]
    return None


def _coordinator_app(
    repo: str, number: int, app_id: int, posted: Iterable[Any] | None = None,
) -> dict:
    """The Coordinator App's id, node id and slug, read from a comment it wrote on the PR.

    ``GET /apps/{slug}`` answers 404 to a user token when the App is private,
    and this module holds no App key. GitHub records the App on each comment
    it authored, in ``performed_via_github_app``, as ``integrate`` also reads
    it. The publisher re-verifies these values against ``GET /app`` with the
    key before it posts, so they are expected values, not a trust root.

    ``posted`` holds that field for comments the caller posted as the App and
    confirmed: dispatch gives, for each findings post, GitHub's readback of
    the comment and, when it carried one, the POST response's. A None is an
    explicit null on the comment; a post with no field at all is refused by
    dispatch before this. Every one is checked the same way, they must agree,
    and the listing, which can lag behind those POSTs, is never read: an empty
    ``posted`` is refused, not a reason to fall back. Only a post by another
    App points at the configured id, so only that refusal names it.
    """
    if posted is not None:
        posted = list(posted)
        where = f"{repo}#{number}"
        other = next((app["id"] for app in posted if isinstance(app, dict)
                      and type(app.get("id")) is int and app["id"] != app_id), None)
        if other is not None:
            raise VerdictError(
                f"a confirmed App post on {where} was written by App {other}, not App "
                f"{app_id}; refusing, {_APP_ID_REMEDY}"
            )
        found = {_app_of(app, app_id) for app in posted}
        if not found:
            raise VerdictError(f"no confirmed App post identity was given for {where}; refusing")
        if None in found:
            raise VerdictError(
                f"a confirmed App post on {where} names no usable identity for App {app_id}; "
                "refusing"
            )
        if len(found) != 1:
            raise VerdictError(
                f"confirmed App posts on {where} disagree about App {app_id}'s identity; refusing"
            )
    else:
        comments = cp._gh_json_all(f"repos/{repo}/issues/{number}/comments")
        found = {
            identity
            for comment in comments if isinstance(comment, dict)
            for identity in [_app_of(comment.get("performed_via_github_app"), app_id)]
            if identity is not None
        }
        if not found:
            raise VerdictError(
                f"no comment on {repo}#{number} was written by App {app_id}; {_APP_ID_REMEDY}, "
                "then post one with `agentic-task author comment`"
            )
        if len(found) != 1:
            raise VerdictError(
                f"comments on {repo}#{number} disagree about App {app_id}'s identity; refusing, "
                "check the App's comments on the PR"
            )
    (identity,) = found
    if identity[2] != COORDINATOR_APP_SLUG:
        raise VerdictError(
            f"App {app_id} is {identity[2]!r}, not {COORDINATOR_APP_SLUG!r}; {_APP_ID_REMEDY}"
        )
    return dict(zip(("id", "node_id", "slug"), identity))


def prepare(
    repo: str,
    number: int,
    *,
    decision: str,
    reviewer: str,
    reviewed_head: str,
    installation_id: int,
    author: str | None = None,
    remote: str = "origin",
    posted_apps: Iterable[Any] | None = None,
) -> tuple[dict, str]:
    """Return (intent, body) for agentic-coordinator-comment, or refuse.

    ``posted_apps`` are the ``performed_via_github_app`` of comments the
    caller posted as the App and confirmed (dispatch's findings). The PR's
    comment listing is read only when ``posted_apps`` is None; an empty list
    is refused.
    """
    work_object = cp.validate_work_object(f"{repo}#{number}")
    if not _SHA_RE.fullmatch(reviewed_head):
        raise VerdictError("--head must be the full 40-hex SHA you reviewed")
    app_id = _configured_app_id()
    pull = _read_pull(repo, number)
    head, base = pull.get("head") or {}, pull.get("base") or {}
    base_repo = base.get("repo") or {}
    if pull.get("state") != "open":
        raise VerdictError(f"{work_object} is not open")
    if (head.get("repo") or {}).get("full_name") != base_repo.get("full_name"):
        raise VerdictError("fork pull requests are not supported by the publisher")
    if head.get("sha") != reviewed_head:
        raise VerdictError(
            f"live head {head.get('sha')} differs from the reviewed head {reviewed_head}; "
            "review the new head"
        )
    base_ref = str(base.get("ref", ""))
    # The publisher checks the LIVE base, not the PR's recorded base OID.
    base_sha = _live_base(repo, base_ref)
    # GitHub's PR commit list stops at 250; beyond that, authorship
    # evidence would be silently incomplete.
    if not isinstance(pull.get("commits"), int) or pull["commits"] > MAX_PR_COMMITS:
        raise VerdictError(f"PR commit count unreadable or above {MAX_PR_COMMITS}")
    commits = cp._gh_json_all(f"repos/{repo}/pulls/{number}/commits")
    author_runtime = select_author(commit_runtimes(commits), reviewer, author)
    verdict = {
        "decision": decision, "work_object": work_object, "head_sha": reviewed_head,
        "base_ref_name": base_ref, "base_sha": base_sha,
        "reviewer_runtime": reviewer, "author_runtime": author_runtime,
    }
    body = verdict_body(verdict)
    app = _coordinator_app(repo, number, app_id, posted_apps)
    bot = cp._gh_json(["api", f"users/{_bot_login(COORDINATOR_APP_SLUG)}"])
    owner, _, name = repo.partition("/")
    intent = {
        "schema_version": "1",
        "remote": remote,
        "owner": owner, "repository": name,
        "repository_id": base_repo.get("id"), "repository_node_id": base_repo.get("node_id"),
        "pr_number": number, "pr_node_id": pull.get("node_id"),
        "head_ref": head.get("ref"), "head_sha": reviewed_head,
        "base_ref": base_ref, "base_sha": base_sha,
        "app_id": app.get("id"), "app_node_id": app.get("node_id"), "app_slug": app.get("slug"),
        "installation_id": installation_id,
        "bot_id": bot.get("id"), "bot_node_id": bot.get("node_id"),
        "body_sha256": hashlib.sha256(body.encode("utf-8")).hexdigest(),
    }
    # The publisher's own dataclass is the schema; constructing it here
    # refuses a malformed identity before any operator approval is asked.
    from agentic_task.github_app import OperatorCommentTarget

    OperatorCommentTarget(**{k: v for k, v in intent.items()
                             if k not in ("schema_version", "remote", "body_sha256")})
    return intent, body


def check(comment_url: str) -> dict:
    """Run the merge gate's durable-carrier verification on a comment."""
    match = re.fullmatch(
        r"https://github\.com/([\w.-]+/[\w.-]+)/pull/(\d+)#issuecomment-(\d+)", comment_url
    )
    if match is None:
        raise VerdictError("not a pull request comment URL")
    repo, number, comment_id = match.groups()
    comment = cp._gh_json(["api", f"repos/{repo}/issues/comments/{comment_id}"])
    lines = cp._verdict_lines(str(comment.get("body", "")) if isinstance(comment, dict) else "")
    if len(lines) != 1:
        raise VerdictError(f"comment carries {len(lines)} canonical VERDICT lines, not 1")
    verdict = cp._verdict_fields(lines[0])
    verdict.update(durable_ref=comment_url, durable_ts=comment.get("created_at"))
    cp.verify_durable_verdict(verdict)
    pull = _read_pull(repo, int(number))
    live_head = (pull.get("head") or {}).get("sha")
    # A retargeted PR keeps head and old-branch tip; compare the branch first.
    same_base = (pull.get("base") or {}).get("ref") == verdict["base_ref_name"]
    # Carrier validity only. The gate also scores later BLOCKs, required
    # checks and base movement at integration time; this is not a preview.
    return {
        **verdict, "carrier": "verified", "carrier_only": True,
        "head_current": live_head == verdict["head_sha"],
        "base_current": same_base
        and _live_base(repo, verdict["base_ref_name"]) == verdict["base_sha"],
    }


def _emit(payload: dict[str, Any], code: int = 0) -> None:
    typer.echo(json.dumps(payload, sort_keys=True, indent=2))
    raise typer.Exit(code)


@verdict_app.command("prepare")
def verdict_prepare_command(
    repo: str = typer.Argument(..., help="owner/name of the PR's repository."),
    number: int = typer.Argument(..., min=1, help="Pull request number."),
    decision: str = typer.Option(..., "--decision", help="PASS or BLOCK."),
    reviewer: str = typer.Option(..., "--reviewer", help="Reviewing runtime, e.g. codex."),
    head: str = typer.Option(..., "--head", help="Full SHA of the head you reviewed."),
    installation_id: int = typer.Option(
        ..., "--installation-id", min=1,
        help="Coordinator App installation id on this repository (operator-supplied).",
    ),
    out_dir: Path = typer.Option(..., "--out-dir", help="New directory for intent and body."),
    author: str | None = typer.Option(None, "--author", help="Author runtime, if ambiguous."),
    remote: str = typer.Option("origin", "--remote", help="Remote name pinned in the intent."),
) -> None:
    """Build a gate-valid VERDICT body and its publication intent. No GitHub write.

    The Coordinator App id comes from AGENTIC_GITHUB_APP_ID; its node id from
    a comment the App wrote on the PR.
    """
    try:
        intent, body = prepare(
            repo, number, decision=decision, reviewer=reviewer, reviewed_head=head,
            installation_id=installation_id, author=author, remote=remote,
        )
        # The publisher accepts only absolute normalized paths.
        out_dir = Path(os.path.abspath(out_dir.expanduser()))
        out_dir.mkdir(mode=0o700, parents=True, exist_ok=False)
    # A hung gh (cp._run's 60 s bound) is a refusal like any other unreadable source.
    except (VerdictError, cp.ProtocolError, ValueError, OSError,
            subprocess.TimeoutExpired) as error:
        _emit({"prepared": False, "error": str(error)}, 1)
    intent_bytes = (json.dumps(intent, indent=2, sort_keys=True) + "\n").encode("utf-8")
    (out_dir / "intent.json").write_bytes(intent_bytes)
    (out_dir / "body.md").write_bytes(body.encode("utf-8"))
    intent_sha = hashlib.sha256(intent_bytes).hexdigest()
    _emit({
        "prepared": True,
        "verdict_line": body.splitlines()[0],
        "intent_file": str(out_dir / "intent.json"),
        "body_file": str(out_dir / "body.md"),
        "intent_sha256": intent_sha,
        "publish": shlex.join([
            "agentic-coordinator-comment", "publish", "--repo", "<absolute checkout>",
            "--intent-file", str(out_dir / "intent.json"), "--intent-sha256", intent_sha,
            "--body-file", str(out_dir / "body.md"), "--key-file", "<coordinator.pem>",
        ]),
        "next": "after publication run: agentic-task verdict check <comment URL>",
    })


@verdict_app.command("check")
def verdict_check_command(
    comment_url: str = typer.Argument(..., help="URL of the published VERDICT comment."),
) -> None:
    """Verify a published VERDICT exactly as the merge gate's durable check does."""
    try:
        result = check(comment_url)
    # A hung or missing gh is a refusal, not a traceback.
    except (VerdictError, cp.ProtocolError, ValueError, OSError,
            subprocess.TimeoutExpired) as error:
        _emit({"carrier": "refused", "error": str(error)}, 1)
    _emit(result, 0 if result["head_current"] else 3)
