"""Integrate a reviewed pull request under the Coordinator App identity.

This is the step that was missing. The App could open pull requests and post
comments, and the assignment subsystem had its own merge authorization, but no
callable path integrated a pull request that had already earned a canonical
PASS. Every integration before this ran from a one-shot script.

Authority comes from the durable verdict, never from the caller. The command is
given a pull request number; the reviewed head, base and base branch are read
from the canonical PASS for that work object, and the authenticated merge gate
must allow before anything is minted. Node identifiers are resolved from
read-only GitHub reads because they are plumbing, not authority: the transport
re-verifies the live target against the reviewed tuple immediately before the
single mutation, and checks the resulting commit's parents and an
authenticated readback of the merged pull request afterwards.

The executing runtime is authenticated by ``run_merge_gate`` as the
carrier-bound reviewer, so a runtime cannot integrate work it reviewed for
itself, and cannot integrate on another reviewer's verdict.

The target is the protected branch, and that is checked rather than assumed.
The reviewed base branch must be the repository's declared default branch and
that branch must report live protection. A canonical PASS on a stacked pull
request is a real review of a real base, but integrating it would advance
another runtime's feature branch outside branch protection while reporting the
same ``confirmed`` receipt as a landing on the protected branch.
"""

from __future__ import annotations

import errno
import json
import os
import subprocess
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import quote

from agentic_task import comms_protocol as cp
from agentic_task.github_app import (
    OperatorCommentTarget, PullIntegrationTransport,
)
from agentic_task.github_integration import GitHubError
from agentic_task.verdict_publication import github_id_remedy, parse_github_id

_COORDINATOR_SLUG = "multi-agentic-coordinator"
_BOT_LOGIN = f"{_COORDINATOR_SLUG}[bot]"
# A refusal is printed to a terminal: Unicode control and format characters
# (C0, C1, DEL, bidi, zero-width, BOM, tags, ...) and line and paragraph
# separators are blanked.
_BLANKED_CATEGORIES = frozenset({"Cc", "Cf", "Zl", "Zp"})
_MAX_DIAGNOSTIC_CHARS = 200
_HEAD_TAIL_CUT = " … "


class IntegrationRefused(Exception):
    """A precondition failed. Nothing was minted or mutated."""


def _require(condition: object, message: str) -> None:
    if not condition:
        raise IntegrationRefused(message)


def _read_failed(query: str, cause: str) -> IntegrationRefused:
    """The one refusal for a failed identity read: which query, and why."""
    return IntegrationRefused(f"read-only GitHub query failed: {query} ({cause})")


def _printable(line: str) -> str:
    """``line`` with every blanked character a space, whitespace collapsed."""
    return " ".join("".join(
        " " if unicodedata.category(char) in _BLANKED_CATEGORIES else char for char in line
    ).split())


def _diagnostic(text: str | None) -> str:
    """gh's error text made safe to print, on one line of at most 200 characters.

    gh puts a flag or field error first, before its usage text, and an API error
    last, after any GH_DEBUG lines; on the ``_app_from_comments`` path,
    ``comms_protocol._run`` has already kept only the first 200 characters of
    gh's stderr. So the first line is always kept, at most half the bound with
    its start kept and a trailing "…" when cut, and the rest is filled with whole
    lines from the end: ``<first> … <tail>``, or joined by a plain space when
    every later line fits after a cut first line. A single line too long keeps
    its start, with a trailing "…".
    """
    lines = [line for line in map(_printable, (text or "").splitlines()) if line]
    whole = " ".join(lines)
    if len(whole) <= _MAX_DIAGNOSTIC_CHARS:
        return whole
    first, rest = lines[0], lines[1:]
    if not rest:
        return first[:_MAX_DIAGNOSTIC_CHARS - len("…")] + "…"
    # Half the bound at most, so an error gh prints last always has room.
    head_cap = _MAX_DIAGNOSTIC_CHARS // 2
    if len(first) > head_cap:
        first = first[:head_cap - len("…")] + "…"
        later = " ".join(rest)
        if len(first) + len(" ") + len(later) <= _MAX_DIAGNOSTIC_CHARS:
            # Nothing dropped between: the first line's own "…" marks its cut.
            return f"{first} {later}"
    room = _MAX_DIAGNOSTIC_CHARS - len(first) - len(_HEAD_TAIL_CUT)
    tail = ""
    for line in reversed(rest):
        joined = f"{line} {tail}" if tail else line
        if len(joined) > room:
            break
        tail = joined
    # A last line longer than the room keeps its own end, never from a space.
    return first + _HEAD_TAIL_CUT + (tail or rest[-1][-room:].lstrip())


