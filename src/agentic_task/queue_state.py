"""Derive what blocks each open pull request, and whose move is next.

Read-only throughout. This exists because the queue's state was being
reconstructed by hand, and a hand-reconstruction was wrong twice in one day.

**This module reports the gate; it does not re-implement it.** The first
revision maintained its own required-check reader, its own check scorer and its
own notion of verdict currency, and every one of them was weaker than the
canonical versions: the reader dropped the producer ``app_id`` a contract binds,
the scorer collapsed repeated observations of one check name so a re-run's
success could hide a required failure, and currency ignored the base *branch* so
a verdict for another branch at the same SHA read as current. A second
implementation of a safety rule is not a convenience, it is a second answer, and
the weaker answer is the one that reports ``ready``.

So the readings come from ``comms_protocol``: ``VERDICT_LINE_RE`` for the line,
``_gh_json_all`` for every comment page, ``verify_durable_verdict`` for the
carrier and the roles, ``gh_jit_snapshot`` for the live authenticated snapshot
and ``evaluate_gate_readings`` for the scoring. ``ready`` is claimed only when
the gate's own evaluator returns no failures.

Unreadable is never defaulted. An unread contract is not an empty one, a base
tip that could not be read is not a stale base, and ancestry that could not be
established is not "contains". Each is its own blocker, because defaulting any
of them in the permissive direction is how a queue reports a pull request ready
when nobody established that it is.
"""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping, Optional, Sequence
from urllib.parse import quote

from agentic_task import comms_protocol as cp

#: The runtimes the integration entrypoint can actually execute as, taken
#: FROM the canonical registry rather than duplicated. `reviewer_credential`
#: refuses any runtime absent from it before reading a credential, so a
#: local copy of this set is a second answer that can silently drift -- and
#: `KNOWN_RUNTIMES` is deliberately wider, admitting runtimes that may appear
#: in a valid verdict line without being executable.
RUNTIMES = tuple(sorted(cp.RUNTIME_APP_SLUGS))

#: Blockers in the order that decides which one drives ``next_action``. A
#: blocker earlier in this tuple is one whose remedy does not depend on the
#: later ones being resolved first.
BLOCKER_ORDER = (
    "base_not_protected",
    "protection_unverified",
    "draft",
    "base_tip_unreadable",
    "no_verdict",
    "verdict_unverified",
    "verdict_not_independent",
    "reviewer_unsupported",
    "verdict_blocks",
    "verdict_head_stale",
    "verdict_base_branch_mismatch",
    "verdict_base_stale",
    "ancestry_unreadable",
    "behind_base",
    "gate_unreadable",
    "gate_refuses",
)


class QueueReadError(Exception):
    """A reading failed or was unreadable. Nothing is inferred from it."""


@dataclass(frozen=True)
class Verdict:
    """One canonical verdict line, plus the carrier that makes it checkable."""

    decision: str
    work_object: str
    head_sha: str
    base_ref_name: str
    base_sha: str
    reviewer_runtime: str
    author_runtime: str
    durable_ref: Optional[str] = None
    durable_ts: Optional[str] = None

    def as_protocol_dict(self) -> dict[str, Any]:
        """The shape ``comms_protocol`` validates and snapshots against."""
        return {
            "schema_version": cp.SCHEMA_VERSION,
            "decision": self.decision,
            "work_object": self.work_object,
            "head_sha": self.head_sha,
            "base_ref_name": self.base_ref_name,
            "base_sha": self.base_sha,
            "reviewer_runtime": self.reviewer_runtime,
            "author_runtime": self.author_runtime,
            "durable_ref": self.durable_ref,
            "durable_ts": self.durable_ts,
        }


def parse_verdicts(
    comments: Iterable[Mapping[str, Any]], work_object: str
) -> list[tuple[int, Verdict]]:
    """Canonical verdict lines for one work object, in comment-id order.

    The carrier's ``html_url`` and ``created_at`` are retained so the verdict
    can be handed to ``verify_durable_verdict``: a line without its carrier is
    syntax, and syntax alone establishes nothing about who published it.

    A comment carrying more than one canonical line is skipped, matching
    ``latest_pass_verdict``: ambiguity is not resolved by picking one. A line
    naming a different work object is skipped even on this thread, because the
    line's own object is authority.
    """
    found: list[tuple[int, Verdict]] = []
    for comment in comments:
        lines = cp.VERDICT_LINE_RE.findall(str(comment.get("body", "")))
        if len(lines) != 1:
            continue
        decision, obj, head, base_name, base, reviewer, author = lines[0]
        if obj != work_object:
            continue
        try:
            comment_id = int(comment["id"])
        except (KeyError, TypeError, ValueError):
            continue
        found.append((
            comment_id,
            Verdict(
                decision, obj, head, base_name, base, reviewer, author,
                durable_ref=comment.get("html_url"),
                durable_ts=comment.get("created_at"),
            ),
        ))
    return sorted(found, key=lambda item: item[0])


