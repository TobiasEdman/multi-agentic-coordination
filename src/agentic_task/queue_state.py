"""Derive what blocks each open pull request, and whose move is next.

Read-only throughout. This exists because the queue's state was being
reconstructed by hand, and a hand-reconstruction was wrong twice in one day:
a checkpoint recorded one pull request's base branch as the protected branch
when it was another pull request's feature branch, which inverted the conclusion
about what could land.

The derivation is a pure function over injected readings, so the classification
is testable without a network, and the input readers are thin. Nothing here
decides anything: it reports the readings and names the earliest obstacle.

Two deliberate choices:

* The verdict parser is ``comms_protocol.VERDICT_LINE_RE`` -- the same one the
  gate reads. A second parser here could accept a line the gate rejects, or
  reject one it accepts, and the queue would then describe a state the gate
  does not act on.
* Every blocker that holds is reported, not just the first. A precedence order
  is a presentation choice, not a fact about the repository, so the order picks
  which obstacle drives ``next_action`` and the rest stay visible.
"""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass
from typing import Any, Iterable, Mapping, Optional, Sequence

from agentic_task import comms_protocol as cp

#: The runtimes that can review each other. Independence is runtime-level, so
#: the reviewer of a work object is the runtime that did not author it.
RUNTIMES = ("claude", "codex")

#: Blockers in the order that decides which one drives ``next_action``. A
#: blocker earlier in this tuple is one whose remedy does not depend on the
#: later ones being resolved first.
BLOCKER_ORDER = (
    "base_not_protected",
    "draft",
    "base_tip_unreadable",
    "no_verdict",
    "verdict_blocks",
    "verdict_head_stale",
    "verdict_base_stale",
    "checks_unreadable",
    "checks_failing",
    "behind_base",
)


class QueueReadError(Exception):
    """A reading failed or was unreadable. Nothing is inferred from it."""


@dataclass(frozen=True)
class Verdict:
    """One canonical verdict line, as the gate reads it."""

    decision: str
    work_object: str
    head_sha: str
    base_ref_name: str
    base_sha: str
    reviewer_runtime: str
    author_runtime: str


def parse_verdicts(
    comments: Iterable[Mapping[str, Any]], work_object: str
) -> list[tuple[int, Verdict]]:
    """Canonical verdict lines for one work object, in comment-id order.

    A comment carrying more than one canonical line is skipped, matching
    ``latest_pass_verdict``: ambiguity is not resolved by picking one of them.
    A line naming a different work object is skipped even when it appears on
    this pull request's thread, because the line's own object is authority.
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
            Verdict(decision, obj, head, base_name, base, reviewer, author),
        ))
    return sorted(found, key=lambda item: item[0])


def other_runtime(runtime: str) -> str:
    """The runtime that reviews ``runtime``'s work."""
    if runtime not in RUNTIMES:
        raise QueueReadError(f"unknown runtime {runtime!r}; cannot derive its reviewer")
    return next(candidate for candidate in RUNTIMES if candidate != runtime)


def author_from_branch(branch: str) -> Optional[str]:
    """The runtime a branch name declares, or ``None`` if it declares none.

    ``agent/<initials>/<runtime>/<area>-<slug>`` is the convention. A branch
    that does not follow it declares nothing, which is reported rather than
    guessed at.
    """
    parts = branch.split("/")
    if len(parts) >= 4 and parts[0] == "agent" and parts[2] in RUNTIMES:
        return parts[2]
    return None


