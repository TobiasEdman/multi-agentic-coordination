"""Posture doctor — mechanical verification of agent-collaboration conventions.

Task 0012.  Field evidence (2026-08-30/31): across one working session, prose
rules were violated or nearly violated eight times; the only violation stopped
before shipping without a human was the one that met a test.  This module
turns the highest-cost conventions into checks that travel with every repo.

Checks are repository-local and offline.  Workflow inspection is
line-oriented on purpose: the core package has no YAML dependency, and the
properties asserted (action pinning, permission grants) are textual.  A
structural parser can replace it without changing finding codes.

Severities: ``error`` fails the doctor (exit 1); ``warning`` reports without
failing.  Known fleet-wide gaps stay warnings until their ledger task closes
— a check that is red everywhere on day one gets deleted, not respected.
"""

from __future__ import annotations

import json
import os
import re
import stat
import subprocess
from dataclasses import asdict, dataclass
from pathlib import Path

from agentic_task import pull_integration as _integration
from agentic_task.channels import inventory_problems, load_inventory
from agentic_task.github_app import bot_noreply_email, branch_update_mismatch

# Floating action refs are tolerated in general (warning) but not in a
# workflow that can mint an app token: a moved tag then runs arbitrary
# upstream code with that capability.
_USES_PATTERN = re.compile(r"^\s*(?:-\s*)?uses:\s*([A-Za-z0-9_.-]+/[A-Za-z0-9_./-]+)@(\S+)")
_PINNED_REF = re.compile(r"[0-9a-f]{40}")
_ID_TOKEN_GRANT = re.compile(r"^\s*id-token:\s*write", re.MULTILINE)

_VERIFIED_TRAILER = re.compile(r"^verified-by:\s*\S", re.IGNORECASE | re.MULTILINE)
_ATTRIBUTION_TRAILER = re.compile(
    r"^co-authored-by:\s*([^<\n]+)<([^>\n]+)>", re.IGNORECASE | re.MULTILINE
)
# Model-family keyword → the vendor domain its attribution must carry.
_VENDOR_DOMAINS: tuple[tuple[str, str], ...] = (
    ("claude", "anthropic.com"),
    ("fable", "anthropic.com"),
    ("opus", "anthropic.com"),
    ("sonnet", "anthropic.com"),
    ("haiku", "anthropic.com"),
    ("codex", "openai.com"),
    ("gpt", "openai.com"),
    ("mistral", "mistral.ai"),
)
_AGENT_RUNTIMES = {"claude", "codex", "mistral"}
# Read only for the numeric user id; branch_update_mismatch checks the rest.
_NOREPLY_USER_ID = re.compile(r"([1-9][0-9]{0,9})\+[^@\s]+@users\.noreply\.github\.com")
# The committer GitHub records on a merge it makes server-side.
_GITHUB_COMMITTER = "noreply@github.com"
_ZERO_DIGEST = re.compile(r"^(?:0{40}|0{64})$")
_MAX_TOOLCHAIN_LOCK_BYTES = 1024 * 1024
_MAX_TOOLCHAIN_LOCK_DEPTH = 128


@dataclass(frozen=True)
class Finding:
    severity: str  # "error" | "warning"
    code: str
    message: str


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=False,
    )


def check_workflow_pinning(repo: Path) -> list[Finding]:
    findings: list[Finding] = []
    workflows = sorted((repo / ".github" / "workflows").glob("*.y*ml"))
    for workflow in workflows:
        text = workflow.read_text(encoding="utf-8", errors="replace")
        grants_id_token = bool(_ID_TOKEN_GRANT.search(text))
        for line in text.splitlines():
            match = _USES_PATTERN.match(line)
            if not match:
                continue
            action, ref = match.groups()
            if action.startswith("./") or _PINNED_REF.fullmatch(ref):
                continue
            severity = "error" if grants_id_token else "warning"
            findings.append(
                Finding(
                    severity,
                    "workflow-action-floating",
                    f"{workflow.name}: {action}@{ref} is not SHA-pinned"
                    + (" and the workflow grants id-token: write" if grants_id_token else ""),
                )
            )
    return findings