def _with_diagnostic(cause: str, text: str | None) -> str:
    """``cause``, then gh's cleaned error text when there is any."""
    detail = _diagnostic(text)
    return f"{cause}: {detail}" if detail else cause


def _gh_read(args: list[str], *, timeout: int = 30) -> Any:
    """Read-only `gh` for identity plumbing. Never used to decide authority."""
    query = " ".join(args)
    try:
        result = subprocess.run(
            ["gh", *args], capture_output=True, text=True, timeout=timeout, check=False
        )
    except (subprocess.TimeoutExpired, OSError, ValueError) as error:
        # A hung or missing gh, or output that is not text (UnicodeDecodeError).
        raise _read_failed(query, type(error).__name__) from None
    if result.returncode != 0:
        # stderr only: stdout is never echoed.
        raise _read_failed(query, _with_diagnostic(f"exit {result.returncode}", result.stderr))
    try:
        return json.loads(result.stdout)
    except ValueError as error:
        raise _read_failed(query, type(error).__name__) from None


def _default_branch(owner: str, repository: str) -> str:
    """The repository's own declaration of its integration target."""
    repo = _gh_read([
        "api", f"repos/{owner}/{repository}", "--jq", "{default_branch:.default_branch}",
    ])
    branch = repo.get("default_branch") if isinstance(repo, Mapping) else None
    _require(isinstance(branch, str) and bool(branch),
             "repository did not report a default branch")
    return str(branch)


def _branch_is_protected(owner: str, repository: str, branch: str) -> bool:
    """Whether GitHub reports live branch protection on ``branch``.

    ``protected`` is a plain boolean on the branch object, so absence is read
    as unreadable rather than as false: anything but a literal ``True`` refuses.
    """
    obj = _gh_read([
        "api", f"repos/{owner}/{repository}/branches/{quote(branch, safe='')}",
        "--jq", "{protected:.protected}",
    ])
    return isinstance(obj, Mapping) and obj.get("protected") is True


def _app_identity(home: Path) -> tuple[int, int, bytes]:
    values = dict(os.environ)
    env_file = home / ".agents" / "secrets" / "github-apps" / "app-ids.env"
    if env_file.exists():
        for raw in env_file.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            values.setdefault(key.strip().removeprefix("export "), value.strip().strip("\"'"))
    for name in ("AGENTIC_GITHUB_APP_ID", "AGENTIC_GITHUB_INSTALLATION_ID",
                 "AGENTIC_GITHUB_APP_PRIVATE_KEY_FILE"):
        _require(values.get(name), f"missing App configuration {name}")
    # The publisher's id parser: int() would also take " 17", "1_001" and non-ASCII digits.
    app_id = parse_github_id(values["AGENTIC_GITHUB_APP_ID"])
    _require(app_id is not None, github_id_remedy("AGENTIC_GITHUB_APP_ID"))
    installation_id = parse_github_id(values["AGENTIC_GITHUB_INSTALLATION_ID"])
    _require(installation_id is not None, github_id_remedy("AGENTIC_GITHUB_INSTALLATION_ID"))
    key_path = Path(values["AGENTIC_GITHUB_APP_PRIVATE_KEY_FILE"]).expanduser()
    _require(key_path.is_file(), "App private key file is not a regular file")
    return app_id, installation_id, key_path.read_bytes()


def _app_from_comments(slug: str, pull: int, app_id: int) -> dict[str, Any]:
    """Read the Coordinator App identity from a comment it authored.

    Every page is read: the App's own comment can sit after the first hundred.
    """
    path = f"repos/{slug}/issues/{pull}/comments"
    try:
        listing = cp._gh_json_all(path)
    except (ValueError, subprocess.TimeoutExpired, OSError) as error:
        # A failed read (ProtocolError, which carries gh's stderr), unreadable JSON,
        # gh's 60 s bound, or no gh at all.
        cause = type(error).__name__
        if isinstance(error, cp.ProtocolError):
            cause = _with_diagnostic(cause, str(error))
        # The query as cp._gh_json_all builds it; the exact-message test pins both.
        raise _read_failed(f"api --paginate --slurp {path}?per_page=100", cause) from None
    apps = [
        comment["performed_via_github_app"] for comment in listing
        if isinstance(comment, dict) and comment.get("performed_via_github_app") is not None
    ]
    _require(apps, f"no App-authored comment on {slug}#{pull} to read the App identity from")
    matching = [
        entry for entry in apps
        if isinstance(entry, dict) and type(entry.get("id")) is int and entry["id"] == app_id
        and entry.get("slug") == _COORDINATOR_SLUG
        and isinstance(entry.get("node_id"), str) and entry["node_id"].strip()
    ]
    _require(matching, "no comment authored by the configured Coordinator App")
    node_ids = {entry["node_id"] for entry in matching}
    _require(len(node_ids) == 1, "App comments disagree about the App node id")
    return {key: matching[0][key] for key in ("id", "node_id", "slug")}