def derive_row(
    pull: Mapping[str, Any],
    *,
    default_branch: str,
    base_tip: Optional[str],
    verdicts: Sequence[tuple[int, Verdict]],
    checks: Mapping[str, str],
    required_contexts: Optional[frozenset[str]],
    head_contains_base: Optional[bool],
    base_paths_changed: Optional[frozenset[str]],
) -> dict[str, Any]:
    """Classify one pull request from readings that were already taken.

    ``None`` for ``required_contexts``, ``head_contains_base`` or
    ``base_paths_changed`` means the reading could not be established. Each is
    reported as unreadable rather than defaulted, because defaulting an
    unreadable contract in the permissive direction is how a queue reports a
    pull request as ready when nobody established that it is.
    """
    base_ref = str(pull["baseRefName"])
    head_sha = str(pull["headRefOid"])
    touched = frozenset(str(entry["path"]) for entry in pull.get("files") or ())
    latest = verdicts[-1][1] if verdicts else None

    declared_author = author_from_branch(str(pull["headRefName"]))
    author = latest.author_runtime if latest is not None else declared_author
    reviewer = other_runtime(author) if author in RUNTIMES else None

    blockers: list[str] = []
    if base_ref != default_branch:
        blockers.append("base_not_protected")
    if pull.get("isDraft") is True:
        blockers.append("draft")

    head_current = base_current = None
    if base_tip is None:
        # Unreadable is not stale. A base whose tip could not be read says
        # nothing about whether the verdict binds it, so neither claim is made.
        blockers.append("base_tip_unreadable")
    if latest is None:
        blockers.append("no_verdict")
    else:
        head_current = latest.head_sha == head_sha
        base_current = None if base_tip is None else latest.base_sha == base_tip
        if not head_current:
            blockers.append("verdict_head_stale")
        elif latest.decision == "BLOCK":
            # A content objection does not lapse because the base moved. The
            # author still owes the fix, and reporting base staleness as the
            # driving blocker would hand the next step to the reviewer.
            blockers.append("verdict_blocks")
        if base_current is False:
            blockers.append("verdict_base_stale")

    if required_contexts is None:
        blockers.append("checks_unreadable")
        failing: list[str] = []
    else:
        failing = sorted(
            context for context in required_contexts if checks.get(context) != "SUCCESS"
        )
        if failing:
            blockers.append("checks_failing")

    if head_contains_base is False:
        blockers.append("behind_base")

    # A PASS whose only staleness is the base SHA, where the base gained no
    # path this pull request also touches, is what phase 2's carry-forward rule
    # would preserve. Reported as a candidate, never as a decision: path
    # non-overlap alone is fail-open for semantic drift, and the rule also
    # requires the required checks green against the current base.
    #
    # Restricted to a PASS on purpose. A BLOCK also survives a base move, but
    # carrying it forward unblocks nothing, and the flag drives a next action
    # about landing.
    overlap = None if base_paths_changed is None else sorted(touched & base_paths_changed)
    carry_forward_candidate = bool(
        latest is not None
        and latest.decision == "PASS"
        and head_current
        and base_current is False
        and overlap == []
    )

    driving = next((name for name in BLOCKER_ORDER if name in blockers), None)
    return {
        "number": int(pull["number"]),
        "head_sha": head_sha,
        "base_ref": base_ref,
        "base_tip": base_tip,
        "author_runtime": author,
        "reviewer_runtime": reviewer,
        "author_declared_by_branch": declared_author,
        "verdict": None if latest is None else {
            "decision": latest.decision,
            "reviewer_runtime": latest.reviewer_runtime,
            "author_runtime": latest.author_runtime,
            "head_current": head_current,
            "base_current": base_current,
            "comment_id": verdicts[-1][0],
        },
        "verdict_count": len(verdicts),
        "required_checks_failing": failing,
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

    ``owner`` is ``None`` wherever the runtime could not be established. A step
    attributed to the wrong runtime is worse than one attributed to nobody,
    because the wrong owner reads as someone else's problem.
    """
    if driving is None:
        return {"next_action": "integrate", "next_owner": reviewer}
    table: dict[str, tuple[str, Optional[str]]] = {
        "base_not_protected": (
            f"retarget at {default_branch}, or land the parent first", author
        ),
        "draft": ("mark ready for review", author),
        "base_tip_unreadable": ("fetch the base ref, then read the queue again", None),
        "no_verdict": ("review", reviewer),
        "verdict_blocks": ("address the block", author),
        "verdict_head_stale": ("review the current head", reviewer),
        "verdict_base_stale": (
            "carry the verdict forward once phase 2 lands, or refresh and review again"
            if carry_forward_candidate
            else "refresh onto the base tip, then review again",
            reviewer if carry_forward_candidate else author,
        ),
        "checks_unreadable": ("establish the required-check contract", None),
        "checks_failing": ("make the required checks green", author),
        "behind_base": (f"bring {default_branch} into the branch", author),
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


def _git(repo_root: str, *args: str) -> Optional[list[str]]:
    result = subprocess.run(
        ["git", "-C", repo_root, *args], capture_output=True, text=True, check=False
    )
    return result.stdout.splitlines() if result.returncode == 0 else None


def read_queue(owner: str, repository: str, *, repo_root: str) -> list[dict[str, Any]]:
    """Read the live queue and classify it. Read-only: no ref is written."""
    slug = f"{owner}/{repository}"
    repo = _gh_json(["api", f"repos/{slug}", "--jq", "{default_branch:.default_branch}"])
    default_branch = repo.get("default_branch") if isinstance(repo, Mapping) else None
    if not isinstance(default_branch, str) or not default_branch:
        raise QueueReadError("repository did not report a default branch")

    required = _required_contexts(slug, default_branch)
    pulls = _gh_json([
        "pr", "list", "--repo", slug, "--state", "open", "--limit", "100", "--json",
        "number,headRefName,headRefOid,baseRefName,isDraft,files,statusCheckRollup",
    ])
    if not isinstance(pulls, list):
        raise QueueReadError("pull request listing was not a list")

    rows = []
    for pull in sorted(pulls, key=lambda p: -int(p["number"])):
        base_ref = str(pull["baseRefName"])
        tip_lines = _git(repo_root, "rev-parse", f"origin/{base_ref}")
        base_tip = tip_lines[0] if tip_lines else None
        work_object = f"{slug}#{int(pull['number'])}"
        comments = _gh_json([
            "api", f"repos/{slug}/issues/{int(pull['number'])}/comments?per_page=100",
        ])
        verdicts = parse_verdicts(comments if isinstance(comments, list) else [], work_object)

        contains = None
        if base_tip:
            probe = subprocess.run(
                ["git", "-C", repo_root, "merge-base", "--is-ancestor",
                 base_tip, str(pull["headRefOid"])],
                capture_output=True, text=True, check=False,
            )
            contains = probe.returncode == 0 if probe.returncode in (0, 1) else None

        moved = None
        if verdicts and base_tip and verdicts[-1][1].base_sha != base_tip:
            names = _git(repo_root, "diff", "--name-only",
                         f"{verdicts[-1][1].base_sha}..{base_tip}")
            moved = None if names is None else frozenset(names)

        rows.append(derive_row(
            pull,
            default_branch=default_branch,
            base_tip=base_tip,
            verdicts=verdicts,
            checks=_check_states(pull.get("statusCheckRollup")),
            required_contexts=required,
            head_contains_base=contains,
            base_paths_changed=moved,
        ))
    return rows


def _check_states(rollup: Any) -> dict[str, str]:
    """Map each reported check to its conclusion, keyed by the context name."""
    states: dict[str, str] = {}
    for entry in rollup or ():
        if not isinstance(entry, Mapping):
            continue
        name = entry.get("name") or entry.get("context")
        state = entry.get("conclusion") or entry.get("state")
        if isinstance(name, str) and isinstance(state, str):
            states[name] = state.upper()
    return states


def _required_contexts(slug: str, branch: str) -> Optional[frozenset[str]]:
    """Required check contexts on ``branch``, or ``None`` if unreadable.

    ``None`` is deliberately distinct from an empty set: empty means the branch
    verifiably requires nothing, while ``None`` means the contract could not be
    read and must not be narrowed.
    """
    try:
        protection = _gh_json([
            "api", f"repos/{slug}/branches/{branch}/protection/required_status_checks",
        ])
    except QueueReadError:
        return None
    if not isinstance(protection, Mapping):
        return None
    declared = protection.get("checks")
    if not isinstance(declared, list):
        return None
    contexts = {
        entry.get("context") for entry in declared
        if isinstance(entry, Mapping) and isinstance(entry.get("context"), str)
    }
    if len(contexts) != len(declared):
        return None
    return frozenset(str(context) for context in contexts)