def other_runtime(runtime: str) -> str:
    """The runtime that reviews ``runtime``'s work."""
    if runtime not in RUNTIMES:
        raise QueueReadError(f"unknown runtime {runtime!r}; cannot derive its reviewer")
    return next(candidate for candidate in RUNTIMES if candidate != runtime)


#: First segments the conventions reserve for fully autonomous runs
#: (``claude/<slug>``, ``codex/<slug>``, ``copilot/<slug>``). A slug may itself
#: contain a slash, so ``claude/codex/x`` would otherwise read as the short
#: form with initials ``claude``; a name under one of these declares nothing.
AUTONOMOUS_PREFIXES = frozenset({"claude", "codex", "copilot"})


def author_from_branch(branch: str) -> Optional[str]:
    """The runtime a branch name declares, or ``None`` if it declares none.

    Two forms declare one: ``agent/<initials>/<runtime>/<slug>`` (the
    runtime-aware form of ``conventions-multi-agent.md`` §3) and
    ``<initials>/<runtime>/<slug>`` (the short form the workshop template
    uses). In both the runtime is the segment after the initials. ``agent/``
    is a namespace the Coordinator App's write operations are confined to,
    not evidence of authorship, so reading the author does not require it.
    Either form is a declaration: nothing here checks that the runtime named
    actually wrote the commits, which is what the attribution trailers are
    for. A name that puts no known runtime in that position (``main``,
    ``feature/x``) declares none, and so does a name under a reserved
    autonomous prefix (``claude/<slug>``), whatever its slug contains.
    """
    parts = branch.split("/")
    if parts and parts[0] == "agent":
        parts = parts[1:]
    elif parts and parts[0] in AUTONOMOUS_PREFIXES:
        return None
    if len(parts) >= 3 and parts[1] in RUNTIMES:
        return parts[1]
    return None