def _target(owner: str, repository: str, pull: int, verdict: Mapping[str, Any],
            app_id: int, installation_id: int, *, base_sha: str) -> OperatorCommentTarget:
    """Bind the reviewed tuple to live identities.

    Head and base branch come from the verdict; the base SHA is the one the
    authenticated gate read, which equals the verdict's unless the gate
    allowed a carry-forward. Everything else is an identifier the transport
    re-checks against GitHub before mutating.
    """
    slug = f"{owner}/{repository}"
    repo = _gh_read(["api", f"repos/{slug}", "--jq", "{id:.id,node_id:.node_id}"])
    pr = _gh_read([
        "pr", "view", str(pull), "--repo", slug, "--json",
        "id,number,headRefName,headRefOid,baseRefName,baseRefOid,state,isDraft",
    ])
    bot = _gh_read(["api", f"users/{_BOT_LOGIN}", "--jq", "{id:.id,node_id:.node_id}"])
    # GET /apps/{slug} needs App-JWT authentication, so a read-only user token
    # cannot reach it. A comment the App authored on this pull request carries
    # the same identity in performed_via_github_app, and the transport still
    # re-verifies it against GET /app with the App key before mutating.
    app = _app_from_comments(slug, pull, app_id)

    _require(
        pr.get("state") == "OPEN",
        "pull request is not open. Next: Author: check whether it is already "
        "merged or intentionally closed; stop if completed or no longer wanted, "
        "otherwise restore an applicable open PR before retrying.",
    )
    _require(pr.get("isDraft") is False, "pull request is a draft")
    # The reviewed tuple is authority; a live head that has moved is refused
    # here rather than discovered after minting.
    _require(pr.get("headRefOid") == verdict["head_sha"],
             "live head differs from the reviewed head")
    _require(pr.get("baseRefName") == verdict["base_ref_name"],
             "live base branch differs from the reviewed base branch")
    return OperatorCommentTarget(
        owner=owner, repository=repository,
        repository_id=int(repo["id"]), repository_node_id=str(repo["node_id"]),
        pr_number=pull, pr_node_id=str(pr["id"]),
        head_ref=str(pr["headRefName"]), head_sha=str(verdict["head_sha"]),
        base_ref=str(verdict["base_ref_name"]), base_sha=str(base_sha),
        app_id=app_id, app_node_id=str(app["node_id"]), app_slug=_COORDINATOR_SLUG,
        installation_id=installation_id,
        bot_id=int(bot["id"]), bot_node_id=str(bot["node_id"]),
    )


def _commit_message(verdict: Mapping[str, Any], base_sha: str) -> str:
    reviewer = verdict["reviewer_runtime"]
    if base_sha == verdict["base_sha"]:
        return (
            f"Reviewed by {reviewer} on the exact head and base.\n\n"
            f"Verified-by: authenticated {reviewer} merge gate on "
            f"{verdict['head_sha']} against {verdict['base_sha']}\n"
        )
    return (
        f"Reviewed by {reviewer} on the exact head; base carried forward.\n\n"
        f"The PASS was bound to base {verdict['base_sha']}. The gate established that\n"
        f"{base_sha} is strictly ahead of it, gained no path this pull request\n"
        f"touches, and carries the required checks on the merge ref of exactly\n"
        f"these two parents, so the review was not repeated.\n\n"
        f"Verified-by: authenticated {reviewer} merge gate on {verdict['head_sha']} "
        f"against {base_sha} (carried forward from {verdict['base_sha']})\n"
    )