def check_review_profile(repo: Path) -> list[Finding]:
    findings: list[Finding] = []
    marker_path = repo / ".agents" / "review-profile.json"
    profile: str | None = None
    if marker_path.is_file():
        try:
            declared = json.loads(marker_path.read_text(encoding="utf-8"))
            profile = declared.get("profile") if isinstance(declared, dict) else None
        except json.JSONDecodeError:
            profile = None
        if profile not in {"advisory", "functioning"}:
            findings.append(
                Finding(
                    "error",
                    "review-profile-invalid",
                    ".agents/review-profile.json must declare profile advisory|functioning",
                )
            )
            return findings

    review_workflows = sorted((repo / ".github" / "workflows").glob("*agent-review*"))
    if not review_workflows:
        if profile == "functioning":
            findings.append(
                Finding(
                    "warning",
                    "review-profile-unused",
                    "profile declares functioning but no agent-review workflow exists",
                )
            )
        return findings

    text = "\n".join(w.read_text(encoding="utf-8", errors="replace") for w in review_workflows)
    grants_id_token = bool(_ID_TOKEN_GRANT.search(text))
    if profile is None:
        findings.append(
            Finding(
                "warning",
                "review-profile-undeclared",
                "agent-review workflow present but .agents/review-profile.json is missing; "
                "declare advisory or functioning so posture can be asserted",
            )
        )
        return findings
    if profile == "advisory" and grants_id_token:
        findings.append(
            Finding(
                "error",
                "review-profile-violated",
                "profile is advisory but the agent-review workflow grants id-token: write "
                "(app-token capability); an advisory reviewer must not be able to authenticate",
            )
        )
    if profile == "functioning" and not grants_id_token:
        findings.append(
            Finding(
                "error",
                "review-profile-violated",
                "profile is functioning but the agent-review workflow lacks id-token: write; "
                "the reviewer cannot authenticate and every review run will fail or skip",
            )
        )
    return findings


def check_toolchain_provenance(repo: Path) -> list[Finding]:
    findings: list[Finding] = []
    manifest = repo / ".agents" / "install-manifest.json"
    if not manifest.is_file():
        if (repo / ".agents").is_dir():
            findings.append(
                Finding(
                    "warning",
                    "install-manifest-missing",
                    ".agents/ exists without install-manifest.json; "
                    "coordination layer was not installed by the installer",
                )
            )
        return findings
    try:
        lock_text = _read_bounded_toolchain_lock(repo)
    except FileNotFoundError:
        findings.append(
            Finding(
                "warning",
                "toolchain-lock-missing",
                "install-manifest present but toolchain-lock.json is absent; "
                "repair this install with exact verified init --apply from the "
                "published operator release",
            )
        )
        return findings
    except (OSError, UnicodeError):
        findings.append(
            Finding(
                "error",
                "toolchain-lock-unreadable",
                "toolchain-lock.json is not readable bounded JSON",
            )
        )
        return findings
    try:
        value = json.loads(lock_text)
    except (ValueError, RecursionError):
        findings.append(
            Finding(
                "error",
                "toolchain-lock-unreadable",
                "toolchain-lock.json is not readable bounded JSON",
            )
        )
        return findings
    if not isinstance(value, dict):
        findings.append(
            Finding(
                "error",
                "toolchain-lock-unreadable",
                "toolchain-lock.json must contain a JSON object",
            )
        )
        return findings
    if _json_depth_exceeds(value, _MAX_TOOLCHAIN_LOCK_DEPTH):
        findings.append(
            Finding(
                "error",
                "toolchain-lock-unreadable",
                "toolchain-lock.json exceeds the bounded JSON nesting depth",
            )
        )
        return findings
    if _contains_placeholder_digest(value):
        findings.append(
            Finding(
                "warning",
                "toolchain-lock-placeholder",
                "toolchain-lock.json carries placeholder digests; refresh this install "
                "with exact verified init --apply from the published operator release",
            )
        )
    return findings