def derive_row(
    pull: Mapping[str, Any],
    *,
    default_branch: str,
    base_protected: Optional[bool],
    base_tip: Optional[str],
    verdicts: Sequence[tuple[int, Verdict]],
    verdict_verified: Optional[bool],
    gate_failures: Optional[Sequence[str]],
    head_contains_base: Optional[bool],
    base_paths_changed: Optional[frozenset[str]],
) -> dict[str, Any]:
    """Classify one pull request from readings that were already taken.

    ``None`` for ``base_tip``, ``verdict_verified``, ``gate_failures`` or
    ``head_contains_base`` means the reading could not be established, and each
    is reported as its own blocker rather than defaulted.
    """
    base_ref = str(pull["baseRefName"])
    head_sha = str(pull["headRefOid"])
    touched = frozenset(str(entry["path"]) for entry in pull.get("files") or ())
    latest = verdicts[-1][1] if verdicts else None

    declared_author = author_from_branch(str(pull["headRefName"]))
    # Roles come from the verdict only while its carrier authenticates. A line
    # whose carrier failed verification is untrusted diagnostic data, and
    # deriving the next owner from it asks the runtime that an invalid line
    # NAMES to act -- for a rejected `reviewer=codex author=codex` line, that
    # meant asking Codex to review its own authorship. The branch's declared
    # runtime is the fallback, because it is evidence independent of the line.
    roles_trusted = latest is not None and verdict_verified is True
    if roles_trusted:
        author = latest.author_runtime
        # The reviewer is NAMED in the verdict. Deriving it from the author
        # would attribute a same-runtime verdict to a runtime that never
        # issued one.
        reviewer = latest.reviewer_runtime
    else:
        author = declared_author
        reviewer = other_runtime(declared_author) if declared_author in RUNTIMES else None

    blockers: list[str] = []
    if base_ref != default_branch:
        blockers.append("base_not_protected")
    elif base_protected is not True:
        # Equality with the default branch is not protection. The integration
        # command requires a positive live `protected: true` reading and
        # refuses without one, so a queue that reports `integrate` on
        # `protected=false` -- or on a reading it could not take -- disagrees
        # with the command it is describing. False and unreadable are kept
        # distinct from targeting a different branch, and from each other by
        # the `base_protected` field below.
        blockers.append("protection_unverified")
    if pull.get("isDraft") is True:
        blockers.append("draft")
    if base_tip is None:
        blockers.append("base_tip_unreadable")

    head_current = base_current = base_branch_matches = None
    if latest is None:
        blockers.append("no_verdict")
    else:
        if verdict_verified is not True:
            # The carrier was not fetched, or did not authenticate. A
            # syntactically canonical line published by anyone at all must not
            # establish readiness.
            blockers.append("verdict_unverified")
        if latest.reviewer_runtime == latest.author_runtime:
            blockers.append("verdict_not_independent")
        if roles_trusted and latest.reviewer_runtime not in RUNTIMES:
            # Valid in a verdict is not the same as executable. The line may
            # authenticate and the gate may return no failures, while
            # `reviewer_credential` refuses this runtime statically.
            blockers.append("reviewer_unsupported")
        head_current = latest.head_sha == head_sha
        base_branch_matches = latest.base_ref_name == base_ref
        base_current = None if base_tip is None else latest.base_sha == base_tip
        if not head_current:
            blockers.append("verdict_head_stale")
        elif latest.decision == "BLOCK":
            blockers.append("verdict_blocks")
        if not base_branch_matches:
            blockers.append("verdict_base_branch_mismatch")
        if base_current is False:
            blockers.append("verdict_base_stale")

    if head_contains_base is None:
        blockers.append("ancestry_unreadable")
    elif head_contains_base is False:
        blockers.append("behind_base")

    if latest is not None and latest.decision == "PASS" and verdict_verified is True:
        # A verified PASS is the only state that could reach `integrate`, so
        # this is exactly where the gate must have been consulted. `None` means
        # the consultation did not complete, which is not an allowing gate.
        if gate_failures is None:
            blockers.append("gate_unreadable")
        elif gate_failures:
            blockers.append("gate_refuses")

    # A PASS whose only staleness is the base SHA, where the base gained no
    # path this pull request also touches, is what a path-scoped carry-forward
    # rule would preserve. Candidacy requires the whole tuple to agree apart
    # from that SHA, and requires the verdict to have authenticated at all.
    overlap = None if base_paths_changed is None else sorted(touched & base_paths_changed)
    carry_forward_candidate = bool(
        latest is not None
        and latest.decision == "PASS"
        and verdict_verified is True
        and latest.reviewer_runtime != latest.author_runtime
        and head_current
        and base_branch_matches
        and base_current is False
        and overlap == []
    )
    if carry_forward_candidate and gate_failures == []:
        # The gate was consulted on this exact verdict and allowed it, which
        # under Phase 2c means it read the live base as strictly ahead, found
        # no overlapping path, and found the required checks on the merge ref
        # of exactly [live base, head]. Neither the stale base SHA nor the
        # head not containing the live base is then an obstacle: the second is
        # the ordinary shape of a carry-forward, since the base is what moved.
        # Unreadable ancestry is still its own blocker; only a definite
        # "behind" is excused, and only here.
        blockers = [
            name for name in blockers if name not in ("verdict_base_stale", "behind_base")
        ]

    driving = next((name for name in BLOCKER_ORDER if name in blockers), None)
    return {
        "number": int(pull["number"]),
        "head_ref": str(pull["headRefName"]),
        "head_sha": head_sha,
        "base_ref": base_ref,
        "base_tip": base_tip,
        "base_protected": base_protected,
        "author_runtime": author,
        "reviewer_runtime": reviewer,
        "author_declared_by_branch": declared_author,
        "verdict": None if latest is None else {
            "decision": latest.decision,
            "reviewer_runtime": latest.reviewer_runtime,
            "author_runtime": latest.author_runtime,
            "verified": verdict_verified,
            "roles_trusted": roles_trusted,
            "head_current": head_current,
            "base_branch_matches": base_branch_matches,
            "base_current": base_current,
            "comment_id": verdicts[-1][0],
        },
        "verdict_count": len(verdicts),
        "gate_failures": None if gate_failures is None else list(gate_failures),
        "paths_touched": len(touched),
        "base_paths_changed": None if base_paths_changed is None else sorted(base_paths_changed),
        "base_path_overlap": overlap,
        "carry_forward_candidate": carry_forward_candidate,
        "blockers": [name for name in BLOCKER_ORDER if name in blockers],
        "blocker": driving,
        **_next_action(driving, author, reviewer, default_branch, carry_forward_candidate),
    }


