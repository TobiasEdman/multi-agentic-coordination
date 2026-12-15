#!/usr/bin/python3 -I
"""Commit coordination protection in one isolated, resumable worktree."""

from __future__ import annotations

import sys

if __name__ == "__main__" and not sys.flags.isolated:
    sys.stdout.write('{"error": "operator must run via /usr/bin/python3 -I", "status": "error"}\n')
    raise SystemExit(2)

import argparse
import datetime as dt
import fcntl
import hashlib
import json
import os
import pwd
import re
import signal
import stat
import subprocess
import tempfile
import threading
import uuid
import zipfile
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator, Mapping
from urllib.parse import urlsplit


# The operator works under the invoking account's home directory, taken from
# the account database rather than from HOME, which the caller controls.
def _account_home() -> Path:
    try:
        home = Path(pwd.getpwuid(os.getuid()).pw_dir)
    except KeyError:
        home = Path()
    if not home.is_absolute():
        # No passwd entry (for example an arbitrary container uid), or an empty
        # or relative home field: use a path that cannot exist, so the
        # trusted-directory checks fail closed later.
        return Path("/nonexistent-account-home")
    return home


ACCOUNT_HOME = _account_home()
DEVELOPER_ROOT = ACCOUNT_HOME / "Developer"
CODEX_STATE = ACCOUNT_HOME / ".Codex"
PRIVATE_TEMP_ROOT = Path("/private/tmp")
INSTALLER_SOURCE_ROOT = (
    DEVELOPER_ROOT / ".agentic-task-runtime/lib/python3.11/site-packages/agentic_task"
)
SYSTEM_PYTHON = Path(
    "/Library/Developer/CommandLineTools/Library/Frameworks/"
    "Python3.framework/Versions/3.9/bin/python3.9"
)
SYSTEM_STDLIB = Path(
    "/Library/Developer/CommandLineTools/Library/Frameworks/"
    "Python3.framework/Versions/3.9/lib/python3.9"
)
PINNED_INSTALLER_FILES = {
    "agentic_task/__init__.py": "4cb311307e1721ac3fc1d2e8fea9cc3fa4e91df1c9f63a64292d9bdabdf25a04",
    "agentic_task/installer.py": "bd891ca9cdc08430e3ddc2dd1a4309939d0c2ee543e1d6db1ad6b229fd2f9c9e",
    "agentic_task/resources/__init__.py": "65d6544105f4a849122aa0fa2fe35ac5678bbbbc21ef35c8b6b17ecf3742aa97",
    "agentic_task/resources/agent-review.yml": "a3130e81fa381fb4348515e73da480349de3edd2d52b126cd8e0ebc53a6b1ee6",
    "agentic_task/resources/agents-block-installer-v1.md": "39c3f991db927ee97924d391fed3be6596032d021c0cb889c18a18c3901d1a26",
    "agentic_task/resources/agents-block.md": "ef274e0ac0349ea70197916b06288e4685ee2965f3bc29b1e48f6337c9d1f7ef",
    "agentic_task/resources/agents-readme-legacy-v1.md": "5ce04d8e78f2059fbf3a4f7990b67c743f759830132fe1bea3a97214d666c4b2",
    "agentic_task/resources/agents-readme-legacy-v2.md": "3f76a66b4c7ee87d7f056a477c55d5801735e3f93b530b39d5eddba6c39b766c",
    "agentic_task/resources/agents-readme-legacy-v3.md": "ef06353aa4f79de929e66c613577c380e46ee7715c70f7f705c3154b753a678b",
    "agentic_task/resources/agents-readme-installer-v1.md": "a746f158a6d68672b83fb77701307b16b5746247a7b7678dd796bf9035ccacb3",
    "agentic_task/resources/agents-readme.md": "6838c4f7586b753a9161fa880d8c87167502bdbcfa12d5db626a155c721a1d85",
    "agentic_task/resources/claude-block-installer-v1.md": "a09852ae44186ea824554a23f3707d9cbb53570ab7c6136e46e81e32d2632cc3",
    "agentic_task/resources/claude-block.md": "9c1ee5230c4aa5e9443182cf1e7e8276aaa6a6a2081379a0c48c571804c058d1",
    "agentic_task/resources/docs-reviewer.md": "030d3ad225510eeff93442f7b9f5cc2c7ee030a6ab2ebfaf503bf4e3b5d1094e",
    "agentic_task/resources/pragmatic-reviewer.md": "6eb2c392a1a61d3bc02b8e9090fcf4ebed3a529231832fe76113ab55d925f968",
    "agentic_task/resources/schema-installer-v1.json": "3e0c5f42d05e87decc36fa234336f3c8d161489f09c818cb9bcd865d14f17894",
    "agentic_task/resources/schema.json": "3979a5a7446596622ec7a8f2824b433aaee568ea8e08245c91e3a192fe06481f",
    "agentic_task/resources/security-reviewer.md": "b6f14345ebf2a5c3640310b043e01be99fb95104583b6d3d0a328d1aea8fba20",
    "agentic_task/resources/tasks.gitkeep": "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
}
GIT = Path("/usr/bin/git")
FALSE = Path("/usr/bin/false")
SSH = Path("/usr/bin/ssh")
BRANCH = "agent/te/codex/coordination-protection"
PINNED_INSTALLER_VERSION = "2"
LEGACY_INSTALLER_VERSION = "1"
LEGACY_INSTALLER_PROVENANCE_SHA256 = (
    "069295145f8c670c42a3b6aa32c1c8e279fa6832e46d42d38b37b7234ec63695"
)
COMMAND_TIMEOUT_SECONDS = 55
# Closed registry of agent identities. The vendor domain is bound to the
# runtime rather than supplied by the caller, so a commit can never claim one
# vendor's model under another vendor's domain — the cross-vendor mismatch
# global rule §7 exists to prevent. Only the exact model string is supplied,
# because no process can infer which model is running it.
AGENT_IDENTITIES: dict[str, tuple[str, str]] = {
    "claude": ("claude-agent", "noreply@anthropic.com"),
    "codex": ("codex-agent", "noreply@openai.com"),
    "mistral": ("mistral-agent", "noreply@mistral.ai"),
}
# Duplicated from agentic_task.cli by design: this operator runs standalone
# under /usr/bin/python3 -I against pinned digests and must not import the
# working-tree package. Keep the two maps in sync.
MODEL_FAMILY_RUNTIMES: dict[str, str] = {
    "claude": "claude",
    "opus": "claude",
    "sonnet": "claude",
    "haiku": "claude",
    "fable": "claude",
    "mythos": "claude",
    "gpt": "codex",
    "codex": "codex",
    "chatgpt": "codex",
    "mistral": "mistral",
    "mixtral": "mistral",
    "codestral": "mistral",
    "devstral": "mistral",
    "magistral": "mistral",
    "ministral": "mistral",
    "pixtral": "mistral",
}
_AGENT_MODEL_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._/-]{0,63}")
# Recorded author of operator commits created before the 2026-09-01
# true-contributor ruling (task 0014). History, not policy: verification of
# preserved rollouts must accept what was legitimately written at the time,
# while commits created from now on are held to the bound agent identity.
LEGACY_COMMIT_IDENTITY_ENV = "AGENTIC_ROLLOUT_LEGACY_COMMIT_IDENTITY"


def legacy_commit_identity_from_env(
    environ: Mapping[str, str] | None = None,
) -> tuple[str, str] | None:
    """Return the pre-ruling operator identity, configured as ``Name <email>``.

    The identity is deployment configuration, not source: an operator who
    verifies rollouts preserved from before the ruling sets
    ``AGENTIC_ROLLOUT_LEGACY_COMMIT_IDENTITY``. Unset or empty means no
    legacy human identity is accepted, so verification fails closed.
    """
    raw = (os.environ if environ is None else environ).get(LEGACY_COMMIT_IDENTITY_ENV, "")
    raw = raw.strip()
    if not raw:
        return None
    match = re.fullmatch(r"([^<>\n]*[^<>\s]) <([^<>\s@]+@[^<>\s@]+)>", raw)
    if match is None:
        raise ValueError(f"{LEGACY_COMMIT_IDENTITY_ENV} must have the form 'Name <email>'")
    return match.group(1), match.group(2)


LEGACY_COMMIT_IDENTITY: tuple[str, str] | None = legacy_commit_identity_from_env()
KNOWN_COMMIT_IDENTITIES: tuple[tuple[str, str], ...] = (
    *((LEGACY_COMMIT_IDENTITY,) if LEGACY_COMMIT_IDENTITY is not None else ()),
    *AGENT_IDENTITIES.values(),
)
_ROLLOUT_ATTRIBUTION: tuple[str, str, str] | None = None


def set_rollout_attribution(runtime: str, model: str) -> tuple[str, str, str]:
    """Bind the true agent identity for this rollout run.

    The vendor domain comes from the runtime registry, never the caller. The
    model string is constrained to one safe line (no newline can reach the
    commit-message template, foreclosing trailer injection), and any token
    naming a *known* other-vendor model family is rejected — the measured §7
    incident class ("Codex Fable 5 <noreply@anthropic.com>" on 82 commits).
    Unknown families pass: future model names cannot be enumerated, so this
    rejects known contradictions rather than proving truth.
    """
    global _ROLLOUT_ATTRIBUTION
    identity = AGENT_IDENTITIES.get(runtime)
    if identity is None:
        known = ", ".join(sorted(AGENT_IDENTITIES))
        raise RolloutError(f"unknown rollout runtime {runtime!r}; known: {known}")
    exact_model = model.strip()
    if _AGENT_MODEL_PATTERN.fullmatch(exact_model) is None:
        raise RolloutError(
            "rollout attribution requires an exact single-line model name "
            "(1-64 chars: letters, digits, space, . _ / -)"
        )
    conflict = _model_family_conflict(runtime, exact_model)
    if conflict is not None:
        raise RolloutError(
            f"model {exact_model!r} names a {conflict} model family "
            f"but the rollout runtime is {runtime}"
        )
    _ROLLOUT_ATTRIBUTION = (identity[0], identity[1], exact_model)
    return _ROLLOUT_ATTRIBUTION


def rollout_attribution() -> tuple[str, str, str]:
    """Return (author_name, vendor_email, exact_model); never fall back to a human."""
    if _ROLLOUT_ATTRIBUTION is None:
        raise RolloutError("rollout attribution is unbound; pass --runtime and --model")
    return _ROLLOUT_ATTRIBUTION


def commit_message() -> str:
    _, email, model = rollout_attribution()
    return COMMIT_MESSAGE_TEMPLATE.format(model=model, email=email)


def _model_family_conflict(runtime: str, model: str) -> str | None:
    """Return the conflicting runtime when the model names another vendor's family."""
    for token in re.split(r"[^a-z0-9]+", model.lower()):
        expected = MODEL_FAMILY_RUNTIMES.get(token)
        if expected is not None and expected != runtime:
            return expected
    return None


def _template_render_parts(template: str, message: bytes) -> tuple[str, str] | None:
    """Extract (model, email) when the message is a rendering of the template."""
    pattern = (
        re.escape(template)
        .replace(re.escape("{model}"), r"([A-Za-z0-9][A-Za-z0-9 ._/-]{0,63})")
        .replace(re.escape("{email}"), r"([A-Za-z0-9@.\-]{1,64})")
    )
    match = re.fullmatch(pattern.encode("utf-8"), message)
    if match is None:
        return None
    return match.group(1).decode("utf-8"), match.group(2).decode("utf-8")


def preserved_attribution_ok(
    name: str, email: str, message: bytes, template: str
) -> bool:
    """One preserved commit is one era: identity and message must agree.

    Validating identity and message independently accepted their
    cross-product — a human author with a post-ruling agent trailer, an
    agent author with the pre-ruling literal, or one vendor's model under
    another vendor's domain. The pairing closes that: the recorded legacy
    human identity may carry only the exact pre-ruling literal, and each
    registered agent identity only its own vendor email plus a model that
    passes the same known-family check as new commits.
    """
    legacy_render = template.format(
        model="Codex GPT-5", email="noreply@openai.com"
    ).encode("utf-8")
    if LEGACY_COMMIT_IDENTITY is not None and (name, email) == LEGACY_COMMIT_IDENTITY:
        return message == legacy_render
    for runtime, identity in AGENT_IDENTITIES.items():
        if (name, email) == identity:
            parts = _template_render_parts(template, message)
            if parts is None:
                return False
            model, message_email = parts
            if message_email != email:
                return False
            return _model_family_conflict(runtime, model) is None
    return False
