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
import re
import subprocess
from dataclasses import asdict, dataclass
from pathlib import Path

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
_ZERO_DIGEST = re.compile(r"^(?:0{40}|0{64})$")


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
    lock = repo / ".agents" / "toolchain-lock.json"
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
    if not lock.is_file():
        findings.append(
            Finding(
                "warning",
                "toolchain-lock-missing",
                "install-manifest present but toolchain-lock.json is absent "
                "(variance under investigation in task 0011)",
            )
        )
        return findings
    try:
        value = json.loads(lock.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        findings.append(Finding("error", "toolchain-lock-unreadable", "toolchain-lock.json is not valid JSON"))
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
    if _contains_placeholder_digest(value):
        findings.append(
            Finding(
                "warning",
                "toolchain-lock-placeholder",
                "toolchain-lock.json carries placeholder digests; the operator release "
                "bundle is unpublished (task 0011; interim rule of 2026-08-31 applies)",
            )
        )
    return findings


def _contains_placeholder_digest(value: object) -> bool:
    """Find zero SHA-1/SHA-256 sentinels anywhere in release provenance."""
    if isinstance(value, str):
        return _ZERO_DIGEST.fullmatch(value) is not None
    if isinstance(value, dict):
        return any(_contains_placeholder_digest(item) for item in value.values())
    if isinstance(value, list):
        return any(_contains_placeholder_digest(item) for item in value)
    return False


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
    for sha in revs:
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


def run_doctor(repo: Path) -> list[Finding]:
    findings: list[Finding] = []
    findings.extend(check_workflow_pinning(repo))
    findings.extend(check_review_profile(repo))
    findings.extend(check_toolchain_provenance(repo))
    findings.extend(check_branch_and_trailers(repo))
    return findings


def findings_as_json(findings: list[Finding]) -> str:
    return json.dumps([asdict(finding) for finding in findings], indent=2, sort_keys=True)