def _next_action(
    driving: Optional[str],
    author: Optional[str],
    reviewer: Optional[str],
    default_branch: str,
    carry_forward_candidate: bool,
) -> dict[str, Any]:
    """The single next step, and whose it is.

    ``owner`` is ``None`` wherever the runtime could not be established: a step
    attributed to the wrong runtime is worse than one attributed to nobody.
    """
    if driving is None:
        return {"next_action": "integrate", "next_owner": reviewer}
    table: dict[str, tuple[str, Optional[str]]] = {
        "base_not_protected": (
            f"retarget at {default_branch}, or land the parent first", author
        ),
        "protection_unverified": (
            "the target branch does not report live protection; integration refuses "
            "without it", None
        ),
        "draft": ("mark ready for review", author),
        "base_tip_unreadable": ("the live base ref could not be read; read again", None),
        "no_verdict": ("review", reviewer),
        "verdict_unverified": (
            "the verdict's carrier did not authenticate; treat it as absent and review", reviewer
        ),
        "verdict_not_independent": (
            "the verdict names one runtime as both reviewer and author; a new "
            "independent review is required", None
        ),
        "reviewer_unsupported": (
            "the verdict names a reviewer the integration command cannot "
            "execute as; a supported runtime must review it", None
        ),
        "verdict_blocks": ("address the block", author),
        "verdict_head_stale": ("review the current head", reviewer),
        "verdict_base_branch_mismatch": (
            "the verdict names a different base branch; review against this one", reviewer
        ),
        "verdict_base_stale": (
            "carry-forward candidate: the base moved without touching this pull "
            "request's paths; re-run the required checks on the merge ref, then "
            "integrate, or refresh and review again"
            if carry_forward_candidate
            else "refresh onto the base tip, then review again",
            reviewer if carry_forward_candidate else author,
        ),
        "ancestry_unreadable": (
            "ancestry against the base tip could not be established; fetch and read again", None
        ),
        "behind_base": (f"bring {default_branch} into the branch", author),
        "gate_unreadable": (
            "the gate could not be evaluated; read again before treating this as ready", None
        ),
        "gate_refuses": ("resolve the gate's own failures", author),
    }
    action, owner = table[driving]
    return {"next_action": action, "next_owner": owner}


# --- readings -------------------------------------------------------------


def _gh_json(args: Sequence[str], *, timeout: int = 60) -> Any:
    result = subprocess.run(
        ["gh", *args], capture_output=True, text=True, timeout=timeout, check=False
    )
    if result.returncode != 0:
        raise QueueReadError(f"read-only GitHub query failed: gh {' '.join(args)}")
    try:
        return json.loads(result.stdout)
    except ValueError:
        raise QueueReadError(f"unreadable JSON from: gh {' '.join(args)}") from None


def _live_base_tip(slug: str, branch: str) -> Optional[str]:
    """The authenticated live tip of ``branch``, or ``None`` if unreadable.

    A local ``origin/<branch>`` is a cache this command neither refreshes nor
    verifies, so after the protected branch moves a stale verdict reads as
    current. The ref is therefore read from GitHub.
    """
    try:
        ref = _gh_json(["api", f"repos/{slug}/git/ref/heads/{branch}"])
    except QueueReadError:
        return None
    if not isinstance(ref, Mapping) or ref.get("ref") != f"refs/heads/{branch}":
        return None
    obj = ref.get("object")
    sha = obj.get("sha") if isinstance(obj, Mapping) else None
    return str(sha) if isinstance(sha, str) and len(sha) == 40 else None


def _branch_protected(slug: str, branch: str) -> Optional[bool]:
    """Whether GitHub reports live protection on ``branch``; ``None`` if unread.

    Equality with the default branch is not protection. `pull_integration`
    requires a positive `protected: true` reading before it will integrate, so
    a queue that reports `integrate` without taking the same reading describes
    a command that would refuse. `protected` is a plain boolean on the branch
    object, so anything but a literal ``True`` is not a positive reading.
    """
    try:
        obj = _gh_json(["api", f"repos/{slug}/branches/{quote(branch, safe='')}"])
    except QueueReadError:
        return None
    if not isinstance(obj, Mapping) or not isinstance(obj.get("protected"), bool):
        return None
    return bool(obj["protected"])


def _verdict_verified(verdict: Verdict) -> Optional[bool]:
    """Whether the canonical line's own carrier authenticates it.

    ``verify_durable_verdict`` fetches the comment the verdict names and binds
    the tuple, the decision, the thread and the author's trust. ``None`` means
    the check itself could not be completed, which is distinct from a verdict
    that was checked and rejected.
    """
    if not verdict.durable_ref or not verdict.durable_ts:
        return False
    try:
        cp.verify_durable_verdict(verdict.as_protocol_dict())
    except cp.ProtocolError:
        return False
    except Exception:  # noqa: BLE001 - an unreadable check is not a rejection
        return None
    return True