ALLOWED_PATHS = {
    ".agents/README.md",
    ".agents/install-manifest.json",
    ".agents/schema.json",
    ".agents/tasks/.gitkeep",
    "AGENTS.md",
    "CLAUDE.md",
}
SAFE_GIT_CONFIG = (
    "-c",
    "core.hooksPath=/dev/null",
    "-c",
    "core.fsmonitor=false",
    "-c",
    "core.pager=cat",
    "-c",
    "diff.external=",
    "-c",
    "interactive.diffFilter=",
    "-c",
    "commit.gpgsign=false",
    "-c",
    "credential.helper=",
    "-c",
    "core.askPass=",
    "-c",
    "protocol.ext.allow=never",
    "-c",
    "core.gitProxy=none",
    "-c",
    "commit.cleanup=verbatim",
    "-c",
    "core.commentChar=#",
    "-c",
    "i18n.commitEncoding=UTF-8",
    "-c",
    "http.sslVerify=true",
    "-c",
    "http.proxy=",
    "-c",
    "http.extraHeader=",
    "-c",
    "http.saveCookies=false",
    "-c",
    "core.alternateRefsCommand=",
    "-c",
    "core.attributesFile=/dev/null",
)
COMMIT_MESSAGE_TEMPLATE = """Install coordination protection

Concurrent Codex and Claude sessions need a shared, reversible baseline before
they can safely coordinate task claims in this repository.

Add managed runtime instructions, migrate any allowlisted legacy protocol,
and record exact installer ownership and rollback state. Preserve all
repository-specific instructions outside the managed blocks.

Not in this commit: pushes, merges, or remote branch-protection changes.

Verified-by: agentic-task init --apply --json — unchanged on repeat
Verified-by: agentic-task uninit --json — rollback planned; diff check clean
Co-Authored-By: {model} <{email}>
"""
INSTALLER_RUNNER = r"""
import hashlib
import json
import os
import stat
import sys
from pathlib import Path

archive, command, repo_text, *flags = sys.argv[1:]
sys.path.insert(0, archive)
from agentic_task.installer import (
    InstallerError,
    _receipt_path,
    apply_plan,
    plan_init,
    plan_uninit,
)

def read_receipt(path):
    before = path.lstat()
    open_flags = os.O_RDONLY | os.O_CLOEXEC
    if hasattr(os, "O_NOFOLLOW"):
        open_flags |= os.O_NOFOLLOW
    descriptor = os.open(path, open_flags)
    try:
        current = os.fstat(descriptor)
        if (
            current.st_dev != before.st_dev
            or current.st_ino != before.st_ino
            or current.st_size != before.st_size
            or not stat.S_ISREG(current.st_mode)
            or current.st_uid != os.getuid()
            or current.st_nlink != 1
            or stat.S_IMODE(current.st_mode) != 0o600
        ):
            raise RuntimeError("trusted receipt identity changed")
        chunks = []
        while True:
            chunk = os.read(descriptor, 1024 * 1024)
            if not chunk:
                break
            chunks.append(chunk)
    finally:
        os.close(descriptor)
    after = path.lstat()
    if (
        after.st_dev != before.st_dev
        or after.st_ino != before.st_ino
        or after.st_size != before.st_size
        or after.st_mtime_ns != before.st_mtime_ns
        or after.st_ctime_ns != before.st_ctime_ns
    ):
        raise RuntimeError("trusted receipt changed while it was read")
    return b"".join(chunks)

try:
    repo = Path(repo_text).resolve(strict=True)
    flag_set = set(flags)
    if len(flag_set) != len(flags) or not flag_set.issubset({"--apply", "--json"}):
        raise InstallerError("unsupported pinned-installer arguments")
    if "--json" not in flag_set:
        raise InstallerError("pinned installer requires JSON output")
    if command == "init":
        plan = plan_init(repo, "coordination")
    elif command == "uninit":
        plan = plan_uninit(repo)
    else:
        raise InstallerError("unsupported pinned-installer command")
    receipt_path = None
    receipt_bytes = None
    if command == "init":
        receipt_relative = _receipt_path(plan.repo)
        receipt_path = plan.trusted_root / receipt_relative
        receipt_changes = [
            change
            for change in plan.changes
            if change.scope == "trusted" and change.path == receipt_relative
        ]
        if len(receipt_changes) == 1 and receipt_changes[0].after is not None:
            receipt_bytes = receipt_changes[0].after
        elif not plan.changes and plan.status == "unchanged":
            receipt_bytes = read_receipt(receipt_path)
        else:
            raise InstallerError("ambiguous trusted receipt plan")
    result = apply_plan(plan) if "--apply" in flag_set else plan.result(applied=False)
    if receipt_path is not None and receipt_bytes is not None:
        result["trusted_receipt_path"] = str(receipt_path)
        result["trusted_receipt_sha256"] = hashlib.sha256(receipt_bytes).hexdigest()
    print(json.dumps(result, sort_keys=True))
except InstallerError as exc:
    print(json.dumps({"status": "error", "error": str(exc)}, sort_keys=True))
    raise SystemExit(1)
"""
PHASES = (
    "prepared",
    "base_fetched",
    "worktree_created",
    "install_planned",
    "installed",
    "staged",
    "committed",
    "preserved",
)
SAFE_REMOTE_SCHEMES = {"https", "ssh", "git", "file"}
SENSITIVE_PATTERNS = (
    re.compile(r"(?i)([a-z][a-z0-9+.-]*://)[^/@\s]+@"),
    re.compile(r"(?i)(bearer\s+)[^\s]+"),
    re.compile(r"(?i)((?:token|password|passwd|secret)=)[^\s&]+"),
    re.compile(r"\b(?:ghp|github_pat)_[A-Za-z0-9_]+\b"),
)


class RolloutError(RuntimeError):
    """A fail-closed operator error safe to show after redaction."""


class TerminationSignal(BaseException):
    """A process-termination signal converted into a cleanup-capable exception."""

    def __init__(self, signum: int) -> None:
        super().__init__(f"received signal {signal.Signals(signum).name}")
        self.signum = signum


@dataclass(frozen=True)
class CommandResult:
    returncode: int
    stdout: str | bytes
    stderr: str | bytes


@dataclass(frozen=True)
class BaseSpec:
    description: str
    branch_name: str
    remote_url: str | None
    remote_url_sha256: str | None
    advertised_sha: str | None


@dataclass(frozen=True)
class InstallerBinding:
    descriptor: int
    device: int
    inode: int
    size: int
    provenance_sha256: str


def redact(value: str) -> str:
    redacted = value
    redacted = SENSITIVE_PATTERNS[0].sub(r"\1***@", redacted)
    redacted = SENSITIVE_PATTERNS[1].sub(r"\1***", redacted)
    redacted = SENSITIVE_PATTERNS[2].sub(r"\1***", redacted)
    redacted = SENSITIVE_PATTERNS[3].sub("***", redacted)
    return redacted


def redact_sensitive(value: str, sensitive_values: tuple[str, ...]) -> str:
    redacted = value
    for sensitive in sorted(set(sensitive_values), key=len, reverse=True):
        if sensitive:
            fingerprint = hashlib.sha256(sensitive.encode()).hexdigest()[:16]
            redacted = redacted.replace(sensitive, f"<origin-url:{fingerprint}>")
    return redact(redacted)


def sha256_descriptor(descriptor: int) -> str:
    os.lseek(descriptor, 0, os.SEEK_SET)
    hasher = hashlib.sha256()
    while chunk := os.read(descriptor, 1024 * 1024):
        hasher.update(chunk)
    os.lseek(descriptor, 0, os.SEEK_SET)
    return hasher.hexdigest()


def read_owned_regular_file(path: Path, *, exact_mode: int | None = None) -> bytes:
    before = path.lstat()
    if (
        stat.S_ISLNK(before.st_mode)
        or not stat.S_ISREG(before.st_mode)
        or before.st_uid != os.getuid()
        or before.st_nlink != 1
        or (exact_mode is not None and stat.S_IMODE(before.st_mode) != exact_mode)
    ):
        raise RolloutError(f"provenance file has unsafe metadata: {path}")
    flags = os.O_RDONLY | os.O_CLOEXEC
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    descriptor = os.open(path, flags)
    try:
        metadata = os.fstat(descriptor)
        if (
            metadata.st_dev != before.st_dev
            or metadata.st_ino != before.st_ino
            or metadata.st_size != before.st_size
            or not stat.S_ISREG(metadata.st_mode)
            or metadata.st_uid != os.getuid()
            or metadata.st_nlink != 1
            or (exact_mode is not None and stat.S_IMODE(metadata.st_mode) != exact_mode)
        ):
            raise RolloutError(f"provenance file identity changed: {path}")
        content = bytearray()
        while chunk := os.read(descriptor, 1024 * 1024):
            content.extend(chunk)
    finally:
        os.close(descriptor)
    after = path.lstat()
    if (
        after.st_dev != before.st_dev
        or after.st_ino != before.st_ino
        or after.st_size != before.st_size
        or after.st_mtime_ns != before.st_mtime_ns
        or after.st_ctime_ns != before.st_ctime_ns
    ):
        raise RolloutError(f"provenance file changed while it was read: {path}")
    return bytes(content)


def sha256_regular_file(path: Path) -> str:
    return hashlib.sha256(read_owned_regular_file(path)).hexdigest()


def validate_sealed_system_runtime() -> None:
    targets = (SYSTEM_PYTHON, SYSTEM_STDLIB, SYSTEM_STDLIB / "lib-dynload")
    checked: set[Path] = set()
    for target in targets:
        current = target
        while current not in checked:
            metadata = current.lstat()
            if stat.S_ISLNK(metadata.st_mode) or metadata.st_uid != 0:
                raise RolloutError(f"system Python runtime path is not sealed: {current}")
            if metadata.st_mode & 0o022:
                raise RolloutError(f"system Python runtime path is writable: {current}")
            if current == target:
                expected_type = stat.S_ISREG if target == SYSTEM_PYTHON else stat.S_ISDIR
                if not expected_type(metadata.st_mode):
                    raise RolloutError(f"system Python runtime path has wrong type: {current}")
            checked.add(current)
            if current.parent == current:
                break
            current = current.parent


def installer_source_bytes() -> dict[str, bytes]:
    result: dict[str, bytes] = {}
    source_parent = INSTALLER_SOURCE_ROOT.parent
    for archive_name, expected_digest in sorted(PINNED_INSTALLER_FILES.items()):
        source = source_parent / archive_name
        content = read_owned_regular_file(source)
        if hashlib.sha256(content).hexdigest() != expected_digest:
            raise RolloutError(f"pinned installer source changed: {archive_name}")
        result[archive_name] = content
    return result