def _read_bounded_toolchain_lock(repo: Path) -> str:
    """Read one lock through no-follow descriptors with a hard byte cap."""

    if not hasattr(os, "O_NOFOLLOW") or os.open not in os.supports_dir_fd:
        raise OSError("descriptor-bound lock inspection is unavailable")
    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    directory_flags |= getattr(os, "O_CLOEXEC", 0)
    file_flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0)
    file_flags |= getattr(os, "O_CLOEXEC", 0)
    repo_fd = os.open(repo, directory_flags)
    agents_fd = -1
    lock_fd = -1
    try:
        agents_fd = os.open(".agents", directory_flags, dir_fd=repo_fd)
        before = os.stat("toolchain-lock.json", dir_fd=agents_fd, follow_symlinks=False)
        lock_fd = os.open("toolchain-lock.json", file_flags, dir_fd=agents_fd)
        opened = os.fstat(lock_fd)
        if (
            not stat.S_ISREG(opened.st_mode)
            or opened.st_nlink != 1
            or opened.st_size > _MAX_TOOLCHAIN_LOCK_BYTES
            or (before.st_dev, before.st_ino, before.st_size)
            != (opened.st_dev, opened.st_ino, opened.st_size)
        ):
            raise OSError("unsafe or oversized toolchain lock")
        chunks: list[bytes] = []
        remaining = _MAX_TOOLCHAIN_LOCK_BYTES + 1
        while remaining:
            chunk = os.read(lock_fd, min(64 * 1024, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        content = b"".join(chunks)
        after = os.fstat(lock_fd)
        if (
            len(content) > _MAX_TOOLCHAIN_LOCK_BYTES
            or len(content) != opened.st_size
            or (after.st_dev, after.st_ino, after.st_size)
            != (opened.st_dev, opened.st_ino, opened.st_size)
        ):
            raise OSError("toolchain lock changed during bounded read")
        return content.decode("utf-8", "strict")
    finally:
        if lock_fd >= 0:
            os.close(lock_fd)
        if agents_fd >= 0:
            os.close(agents_fd)
        os.close(repo_fd)


def _json_depth_exceeds(value: object, limit: int) -> bool:
    """Bound diagnostic traversal independently of parser recursion limits."""
    pending = [(value, 1)]
    while pending:
        current, depth = pending.pop()
        if depth > limit:
            return True
        child_depth = depth + 1
        if isinstance(current, dict):
            pending.extend((child, child_depth) for child in current.values())
        elif isinstance(current, list):
            pending.extend((child, child_depth) for child in current)
    return False


def _contains_placeholder_digest(value: object) -> bool:
    """Find zero SHA-1/SHA-256 sentinels anywhere in release provenance."""
    pending = [value]
    while pending:
        current = pending.pop()
        if isinstance(current, str):
            if _ZERO_DIGEST.fullmatch(current) is not None:
                return True
        elif isinstance(current, dict):
            pending.extend(current.values())
        elif isinstance(current, list):
            pending.extend(current)
    return False


def _is_app_branch_update(repo: Path, sha: str, branch_commits: set[str]) -> bool:
    """Whether ``sha`` is the merge ``agentic-task author update-branch`` makes.

    ``branch_commits`` is base..HEAD. The commit is GitHub's, authored by the
    Coordinator bot, and carries no trailers by design (task 0081). It must
    pass the transport's own confirmation predicate, with the head bound to
    its one parent on the branch and the base to its one parent on the base,
    so the predicate decides the parent count and order. The committer check
    keeps out merges made locally under the bot's name, and the tree check
    means the commit carries no change of its own. Identity here is text:
    this is hygiene, like the trailer check, not proof of who made it.
    """
    # GitHub signs the commit; log.showSignature would prepend gpg lines.
    read = _git(repo, "log", "-1", "--no-show-signature", "--format=%P%n%ae%n%ce%n%T", sha)
    fields = read.stdout.split("\n")
    if read.returncode != 0 or len(fields) < 4:
        return False
    parents, (author, committer, tree) = tuple(fields[0].split()), fields[1:4]
    user = _NOREPLY_USER_ID.fullmatch(author)
    if user is None or committer != _GITHUB_COMMITTER:
        return False
    # A parent of a base..HEAD commit is either in base..HEAD or on the base.
    heads = [parent for parent in parents if parent in branch_commits]
    bases = [parent for parent in parents if parent not in branch_commits]
    if len(heads) != 1 or len(bases) != 1:
        return False
    if branch_update_mismatch(
        parents, author, head_sha=heads[0], base_sha=bases[0],
        bot_email=bot_noreply_email(int(user.group(1)), _integration._BOT_LOGIN),
    ):
        return False
    merged = _git(repo, "merge-tree", "--write-tree", *parents)
    return merged.returncode == 0 and merged.stdout.split("\n", 1)[0] == tree


def check_branch_and_trailers(repo: Path) -> list[Finding]:
    findings: list[Finding] = []
    branch = _git(repo, "branch", "--show-current").stdout.strip()
    if not branch.startswith("agent/"):
        return findings

    segments = branch.split("/")
    if len(segments) < 4 or segments[2] not in _AGENT_RUNTIMES:
        findings.append(
            Finding(
                "error",
                "branch-naming",
                f"agent branch {branch!r} does not match "
                "agent/<initials>/<runtime claude|codex|mistral>/<area-slug>",
            )
        )

    base = next(
        (
            candidate
            for candidate in ("origin/main", "origin/master", "main", "master")
            if _git(repo, "rev-parse", "--verify", "--quiet", candidate).returncode == 0
        ),
        None,
    )
    if base is None:
        findings.append(
            Finding("warning", "trailers-unverifiable", "no main/master base found to diff against")
        )
        return findings
    revs = _git(repo, "rev-list", f"{base}..HEAD").stdout.split()
    branch_commits = set(revs)
    for sha in revs:
        if _is_app_branch_update(repo, sha, branch_commits):
            continue
        body = _git(repo, "log", "-1", "--format=%B", sha).stdout
        short = sha[:9]
        if not _VERIFIED_TRAILER.search(body):
            findings.append(
                Finding("error", "trailer-verified-by-missing", f"{short}: no Verified-by: trailer")
            )
        attribution = _ATTRIBUTION_TRAILER.search(body)
        if attribution is None:
            findings.append(
                Finding(
                    "error",
                    "trailer-attribution-missing",
                    f"{short}: no Co-Authored-By: trailer on an agent-branch commit",
                )
            )
            continue
        name = attribution.group(1).strip().lower()
        email = attribution.group(2).strip().lower()
        for keyword, domain in _VENDOR_DOMAINS:
            if keyword in name and not email.endswith(domain):
                findings.append(
                    Finding(
                        "error",
                        "trailer-vendor-mismatch",
                        f"{short}: attribution names {keyword!r} but the address is {email!r} "
                        f"(expected @{domain})",
                    )
                )
                break
    return findings


def check_channels(repo: Path) -> list[Finding]:
    """Declared channel topology versus what the task ledger shows.

    The declaration answers "who am I coordinating with, and how do I reach
    them" — the question two sessions in a row answered wrongly by inspecting
    a local session store that hosted peers never appear in.
    """
    return [
        Finding(severity, code, message)
        for severity, code, message in inventory_problems(load_inventory(repo))
    ]


def check_people(repo: Path) -> list[Finding]:
    """The roster in the checkout parses under the gate's own rules."""
    from agentic_task.people import roster_problems

    return [Finding(severity, code, message) for severity, code, message in roster_problems(repo)]


def run_doctor(repo: Path) -> list[Finding]:
    findings: list[Finding] = []
    findings.extend(check_workflow_pinning(repo))
    findings.extend(check_review_profile(repo))
    findings.extend(check_toolchain_provenance(repo))
    findings.extend(check_branch_and_trailers(repo))
    findings.extend(check_channels(repo))
    findings.extend(check_people(repo))
    return findings


def findings_as_json(findings: list[Finding]) -> str:
    return json.dumps([asdict(finding) for finding in findings], indent=2, sort_keys=True)