def _gate_failures(verdict: Verdict) -> Optional[list[str]]:
    """The canonical gate's own failures for this verdict, or ``None``.

    This is the gate's snapshot and the gate's scoring, not a parallel reading:
    the required-check contract, its producer bindings and the conservative
    treatment of repeated observations all come from ``comms_protocol``.
    """
    try:
        declared = cp.authenticated_gates(verdict.work_object)
        jit = cp.gh_jit_snapshot(
            verdict.as_protocol_dict(), verdict.reviewer_runtime, declared
        )
        _allowed, failures = cp.evaluate_gate_readings(
            verdict.as_protocol_dict(), jit, datetime.now(timezone.utc)
        )
    except Exception:  # noqa: BLE001 - unreadable is reported, never defaulted
        return None
    return list(failures)


def read_queue(owner: str, repository: str, *, repo_root: str) -> list[dict[str, Any]]:
    """Read the live queue and classify it. Read-only: no ref is written."""
    slug = f"{owner}/{repository}"
    repo = _gh_json(["api", f"repos/{slug}", "--jq", "{default_branch:.default_branch}"])
    default_branch = repo.get("default_branch") if isinstance(repo, Mapping) else None
    if not isinstance(default_branch, str) or not default_branch:
        raise QueueReadError("repository did not report a default branch")

    pulls = _gh_json([
        "pr", "list", "--repo", slug, "--state", "open", "--limit", "100", "--json",
        "number,headRefName,headRefOid,baseRefName,isDraft,files",
    ])
    if not isinstance(pulls, list):
        raise QueueReadError("pull request listing was not a list")

    rows = []
    for pull in sorted(pulls, key=lambda p: -int(p["number"])):
        number = int(pull["number"])
        base_ref = str(pull["baseRefName"])
        base_tip = _live_base_tip(slug, base_ref)
        base_protected = _branch_protected(slug, base_ref)
        work_object = f"{slug}#{number}"

        # Every page, through the collector the protocol itself uses. A current
        # PASS on page one and a later BLOCK on page two is otherwise a PASS.
        try:
            comments = cp._gh_json_all(f"repos/{slug}/issues/{number}/comments")
        except Exception:  # noqa: BLE001
            raise QueueReadError(f"could not read the comment history of #{number}") from None
        verdicts = parse_verdicts(comments if isinstance(comments, list) else [], work_object)

        latest = verdicts[-1][1] if verdicts else None
        verified = None if latest is None else _verdict_verified(latest)
        failures = None
        if latest is not None and latest.decision == "PASS" and verified is True:
            # The gate is consulted only where a verified PASS could make this
            # ready; nothing else can reach `integrate`, so nothing else needs
            # the extra authenticated reads.
            failures = _gate_failures(latest)

        contains = _ancestry(repo_root, base_tip, str(pull["headRefOid"]))
        moved = None
        if latest and base_tip and latest.base_sha != base_tip:
            names = _git(repo_root, "diff", "--name-only", f"{latest.base_sha}..{base_tip}")
            moved = None if names is None else frozenset(names)

        rows.append(derive_row(
            pull,
            default_branch=default_branch,
            base_protected=base_protected,
            base_tip=base_tip,
            verdicts=verdicts,
            verdict_verified=verified,
            gate_failures=failures,
            head_contains_base=contains,
            base_paths_changed=moved,
        ))
    return rows


def _git(repo_root: str, *args: str) -> Optional[list[str]]:
    result = subprocess.run(
        ["git", "-C", repo_root, *args], capture_output=True, text=True, check=False
    )
    return result.stdout.splitlines() if result.returncode == 0 else None


def _ancestry(repo_root: str, base_tip: Optional[str], head: str) -> Optional[bool]:
    """Whether ``head`` contains ``base_tip``, or ``None`` if unestablished.

    A missing object answers nothing, so the objects are required to be present
    before the probe's exit status is read as an answer.
    """
    if not base_tip:
        return None
    for oid in (base_tip, head):
        probe = subprocess.run(
            ["git", "-C", repo_root, "cat-file", "-e", f"{oid}^{{commit}}"],
            capture_output=True, text=True, check=False,
        )
        if probe.returncode != 0:
            return None
    result = subprocess.run(
        ["git", "-C", repo_root, "merge-base", "--is-ancestor", base_tip, head],
        capture_output=True, text=True, check=False,
    )
    return result.returncode == 0 if result.returncode in (0, 1) else None