def write_pinned_installer_archive(archive: object) -> None:
    with zipfile.ZipFile(archive, mode="w", compression=zipfile.ZIP_STORED) as bundle:
        for archive_name, content in installer_source_bytes().items():
            info = zipfile.ZipInfo(archive_name, date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_STORED
            info.external_attr = (stat.S_IFREG | 0o444) << 16
            bundle.writestr(info, content)


def validate_installer_binding(binding: InstallerBinding) -> None:
    validate_sealed_system_runtime()
    descriptor_metadata = os.fstat(binding.descriptor)
    if (
        descriptor_metadata.st_dev != binding.device
        or descriptor_metadata.st_ino != binding.inode
        or descriptor_metadata.st_size != binding.size
        or not stat.S_ISREG(descriptor_metadata.st_mode)
        or descriptor_metadata.st_uid != os.getuid()
        or descriptor_metadata.st_nlink != 0
    ):
        raise RolloutError("pinned installer descriptor identity changed")
    if sha256_descriptor(binding.descriptor) != binding.provenance_sha256:
        raise RolloutError("pinned installer archive content changed")


@contextmanager
def pinned_installer() -> Iterator[InstallerBinding]:
    validate_sealed_system_runtime()
    with tempfile.TemporaryFile(mode="w+b", dir=PRIVATE_TEMP_ROOT) as archive:
        write_pinned_installer_archive(archive)
        archive.flush()
        os.fsync(archive.fileno())
        descriptor = archive.fileno()
        metadata = os.fstat(descriptor)
        provenance = sha256_descriptor(descriptor)
        binding = InstallerBinding(
            descriptor,
            metadata.st_dev,
            metadata.st_ino,
            metadata.st_size,
            provenance,
        )
        validate_installer_binding(binding)
        yield binding
        validate_installer_binding(binding)


def command_environment(*, attribute_source: str | None = None) -> dict[str, str]:
    try:
        account = pwd.getpwuid(os.getuid())
    except KeyError as exc:
        raise RolloutError("the invoking account has no passwd entry") from exc
    environment = {
        "HOME": account.pw_dir,
        "USER": account.pw_name,
        "LOGNAME": account.pw_name,
        "TMPDIR": str(PRIVATE_TEMP_ROOT),
        "LANG": "C",
        "LC_ALL": "C",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_NO_REPLACE_OBJECTS": "1",
        "GIT_NO_LAZY_FETCH": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_PAGER": "cat",
        "GIT_EDITOR": str(FALSE),
        "GIT_SEQUENCE_EDITOR": str(FALSE),
        "GIT_SSH_COMMAND": f"{SSH} -F /dev/null -o BatchMode=yes",
        "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
    }
    # Read-only Git invocations must work without a bound runtime, so author
    # variables are exported only once one is bound. The hardened environment
    # disables system and global config, so an unbound commit attempt fails
    # for want of any identity rather than silently inheriting a human's.
    if _ROLLOUT_ATTRIBUTION is not None:
        author_name, author_email, _ = _ROLLOUT_ATTRIBUTION
        environment |= {
            "GIT_AUTHOR_NAME": author_name,
            "GIT_AUTHOR_EMAIL": author_email,
            "GIT_COMMITTER_NAME": author_name,
            "GIT_COMMITTER_EMAIL": author_email,
        }
    assignments = SAFE_GIT_CONFIG[1::2]
    if len(SAFE_GIT_CONFIG) % 2 or SAFE_GIT_CONFIG[::2] != ("-c",) * len(assignments):
        raise RolloutError("internal error: malformed safe Git configuration")
    environment["GIT_CONFIG_COUNT"] = str(len(assignments))
    for index, assignment in enumerate(assignments):
        key, separator, value = assignment.partition("=")
        if not separator or not key:
            raise RolloutError("internal error: malformed safe Git assignment")
        environment[f"GIT_CONFIG_KEY_{index}"] = key
        environment[f"GIT_CONFIG_VALUE_{index}"] = value
    if attribute_source is not None:
        if re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", attribute_source) is None:
            raise RolloutError("Git attribute source is not an exact object ID")
        environment["GIT_ATTR_SOURCE"] = attribute_source
    return environment


def stop_process_group(
    process: subprocess.Popen[str] | subprocess.Popen[bytes],
) -> None:
    """Terminate and reap a command and any descendants in its session."""
    handled = {signal.SIGINT, signal.SIGTERM, signal.SIGHUP}
    previous_mask = signal.pthread_sigmask(signal.SIG_BLOCK, handled)
    try:
        if process.poll() is None:
            try:
                os.killpg(process.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
        try:
            process.communicate(timeout=2)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.communicate()
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, previous_mask)


@contextmanager
def termination_signal_handlers() -> Iterator[None]:
    """Raise on termination so rollout cleanup and journaling always run."""
    if threading.current_thread() is not threading.main_thread():
        raise RolloutError("termination handlers require the main thread")
    handled = (signal.SIGTERM, signal.SIGHUP)
    previous = {signum: signal.getsignal(signum) for signum in handled}

    def raise_termination(signum: int, _frame: object) -> None:
        for handled_signal in handled:
            signal.signal(handled_signal, signal.SIG_IGN)
        raise TerminationSignal(signum)

    try:
        for signum in handled:
            signal.signal(signum, raise_termination)
        yield
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)


@contextmanager
def block_termination_signals_during_spawn() -> Iterator[set[signal.Signals]]:
    """Keep termination pending until a spawned child can be accounted for."""
    if threading.current_thread() is not threading.main_thread():
        yield signal.pthread_sigmask(signal.SIG_BLOCK, set())
        return
    handled = {signal.SIGINT, signal.SIGTERM, signal.SIGHUP}
    previous_mask = signal.pthread_sigmask(signal.SIG_BLOCK, handled)
    try:
        yield previous_mask
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, previous_mask)