def _reserve_receipt(receipt_path: Path) -> int:
    """Create the receipt exclusively, before any transport object exists.

    The reservation is the mutual exclusion. A separate existence check lets
    two invocations both pass it, both open a publisher, and the loser then
    overwrite the winner's successful receipt with its own refusal. ``O_EXCL``
    makes exactly one invocation the owner, and the returned descriptor stays
    the only writer of that path for the rest of the run.
    """
    try:
        receipt_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        return os.open(receipt_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        raise IntegrationRefused(
            f"receipt already exists at {receipt_path}: inspect it rather than retrying"
        ) from None
    except OSError as error:
        raise IntegrationRefused(f"receipt path is unusable: {error}") from None


def integrate(*, owner: str, repository: str, pull: int, reviewer_runtime: str,
              receipt_path: Path, home: Path | None = None,
              human_approval_ref: str | None = None) -> dict[str, Any]:
    """Integrate one reviewed pull request, or refuse without mutating."""
    home = home or Path.home()
    work_object = f"{owner}/{repository}#{pull}"
    receipt: dict[str, Any] = {
        "schema_version": "1", "work_object": work_object,
        "reviewer_runtime": reviewer_runtime, "integration": "not_attempted",
        "cleanup": "not_needed", "started_at": datetime.now(timezone.utc).isoformat(),
    }

    # The path is reserved before any transport object exists, so a second
    # invocation refuses here instead of racing to the mutation and then
    # overwriting this run's recorded result.
    handle = _reserve_receipt(receipt_path)

    def save() -> None:
        # Written through the reserving descriptor only: the invocation that
        # owns the reservation is the only writer of its own evidence.
        #
        # `os.write` may accept fewer bytes than it was offered. Ignoring the
        # count returns as though the receipt had been recorded while leaving
        # truncated JSON on disk, so the remainder is offered again until it
        # is accepted. A pass that accepts nothing is a failure rather than a
        # reason to keep looping: a descriptor making no progress will not
        # start.
        payload = (json.dumps(receipt, indent=2, sort_keys=True) + "\n").encode("utf-8")
        os.lseek(handle, 0, os.SEEK_SET)
        os.ftruncate(handle, 0)
        pending = memoryview(payload)
        while pending:
            written = os.write(handle, pending)
            if written <= 0:
                raise OSError(
                    errno.ENOSPC,
                    f"receipt write made no progress with {len(pending)} bytes unwritten",
                    str(receipt_path),
                )
            pending = pending[written:]

    def release() -> None:
        # Reached only before anything is minted or mutated: that refusal
        # changed nothing, so the reservation is handed back rather than left
        # standing as an outcome an operator has to clear by hand.
        try:
            os.close(handle)
        finally:
            receipt_path.unlink(missing_ok=True)

    # Everything up to the first mint is a precondition. A protocol failure
    # here -- no canonical PASS, an unreadable carrier, a refusing gate -- is a
    # refusal that changed nothing, not an integration whose outcome is
    # unknown. Reporting it as the latter would send an operator looking for
    # state that was never created.
    try:
        # The first write is itself a pre-effect step. A filesystem that
        # refuses it -- ENOSPC, or a descriptor that stores nothing -- has to
        # hand back the reservation and the descriptor like any other
        # precondition failure, rather than leaving a reserved path and a live
        # descriptor behind with no transport ever constructed.
        save()  # The reservation is a readable receipt from the moment it exists.
        try:
            verdict = (
                cp.human_approval_verdict(work_object, human_approval_ref)
                if human_approval_ref is not None
                else cp.latest_pass_verdict(work_object, reviewer_runtime)
            )
        except cp.ProtocolError as error:
            raise IntegrationRefused(
                f"precondition not met: {error}. Next: Reviewer: verify the "
                "authenticated review history and publish an applicable canonical PASS "
                "before retrying."
            ) from None
        receipt["verdict"] = {
            key: verdict[key] for key in
            ("work_object", "head_sha", "base_ref_name", "base_sha",
             "reviewer_runtime", "author_runtime")
        }
        if human_approval_ref is not None:
            _require(verdict["reviewer_runtime"] == "human"
                     and verdict["author_runtime"] == reviewer_runtime,
                     "human approval must name the executing author runtime")
            receipt["approval_mode"] = "human"
            receipt["reviewer_runtime"] = "human"
            receipt["executing_runtime"] = reviewer_runtime
            receipt["human_approval_ref"] = human_approval_ref
            receipt["human_approval_created_at"] = verdict["durable_ts"]
            receipt["cross_runtime_review_replaced"] = True
        else:
            _require(verdict["author_runtime"] != reviewer_runtime,
                     "reviewer and author runtimes are the same; independence is runtime-level")

        # The reviewed base branch has to BE the protected branch, not merely
        # agree with itself. The transport names its target `protected_branch`
        # and takes the reviewed base ref for it; without this check that name
        # would be whatever the verdict said, so a PASS on a stacked pull
        # request would land under App identity in an unprotected feature
        # branch -- advancing another runtime's branch and invalidating its
        # review state -- and report `confirmed` indistinguishably from a
        # landing on the protected branch.
        protected_branch = _default_branch(owner, repository)
        receipt["protected_branch"] = protected_branch
        _require(
            verdict["base_ref_name"] == protected_branch,
            f"reviewed base branch {verdict['base_ref_name']} is not the protected "
            f"branch {protected_branch}: land the parent pull request first, or "
            f"retarget this one at {protected_branch} and have it reviewed again",
        )
        # Protection off is refused rather than noted. Integration derives part
        # of its meaning from the required checks on the target; landing while
        # the control is off would record a governed integration that was not.
        receipt["protected_branch_verified"] = _branch_is_protected(
            owner, repository, protected_branch
        )
        _require(
            receipt["protected_branch_verified"],
            f"{protected_branch} does not report live branch protection; "
            "integration is refused while the control is off. Next: Operator: "
            "verify the intended policy and restore authorized branch protection "
            "before retrying.",
        )

        credential = cp.reviewer_credential(reviewer_runtime, home)
        if human_approval_ref is not None:
            allowed, failures, snapshot = cp.merge_gate_reading(
                verdict, credential, human_approval=True,
            )
        else:
            allowed, failures, snapshot = cp.merge_gate_reading(verdict, credential)
        receipt["gate_allowed"] = bool(allowed)
        receipt["gate_failures"] = list(failures)
        receipt["gate_at"] = datetime.now(timezone.utc).isoformat()
        _require(
            allowed and not failures,
            f"authenticated merge gate refused: {cp.format_gate_refusal(failures)}",
        )
        # The merge's first parent is the base the GATE saw, not the base the
        # verdict named. They differ only under a carry-forward (Phase 2c),
        # where the gate has already established that the live base is
        # strictly ahead of the reviewed one, gained no path this pull request
        # touches, and carries the required checks on the merge ref. Binding
        # the transport to the reviewed base would then make it refuse a
        # landing the gate allowed; binding it to a base the gate did not read
        # would let the two disagree. An allowing gate without a snapshot is
        # a contract violation, refused rather than defaulted.
        _require(
            isinstance(snapshot, dict) and isinstance(snapshot.get("base_sha"), str),
            "merge gate allowed without a readable snapshot; refusing",
        )
        live_base = snapshot["base_sha"]
        _require(human_approval_ref is None or live_base == verdict["base_sha"],
                 "human approval does not carry forward across a base change")
        carried_forward = live_base != verdict["base_sha"]
        receipt["base_sha"] = live_base
        receipt["carried_forward_from"] = verdict["base_sha"] if carried_forward else None
        if carried_forward:
            reading = snapshot.get("base_carry_forward")
            receipt["carry_forward"] = (
                {
                    key: reading.get(key)
                    for key in ("status", "base_paths_changed", "pr_paths",
                                "merge_ref_sha", "merge_ref_parents")
                }
                if isinstance(reading, dict) else None
            )

        app_id, installation_id, key = _app_identity(home)
        target = _target(
            owner, repository, pull, verdict, app_id, installation_id, base_sha=live_base
        )
        transport = PullIntegrationTransport(target, private_key_pem=key)
    except cp.ProtocolError as error:
        release()
        raise IntegrationRefused(
            f"precondition not met: {cp.format_gate_refusal([f'gate-error: {error}'])}"
        ) from None
    except BaseException:
        # Nothing was minted or mutated before the publisher is opened, so a
        # failure here leaves no receipt and no reservation behind either.
        release()
        raise
    try:
        transport.open_publisher()
        receipt["integration"] = "attempted"
        save()  # Persist intent before the one non-retried mutation.
        message = _commit_message(verdict, live_base)
        if human_approval_ref is not None:
            message = (
                f"Human approval replaced cross-runtime review: {human_approval_ref}\n\n"
                f"Executed by {reviewer_runtime}; no cross-runtime review claimed.\n\n"
                f"Verified-by: authenticated human-approval gate on "
                f"{verdict['head_sha']} against {live_base}\n"
            )
        outcome = transport.integrate(commit_message=message)
        receipt["integration"] = "confirmed"
        receipt["result"] = outcome
    except GitHubError as error:
        receipt["integration"] = (
            "uncertain" if transport.integration_attempted else "refused"
        )
        receipt["error"] = error.code
        raise
    finally:
        try:
            transport.close_publisher()
        finally:
            receipt["cleanup"] = transport.cleanup_state
            receipt["finished_at"] = datetime.now(timezone.utc).isoformat()
            try:
                save()
            finally:
                os.close(handle)
    return receipt