def run_command(
    arguments: list[str | Path],
    *,
    cwd: Path | None = None,
    input_data: str | bytes | None = None,
    binary: bool = False,
    allowed_codes: frozenset[int] = frozenset({0}),
    pass_fds: tuple[int, ...] = (),
    sensitive_values: tuple[str, ...] = (),
    attribute_source: str | None = None,
) -> CommandResult:
    argv = [str(argument) for argument in arguments]
    process: subprocess.Popen[str] | subprocess.Popen[bytes] | None = None
    try:
        with block_termination_signals_during_spawn() as child_signal_mask:

            def restore_child_signal_mask() -> None:
                signal.pthread_sigmask(signal.SIG_SETMASK, child_signal_mask)

            process = subprocess.Popen(
                argv,
                cwd=cwd,
                env=command_environment(attribute_source=attribute_source),
                stdin=(subprocess.PIPE if input_data is not None else subprocess.DEVNULL),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=not binary,
                start_new_session=True,
                preexec_fn=restore_child_signal_mask,
                pass_fds=pass_fds,
            )
        stdout, stderr = process.communicate(
            input=input_data,
            timeout=COMMAND_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired as exc:
        stop_process_group(process)
        command = redact_sensitive(" ".join(argv), sensitive_values)
        raise RolloutError(
            f"command timed out and its process group was stopped: {command}"
        ) from exc
    except BaseException:
        if process is not None:
            stop_process_group(process)
        raise
    assert process is not None
    if process.returncode not in allowed_codes:
        command = redact_sensitive(" ".join(argv), sensitive_values)
        raw_detail = stderr if stderr else stdout
        if isinstance(raw_detail, bytes):
            detail = raw_detail.decode("utf-8", errors="replace")
        else:
            detail = raw_detail
        raise RolloutError(
            f"command failed ({process.returncode}): {command}\n"
            f"{redact_sensitive(detail.strip(), sensitive_values)}"
        )
    return CommandResult(process.returncode, stdout, stderr)


def git(
    repo: Path,
    *arguments: str,
    allowed_codes: frozenset[int] = frozenset({0}),
    sensitive_values: tuple[str, ...] = (),
    attribute_source: str | None = None,
) -> CommandResult:
    return run_command(
        [GIT, *SAFE_GIT_CONFIG, "-C", repo, *arguments],
        allowed_codes=allowed_codes,
        sensitive_values=sensitive_values,
        attribute_source=attribute_source,
    )


def git_bytes(
    repo: Path,
    *arguments: str,
    input_data: bytes | None = None,
    allowed_codes: frozenset[int] = frozenset({0}),
    sensitive_values: tuple[str, ...] = (),
    attribute_source: str | None = None,
) -> CommandResult:
    return run_command(
        [GIT, *SAFE_GIT_CONFIG, "-C", repo, *arguments],
        input_data=input_data,
        binary=True,
        allowed_codes=allowed_codes,
        sensitive_values=sensitive_values,
        attribute_source=attribute_source,
    )


def text(result: CommandResult) -> str:
    if not isinstance(result.stdout, str):
        raise RolloutError("internal error: expected text command output")
    return result.stdout


def bytes_output(result: CommandResult) -> bytes:
    if not isinstance(result.stdout, bytes):
        raise RolloutError("internal error: expected binary command output")
    return result.stdout


def json_command(
    installer: InstallerBinding,
    *arguments: str | Path,
    cwd: Path,
    attribute_source: str,
) -> dict[str, object]:
    validate_installer_binding(installer)
    os.lseek(installer.descriptor, 0, os.SEEK_SET)
    result = run_command(
        [
            SYSTEM_PYTHON,
            "-I",
            "-S",
            "-B",
            "-c",
            INSTALLER_RUNNER,
            f"/dev/fd/{installer.descriptor}",
            *arguments,
        ],
        cwd=cwd,
        pass_fds=(installer.descriptor,),
        attribute_source=attribute_source,
    )
    validate_installer_binding(installer)
    try:
        payload = json.loads(text(result))
    except json.JSONDecodeError as exc:
        raise RolloutError("command did not return a JSON object") from exc
    if not isinstance(payload, dict):
        raise RolloutError("command returned a non-object JSON payload")
    return payload


def expect_status(payload: Mapping[str, object], expected: str, phase: str) -> None:
    actual = payload.get("status")
    if actual != expected:
        raise RolloutError(f"{phase}: expected status {expected!r}, got {actual!r}")


def require_real_owned_directory(path: Path, *, create: bool = False) -> None:
    if create:
        try:
            path.mkdir(mode=0o700)
        except FileExistsError:
            pass
    try:
        metadata = path.lstat()
    except FileNotFoundError as exc:
        raise RolloutError(f"required directory is missing: {path}") from exc
    if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISDIR(metadata.st_mode):
        raise RolloutError(f"trusted directory is not a real directory: {path}")
    if metadata.st_uid != os.getuid() or metadata.st_mode & 0o022:
        raise RolloutError(f"trusted directory has unsafe ownership or permissions: {path}")


def resolved_developer_root() -> Path:
    try:
        return DEVELOPER_ROOT.resolve(strict=True)
    except FileNotFoundError as exc:
        raise RolloutError(f"developer root is missing: {DEVELOPER_ROOT}") from exc


def require_primary_repository(repo: Path) -> tuple[Path, Path]:
    root = repo.resolve(strict=True)
    developer_root = resolved_developer_root()
    try:
        root.relative_to(developer_root)
    except ValueError as exc:
        raise RolloutError(f"repository is outside {developer_root}: {root}") from exc
    dot_git = root / ".git"
    try:
        dot_git_metadata = dot_git.lstat()
    except FileNotFoundError as exc:
        raise RolloutError(f"primary repository metadata is missing: {dot_git}") from exc
    if stat.S_ISLNK(dot_git_metadata.st_mode) or not stat.S_ISDIR(dot_git_metadata.st_mode):
        raise RolloutError(f"primary .git must be a real directory: {dot_git}")
    top_level = Path(text(git(root, "rev-parse", "--show-toplevel")).strip()).resolve(strict=True)
    common = Path(
        text(
            git(
                root,
                "rev-parse",
                "--path-format=absolute",
                "--git-common-dir",
            )
        ).strip()
    ).resolve(strict=True)
    if top_level != root or common != dot_git.resolve(strict=True):
        raise RolloutError("Git repository identity escapes the requested primary root")
    bare = text(git(root, "rev-parse", "--is-bare-repository")).strip()
    if bare != "false":
        raise RolloutError("rollout target must not be a bare repository")
    return root, common


def validate_worktree(
    primary: Path,
    worktree: Path,
    common: Path,
    *,
    expected_head: str,
) -> None:
    if not os.path.lexists(worktree):
        raise RolloutError(f"expected worktree is missing: {worktree}")
    resolved = worktree.resolve(strict=True)
    if resolved != worktree:
        raise RolloutError(f"worktree path is aliased: {worktree}")
    dot_git = worktree / ".git"
    metadata = dot_git.lstat()
    if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISREG(metadata.st_mode):
        raise RolloutError(f"linked worktree .git must be a real file: {dot_git}")
    top = Path(text(git(worktree, "rev-parse", "--show-toplevel")).strip()).resolve(strict=True)
    actual_common = Path(
        text(
            git(
                worktree,
                "rev-parse",
                "--path-format=absolute",
                "--git-common-dir",
            )
        ).strip()
    ).resolve(strict=True)
    if top != worktree or actual_common != common:
        raise RolloutError("linked worktree identity does not match its primary repository")
    branch = text(git(worktree, "branch", "--show-current")).strip()
    head = text(git(worktree, "rev-parse", "HEAD")).strip()
    if branch != BRANCH or head != expected_head:
        raise RolloutError(f"worktree branch/head mismatch: branch={branch!r} head={head!r}")
    registered = text(git(primary, "worktree", "list", "--porcelain"))
    if f"worktree {worktree}\n" not in registered:
        raise RolloutError("linked worktree is not registered at the expected path")


def validate_regular_owned_file(path: Path, *, exact_mode: int | None = None) -> None:
    try:
        metadata = path.lstat()
    except FileNotFoundError as exc:
        raise RolloutError(f"trusted file is missing: {path}") from exc
    if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISREG(metadata.st_mode):
        raise RolloutError(f"trusted file is not a regular file: {path}")
    if metadata.st_uid != os.getuid() or metadata.st_nlink != 1:
        raise RolloutError(f"trusted file has unsafe ownership or link count: {path}")
    if exact_mode is not None and stat.S_IMODE(metadata.st_mode) != exact_mode:
        raise RolloutError(f"trusted file has unexpected mode: {path}")


def ensure_state_directories(common: Path) -> Path:
    require_real_owned_directory(common)
    agentic = common / "agentic-task"
    runs = agentic / "rollout-runs"
    require_real_owned_directory(agentic, create=True)
    require_real_owned_directory(runs, create=True)
    return runs


@contextmanager
def rollout_lock(runs: Path, receipt_id: str) -> Iterator[None]:
    lock_path = runs / f"{receipt_id}.lock"
    flags = os.O_CREAT | os.O_RDWR | os.O_CLOEXEC
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    descriptor = os.open(lock_path, flags, 0o600)
    try:
        metadata = os.fstat(descriptor)
        if (
            not stat.S_ISREG(metadata.st_mode)
            or metadata.st_uid != os.getuid()
            or metadata.st_nlink != 1
        ):
            raise RolloutError(f"rollout lock has unsafe metadata: {lock_path}")
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RolloutError(
                f"another rollout process holds the repository lock: {lock_path}"
            ) from exc
        yield
    finally:
        fcntl.flock(descriptor, fcntl.LOCK_UN)
        os.close(descriptor)


def canonical_json(value: Mapping[str, object]) -> bytes:
    return (json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n").encode()


def atomic_write_state(path: Path, state: Mapping[str, object]) -> None:
    require_real_owned_directory(path.parent)
    if os.path.lexists(path):
        validate_regular_owned_file(path, exact_mode=0o600)
    temporary = path.parent / f".{path.name}.{uuid.uuid4().hex}.tmp"
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_CLOEXEC
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    descriptor = os.open(temporary, flags, 0o600)
    try:
        content = canonical_json(state)
        offset = 0
        while offset < len(content):
            offset += os.write(descriptor, content[offset:])
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
    try:
        os.replace(temporary, path)
        directory_descriptor = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory_descriptor)
        finally:
            os.close(directory_descriptor)
    except BaseException:
        if os.path.lexists(temporary):
            temporary.unlink()
        raise


def load_state(path: Path) -> dict[str, object] | None:
    if not os.path.lexists(path):
        return None
    try:
        content = read_owned_regular_file(path, exact_mode=0o600)
        value = json.loads(content.decode("utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise RolloutError(f"rollout run receipt is invalid: {path}") from exc
    if not isinstance(value, dict):
        raise RolloutError(f"rollout run receipt is not an object: {path}")
    return value


def append_durable(path: Path, content: str) -> None:
    require_real_owned_directory(path.parent, create=True)
    flags = os.O_CREAT | os.O_APPEND | os.O_WRONLY | os.O_CLOEXEC
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    descriptor = os.open(path, flags, 0o600)
    try:
        metadata = os.fstat(descriptor)
        if (
            not stat.S_ISREG(metadata.st_mode)
            or metadata.st_uid != os.getuid()
            or metadata.st_nlink != 1
        ):
            raise RolloutError(f"coordination log has unsafe metadata: {path}")
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        encoded = content.encode("utf-8")
        offset = 0
        while offset < len(encoded):
            offset += os.write(descriptor, encoded[offset:])
        os.fsync(descriptor)
    finally:
        fcntl.flock(descriptor, fcntl.LOCK_UN)
        os.close(descriptor)


def session_identity() -> str:
    return (
        os.environ.get("CODEX_SESSION_ID")
        or os.environ.get("CODEX_THREAD_ID")
        or os.environ.get("CLAUDE_CODE_SESSION_ID")
        or "unknown"
    )


def record_event(
    state: dict[str, object],
    state_path: Path,
    event: str,
    *,
    detail: str = "",
    unique_key: str | None = None,
) -> None:
    events = state.get("events")
    if not isinstance(events, list) or not all(isinstance(item, str) for item in events):
        raise RolloutError("rollout receipt event journal is invalid")
    key = unique_key or event
    if key in events:
        return
    timestamp = dt.datetime.now(dt.timezone.utc).isoformat()
    event_id = f"{state['run_id']}:{key}"
    record = {
        "id": event_id,
        "from": session_identity(),
        "ts": timestamp,
        "event": event,
        "run_id": state["run_id"],
        "repo": state["repository"],
        "git_common_dir": state["git_common_dir"],
        "branch": state["branch"],
        "worktree": state["worktree"],
        "base_ref": state["base_ref"],
        "base_sha": state.get("base_sha"),
        "commit": state.get("commit"),
        "phase": state["phase"],
        "detail": redact(detail),
    }
    slug = str(state["repository"]).replace("/", "-")
    inbox = CODEX_STATE / "session-inbox" / f"{slug}.jsonl"
    append_durable(inbox, json.dumps(record, sort_keys=True, ensure_ascii=False) + "\n")
    journal = CODEX_STATE / "active-sessions/worktrees.log"
    journal_line = (
        f"{timestamp}  {Path(str(state['repository'])).name}  {state['branch']}  "
        f"{state['worktree']}  run={state['run_id']} event={event} "
        f"base={state.get('base_sha') or '-'} commit={state.get('commit') or '-'}\n"
    )
    append_durable(journal, journal_line)
    events.append(key)
    atomic_write_state(state_path, state)


def validate_remote_url(value: str) -> None:
    if "\n" in value or "\r" in value or not value:
        raise RolloutError("origin URL is empty or malformed")
    if value.startswith("/"):
        try:
            Path(value).resolve(strict=True)
        except OSError as exc:
            raise RolloutError("local origin path is invalid") from exc
        return
    if re.fullmatch(r"[A-Za-z0-9._-]+@[A-Za-z0-9._-]+:.+", value):
        return
    match = re.match(r"^([A-Za-z][A-Za-z0-9+.-]*):", value)
    if match is None or match.group(1).lower() not in SAFE_REMOTE_SCHEMES:
        raise RolloutError("origin uses an unsupported transport")
    try:
        parsed = urlsplit(value)
        password = parsed.password
        username = parsed.username
    except ValueError as exc:
        raise RolloutError("origin URL has malformed user information") from exc
    scheme = match.group(1).lower()
    if password is not None or (username is not None and scheme != "ssh"):
        raise RolloutError("origin URL must not embed credentials")


def reject_transport_overrides(repo: Path) -> None:
    result = git(
        repo,
        "config",
        "--show-scope",
        "--name-only",
        "--get-regexp",
        r"^(http\.|url\..*\.(insteadof|pushinsteadof)$)",
        allowed_codes=frozenset({0, 1}),
    )
    if result.returncode == 1:
        return
    for line in text(result).splitlines():
        fields = line.split(maxsplit=1)
        if len(fields) != 2:
            raise RolloutError("Git returned malformed scoped configuration")
        scope, key = fields
        if scope != "command":
            if key.startswith("http."):
                raise RolloutError("repository HTTP transport overrides are not allowed")
            raise RolloutError("active Git URL rewrite rules are not allowed")


def raw_origin_url(repo: Path) -> str | None:
    reject_transport_overrides(repo)
    result = git_bytes(
        repo,
        "config",
        "--local",
        "--no-includes",
        "--null",
        "--get-all",
        "remote.origin.url",
        allowed_codes=frozenset({0, 1}),
    )
    if result.returncode == 1:
        return None
    values = [value for value in bytes_output(result).split(b"\0") if value]
    if len(values) != 1:
        raise RolloutError("origin must have exactly one local fetch URL")
    try:
        return values[0].decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise RolloutError("origin URL is not UTF-8") from exc


def query_remote_head(repo: Path, remote_url: str) -> tuple[str, str]:
    reject_transport_overrides(repo)
    lines = text(
        git(
            repo,
            "ls-remote",
            "--symref",
            remote_url,
            "HEAD",
            sensitive_values=(remote_url,),
        )
    ).splitlines()
    symbolic = [
        match.group(1)
        for line in lines
        if (match := re.fullmatch(r"ref: refs/heads/([^\t]+)\tHEAD", line))
    ]
    heads = [
        match.group(1)
        for line in lines
        if (match := re.fullmatch(r"([0-9a-f]{40}|[0-9a-f]{64})\tHEAD", line))
    ]
    if len(symbolic) != 1 or len(heads) != 1:
        raise RolloutError("could not bind origin's default branch to its advertised SHA")
    return symbolic[0], heads[0]


def discover_local_branch(repo: Path, branch_name: str) -> BaseSpec | None:
    result = git(
        repo,
        "show-ref",
        "--verify",
        "--quiet",
        f"refs/heads/{branch_name}",
        allowed_codes=frozenset({0, 1}),
    )
    if result.returncode == 1:
        return None
    branch_ref = f"refs/heads/{branch_name}^{{commit}}"
    base_sha = text(git(repo, "rev-parse", "--verify", branch_ref)).strip()
    if re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", base_sha) is None:
        raise RolloutError("local default branch has an invalid commit identity")
    return BaseSpec(branch_name, branch_name, None, None, base_sha)


def discover_base(repo: Path, *, local_base: bool = False) -> BaseSpec:
    if local_base:
        local_main = discover_local_branch(repo, "main")
        if local_main is None:
            raise RolloutError("explicit local base requires refs/heads/main")
        return local_main

    remote_url = raw_origin_url(repo)
    if remote_url is not None:
        validate_remote_url(remote_url)
        branch_name, advertised_sha = query_remote_head(repo, remote_url)
        check_ref = git(
            repo,
            "check-ref-format",
            "--branch",
            branch_name,
            allowed_codes=frozenset({0, 1}),
        )
        if check_ref.returncode != 0:
            raise RolloutError("origin default branch name is invalid")
        return BaseSpec(
            f"origin/{branch_name}",
            branch_name,
            remote_url,
            hashlib.sha256(remote_url.encode()).hexdigest(),
            advertised_sha,
        )
    for candidate in ("main", "master"):
        local_branch = discover_local_branch(repo, candidate)
        if local_branch is not None:
            return local_branch
    raise RolloutError("repository has neither origin nor a local main/master branch")


def materialize_base(repo: Path, spec: BaseSpec) -> str:
    reject_object_alternates(repo)
    reject_shallow_repository(repo)
    if spec.remote_url is not None:
        if raw_origin_url(repo) != spec.remote_url:
            raise RolloutError("origin URL changed before the exact-ref fetch")
        if spec.advertised_sha is None:
            raise RolloutError("remote base is missing its advertised HEAD SHA")
        if query_remote_head(repo, spec.remote_url) != (
            spec.branch_name,
            spec.advertised_sha,
        ):
            raise RolloutError("origin HEAD changed before the exact-ref fetch")
        source_ref = f"refs/heads/{spec.branch_name}"
        fetch_arguments = [
            "fetch",
            "--no-tags",
            "--no-write-fetch-head",
            "--recurse-submodules=no",
            "--no-auto-maintenance",
        ]
        refs_before = bytes_output(
            git_bytes(
                repo,
                "for-each-ref",
                "--format=%(refname)%00%(objectname)%00%(symref)%00",
            )
        )
        git(
            repo,
            *fetch_arguments,
            spec.remote_url,
            source_ref,
            sensitive_values=(spec.remote_url,),
        )
        refs_after = bytes_output(
            git_bytes(
                repo,
                "for-each-ref",
                "--format=%(refname)%00%(objectname)%00%(symref)%00",
            )
        )
        if refs_after != refs_before:
            raise RolloutError("exact-ref fetch unexpectedly changed a local ref")
        base_sha = spec.advertised_sha
        git(repo, "cat-file", "-e", f"{base_sha}^{{commit}}")
        if missing_reachable_objects(repo, base_sha):
            git(
                repo,
                *fetch_arguments,
                "--refetch",
                "--no-filter",
                spec.remote_url,
                source_ref,
                sensitive_values=(spec.remote_url,),
            )
            refs_after_refetch = bytes_output(
                git_bytes(
                    repo,
                    "for-each-ref",
                    "--format=%(refname)%00%(objectname)%00%(symref)%00",
                )
            )
            if refs_after_refetch != refs_before:
                raise RolloutError("unfiltered refetch unexpectedly changed a local ref")
            git(repo, "cat-file", "-e", f"{base_sha}^{{commit}}")
            missing = missing_reachable_objects(repo, base_sha)
            if missing:
                raise RolloutError(
                    "remote base remains incomplete after an unfiltered refetch: "
                    f"{len(missing)} object(s) missing"
                )
        if query_remote_head(repo, spec.remote_url) != (
            spec.branch_name,
            spec.advertised_sha,
        ):
            raise RolloutError("origin HEAD changed during the exact-ref fetch")
        return base_sha
    if spec.advertised_sha is None:
        raise RolloutError("local base is missing its bound branch SHA")
    branch_ref = f"refs/heads/{spec.branch_name}^{{commit}}"
    base_sha = text(git(repo, "rev-parse", "--verify", branch_ref)).strip()
    if base_sha != spec.advertised_sha:
        raise RolloutError("local default branch changed before base materialization")
    missing = missing_reachable_objects(repo, base_sha)
    if missing:
        raise RolloutError(
            "local base object graph is incomplete; origin was not consulted: "
            f"{len(missing)} object(s) missing"
        )
    return base_sha


def missing_reachable_objects(repo: Path, commit: str) -> list[str]:
    result = text(
        git(
            repo,
            "rev-list",
            "--objects",
            "--missing=print",
            commit,
        )
    )
    return [line[1:] for line in result.splitlines() if line.startswith("?")]


def reject_object_alternates(repo: Path) -> None:
    common = Path(
        text(
            git(
                repo,
                "rev-parse",
                "--path-format=absolute",
                "--git-common-dir",
            )
        ).strip()
    ).resolve(strict=True)
    alternates = common / "objects/info/alternates"
    if os.path.lexists(alternates):
        raise RolloutError("Git object alternates are not allowed for a frozen base")


def reject_shallow_repository(repo: Path) -> None:
    shallow = text(git(repo, "rev-parse", "--is-shallow-repository")).strip()
    if shallow == "true":
        raise RolloutError("shallow repositories are not allowed for a frozen base")
    if shallow != "false":
        raise RolloutError("Git returned an invalid shallow-repository state")


def assert_no_checkout_filters(repo: Path, base_sha: str) -> None:
    tracked = bytes_output(git_bytes(repo, "ls-tree", "-r", "-z", "--name-only", base_sha))
    requested = tracked + b"".join(path.encode() + b"\0" for path in sorted(ALLOWED_PATHS))
    attributes = bytes_output(
        git_bytes(
            repo,
            "check-attr",
            f"--source={base_sha}",
            "--stdin",
            "-z",
            "filter",
            input_data=requested,
        )
    )
    parts = attributes.split(b"\0")
    if parts and parts[-1] == b"":
        parts.pop()
    if len(parts) % 3:
        raise RolloutError("git check-attr returned a malformed record stream")
    active: list[str] = []
    for index in range(0, len(parts), 3):
        path, attribute, value = parts[index : index + 3]
        if attribute != b"filter":
            raise RolloutError("git check-attr returned an unexpected attribute")
        if value not in {b"unspecified", b"unset"}:
            active.append(f"{path.decode(errors='replace')}={value.decode(errors='replace')}")
    if active:
        sample = ", ".join(active[:5])
        raise RolloutError(f"checkout would invoke configured Git filters: {sample}")
    configured = git_bytes(
        repo,
        "config",
        "--local",
        "--includes",
        "--name-only",
        "--null",
        "--get-regexp",
        r"^filter\..*\.(clean|smudge|process)$",
        allowed_codes=frozenset({0, 1}),
        attribute_source=base_sha,
    )
    if configured.returncode == 0:
        names = [name for name in bytes_output(configured).split(b"\0") if name]
        if names:
            raise RolloutError("repository activates configured Git filter drivers")


def porcelain_entries(
    worktree: Path,
    *,
    include_ignored: bool = False,
    attribute_source: str | None = None,
) -> list[tuple[str, str]]:
    ignored_arguments = ("--ignored=matching",) if include_ignored else ()
    payload = bytes_output(
        git_bytes(
            worktree,
            "status",
            "--porcelain=v1",
            "-z",
            "--untracked-files=all",
            *ignored_arguments,
            attribute_source=attribute_source,
        )
    )
    records = payload.split(b"\0")
    if records and records[-1] == b"":
        records.pop()
    entries: list[tuple[str, str]] = []
    for record in records:
        if len(record) < 4 or record[2:3] != b" ":
            raise RolloutError("git status returned an unparseable porcelain record")
        status_code = record[:2].decode("ascii", errors="strict")
        if "R" in status_code or "C" in status_code:
            raise RolloutError("unexpected rename/copy in installer output")
        if "U" in status_code or status_code in {"AA", "DD"}:
            raise RolloutError("unmerged status appeared in rollout worktree")
        path = record[3:].decode("utf-8", errors="strict")
        entries.append((status_code, path))
    return entries


def changed_paths(worktree: Path, *, attribute_source: str | None = None) -> set[str]:
    return {
        path
        for _, path in porcelain_entries(
            worktree,
            attribute_source=attribute_source,
        )
    }


def require_allowed_changes(
    worktree: Path,
    *,
    attribute_source: str | None = None,
) -> set[str]:
    changed = changed_paths(worktree, attribute_source=attribute_source)
    unexpected = changed - ALLOWED_PATHS
    if unexpected:
        raise RolloutError(f"installer changed unexpected paths: {sorted(unexpected)}")
    if not changed:
        raise RolloutError("installer produced no tracked or untracked changes")
    return changed


def require_clean(
    worktree: Path,
    *,
    include_ignored: bool = False,
    attribute_source: str | None = None,
) -> None:
    entries = porcelain_entries(
        worktree,
        include_ignored=include_ignored,
        attribute_source=attribute_source,
    )
    if entries:
        raise RolloutError(f"worktree is not clean: {[path for _, path in entries]}")


def exact_diff_paths(
    worktree: Path,
    *arguments: str,
    attribute_source: str | None = None,
) -> set[str]:
    payload = bytes_output(
        git_bytes(
            worktree,
            "diff",
            "--no-ext-diff",
            "--no-textconv",
            *arguments,
            "--name-only",
            "-z",
            attribute_source=attribute_source,
        )
    )
    return {item.decode("utf-8", errors="strict") for item in payload.split(b"\0") if item}


def expected_installer_receipt(common: Path, worktree: Path) -> Path:
    repository_id = hashlib.sha256(str(worktree).encode()).hexdigest()
    return common / "agentic-task/receipts" / f"{repository_id}.json"


def validate_installer_receipt(
    common: Path,
    worktree: Path,
    expected_sha256: str,
) -> Path:
    receipt = expected_installer_receipt(common, worktree)
    try:
        receipt.relative_to(common)
    except ValueError as exc:
        raise RolloutError("installer receipt escaped the Git common directory") from exc
    if re.fullmatch(r"[0-9a-f]{64}", expected_sha256) is None:
        raise RolloutError("trusted installer receipt digest is invalid")
    content = read_owned_regular_file(receipt, exact_mode=0o600)
    if hashlib.sha256(content).hexdigest() != expected_sha256:
        raise RolloutError("trusted installer receipt differs from the run binding")
    return receipt


def receipt_binding_from_payload(
    payload: Mapping[str, object],
    common: Path,
    worktree: Path,
) -> tuple[Path, str]:
    expected_path = expected_installer_receipt(common, worktree)
    reported_path = payload.get("trusted_receipt_path")
    reported_digest = payload.get("trusted_receipt_sha256")
    if not isinstance(reported_path, str) or Path(reported_path) != expected_path:
        raise RolloutError("installer did not bind the exact trusted receipt path")
    if (
        not isinstance(reported_digest, str)
        or re.fullmatch(r"[0-9a-f]{64}", reported_digest) is None
    ):
        raise RolloutError("installer did not bind a valid trusted receipt digest")
    return expected_path, reported_digest


def expected_content_from_receipt(
    receipt: Path,
    worktree: Path,
    expected_receipt_sha256: str,
    *,
    installer_version: str = PINNED_INSTALLER_VERSION,
) -> dict[str, str]:
    try:
        content = read_owned_regular_file(receipt, exact_mode=0o600)
        if hashlib.sha256(content).hexdigest() != expected_receipt_sha256:
            raise RolloutError("trusted installer receipt differs from the run binding")
        payload = json.loads(content.decode("utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise RolloutError("trusted installer receipt is not valid JSON") from exc
    expected_keys = {
        "artifacts",
        "created_directories",
        "installer_version",
        "manifest_sha256",
        "profile",
        "repository",
        "schema_version",
        "trusted_created_directories",
    }
    if not isinstance(payload, dict) or set(payload) != expected_keys:
        raise RolloutError("trusted installer receipt has an unexpected shape")
    if (
        payload["schema_version"] != "1"
        or payload["installer_version"] != installer_version
        or payload["profile"] != "coordination"
        or payload["repository"] != str(worktree)
    ):
        raise RolloutError("trusted installer receipt identity changed")
    manifest_digest = payload["manifest_sha256"]
    if (
        not isinstance(manifest_digest, str)
        or re.fullmatch(r"[0-9a-f]{64}", manifest_digest) is None
    ):
        raise RolloutError("trusted installer manifest digest is invalid")
    artifacts = payload["artifacts"]
    if not isinstance(artifacts, list):
        raise RolloutError("trusted installer artifact list is invalid")
    expected = {".agents/install-manifest.json": manifest_digest}
    artifact_keys = {
        "after_sha256",
        "before_sha256",
        "fragment_sha256",
        "kind",
        "owned",
        "path",
    }
    for artifact in artifacts:
        if not isinstance(artifact, dict) or set(artifact) != artifact_keys:
            raise RolloutError("trusted installer artifact shape is invalid")
        path = artifact["path"]
        digest = artifact["after_sha256"]
        if (
            not isinstance(path, str)
            or path in expected
            or path not in ALLOWED_PATHS
            or not isinstance(digest, str)
            or re.fullmatch(r"[0-9a-f]{64}", digest) is None
        ):
            raise RolloutError("trusted installer artifact identity is invalid")
        expected[path] = digest
    if set(expected) != ALLOWED_PATHS:
        raise RolloutError("trusted installer receipt does not bind every managed path")
    return dict(sorted(expected.items()))


def verify_worktree_content(worktree: Path, expected: Mapping[str, str]) -> None:
    if set(expected) != ALLOWED_PATHS:
        raise RolloutError("expected installer content path set is invalid")
    for relative, digest in expected.items():
        if re.fullmatch(r"[0-9a-f]{64}", digest) is None:
            raise RolloutError("expected installer content digest is invalid")
        if sha256_regular_file(worktree / relative) != digest:
            raise RolloutError(f"installer-produced content drifted: {relative}")


def plan_installation(
    installer: InstallerBinding,
    worktree: Path,
    common: Path,
    base_sha: str,
) -> tuple[Path, str]:
    manifest = worktree / ".agents/install-manifest.json"
    if porcelain_entries(worktree, attribute_source=base_sha) or os.path.lexists(manifest):
        raise RolloutError("worktree changed before the installer plan was durably bound")
    preview = json_command(
        installer,
        "init",
        worktree,
        "--json",
        cwd=worktree,
        attribute_source=base_sha,
    )
    expect_status(preview, "planned", "preview")
    return receipt_binding_from_payload(preview, common, worktree)


def apply_and_verify_installation(
    installer: InstallerBinding,
    worktree: Path,
    common: Path,
    expected_receipt_sha256: str,
    base_sha: str,
) -> Path:
    applied = json_command(
        installer,
        "init",
        worktree,
        "--apply",
        "--json",
        cwd=worktree,
        attribute_source=base_sha,
    )
    if applied.get("status") not in {"applied", "unchanged"}:
        raise RolloutError(
            f"apply: expected status 'applied' or 'unchanged', got {applied.get('status')!r}"
        )
    receipt, applied_digest = receipt_binding_from_payload(applied, common, worktree)
    if applied_digest != expected_receipt_sha256:
        raise RolloutError("applied installer receipt differs from the planned binding")
    validate_installer_receipt(
        common,
        worktree,
        expected_receipt_sha256,
    )
    verify_installed_state(
        installer,
        worktree,
        common,
        expected_receipt_sha256,
        base_sha,
    )
    return receipt


def verify_installed_state(
    installer: InstallerBinding,
    worktree: Path,
    common: Path,
    expected_receipt_sha256: str,
    base_sha: str,
    *,
    require_changes: bool = True,
) -> Path:
    repeated = json_command(
        installer,
        "init",
        worktree,
        "--apply",
        "--json",
        cwd=worktree,
        attribute_source=base_sha,
    )
    expect_status(repeated, "unchanged", "repeat apply")
    receipt, repeated_digest = receipt_binding_from_payload(repeated, common, worktree)
    if repeated_digest != expected_receipt_sha256:
        raise RolloutError("repeat apply returned a different receipt binding")
    rollback = json_command(
        installer,
        "uninit",
        worktree,
        "--json",
        cwd=worktree,
        attribute_source=base_sha,
    )
    expect_status(rollback, "planned", "rollback preview")
    git(
        worktree,
        "diff",
        "--no-ext-diff",
        "--no-textconv",
        "--check",
        attribute_source=base_sha,
    )
    if require_changes:
        require_allowed_changes(worktree, attribute_source=base_sha)
    else:
        require_clean(worktree, attribute_source=base_sha)
    validate_installer_receipt(common, worktree, expected_receipt_sha256)
    verify_worktree_content(
        worktree,
        expected_content_from_receipt(
            receipt,
            worktree,
            expected_receipt_sha256,
        ),
    )
    return receipt


def validate_expected_contract(
    expected_paths: set[str], expected_content: Mapping[str, str]
) -> None:
    if not expected_paths or not expected_paths.issubset(ALLOWED_PATHS):
        raise RolloutError("expected rollout path set is empty or outside the allowlist")
    if set(expected_content) != ALLOWED_PATHS or any(
        not isinstance(digest, str) or re.fullmatch(r"[0-9a-f]{64}", digest) is None
        for digest in expected_content.values()
    ):
        raise RolloutError("expected installer content binding is invalid")


def verify_tree_contract(
    repo: Path,
    base_sha: str,
    tree: str,
    expected_paths: set[str],
    expected_content: Mapping[str, str],
) -> None:
    validate_expected_contract(expected_paths, expected_content)
    if re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", tree) is None:
        raise RolloutError("rollout tree identity is invalid")
    object_type = text(git(repo, "cat-file", "-t", tree)).strip()
    if object_type != "tree":
        raise RolloutError("rollout tree object is not a tree")
    payload = bytes_output(
        git_bytes(
            repo,
            "diff",
            "--no-ext-diff",
            "--no-textconv",
            "--name-only",
            "-z",
            base_sha,
            tree,
            "--",
        )
    )
    actual_paths = {item.decode("utf-8", errors="strict") for item in payload.split(b"\0") if item}
    if actual_paths != expected_paths:
        raise RolloutError(
            f"rollout tree path set changed: expected={sorted(expected_paths)} "
            f"actual={sorted(actual_paths)}"
        )
    for relative, digest in expected_content.items():
        expected_mode = expected_blob_mode(repo, base_sha, relative)
        if blob_mode_at_tree(repo, tree, relative) != expected_mode:
            raise RolloutError(f"rollout tree mode changed: {relative}")
        content = bytes_output(git_bytes(repo, "show", f"{tree}:{relative}"))
        if hashlib.sha256(content).hexdigest() != digest:
            raise RolloutError(f"rollout tree content changed: {relative}")


def verify_commit(
    worktree: Path,
    base_sha: str,
    commit: str,
    expected_paths: set[str],
    expected_content: Mapping[str, str],
    expected_identity: tuple[str, str] | None = None,
) -> None:
    """Verify a rollout commit's structure, message, identity and content.

    ``expected_identity`` distinguishes the two callers: pass the bound
    attribution when verifying a commit created by this run (exact match);
    pass ``None`` when verifying a preserved commit from an earlier run,
    which is held to the identities and messages legitimate at creation
    time (``KNOWN_COMMIT_IDENTITIES`` / ``_historical_message_ok``) rather
    than to whatever runtime happens to be bound today.
    """
    for name, identifier in (("base", base_sha), ("commit", commit)):
        if re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", identifier) is None:
            raise RolloutError(f"rollout {name} identity is invalid")
    if text(git(worktree, "cat-file", "-t", commit)).strip() != "commit":
        raise RolloutError("rollout commit object is not a commit")
    raw_commit = bytes_output(git_bytes(worktree, "cat-file", "commit", commit))
    headers, separator, message = raw_commit.partition(b"\n\n")
    if not separator:
        raise RolloutError("rollout commit message or required trailers changed")
    header_lines = headers.splitlines()
    if len(header_lines) != 4 or [line.split(b" ", 1)[0] for line in header_lines] != [
        b"tree",
        b"parent",
        b"author",
        b"committer",
    ]:
        raise RolloutError("rollout commit contains unexpected raw headers")
    tree_headers = [
        line.removeprefix(b"tree ") for line in header_lines if line.startswith(b"tree ")
    ]
    parent_headers = [
        line.removeprefix(b"parent ") for line in header_lines if line.startswith(b"parent ")
    ]
    if (
        len(tree_headers) != 1
        or re.fullmatch(rb"(?:[0-9a-f]{40}|[0-9a-f]{64})", tree_headers[0]) is None
    ):
        raise RolloutError("rollout commit tree header is invalid")
    if len(parent_headers) != 1 or parent_headers[0].decode() != base_sha:
        raise RolloutError("rollout commit must have exactly the frozen base as parent")
    identities: dict[bytes, tuple[str, str]] = {}
    for header_name in (b"author", b"committer"):
        matches = [
            line.removeprefix(header_name + b" ")
            for line in header_lines
            if line.startswith(header_name + b" ")
        ]
        parsed = (
            re.fullmatch(rb"(.+) <([^<>]+)> [0-9]+ [+-][0-9]{4}", matches[0])
            if len(matches) == 1
            else None
        )
        if parsed is None:
            raise RolloutError(f"rollout commit {header_name.decode()} identity changed")
        identities[header_name] = (
            parsed.group(1).decode("utf-8"),
            parsed.group(2).decode("utf-8"),
        )
    if expected_identity is not None:
        for header_name in (b"author", b"committer"):
            if identities[header_name] != expected_identity:
                raise RolloutError(
                    f"rollout commit {header_name.decode()} identity changed"
                )
        if message != commit_message().encode("utf-8"):
            raise RolloutError("rollout commit message or required trailers changed")
    else:
        if identities[b"author"] != identities[b"committer"]:
            raise RolloutError("rollout commit author identity changed")
        name, email = identities[b"author"]
        if not preserved_attribution_ok(name, email, message, COMMIT_MESSAGE_TEMPLATE):
            raise RolloutError("rollout commit author identity changed")
    verify_tree_contract(
        worktree,
        base_sha,
        tree_headers[0].decode(),
        expected_paths,
        expected_content,
    )


def validate_state(
    state: Mapping[str, object],
    *,
    installer: InstallerBinding,
    repo: Path,
    common: Path,
    worktree: Path,
    state_path: Path,
    local_base: bool = False,
) -> None:
    version_one_keys = {
        "attempt",
        "base_advertised_sha",
        "base_branch",
        "base_ref",
        "base_sha",
        "branch",
        "commit",
        "events",
        "expected_content_sha256",
        "expected_paths",
        "expected_tree",
        "git_common_dir",
        "installer_provenance_sha256",
        "installer_receipt",
        "installer_receipt_sha256",
        "last_error",
        "phase",
        "remote_url_sha256",
        "repository",
        "run_id",
        "schema_version",
        "state_path",
        "status",
        "worktree",
    }
    schema_version = state.get("schema_version")
    if schema_version == "1":
        if set(state) != version_one_keys:
            raise RolloutError("rollout receipt has an unexpected field set")
        if local_base:
            raise RolloutError("legacy rollout receipt cannot resume with --local-base")
        base_mode = "default"
    elif schema_version == "2":
        if set(state) != version_one_keys | {"base_mode"}:
            raise RolloutError("rollout receipt has an unexpected field set")
        base_mode = state.get("base_mode")
        expected_mode = "local-main-explicit" if local_base else "default"
        if base_mode != expected_mode:
            raise RolloutError("rollout receipt base mode does not match this invocation")
    else:
        raise RolloutError("rollout receipt schema version is invalid")
    if base_mode not in {"default", "local-main-explicit"}:
        raise RolloutError("rollout receipt has an unexpected field set")
    required = {
        "repository": str(repo),
        "git_common_dir": str(common),
        "branch": BRANCH,
        "worktree": str(worktree),
        "state_path": str(state_path),
        "installer_provenance_sha256": installer.provenance_sha256,
    }
    for key, expected in required.items():
        if state.get(key) != expected:
            raise RolloutError(f"rollout receipt field {key!r} does not match target")
    if state.get("phase") not in PHASES:
        raise RolloutError("rollout receipt phase is invalid")
    try:
        run_uuid = uuid.UUID(str(state.get("run_id")))
    except (ValueError, AttributeError) as exc:
        raise RolloutError("rollout receipt run ID is invalid") from exc
    if (
        str(run_uuid) != state.get("run_id")
        or not isinstance(state.get("attempt"), int)
        or int(state["attempt"]) < 1
    ):
        raise RolloutError("rollout receipt identity is invalid")
    if not isinstance(state.get("base_ref"), str) or not isinstance(state.get("base_branch"), str):
        raise RolloutError("rollout receipt base description is invalid")
    if base_mode == "local-main-explicit" and (
        state.get("base_ref") != "main"
        or state.get("base_branch") != "main"
        or state.get("remote_url_sha256") is not None
    ):
        raise RolloutError("explicit local rollout receipt is not bound to local main")
    remote_digest = state.get("remote_url_sha256")
    advertised_sha = state.get("base_advertised_sha")
    if (
        not isinstance(advertised_sha, str)
        or re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", advertised_sha) is None
    ):
        raise RolloutError("rollout receipt has an invalid bound base SHA")
    if remote_digest is not None and (
        not isinstance(remote_digest, str) or re.fullmatch(r"[0-9a-f]{64}", remote_digest) is None
    ):
        raise RolloutError("remote rollout receipt has invalid identity digests")
    if phase_at_least(state, "base_fetched"):
        base_sha = state.get("base_sha")
        if (
            not isinstance(base_sha, str)
            or re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", base_sha) is None
        ):
            raise RolloutError("rollout receipt frozen base is invalid")
        if base_sha != advertised_sha:
            raise RolloutError("rollout receipt base differs from its bound branch SHA")
    elif state.get("base_sha") is not None:
        raise RolloutError("rollout receipt recorded a base before fetching it")
    expected_paths_value = state.get("expected_paths")
    if not isinstance(expected_paths_value, list) or not all(
        isinstance(path, str) for path in expected_paths_value
    ):
        raise RolloutError("rollout receipt expected path list is invalid")
    expected_paths = set(expected_paths_value)
    expected_content = state.get("expected_content_sha256")
    receipt = state.get("installer_receipt")
    receipt_digest = state.get("installer_receipt_sha256")
    if phase_at_least(state, "install_planned"):
        if not isinstance(receipt, str) or Path(receipt) != expected_installer_receipt(
            common, worktree
        ):
            raise RolloutError("rollout receipt installer receipt path is invalid")
        if (
            not isinstance(receipt_digest, str)
            or re.fullmatch(r"[0-9a-f]{64}", receipt_digest) is None
        ):
            raise RolloutError("rollout receipt installer digest is invalid")
    elif receipt is not None or receipt_digest is not None:
        raise RolloutError("rollout receipt contains an installer binding too early")
    if phase_at_least(state, "installed"):
        if len(expected_paths) != len(expected_paths_value) or not isinstance(
            expected_content, dict
        ):
            raise RolloutError("installed rollout receipt content binding is invalid")
        validate_expected_contract(expected_paths, expected_content)
    elif expected_paths_value or expected_content != {}:
        raise RolloutError("rollout receipt contains installer state too early")
    if phase_at_least(state, "staged"):
        expected_tree = state.get("expected_tree")
        if (
            not isinstance(expected_tree, str)
            or re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", expected_tree) is None
        ):
            raise RolloutError("rollout receipt expected tree is invalid")
    elif state.get("expected_tree") is not None:
        raise RolloutError("rollout receipt contains a staged tree too early")
    if phase_at_least(state, "committed"):
        commit = state.get("commit")
        if (
            not isinstance(commit, str)
            or re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", commit) is None
        ):
            raise RolloutError("rollout receipt commit is invalid")
    elif state.get("commit") is not None:
        raise RolloutError("rollout receipt contains a commit too early")
    if state.get("status") not in {"running", "failed", "committed", "preserved"}:
        raise RolloutError("rollout receipt status is invalid")
    if state.get("last_error") is not None and not isinstance(state.get("last_error"), str):
        raise RolloutError("rollout receipt error field is invalid")
    events = state.get("events")
    if not isinstance(events, list) or not all(isinstance(item, str) for item in events):
        raise RolloutError("rollout receipt event list is invalid")
    if len(events) != len(set(events)):
        raise RolloutError("rollout receipt event list contains duplicates")


def phase_at_least(state: Mapping[str, object], expected: str) -> bool:
    return PHASES.index(str(state["phase"])) >= PHASES.index(expected)


def worktree_path(repo: Path, common: Path) -> Path:
    relative = repo.relative_to(resolved_developer_root()).as_posix()
    safe_name = relative.replace("/", "-")
    identity = hashlib.sha256(f"{repo}\0{common}".encode()).hexdigest()[:12]
    return DEVELOPER_ROOT / f"{safe_name}-wt-coordination-protection-{identity}"


def branch_exists(repo: Path) -> bool:
    result = git(
        repo,
        "show-ref",
        "--verify",
        "--quiet",
        f"refs/heads/{BRANCH}",
        allowed_codes=frozenset({0, 1}),
    )
    return result.returncode == 0


def reconcile_worktree_creation(
    repo: Path,
    worktree: Path,
    common: Path,
    base_sha: str,
) -> None:
    path_present = os.path.lexists(worktree)
    local_branch_present = branch_exists(repo)
    if not path_present and not local_branch_present:
        git(
            repo,
            "worktree",
            "add",
            worktree,
            "-b",
            BRANCH,
            base_sha,
            attribute_source=base_sha,
        )
    elif path_present and local_branch_present:
        validate_worktree(repo, worktree, common, expected_head=base_sha)
    else:
        raise RolloutError(
            "partial worktree creation requires manual audit; branch/path presence differs"
        )
    validate_worktree(repo, worktree, common, expected_head=base_sha)
    assert_no_checkout_filters(worktree, base_sha)
    require_clean(worktree, attribute_source=base_sha)


def blob_mode_at_tree(repo: Path, treeish: str, relative: str) -> str | None:
    payload = bytes_output(
        git_bytes(
            repo,
            "ls-tree",
            "-z",
            treeish,
            "--",
            relative,
            attribute_source=treeish,
        )
    )
    records = [record for record in payload.split(b"\0") if record]
    if not records:
        return None
    if len(records) != 1 or b"\t" not in records[0]:
        raise RolloutError(f"base tree mode is ambiguous for managed path: {relative}")
    metadata, path = records[0].split(b"\t", 1)
    fields = metadata.split()
    if (
        len(fields) != 3
        or fields[0] not in {b"100644", b"100755"}
        or fields[1] != b"blob"
        or path.decode("utf-8", errors="strict") != relative
    ):
        raise RolloutError(f"base tree has an unsafe managed path mode: {relative}")
    return fields[0].decode("ascii")


def expected_blob_mode(repo: Path, base_sha: str, relative: str) -> str:
    return blob_mode_at_tree(repo, base_sha, relative) or "100644"


def stage_verified_blob(
    worktree: Path,
    base_sha: str,
    relative: str,
    expected_sha256: str,
) -> None:
    git_mode = expected_blob_mode(worktree, base_sha, relative)
    file_mode = 0o755 if git_mode == "100755" else 0o644
    content = read_owned_regular_file(
        worktree / relative,
        exact_mode=file_mode,
    )
    if hashlib.sha256(content).hexdigest() != expected_sha256:
        raise RolloutError(f"installer-produced content drifted: {relative}")
    blob = (
        bytes_output(
            git_bytes(
                worktree,
                "hash-object",
                "-w",
                "--stdin",
                input_data=content,
                attribute_source=base_sha,
            )
        )
        .decode("ascii", errors="strict")
        .strip()
    )
    if re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", blob) is None:
        raise RolloutError("git hash-object returned an invalid blob identity")
    git(
        worktree,
        "update-index",
        "--add",
        "--cacheinfo",
        f"{git_mode},{blob},{relative}",
        attribute_source=base_sha,
    )


def reconcile_staging(
    worktree: Path,
    base_sha: str,
    expected_content: Mapping[str, str],
) -> tuple[set[str], str]:
    assert_no_checkout_filters(worktree, base_sha)
    head = text(git(worktree, "rev-parse", "HEAD", attribute_source=base_sha)).strip()
    if head != base_sha:
        raise RolloutError("HEAD advanced before the staged phase was recorded")
    verify_worktree_content(worktree, expected_content)
    entries_before = porcelain_entries(worktree, attribute_source=base_sha)
    if any(status_code[0] not in {" ", "?"} for status_code, _ in entries_before):
        raise RolloutError("rollout index changed before verified staging")
    changed = require_allowed_changes(worktree, attribute_source=base_sha)
    for relative in sorted(changed):
        stage_verified_blob(
            worktree,
            base_sha,
            relative,
            expected_content[relative],
        )
    git(
        worktree,
        "diff",
        "--no-ext-diff",
        "--no-textconv",
        "--cached",
        "--check",
        attribute_source=base_sha,
    )
    entries = porcelain_entries(worktree, attribute_source=base_sha)
    if any(status_code[1] != " " for status_code, _ in entries):
        raise RolloutError("unstaged or untracked changes remain after exact-path staging")
    staged = exact_diff_paths(
        worktree,
        "--cached",
        attribute_source=base_sha,
    )
    if staged != changed or not staged:
        raise RolloutError(
            f"staged paths do not match installer paths: staged={sorted(staged)} "
            f"changed={sorted(changed)}"
        )
    tree = text(git(worktree, "write-tree", attribute_source=base_sha)).strip()
    verify_tree_contract(worktree, base_sha, tree, staged, expected_content)
    if text(git(worktree, "write-tree", attribute_source=base_sha)).strip() != tree:
        raise RolloutError("rollout index changed during tree verification")
    return staged, tree


def verify_direct_rollout_branch(worktree: Path, expected_head: str) -> None:
    symbolic = git(
        worktree,
        "symbolic-ref",
        "-q",
        f"refs/heads/{BRANCH}",
        allowed_codes=frozenset({0, 1}),
    )
    if symbolic.returncode == 0:
        raise RolloutError("rollout branch ref became symbolic")
    branch_head = text(git(worktree, "rev-parse", f"refs/heads/{BRANCH}")).strip()
    if branch_head != expected_head:
        raise RolloutError("rollout branch changed before atomic commit publication")


def reconcile_commit(
    worktree: Path,
    base_sha: str,
    expected_paths: set[str],
    expected_content: Mapping[str, str],
    expected_tree: str,
) -> str:
    head = text(git(worktree, "rev-parse", "HEAD")).strip()
    if head == base_sha:
        verify_direct_rollout_branch(worktree, base_sha)
        if text(git(worktree, "write-tree")).strip() != expected_tree:
            raise RolloutError("rollout index no longer matches its verified tree")
        verify_tree_contract(
            worktree,
            base_sha,
            expected_tree,
            expected_paths,
            expected_content,
        )
        commit = (
            bytes_output(
                git_bytes(
                    worktree,
                    "commit-tree",
                    expected_tree,
                    "-p",
                    base_sha,
                    input_data=commit_message().encode(),
                )
            )
            .decode("ascii", errors="strict")
            .strip()
        )
        verify_commit(
            worktree,
            base_sha,
            commit,
            expected_paths,
            expected_content,
            expected_identity=rollout_attribution()[:2],
        )
        verify_direct_rollout_branch(worktree, base_sha)
        git(
            worktree,
            "update-ref",
            "--no-deref",
            f"refs/heads/{BRANCH}",
            commit,
            base_sha,
        )
        head = text(git(worktree, "rev-parse", "HEAD")).strip()
        if head != commit:
            raise RolloutError("worktree HEAD did not follow the committed rollout ref")
    verify_commit(worktree, base_sha, head, expected_paths, expected_content)
    require_clean(worktree, attribute_source=base_sha)
    return head


def verify_preserved_state(
    repo: Path,
    common: Path,
    worktree: Path,
    commit: str,
    installer_receipt: Path,
    installer_receipt_sha256: str,
) -> None:
    verify_direct_rollout_branch(repo, commit)
    registered = text(git(repo, "worktree", "list", "--porcelain"))
    is_registered = f"worktree {worktree}\n" in registered
    if not os.path.lexists(worktree):
        raise RolloutError("preserved rollout worktree is missing")
    if not is_registered:
        raise RolloutError("preserved rollout worktree is not registered")
    validate_worktree(repo, worktree, common, expected_head=commit)
    assert_no_checkout_filters(worktree, commit)
    require_clean(
        worktree,
        include_ignored=True,
        attribute_source=commit,
    )
    branch_sha = text(git(repo, "rev-parse", "--verify", f"refs/heads/{BRANCH}^{{commit}}")).strip()
    if branch_sha != commit:
        raise RolloutError("rollout branch no longer preserves the verified commit")
    validate_installer_receipt(
        common,
        worktree,
        installer_receipt_sha256,
    )
    try:
        installer_receipt.relative_to(common)
    except ValueError as exc:
        raise RolloutError("preserved installer receipt escaped the common Git directory") from exc


def verify_committed_state(
    installer: InstallerBinding,
    repo: Path,
    common: Path,
    worktree: Path,
    base_sha: str,
    commit: str,
    expected_paths: set[str],
    expected_content: Mapping[str, str],
    installer_receipt: Path,
    installer_receipt_sha256: str,
) -> None:
    if installer_receipt != expected_installer_receipt(common, worktree):
        raise RolloutError("preserved installer receipt path changed")
    validate_installer_receipt(common, worktree, installer_receipt_sha256)
    if expected_content_from_receipt(
        installer_receipt,
        worktree,
        installer_receipt_sha256,
    ) != dict(expected_content):
        raise RolloutError("commit content binding differs from installer receipt")
    verify_direct_rollout_branch(repo, commit)
    if not os.path.lexists(worktree):
        raise RolloutError("committed rollout worktree is missing")
    validate_worktree(repo, worktree, common, expected_head=commit)
    assert_no_checkout_filters(worktree, commit)
    verify_commit(
        worktree,
        base_sha,
        commit,
        expected_paths,
        expected_content,
    )
    verify_installed_state(
        installer,
        worktree,
        common,
        installer_receipt_sha256,
        base_sha,
        require_changes=False,
    )
    require_clean(
        worktree,
        include_ignored=True,
        attribute_source=commit,
    )
    verify_preserved_state(
        repo,
        common,
        worktree,
        commit,
        installer_receipt,
        installer_receipt_sha256,
    )


def preserve_verified_worktree(
    repo: Path,
    common: Path,
    worktree: Path,
    commit: str,
    installer_receipt: Path,
    installer_receipt_sha256: str,
) -> None:
    if not os.path.lexists(worktree):
        raise RolloutError("refuse preservation because rollout worktree is missing")
    validate_worktree(repo, worktree, common, expected_head=commit)
    assert_no_checkout_filters(worktree, commit)
    require_clean(
        worktree,
        include_ignored=True,
        attribute_source=commit,
    )
    branch_sha = text(git(repo, "rev-parse", "--verify", f"refs/heads/{BRANCH}^{{commit}}")).strip()
    if branch_sha != commit:
        raise RolloutError("rollout branch does not preserve the verified commit")
    validate_installer_receipt(
        common,
        worktree,
        installer_receipt_sha256,
    )
    verify_preserved_state(
        repo,
        common,
        worktree,
        commit,
        installer_receipt,
        installer_receipt_sha256,
    )


def released_result(
    state: Mapping[str, object], *, status: str = "committed-worktree-preserved"
) -> dict[str, str]:
    return {
        "repo": str(Path(str(state["repository"])).relative_to(DEVELOPER_ROOT)),
        "base": str(state["base_ref"]),
        "base_sha": str(state["base_sha"]),
        "branch": str(state["branch"]),
        "commit": str(state["commit"]),
        "worktree": str(state["worktree"]),
        "installer_receipt": str(state["installer_receipt"]),
        "run_id": str(state["run_id"]),
        "status": status,
    }


def finalize_committed_rollout(
    installer: InstallerBinding,
    state: dict[str, object],
    state_path: Path,
    repo: Path,
    common: Path,
    worktree: Path,
) -> dict[str, str]:
    base_sha = str(state["base_sha"])
    commit = str(state["commit"])
    installer_receipt = Path(str(state["installer_receipt"]))
    installer_receipt_sha256 = str(state["installer_receipt_sha256"])
    expected_paths = {str(path) for path in state["expected_paths"]}
    expected_content = {
        str(path): str(digest) for path, digest in dict(state["expected_content_sha256"]).items()
    }
    verify_committed_state(
        installer,
        repo,
        common,
        worktree,
        base_sha,
        commit,
        expected_paths,
        expected_content,
        installer_receipt,
        installer_receipt_sha256,
    )
    record_event(state, state_path, "success")
    preserve_verified_worktree(
        repo,
        common,
        worktree,
        commit,
        installer_receipt,
        installer_receipt_sha256,
    )
    state["phase"] = "preserved"
    state["status"] = "preserved"
    state["last_error"] = None
    atomic_write_state(state_path, state)
    record_event(state, state_path, "preserve")
    return released_result(state)


def validate_frozen_base(repo: Path, base_sha: str) -> None:
    reject_object_alternates(repo)
    reject_shallow_repository(repo)
    if not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", base_sha):
        raise RolloutError("frozen base SHA is invalid")
    git(repo, "cat-file", "-e", f"{base_sha}^{{commit}}")
    missing = missing_reachable_objects(repo, base_sha)
    if missing:
        raise RolloutError(
            f"frozen base object graph is incomplete: {len(missing)} object(s) missing"
        )


def rollout(
    repo_argument: Path,
    resume_run_id: str | None,
    *,
    local_base: bool = False,
) -> dict[str, str]:
    with pinned_installer() as installer:
        return rollout_with_installer(
            installer,
            repo_argument,
            resume_run_id,
            local_base=local_base,
        )


def rollout_with_installer(
    installer: InstallerBinding,
    repo_argument: Path,
    resume_run_id: str | None,
    *,
    local_base: bool = False,
) -> dict[str, str]:
    repo, common = require_primary_repository(repo_argument)
    worktree = worktree_path(repo, common)
    receipt_id = hashlib.sha256(f"{repo}\0{common}\0{BRANCH}".encode()).hexdigest()
    runs = ensure_state_directories(common)
    state_path = runs / f"{receipt_id}.json"

    with rollout_lock(runs, receipt_id):
        state = load_state(state_path)
        try:
            if state is None:
                if resume_run_id is not None:
                    raise RolloutError("--resume was provided but no rollout receipt exists")
                if branch_exists(repo) or os.path.lexists(worktree):
                    raise RolloutError(
                        "rollout branch or worktree exists without a trusted run receipt"
                    )
                base_spec = discover_base(repo, local_base=local_base)
                state = {
                    "schema_version": "2",
                    "run_id": str(uuid.uuid4()),
                    "attempt": 1,
                    "status": "running",
                    "phase": "prepared",
                    "repository": str(repo),
                    "git_common_dir": str(common),
                    "branch": BRANCH,
                    "worktree": str(worktree),
                    "state_path": str(state_path),
                    "base_mode": ("local-main-explicit" if local_base else "default"),
                    "base_ref": base_spec.description,
                    "base_branch": base_spec.branch_name,
                    "remote_url_sha256": base_spec.remote_url_sha256,
                    "base_advertised_sha": base_spec.advertised_sha,
                    "base_sha": None,
                    "installer_provenance_sha256": installer.provenance_sha256,
                    "installer_receipt": None,
                    "installer_receipt_sha256": None,
                    "commit": None,
                    "expected_paths": [],
                    "expected_content_sha256": {},
                    "expected_tree": None,
                    "events": [],
                    "last_error": None,
                }
                atomic_write_state(state_path, state)
                record_event(state, state_path, "start")
            else:
                validate_state(
                    state,
                    installer=installer,
                    repo=repo,
                    common=common,
                    worktree=worktree,
                    state_path=state_path,
                    local_base=local_base,
                )
                if state["phase"] == "preserved":
                    state["status"] = "preserved"
                    state["last_error"] = None
                    atomic_write_state(state_path, state)
                    installer_receipt = Path(str(state["installer_receipt"]))
                    installer_receipt_sha256 = str(state["installer_receipt_sha256"])
                    expected_paths = {str(path) for path in state["expected_paths"]}
                    expected_content = {
                        str(path): str(digest)
                        for path, digest in dict(state["expected_content_sha256"]).items()
                    }
                    verify_committed_state(
                        installer,
                        repo,
                        common,
                        worktree,
                        str(state["base_sha"]),
                        str(state["commit"]),
                        expected_paths,
                        expected_content,
                        installer_receipt,
                        installer_receipt_sha256,
                    )
                    record_event(state, state_path, "preserve")
                    return released_result(state, status="already-committed")
                if resume_run_id != state["run_id"]:
                    raise RolloutError(
                        "incomplete rollout exists; retry with "
                        f"--resume {state['run_id']} after inspecting its receipt"
                    )
                state["attempt"] = int(state["attempt"]) + 1
                state["status"] = "running"
                state["last_error"] = None
                atomic_write_state(state_path, state)
                record_event(
                    state,
                    state_path,
                    "resume",
                    unique_key=f"resume:{state['attempt']}",
                )

            if phase_at_least(state, "committed"):
                return finalize_committed_rollout(
                    installer,
                    state,
                    state_path,
                    repo,
                    common,
                    worktree,
                )

            if not phase_at_least(state, "base_fetched"):
                base_spec = discover_base(repo, local_base=local_base)
                if (
                    base_spec.description != state["base_ref"]
                    or base_spec.branch_name != state["base_branch"]
                    or base_spec.remote_url_sha256 != state["remote_url_sha256"]
                    or base_spec.advertised_sha != state["base_advertised_sha"]
                ):
                    raise RolloutError("base or origin identity changed since run receipt creation")
                base_sha = materialize_base(repo, base_spec)
                assert_no_checkout_filters(repo, base_sha)
                state["base_sha"] = base_sha
                state["phase"] = "base_fetched"
                atomic_write_state(state_path, state)
            base_sha = str(state["base_sha"])
            validate_frozen_base(repo, base_sha)

            if not phase_at_least(state, "worktree_created"):
                reconcile_worktree_creation(repo, worktree, common, base_sha)
                state["phase"] = "worktree_created"
                atomic_write_state(state_path, state)
            assert_no_checkout_filters(worktree, base_sha)

            if state["phase"] == "staged" and os.path.lexists(worktree):
                staged_head = text(
                    git(
                        worktree,
                        "rev-parse",
                        "HEAD",
                        attribute_source=base_sha,
                    )
                ).strip()
                if staged_head != base_sha:
                    staged_paths = {str(path) for path in state["expected_paths"]}
                    expected_content = {
                        str(path): str(digest)
                        for path, digest in dict(state["expected_content_sha256"]).items()
                    }
                    verify_commit(
                        worktree,
                        base_sha,
                        staged_head,
                        staged_paths,
                        expected_content,
                    )
                    require_clean(worktree, attribute_source=base_sha)
                    state["commit"] = staged_head
                    state["phase"] = "committed"
                    state["status"] = "committed"
                    atomic_write_state(state_path, state)

            if not phase_at_least(state, "committed"):
                validate_worktree(repo, worktree, common, expected_head=base_sha)
                if not phase_at_least(state, "install_planned"):
                    installer_receipt, installer_receipt_sha256 = plan_installation(
                        installer,
                        worktree,
                        common,
                        base_sha,
                    )
                    state["installer_receipt"] = str(installer_receipt)
                    state["installer_receipt_sha256"] = installer_receipt_sha256
                    state["phase"] = "install_planned"
                    atomic_write_state(state_path, state)
                if not phase_at_least(state, "installed"):
                    installer_receipt = Path(str(state["installer_receipt"]))
                    installer_receipt_sha256 = str(state["installer_receipt_sha256"])
                    applied_receipt = apply_and_verify_installation(
                        installer,
                        worktree,
                        common,
                        installer_receipt_sha256,
                        base_sha,
                    )
                    if applied_receipt != installer_receipt:
                        raise RolloutError("applied installer receipt path differs from the plan")
                    state["expected_paths"] = sorted(
                        require_allowed_changes(
                            worktree,
                            attribute_source=base_sha,
                        )
                    )
                    state["expected_content_sha256"] = expected_content_from_receipt(
                        installer_receipt,
                        worktree,
                        installer_receipt_sha256,
                    )
                    state["phase"] = "installed"
                    atomic_write_state(state_path, state)
                installer_receipt = Path(str(state["installer_receipt"]))
                installer_receipt_sha256 = str(state["installer_receipt_sha256"])
                verify_installed_state(
                    installer,
                    worktree,
                    common,
                    installer_receipt_sha256,
                    base_sha,
                )
                expected_content = {
                    str(path): str(digest)
                    for path, digest in dict(state["expected_content_sha256"]).items()
                }
                if (
                    expected_content_from_receipt(
                        installer_receipt,
                        worktree,
                        installer_receipt_sha256,
                    )
                    != expected_content
                ):
                    raise RolloutError(
                        "installer receipt content no longer matches the run binding"
                    )

                if not phase_at_least(state, "staged"):
                    staged, expected_tree = reconcile_staging(
                        worktree,
                        base_sha,
                        expected_content,
                    )
                    state["expected_paths"] = sorted(staged)
                    state["expected_tree"] = expected_tree
                    state["phase"] = "staged"
                    atomic_write_state(state_path, state)
                expected_paths = {str(path) for path in state["expected_paths"]}
                commit = reconcile_commit(
                    worktree,
                    base_sha,
                    expected_paths,
                    expected_content,
                    str(state["expected_tree"]),
                )
                state["commit"] = commit
                state["phase"] = "committed"
                state["status"] = "committed"
                atomic_write_state(state_path, state)

            return finalize_committed_rollout(
                installer,
                state,
                state_path,
                repo,
                common,
                worktree,
            )
        except BaseException as exc:
            if state is not None:
                state["status"] = "failed"
                state["last_error"] = redact(str(exc))
                try:
                    atomic_write_state(state_path, state)
                    record_event(
                        state,
                        state_path,
                        "failure",
                        detail=str(exc),
                        unique_key=f"failure:{state['attempt']}:{state['phase']}",
                    )
                except BaseException as record_error:
                    state["last_error"] = redact(f"{exc}; terminal record failure: {record_error}")
                    atomic_write_state(state_path, state)
                if isinstance(exc, (KeyboardInterrupt, SystemExit, TerminationSignal)):
                    raise
                raise RolloutError(
                    f"run {state['run_id']} failed at phase {state['phase']}: "
                    f"{redact(str(exc))}; retry only after inspection with "
                    f"--resume {state['run_id']}"
                ) from exc
            raise


def main() -> int:
    if not sys.flags.isolated:
        print(
            json.dumps(
                {
                    "status": "error",
                    "error": "operator must run via /usr/bin/python3 -I",
                },
                sort_keys=True,
            )
        )
        return 2
    parser = argparse.ArgumentParser()
    parser.add_argument("repo", type=Path)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--resume", metavar="RUN_ID")
    parser.add_argument(
        "--local-base",
        action="store_true",
        help="explicitly ignore origin and bind exactly refs/heads/main^{commit}",
    )
    parser.add_argument(
        "--runtime",
        choices=sorted(AGENT_IDENTITIES),
        required=True,
        help="runtime performing the rollout; binds the commit author identity",
    )
    parser.add_argument(
        "--model",
        required=True,
        metavar="NAME",
        help="exact model as the runtime reports it, e.g. 'Claude Opus 5'",
    )
    args = parser.parse_args()
    if not args.apply:
        parser.error("rollout mutation requires --apply")
    try:
        set_rollout_attribution(args.runtime, args.model)
    except RolloutError as exc:
        parser.error(str(exc))
    try:
        with termination_signal_handlers():
            result = rollout(args.repo, args.resume, local_base=args.local_base)
    except TerminationSignal as exc:
        print(
            json.dumps(
                {
                    "repo": str(args.repo),
                    "status": "error",
                    "error": redact(str(exc)),
                },
                sort_keys=True,
            )
        )
        return 128 + exc.signum
    except (OSError, RolloutError, UnicodeError) as exc:
        print(
            json.dumps(
                {
                    "repo": str(args.repo),
                    "status": "error",
                    "error": redact(str(exc)),
                },
                sort_keys=True,
            )
        )
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
