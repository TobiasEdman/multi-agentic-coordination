#!/usr/bin/env python3
"""One-shot Coordinator App publisher for a reviewed multi-agentic release.

Task 0091 admits this file as the release-writing route for 0.7.8: the GitHub
CLI stays read-only and no personal token is used. The script publishes what
one frozen, reviewed plan describes, and nothing else.

Run it as ``python -I -B scripts/publish_release.py`` (optimized or
non-isolated startup is refused):

    --plan FILE --preflight   validate plan, bundle, review and runtime; no
                              secret read, network call or state write
    --plan FILE --publish     publish once, with durable intent and readback
    --plan FILE --reconcile   compare GitHub with the plan and the journal:
                              GET requests plus its own token mint and
                              revocation, and one local reconcile-NNN.json
                              report; no release, asset or tag write, and
                              no repair
    --write-plan --template FILE --out FILE
                              fill sizes, hashes and the publisher binding
                              into a new plan; the review is bound afterwards

Exit codes:

    0  --publish: published_verified with the token revoked; --reconcile:
       published_complete, report written, token revoked
    2  refused before any secret read or network call
    3  stopped before publication with every write's outcome known; a
       confirmed draft or assets may exist (see the receipt). --reconcile:
       a definite state other than published_complete
    4  uncertain: a write's outcome is unknown, or the receipt of a run that
       wrote could not be persisted; only --reconcile may establish what
       happened. --reconcile: unreadable or ambiguous
    5  token revocation failed after a verified publication or a stop; the
       token expires on its own within an hour
    6  published, but the published readback did not verify (whatever the
       revocation result, which the receipt records)

Invariants, in the order a reviewer should check them:

* Everything local is validated before the private key path is read: plan
  schema, publisher bytes and runtime, the owner-only empty state directory,
  bundle files opened beneath the bundle directory without following
  symlinks, and the detached review that binds ``plan_core_sha256``. The
  uploaded bytes are the bytes hashed here; no path is reopened later.
* ``--publish`` also checks, before it writes the start marker, the key
  file's metadata (never its content) and that the TLS trust store loads,
  so a local fault refuses instead of spending the reviewed plan.
* The plan core is the canonical JSON of the plan without its ``review``
  member, so the plan can name its review and the review can name the plan.
* Only https://api.github.com and https://uploads.github.com are reachable,
  through an opener with a single HTTPS handler: no proxy, redirect, cookie
  or auth handler, and a CA store that ignores SSL_CERT_FILE/SSL_CERT_DIR.
  Every route is built here and checked against a fixed allowlist; the
  returned upload_url is compared, never followed.
* Each write (token, draft, each upload, publication) is preceded by an
  fsynced journal intent and followed by a validated confirmation. A write
  whose outcome is unknown is "uncertain": the run stops, nothing is
  retried, and only ``--reconcile`` may establish what happened.
* Nothing is deleted or overwritten. The only DELETE is the revocation of
  the installation token, attempted on every exit path that holds one.
  SIGINT, SIGTERM and SIGHUP become one interruption while the remote steps
  run; during setup and cleanup they are recorded and deferred, so neither
  the stop record, the revocation nor the receipt is cut short. A hard kill
  (SIGKILL, power loss) is not covered: the token then expires on its own
  within an hour.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import platform
import re
import signal
import ssl
import stat
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import PurePosixPath
from typing import Any, Callable, Mapping, Protocol
from urllib.parse import quote, urlsplit
from urllib.request import HTTPSHandler, OpenerDirector, Request

API = "https://api.github.com"
UPLOADS = "https://uploads.github.com"
FIXED_HOSTS = frozenset({"api.github.com", "uploads.github.com"})
# The only live evidence of release and asset shapes (the v0.7.6 readbacks)
# was produced under this contract, so pin it instead of inheriting a default.
API_VERSION = "2022-11-28"
USER_AGENT = "multi-agentic-release-publisher/1"
PLAN_SCHEMA = "multi-agentic/release-publication-plan/v1"
REVIEW_SCHEMA = "multi-agentic/release-publication-review/v1"
RECEIPT_SCHEMA = "multi-agentic/release-publication-receipt/v1"
RECONCILE_SCHEMA = "multi-agentic/release-publication-reconcile/v1"
ROUTE = "scripts/publish_release.py one-shot source script (not an installed agentic-task command)"
TOKEN_PERMISSIONS = {"contents": "write", "metadata": "read"}
KEY_ENV = "AGENTIC_GITHUB_APP_PRIVATE_KEY_FILE"
CONTENT_TYPES = frozenset({"application/octet-stream", "application/json", "text/plain",
                           "application/gzip", "application/zip"})
RUNTIME_KEYS = frozenset({"python", "implementation", "executable", "pyjwt", "cryptography"})

MARKER = "publication.started.json"
JOURNAL = "publication.journal.jsonl"
RECEIPT = "publication-receipt.json"

MAX_PLAN_BYTES = 256 * 1024
MAX_REVIEW_BYTES = 256 * 1024
MAX_NOTES_BYTES = 100_000
MAX_KEY_BYTES = 16 * 1024
MAX_SCRIPT_BYTES = 1024 * 1024
MAX_JOURNAL_BYTES = 4 * 1024 * 1024
MAX_ASSETS = 50
MAX_ASSET_BYTES = 256 * 1024 * 1024
MAX_TOTAL_BYTES = 512 * 1024 * 1024
MAX_RESPONSE_BYTES = 1024 * 1024
MAX_LIST_BYTES = 4 * 1024 * 1024
RELEASES_PER_PAGE = 50
MAX_RELEASE_PAGES = 20
API_TIMEOUT = 30.0
API_WALL = 90.0
CLEANUP_TIMEOUT = 15.0
JWT_SKEW = 60
JWT_LIFETIME = 540
TOKEN_MIN_LIFETIME = 50 * 60
TOKEN_MAX_LIFETIME = 61 * 60

EXIT_OK, EXIT_REFUSED, EXIT_STOPPED, EXIT_UNCERTAIN, EXIT_CLEANUP = 0, 2, 3, 4, 5
EXIT_PUBLISHED_UNVERIFIED = 6
INTERRUPT_SIGNALS = ("SIGINT", "SIGTERM", "SIGHUP")

HEX40 = re.compile(r"[0-9a-f]{40}")
HEX64 = re.compile(r"[0-9a-f]{64}")
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
COMPONENT = re.compile(r"[A-Za-z0-9_.-]{1,100}")
TAG = re.compile(r"v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")
SLUG = re.compile(r"[a-z0-9][a-z0-9-]{0,99}")
TITLE = re.compile(r"[^\x00-\x1f\x7f]{1,256}")
NODE = re.compile(r"[A-Za-z0-9_=-]{4,128}")
BEARER = re.compile(r"[A-Za-z0-9_.~+/=-]{1,4096}")
SAFE_DETAIL = re.compile(r"[A-Za-z0-9_.:/\[\]-]{0,128}")
O_CLOEXEC = getattr(os, "O_CLOEXEC", 0)


# --------------------------------------------------------------------------
# Errors. Codes and details are safe to print: never tokens, keys or bodies.
# --------------------------------------------------------------------------

class PublishError(Exception):
    """A stop with a stable code; details keep only short, plain scalars."""

    def __init__(self, code: str, **details: Any) -> None:
        super().__init__(code)
        self.code = code
        self.details = {key: value for key, value in details.items()
                        if type(value) is int
                        or (isinstance(value, str) and SAFE_DETAIL.fullmatch(value))}


class Refusal(PublishError):
    """A check failed. On its own it implies no remote effect."""


class Rejected(PublishError):
    """GitHub definitively refused a write (4xx): nothing was applied."""


class Uncertain(PublishError):
    """A write may or may not have taken effect. Never retried."""


class PersistenceFailure(PublishError):
    """A durable local record could not be written."""


class TransportError(Exception):
    """Network-level failure. The message is a fixed code, never response bytes."""


class Interrupted(KeyboardInterrupt):
    """SIGINT, SIGTERM or SIGHUP, converted into the one interruption path."""

    def __init__(self, name: str) -> None:
        super().__init__(name)
        self.signal = name


def _stop_code(exc: BaseException) -> str:
    if isinstance(exc, PublishError):
        return exc.code
    if isinstance(exc, KeyboardInterrupt):
        return "interrupted"
    return "unexpected_" + type(exc).__name__


def _need(condition: Any, code: str, **details: Any) -> None:
    if not condition:
        raise Refusal(code, **details)


def _pos_int(value: Any) -> bool:
    return type(value) is int and 0 < value < 2**63


def _int_eq(value: Any, expected: int) -> bool:
    return type(value) is int and value == expected


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def canonical(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=True).encode("ascii")


def strict_json(data: bytes) -> Any:
    """Decode UTF-8 JSON, refusing duplicate keys and non-finite numbers."""
    def pairs(items: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in items:
            if key in result:
                raise ValueError("duplicate key")
            result[key] = value
        return result

    def constant(_: str) -> Any:
        raise ValueError("non-finite number")

    return json.loads(data.decode("utf-8"), object_pairs_hook=pairs, parse_constant=constant)


def _load_json(data: bytes, code: str) -> Any:
    try:
        return strict_json(data)
    except (ValueError, RecursionError):
        raise Refusal(code) from None


def utc_iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat()


def emit(payload: Mapping[str, Any]) -> None:
    print(json.dumps(payload, indent=2, sort_keys=True))


def _evidence(value: Any) -> bytes:
    return json.dumps(value, indent=2, sort_keys=True).encode("utf-8") + b"\n"


# --------------------------------------------------------------------------
# Local files: no symlinks, no special files, no aliases, owner-controlled.
# --------------------------------------------------------------------------

def check_directory(path: Any, *, private: bool, code: str) -> None:
    """Absolute and canonical (no symlinked component), ours, not writable by others."""
    if not isinstance(path, str) or not os.path.isabs(path) or os.path.realpath(path) != path:
        raise Refusal(code + "_path_not_canonical")
    try:
        info = os.lstat(path)
    except OSError:
        raise Refusal(code + "_missing") from None
    mask = 0o077 if private else 0o022
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & mask:
        raise Refusal(code + "_unsafe")


def read_fd(fd: int, *, limit: int, private: bool = False) -> bytes:
    """Read one stable, single-link regular file we own from an open descriptor."""
    before = os.fstat(fd)
    if not stat.S_ISREG(before.st_mode):
        raise Refusal("special_file_refused")
    mask = 0o077 if private else 0o022
    if before.st_uid != os.getuid() or before.st_mode & mask or before.st_nlink != 1:
        raise Refusal("file_owner_mode_or_links_unsafe")
    if before.st_size > limit:
        raise Refusal("file_too_large")
    chunks, total = [], 0
    while True:
        chunk = os.read(fd, min(1 << 20, limit + 1 - total))
        if not chunk:
            break
        chunks.append(chunk)
        total += len(chunk)
        if total > limit:
            raise Refusal("file_too_large")
    after = os.fstat(fd)
    if (total != before.st_size
            or (after.st_size, after.st_mtime_ns, after.st_ino)
            != (before.st_size, before.st_mtime_ns, before.st_ino)):
        raise Refusal("file_changed_while_read")
    return b"".join(chunks)


def read_path(path: str, *, limit: int, private: bool = False) -> bytes:
    if not os.path.isabs(path) or os.path.realpath(path) != path:
        raise Refusal("file_path_not_canonical")
    try:
        fd = os.open(path, os.O_RDONLY | O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        raise Refusal("file_unreadable") from None
    try:
        return read_fd(fd, limit=limit, private=private)
    finally:
        os.close(fd)


def open_beneath(base: str, relative: Any) -> int:
    """Open ``base/relative`` read-only without following a symlink anywhere."""
    path = PurePosixPath(relative) if isinstance(relative, str) else None
    if (path is None or path.is_absolute() or not path.parts or str(path) != relative
            or any(part in (".", "..") or not NAME.fullmatch(part) for part in path.parts)):
        raise Refusal("path_escape_refused")
    flags = os.O_RDONLY | O_CLOEXEC | os.O_NOFOLLOW
    try:
        fd = os.open(base, flags | os.O_DIRECTORY)
    except OSError:
        raise Refusal("bundle_dir_unreadable") from None
    try:
        for part in path.parts[:-1]:
            child = os.open(part, flags | os.O_DIRECTORY, dir_fd=fd)
            os.close(fd)
            fd = child
        # O_NONBLOCK: a FIFO must not hang the open; fstat then refuses it.
        return os.open(path.parts[-1], flags | os.O_NONBLOCK, dir_fd=fd)
    except OSError:
        raise Refusal("bundle_path_unsafe_or_missing") from None
    finally:
        os.close(fd)


def current_runtime() -> dict[str, Any]:
    from importlib import metadata

    def version(name: str) -> str | None:
        try:
            return metadata.version(name)
        except metadata.PackageNotFoundError:
            return None

    return {"python": platform.python_version(), "implementation": sys.implementation.name,
            "executable": sys.executable, "pyjwt": version("PyJWT"),
            "cryptography": version("cryptography")}


# --------------------------------------------------------------------------
# The plan: a strict schema, then a snapshot of every byte it names.
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class AssetSpec:
    name: str
    path: str
    size: int
    sha256: str
    content_type: str


@dataclass(frozen=True)
class Plan:
    full_name: str
    owner: str
    repository_id: int
    source_branch: str
    app_id: int
    app_slug: str
    installation_id: int
    bot_login: str
    bot_id: int
    tag: str
    version: str
    target: str
    title: str
    notes_path: str
    notes_sha256: str
    make_latest: str
    latest_before: tuple[int, str] | None
    bundle_dir: str
    assets: tuple[AssetSpec, ...]
    publisher_sha256: str
    runtime: dict[str, Any]
    state_dir: str
    review: tuple[str, str] | None


def _keys(value: Any, required: set[str], optional: frozenset[str] = frozenset(), *,
          code: str) -> dict[str, Any]:
    if not isinstance(value, dict) or not required <= set(value) \
            or set(value) - required - optional:
        raise Refusal(code)
    return value


def _str(value: Any, pattern: re.Pattern[str]) -> bool:
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def parse_plan(raw: Any) -> Plan:
    top = _keys(raw, {"schema", "repository", "app", "release", "bundle_dir", "assets",
                      "publisher", "state_dir"}, frozenset({"review"}), code="plan_schema_invalid")
    _need(top["schema"] == PLAN_SCHEMA, "plan_schema_invalid")
    repo = _keys(top["repository"], {"full_name", "id", "source_branch"},
                 code="plan_repository_invalid")
    parts = repo["full_name"].split("/") if isinstance(repo["full_name"], str) else []
    _need(len(parts) == 2 and all(_str(p, COMPONENT) and p not in (".", "..") for p in parts)
          and _pos_int(repo["id"]) and _str(repo["source_branch"], NAME),
          "plan_repository_invalid")
    app = _keys(top["app"], {"id", "slug", "installation_id", "bot_login", "bot_id"},
                code="plan_app_invalid")
    _need(_pos_int(app["id"]) and _pos_int(app["installation_id"]) and _pos_int(app["bot_id"])
          and _str(app["slug"], SLUG) and app["bot_login"] == str(app["slug"]) + "[bot]",
          "plan_app_invalid")

    release = _keys(top["release"], {"tag", "version", "target_commitish", "title", "notes",
                                     "make_latest", "latest_before"}, code="plan_release_invalid")
    tag, version = release["tag"], release["version"]
    _need(_str(tag, TAG) and isinstance(version, str) and tag == "v" + version,
          "plan_tag_version_mismatch")
    _need(_str(release["target_commitish"], HEX40), "plan_source_invalid")
    _need(_str(release["title"], TITLE) and version in release["title"], "plan_title_invalid")
    notes = _keys(release["notes"], {"path", "sha256"}, code="plan_notes_invalid")
    _need(isinstance(notes["path"], str) and _str(notes["sha256"], HEX64), "plan_notes_invalid")
    _need(release["make_latest"] in ("true", "false"), "plan_latest_policy_invalid")
    latest_before = None
    if release["latest_before"] is None:
        # Without a known Latest, "false" has no release to preserve.
        _need(release["make_latest"] == "true", "plan_latest_policy_invalid")
    else:
        latest = _keys(release["latest_before"], {"id", "tag"}, code="plan_latest_policy_invalid")
        _need(_pos_int(latest["id"]) and _str(latest["tag"], TAG) and latest["tag"] != tag,
              "plan_latest_policy_invalid")
        latest_before = (latest["id"], latest["tag"])

    _need(isinstance(top["assets"], list) and 1 <= len(top["assets"]) <= MAX_ASSETS,
          "plan_assets_invalid")
    assets, folded, total = [], set(), 0
    for item in top["assets"]:
        item = _keys(item, {"name", "path", "size", "sha256", "content_type"},
                     code="plan_asset_invalid")
        name = item["name"]
        _need(_str(name, NAME) and ".." not in name, "asset_name_unsafe")
        _need(isinstance(item["path"], str) and PurePosixPath(item["path"]).name == name,
              "asset_path_name_mismatch", name=name)
        # GitHub asset names are case-insensitive; refuse aliases up front.
        _need(name.casefold() not in folded, "asset_name_duplicate", name=name)
        folded.add(name.casefold())
        _need(_pos_int(item["size"]) and item["size"] <= MAX_ASSET_BYTES,
              "asset_size_invalid", name=name)
        _need(_str(item["sha256"], HEX64), "asset_hash_invalid", name=name)
        _need(isinstance(item["content_type"], str) and item["content_type"] in CONTENT_TYPES,
              "asset_content_type_invalid", name=name)
        if name.endswith(".whl"):
            _need("-" + version + "-" in name, "asset_version_mismatch", name=name)
        if name.endswith(".tar.gz"):
            _need(name.endswith("-" + version + ".tar.gz"), "asset_version_mismatch", name=name)
        total += item["size"]
        assets.append(AssetSpec(name, item["path"], item["size"], item["sha256"],
                                item["content_type"]))
    _need(total <= MAX_TOTAL_BYTES, "plan_assets_too_large")

    publisher = _keys(top["publisher"], {"sha256", "runtime"}, code="plan_publisher_invalid")
    runtime = _keys(publisher["runtime"], set(RUNTIME_KEYS), code="plan_runtime_invalid")
    _need(_str(publisher["sha256"], HEX64)
          and all(isinstance(value, str) and value for value in runtime.values()),
          "plan_publisher_invalid")
    _need(isinstance(top["bundle_dir"], str) and isinstance(top["state_dir"], str)
          and top["bundle_dir"] != top["state_dir"], "plan_directories_invalid")
    review = None
    if "review" in top:
        bound = _keys(top["review"], {"path", "sha256"}, code="plan_review_invalid")
        _need(isinstance(bound["path"], str) and _str(bound["sha256"], HEX64),
              "plan_review_invalid")
        review = (bound["path"], bound["sha256"])
    return Plan(repo["full_name"], parts[0], repo["id"], repo["source_branch"], app["id"],
                app["slug"], app["installation_id"], app["bot_login"], app["bot_id"], tag,
                version, release["target_commitish"], release["title"], notes["path"],
                notes["sha256"], release["make_latest"], latest_before, top["bundle_dir"],
                tuple(assets), publisher["sha256"], dict(runtime), top["state_dir"], review)


def plan_core_sha256(raw: Mapping[str, Any]) -> str:
    return sha256_hex(canonical({key: value for key, value in raw.items() if key != "review"}))


@dataclass(frozen=True)
class Prepared:
    plan: Plan
    plan_core_sha256: str
    review_sha256: str
    publisher_sha256: str
    notes: str
    assets: tuple[tuple[AssetSpec, bytes], ...]


def prepare(plan_path: str, *, mode: str, script_path: str) -> Prepared:
    """Every local check, in a fixed order, before any secret or network access."""
    raw = _load_json(read_path(plan_path, limit=MAX_PLAN_BYTES), "plan_not_json")
    plan = parse_plan(raw)
    core = plan_core_sha256(raw)
    publisher = sha256_hex(read_path(script_path, limit=MAX_SCRIPT_BYTES))
    _need(plan.publisher_sha256 == publisher, "publisher_bytes_mismatch")
    _need(plan.runtime == current_runtime(), "publisher_runtime_mismatch")

    check_directory(plan.state_dir, private=True, code="state_dir")
    entries = os.listdir(plan.state_dir)
    if mode == "reconcile":
        _need(MARKER in entries, "publication_marker_missing")
    else:
        # A started marker, journal or receipt means an attempt already exists.
        _need(not entries, "state_dir_not_empty")
    check_directory(plan.bundle_dir, private=False, code="bundle_dir")

    seen: set[tuple[int, int]] = set()

    def load(relative: str, limit: int) -> bytes:
        fd = open_beneath(plan.bundle_dir, relative)
        try:
            info = os.fstat(fd)
            _need((info.st_dev, info.st_ino) not in seen, "duplicate_file_alias")
            seen.add((info.st_dev, info.st_ino))
            return read_fd(fd, limit=limit)
        finally:
            os.close(fd)

    notes_bytes = load(plan.notes_path, MAX_NOTES_BYTES)
    _need(sha256_hex(notes_bytes) == plan.notes_sha256, "notes_hash_mismatch")
    try:
        notes = notes_bytes.decode("utf-8")
    except UnicodeDecodeError:
        raise Refusal("notes_not_utf8") from None
    _need(plan.target in notes and plan.version in notes, "notes_do_not_name_source")
    assets = []
    for spec in plan.assets:
        data = load(spec.path, MAX_ASSET_BYTES)
        _need(len(data) == spec.size, "asset_size_mismatch", name=spec.name)
        _need(sha256_hex(data) == spec.sha256, "asset_hash_mismatch", name=spec.name)
        assets.append((spec, data))

    if plan.review is None:
        raise Refusal("review_binding_missing", plan_core_sha256=core)
    review_bytes = load(plan.review[0], MAX_REVIEW_BYTES)
    review_sha = sha256_hex(review_bytes)
    _need(review_sha == plan.review[1], "review_hash_mismatch")
    review = _load_json(review_bytes, "review_not_json")
    _need(isinstance(review, dict) and review.get("schema") == REVIEW_SCHEMA, "review_invalid")
    _need(review.get("verdict") == "PASS", "review_verdict_not_pass")
    _need(review.get("plan_core_sha256") == core, "review_plan_mismatch", plan_core_sha256=core)
    _need(review.get("publisher_sha256") == publisher, "review_publisher_mismatch")
    return Prepared(plan, core, review_sha, publisher, notes, tuple(assets))


# --------------------------------------------------------------------------
# Transport: one HTTPS handler, two fixed hosts, bounded replies.
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class Reply:
    status: int
    headers: Mapping[str, str]  # lower-cased names
    body: bytes


class Transport(Protocol):
    def send(self, method: str, url: str, headers: Mapping[str, str], body: bytes | None, *,
             timeout: float, wall: float, limit: int) -> Reply: ...


def check_fixed_url(url: str) -> None:
    parts = urlsplit(url)
    segments = parts.path.split("/")[1:]
    if (parts.scheme != "https" or parts.hostname not in FIXED_HOSTS
            or parts.netloc != parts.hostname or parts.fragment
            or not parts.path.startswith("/")
            or any(segment in ("", ".", "..") for segment in segments)):
        raise Refusal("url_not_allowed")


def tls_context() -> ssl.SSLContext:
    """Trust only the interpreter's compiled-in CA store, never SSL_CERT_FILE/DIR."""
    paths = ssl.get_default_verify_paths()
    cafile = paths.openssl_cafile if os.path.isfile(paths.openssl_cafile) else None
    capath = paths.openssl_capath if os.path.isdir(paths.openssl_capath) else None
    if cafile is None and capath is None:
        raise Refusal("tls_trust_store_unavailable")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)  # verifies chain and hostname
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_verify_locations(cafile=cafile, capath=capath)
    return context


class _PinnedHTTPSHandler(HTTPSHandler):
    """The opener's only handler, so proxies and redirects are never processed."""

    def __init__(self, context: ssl.SSLContext, connection_class: type) -> None:
        super().__init__(context=context)
        self._pinned_context = context
        self._connection_class = connection_class

    def https_open(self, req: Request) -> Any:
        return self.do_open(self._connection_class, req, context=self._pinned_context)


class UrllibTransport:
    """Real transport. A 3xx reply is returned as-is; the client refuses it."""

    def __init__(self, *, connection_class: type = http.client.HTTPSConnection,
                 context_factory: Callable[[], ssl.SSLContext] = tls_context) -> None:
        self._connection_class = connection_class
        self._context_factory = context_factory

    def send(self, method: str, url: str, headers: Mapping[str, str], body: bytes | None, *,
             timeout: float, wall: float, limit: int) -> Reply:
        check_fixed_url(url)
        opener = OpenerDirector()
        opener.add_handler(_PinnedHTTPSHandler(self._context_factory(), self._connection_class))
        request = Request(url, data=body, headers=dict(headers), method=method)
        deadline = time.monotonic() + wall
        try:
            response = opener.open(request, timeout=timeout)
        except Exception:
            raise TransportError("exchange_failed") from None
        if response is None:
            raise TransportError("no_handler")
        try:
            status = response.status
            names: dict[str, str] = {}
            for name, value in response.headers.items():
                names.setdefault(name.lower(), value)
            chunks, total = [], 0
            while True:
                if time.monotonic() > deadline:
                    raise TransportError("wall_time_exceeded")
                chunk = response.read(min(65536, limit + 1 - total))
                if not chunk:
                    break
                chunks.append(chunk)
                total += len(chunk)
                if total > limit:
                    raise TransportError("response_too_large")
            # http.client returns a short body silently when the peer closes
            # early; a declared length that was not met is a lost response.
            declared = names.get("content-length")
            if declared is not None and (not declared.isdigit() or int(declared) != total):
                raise TransportError("response_truncated")
        except TransportError:
            raise
        except Exception:
            raise TransportError("response_lost") from None
        finally:
            response.close()
        return Reply(status, names, b"".join(chunks))


# --------------------------------------------------------------------------
# Client: exact routes for one repository and installation.
# --------------------------------------------------------------------------

class GitHubClient:
    """Every request this publisher can make. Writes are attempted at most once."""

    def __init__(self, plan: Plan, transport: Transport, *, readonly: bool = False) -> None:
        self.plan = plan
        self.transport = transport
        self.readonly = readonly
        self.bound_release_id: int | None = None
        self._writes: set[tuple[str, str]] = set()
        self.prefix = "/repos/" + plan.full_name
        repo = re.escape(self.prefix)
        tag = re.escape(plan.tag)
        installation = "/app/installations/%d" % plan.installation_id
        self._token_routes = (installation + "/access_tokens", "/installation/token")
        rid = "[1-9][0-9]{0,18}"
        self._routes = [(method, base, re.compile(pattern)) for method, base, pattern in (
            ("GET", API, r"/app"),
            ("GET", API, re.escape(installation)),
            ("POST", API, re.escape(installation + "/access_tokens")),
            ("DELETE", API, r"/installation/token"),
            ("GET", API, repo),
            ("GET", API, repo + r"/git/commits/[0-9a-f]{40}"),
            ("GET", API, repo + r"/compare/[0-9a-f]{40}\.\.\.[A-Za-z0-9._-]+"
                                r"\?per_page=1&page=1"),
            ("GET", API, repo + r"/git/ref/tags/" + tag),
            ("GET", API, repo + r"/releases\?per_page=%d&page=[1-9][0-9]?" % RELEASES_PER_PAGE),
            ("GET", API, repo + r"/releases/" + rid),
            ("GET", API, repo + r"/releases/" + rid + r"/assets\?per_page=100&page=1"),
            ("GET", API, repo + r"/releases/tags/" + tag),
            ("GET", API, repo + r"/releases/latest"),
            ("POST", API, repo + r"/releases"),
            ("PATCH", API, repo + r"/releases/" + rid),
            ("POST", UPLOADS, repo + r"/releases/" + rid + r"/assets\?name=[A-Za-z0-9._-]+"),
        )]

    def _exchange(self, method: str, base: str, path: str, *, auth: str, body: bytes | None = None,
                  content_type: str | None = None, timeout: float = API_TIMEOUT,
                  wall: float = API_WALL, limit: int = MAX_RESPONSE_BYTES) -> Reply:
        if not any(m == method and b == base and p.fullmatch(path) for m, b, p in self._routes):
            raise Refusal("route_not_allowed", method=method)
        if self.readonly and method != "GET" and path not in self._token_routes:
            raise Refusal("readonly_write_refused", method=method)
        if not isinstance(auth, str) or not BEARER.fullmatch(auth):
            raise Refusal("credential_invalid")
        url = base + path
        check_fixed_url(url)
        headers = {"Accept": "application/vnd.github+json", "Authorization": "Bearer " + auth,
                   "User-Agent": USER_AGENT, "X-GitHub-Api-Version": API_VERSION}
        if body is not None:
            headers["Content-Type"] = str(content_type)
            headers["Content-Length"] = str(len(body))
        write = method != "GET"
        if write:
            # Structural no-retry: the same write can never be sent twice.
            if (method, url) in self._writes:
                raise Refusal("write_replay_refused", method=method)
            self._writes.add((method, url))
        try:
            reply = self.transport.send(method, url, headers, body, timeout=timeout,
                                        wall=wall, limit=limit)
        except TransportError as exc:
            reason = str(exc)
            if write:
                raise Uncertain("response_lost", method=method, reason=reason) from None
            raise Refusal("transport_failed", method=method, reason=reason) from None
        if not isinstance(reply, Reply) or type(reply.status) is not int \
                or not isinstance(reply.body, bytes) or not isinstance(reply.headers, Mapping):
            raise (Uncertain if write else Refusal)("reply_invalid", method=method)
        return reply

    def _decode(self, reply: Reply, *, method: str, expect: int, absent_ok: bool = False,
                array: bool = False) -> Any:
        write = method != "GET"
        fail = Uncertain if write else Refusal
        status = reply.status
        if absent_ok and status == 404:
            return None
        if status != expect:
            if 300 <= status < 400:
                raise fail("redirect_refused", method=method, status=status)
            if write and 400 <= status < 500 and status not in (408, 429):
                raise Rejected("write_rejected", method=method, status=status)
            raise fail("unexpected_status", method=method, status=status)
        if expect == 204:
            if reply.body:
                raise fail("unexpected_body", method=method)
            return None
        content_type = str(reply.headers.get("content-type", ""))
        if content_type.split(";")[0].strip().lower() != "application/json":
            raise fail("unexpected_content_type", method=method)
        try:
            value = strict_json(reply.body)
        except (ValueError, RecursionError):
            raise fail("malformed_json", method=method) from None
        if not isinstance(value, list if array else dict):
            raise fail("unexpected_shape", method=method)
        return value

    def get(self, path: str, *, auth: str, absent_ok: bool = False, array: bool = False,
            limit: int = MAX_RESPONSE_BYTES) -> Any:
        reply = self._exchange("GET", API, path, auth=auth, limit=limit)
        return self._decode(reply, method="GET", expect=200, absent_ok=absent_ok, array=array)

    def _write_json(self, method: str, path: str, payload: Mapping[str, Any], *, auth: str,
                    expect: int) -> Any:
        body = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        reply = self._exchange(method, API, path, auth=auth, body=body,
                               content_type="application/json")
        return self._decode(reply, method=method, expect=expect)

    # App and token -------------------------------------------------------
    def app(self, jwt: str) -> dict[str, Any]:
        return self.get("/app", auth=jwt)

    def installation(self, jwt: str) -> dict[str, Any]:
        return self.get("/app/installations/%d" % self.plan.installation_id, auth=jwt)

    def mint_token(self, jwt: str) -> dict[str, Any]:
        return self._write_json(
            "POST", "/app/installations/%d/access_tokens" % self.plan.installation_id,
            {"repository_ids": [self.plan.repository_id], "permissions": TOKEN_PERMISSIONS},
            auth=jwt, expect=201)

    def revoke(self, token: str) -> None:
        reply = self._exchange("DELETE", API, "/installation/token", auth=token,
                               timeout=CLEANUP_TIMEOUT, wall=CLEANUP_TIMEOUT, limit=64 * 1024)
        self._decode(reply, method="DELETE", expect=204)

    # Repository reads ----------------------------------------------------
    def repository(self, token: str) -> dict[str, Any]:
        return self.get(self.prefix, auth=token)

    def commit(self, token: str) -> dict[str, Any]:
        return self.get(self.prefix + "/git/commits/" + self.plan.target, auth=token)

    def compare(self, token: str) -> dict[str, Any]:
        path = "%s/compare/%s...%s?per_page=1&page=1" % (
            self.prefix, self.plan.target, self.plan.source_branch)
        return self.get(path, auth=token, limit=MAX_LIST_BYTES)

    def tag_ref(self, token: str) -> dict[str, Any] | None:
        return self.get(self.prefix + "/git/ref/tags/" + self.plan.tag, auth=token,
                        absent_ok=True)

    def release_by_tag(self, token: str) -> dict[str, Any] | None:
        return self.get(self.prefix + "/releases/tags/" + self.plan.tag, auth=token,
                        absent_ok=True)

    def releases_page(self, token: str, page: int) -> list[Any]:
        path = "%s/releases?per_page=%d&page=%d" % (self.prefix, RELEASES_PER_PAGE, page)
        return self.get(path, auth=token, array=True, limit=MAX_LIST_BYTES)

    def release(self, token: str, release_id: int) -> dict[str, Any]:
        return self.get("%s/releases/%d" % (self.prefix, release_id), auth=token)

    def release_assets(self, token: str, release_id: int) -> list[Any]:
        path = "%s/releases/%d/assets?per_page=100&page=1" % (self.prefix, release_id)
        return self.get(path, auth=token, array=True, limit=MAX_LIST_BYTES)

    def latest(self, token: str) -> dict[str, Any] | None:
        return self.get(self.prefix + "/releases/latest", auth=token, absent_ok=True)

    # Release writes ------------------------------------------------------
    def create_draft(self, token: str, notes: str) -> dict[str, Any]:
        plan = self.plan
        return self._write_json("POST", self.prefix + "/releases", {
            "tag_name": plan.tag, "target_commitish": plan.target, "name": plan.title,
            "body": notes, "draft": True, "prerelease": False, "generate_release_notes": False,
        }, auth=token, expect=201)

    def bind_release(self, release_id: int) -> None:
        if self.bound_release_id is not None:
            raise Refusal("release_already_bound")
        self.bound_release_id = release_id

    def upload(self, token: str, spec: AssetSpec, data: bytes) -> dict[str, Any]:
        """POST the snapshot bytes to a route built here, never from upload_url."""
        rid = self.bound_release_id
        _need(rid is not None, "upload_release_unbound")
        _need(len(data) == spec.size and sha256_hex(data) == spec.sha256, "upload_bytes_changed")
        path = "%s/releases/%d/assets?name=%s" % (self.prefix, rid, quote(spec.name, safe=""))
        wall = min(900.0, 60.0 + spec.size / (256 * 1024))
        reply = self._exchange("POST", UPLOADS, path, auth=token, body=data,
                               content_type=spec.content_type, timeout=2 * API_TIMEOUT,
                               wall=wall)
        return self._decode(reply, method="POST", expect=201)

    def publish(self, token: str, release_id: int) -> dict[str, Any]:
        _need(release_id == self.bound_release_id, "publish_release_unbound")
        plan = self.plan
        return self._write_json("PATCH", "%s/releases/%d" % (self.prefix, release_id), {
            "tag_name": plan.tag, "target_commitish": plan.target, "draft": False,
            "prerelease": False, "make_latest": plan.make_latest,
        }, auth=token, expect=200)


# --------------------------------------------------------------------------
# Credentials: App key -> JWT -> one repository-scoped installation token.
# --------------------------------------------------------------------------

def check_private_key_file(env: Mapping[str, str]) -> str:
    """Metadata only, never the content: every condition the key read enforces.

    Set, in an owner-only directory, not a symlink, a regular single-link file
    owned by this user with no group or other bits, readable and small enough.
    """
    path = env.get(KEY_ENV)
    if not isinstance(path, str) or not path:
        raise Refusal("private_key_path_unset")
    check_directory(os.path.dirname(path), private=True, code="private_key_dir")
    if os.path.realpath(path) != path:
        raise Refusal("file_path_not_canonical")
    try:
        info = os.lstat(path)
    except OSError:
        raise Refusal("file_unreadable") from None
    if not stat.S_ISREG(info.st_mode):
        raise Refusal("special_file_refused")
    if info.st_uid != os.getuid() or info.st_mode & 0o077 or info.st_nlink != 1:
        raise Refusal("file_owner_mode_or_links_unsafe")
    if info.st_size > MAX_KEY_BYTES:
        raise Refusal("file_too_large")
    if not os.access(path, os.R_OK):  # lstat above: not a symlink
        raise Refusal("file_unreadable")
    return path


def check_tls_trust() -> None:
    """The trust store the transport will use must load now, before any marker."""
    try:
        tls_context()
    except (OSError, ValueError):  # ssl.SSLError is an OSError
        raise Refusal("tls_trust_store_unloadable") from None


def read_private_key(env: Mapping[str, str]) -> bytes:
    """Read the App key named by AGENTIC_GITHUB_APP_PRIVATE_KEY_FILE: owner-only, no links."""
    path = check_private_key_file(env)
    data = read_path(path, limit=MAX_KEY_BYTES, private=True)
    _need(data.startswith(b"-----BEGIN ") and b"PRIVATE KEY-----" in data, "private_key_not_pem")
    return data


def default_jwt_encoder(payload: Mapping[str, Any], key: bytes, algorithm: str) -> str | bytes:
    try:
        import jwt
    except ImportError:
        raise Refusal("pyjwt_missing") from None
    return jwt.encode(dict(payload), key, algorithm=algorithm)


def mint_app_jwt(app_id: int, key: bytes, encoder: Callable[..., Any], now: float) -> str:
    """The same claims as agentic_task.github_app: 60 s back-dated, under 10 minutes."""
    value = encoder({"iat": int(now) - JWT_SKEW, "exp": int(now) + JWT_LIFETIME,
                     "iss": str(app_id)}, key, "RS256")
    if isinstance(value, bytes):
        value = value.decode("ascii", "replace")
    _need(isinstance(value, str) and BEARER.fullmatch(value), "app_jwt_invalid")
    return value


def open_app_session(client: GitHubClient, plan: Plan, key_reader: Callable[..., bytes],
                     encoder: Callable[..., Any], clock: Callable[[], float],
                     env: Mapping[str, str]) -> str:
    key = key_reader(env)
    try:
        jwt = mint_app_jwt(plan.app_id, key, encoder, clock())
    finally:
        del key
    app = client.app(jwt)
    _need(_int_eq(app.get("id"), plan.app_id) and app.get("slug") == plan.app_slug,
          "app_identity_mismatch")
    installation = client.installation(jwt)
    account = installation.get("account")
    _need(_int_eq(installation.get("id"), plan.installation_id)
          and _int_eq(installation.get("app_id"), plan.app_id)
          and installation.get("app_slug") == plan.app_slug
          and isinstance(account, dict) and account.get("login") == plan.owner
          and installation.get("suspended_at") is None, "installation_identity_mismatch")
    return jwt


def token_from_envelope(envelope: Any) -> str | None:
    token = envelope.get("token") if isinstance(envelope, dict) else None
    return token if isinstance(token, str) and BEARER.fullmatch(token) else None


def validate_token_envelope(envelope: dict[str, Any], plan: Plan, now: float) -> tuple[str, str]:
    expires = envelope.get("expires_at")
    try:
        parsed = datetime.fromisoformat(expires.replace("Z", "+00:00"))
        lifetime = parsed.timestamp() - now if parsed.tzinfo is not None else -1.0
    except (AttributeError, TypeError, ValueError, OverflowError):
        raise Refusal("token_expiry_invalid") from None
    _need(TOKEN_MIN_LIFETIME <= lifetime <= TOKEN_MAX_LIFETIME, "token_expiry_invalid")
    _need(envelope.get("permissions") == TOKEN_PERMISSIONS, "token_permissions_mismatch")
    _need(envelope.get("repository_selection") in (None, "selected"), "token_repository_mismatch")
    repos = envelope.get("repositories")
    _need(isinstance(repos, list) and len(repos) == 1 and isinstance(repos[0], dict),
          "token_repository_mismatch")
    repo = repos[0]
    _need(_int_eq(repo.get("id"), plan.repository_id) and repo.get("full_name") == plan.full_name
          and _str(repo.get("node_id"), NODE), "token_repository_mismatch")
    return expires, repo["node_id"]


# --------------------------------------------------------------------------
# Readback checks shared by publication and reconciliation.
# --------------------------------------------------------------------------

def upload_template(plan: Plan, release_id: int) -> str:
    return "%s/repos/%s/releases/%d/assets{?name,label}" % (UPLOADS, plan.full_name, release_id)


def check_author(value: Any, plan: Plan, code: str) -> None:
    _need(isinstance(value, dict) and value.get("login") == plan.bot_login
          and _int_eq(value.get("id"), plan.bot_id) and value.get("type") == "Bot", code)


def check_release(release: Any, plan: Plan, notes: str, *, draft: bool,
                  release_id: int | None = None) -> int:
    """The exact (id, tag, source, title, body, state, author, upload route) tuple."""
    _need(isinstance(release, dict) and _pos_int(release.get("id")), "release_id_invalid")
    rid = release["id"]
    _need(release_id is None or rid == release_id, "release_id_mismatch")
    _need(release.get("tag_name") == plan.tag, "release_tag_mismatch")
    _need(release.get("target_commitish") == plan.target, "release_source_mismatch")
    _need(release.get("name") == plan.title and release.get("body") == notes,
          "release_text_mismatch")
    _need(release.get("draft") is draft and release.get("prerelease") is False,
          "release_state_mismatch")
    check_author(release.get("author"), plan, "release_author_mismatch")
    # Compared, never followed: uploads use the route the client builds.
    _need(release.get("upload_url") == upload_template(plan, rid), "upload_url_mismatch")
    _need(isinstance(release.get("assets"), list), "release_assets_invalid")
    if not draft:
        _need(release.get("html_url")
              == "https://github.com/%s/releases/tag/%s" % (plan.full_name, plan.tag)
              and isinstance(release.get("published_at"), str), "release_publication_invalid")
    return rid


def check_asset(item: Any, spec: AssetSpec | None, plan: Plan) -> dict[str, Any]:
    """Name, size, type, state and uploader; the digest only when GitHub reports one."""
    _need(isinstance(item, dict) and spec is not None, "asset_unexpected")
    _need(_pos_int(item.get("id")) and item.get("name") == spec.name
          and item.get("state") == "uploaded" and _int_eq(item.get("size"), spec.size)
          and item.get("content_type") == spec.content_type, "asset_mismatch", name=spec.name)
    check_author(item.get("uploader"), plan, "asset_uploader_mismatch")
    digest = item.get("digest")
    _need(digest is None or digest == "sha256:" + spec.sha256, "asset_digest_mismatch",
          name=spec.name)
    return {"id": item["id"], "server_digest": digest}


def check_inventory(items: Any, plan: Plan, confirmed: Mapping[str, Mapping[str, Any]]) -> None:
    """Exactly the planned assets, each with the ID its upload returned."""
    _need(isinstance(items, list) and len(items) == len(plan.assets), "asset_inventory_mismatch")
    expected = {spec.name: spec for spec in plan.assets}
    seen = set()
    for item in items:
        name = item.get("name") if isinstance(item, dict) else None
        _need(isinstance(name, str) and name not in seen, "asset_inventory_mismatch")
        seen.add(name)
        info = check_asset(item, expected.get(name), plan)
        _need(name in confirmed and info["id"] == confirmed[name]["id"],
              "asset_inventory_mismatch", name=name)
    _need(seen == set(expected), "asset_inventory_mismatch")


def check_tag_ref(ref: Any, plan: Plan) -> None:
    target = ref.get("object") if isinstance(ref, dict) else None
    _need(isinstance(target, dict) and ref.get("ref") == "refs/tags/" + plan.tag
          and target.get("type") == "commit" and target.get("sha") == plan.target,
          "tag_ref_mismatch")


def scan_releases(client: GitHubClient, token: str, plan: Plan) -> list[dict[str, Any]]:
    """Every release, drafts included, whose tag equals the plan's (case-folded)."""
    matches = []
    for page in range(1, MAX_RELEASE_PAGES + 1):
        items = client.releases_page(token, page)
        _need(len(items) <= RELEASES_PER_PAGE, "release_page_oversized")
        for item in items:
            _need(isinstance(item, dict) and _pos_int(item.get("id"))
                  and isinstance(item.get("tag_name"), str), "release_list_malformed")
            if item["tag_name"].casefold() == plan.tag.casefold():
                matches.append(item)
        if len(items) < RELEASES_PER_PAGE:
            return matches
    raise Refusal("release_inventory_unbounded")


def check_latest(client: GitHubClient, token: str, expected: tuple[int, str] | None) -> Any:
    latest = client.latest(token)
    if expected is None:
        _need(latest is None, "latest_release_mismatch")
        return None
    _need(latest is not None and _int_eq(latest.get("id"), expected[0])
          and latest.get("tag_name") == expected[1], "latest_release_mismatch")
    return expected[0]


# --------------------------------------------------------------------------
# Durable state: exclusive marker, fsynced append-only journal, receipts.
# --------------------------------------------------------------------------

def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        view = view[written:]


class Journal:
    """Append-only JSON lines; every record is fsynced before the caller proceeds."""

    def __init__(self, fd: int, fsync: Callable[[int], None], clock: Callable[[], float]) -> None:
        self.fd = fd
        self.fsync = fsync
        self.clock = clock
        self.seq = 0

    def append(self, event: str, phase: str, **details: Any) -> None:
        self.seq += 1
        record = {"seq": self.seq, "at": utc_iso(self.clock()), "event": event, "phase": phase,
                  **details}
        try:
            _write_all(self.fd, json.dumps(record, sort_keys=True).encode("utf-8") + b"\n")
            self.fsync(self.fd)
        except OSError:
            raise PersistenceFailure("journal_write_failed", phase=phase) from None


class StateDir:
    def __init__(self, path: str, *, fsync: Callable[[int], None],
                 clock: Callable[[], float]) -> None:
        self.path = path
        self.fsync = fsync
        self.clock = clock

    def _sync_dir(self) -> None:
        fd = os.open(self.path, os.O_RDONLY | O_CLOEXEC | os.O_DIRECTORY)
        try:
            self.fsync(fd)
        finally:
            os.close(fd)

    def _open_new(self, name: str, *, append: bool = False) -> int:
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | O_CLOEXEC
        return os.open(os.path.join(self.path, name), flags | (os.O_APPEND if append else 0),
                       0o600)

    def create(self, name: str, data: bytes) -> None:
        """Create one new file (never replace one), fsync it and the directory."""
        try:
            fd = self._open_new(name)
            try:
                _write_all(fd, data)
                self.fsync(fd)
            finally:
                os.close(fd)
            self._sync_dir()
        except OSError:
            raise PersistenceFailure("state_write_failed", name=name) from None

    def open_journal(self) -> Journal:
        try:
            fd = self._open_new(JOURNAL, append=True)
            self._sync_dir()
        except OSError:
            raise PersistenceFailure("state_write_failed", name=JOURNAL) from None
        return Journal(fd, self.fsync, self.clock)


# --------------------------------------------------------------------------
# Publication.
# --------------------------------------------------------------------------

class SignalGuard:
    """SIGINT, SIGTERM and SIGHUP handlers for exactly the duration of one run.

    While armed (the remote steps) the first signal raises ``Interrupted``;
    at most one is ever raised. Outside that window (state setup, the stop
    record, revocation, the receipt) a signal is only recorded, so it can
    never cut cleanup short. A signal recorded before arming interrupts at
    the moment of arming, before any secret read or request.
    """

    def __init__(self) -> None:
        self.received: list[str] = []
        self._armed = False
        self._fired = False
        self._previous: dict[int, Any] = {}

    def install(self) -> None:
        try:
            for name in INTERRUPT_SIGNALS:
                number = getattr(signal, name)
                self._previous[number] = signal.signal(number, self._handle)
        except (AttributeError, OSError, ValueError):  # e.g. not the main thread
            self.restore()
            raise Refusal("signal_handlers_unavailable") from None

    def restore(self) -> None:
        while self._previous:
            number, handler = self._previous.popitem()
            signal.signal(number, signal.SIG_DFL if handler is None else handler)

    def _handle(self, signum: int, _frame: Any) -> None:
        name = signal.Signals(signum).name
        self.received.append(name)
        if self._armed and not self._fired:
            self._armed, self._fired = False, True
            raise Interrupted(name)

    def arm(self) -> None:
        self._armed = True  # first, so a signal from here on raises itself
        if self.received and not self._fired:
            self._armed, self._fired = False, True
            raise Interrupted(self.received[0])

    def disarm(self) -> None:
        self._armed = False


class _Runner:
    def __init__(self, prepared: Prepared, client: GitHubClient, state: StateDir, *,
                 key_reader: Callable[..., bytes], jwt_encoder: Callable[..., Any],
                 clock: Callable[[], float], env: Mapping[str, str]) -> None:
        self.p, self.plan, self.client, self.state = prepared, prepared.plan, client, state
        self.key_reader, self.jwt_encoder = key_reader, jwt_encoder
        self.clock, self.env = clock, env
        self.signals = SignalGuard()

    def run(self) -> int:
        """The signal handlers exist for the run only; the previous ones return."""
        try:
            self.signals.install()
        except Refusal as exc:
            emit({"ready": False, "error": exc.code})
            return EXIT_REFUSED
        try:
            return self._run()
        finally:
            self.signals.restore()

    def _run(self) -> int:
        raise NotImplementedError


class Publication(_Runner):
    """One attempt. Every exit path revokes a held token and writes a receipt."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.journal: Journal | None = None
        self.phase = "start"
        self.inflight: str | None = None
        self.writes_started = False
        self.uncertain: list[str] = []  # sticky: entries are never removed
        self.error: dict[str, Any] | None = None
        self.token: str | None = None
        self.token_expires: str | None = None
        self.cleanup = "no_token_minted"
        self.release_id: int | None = None
        self.observed_release_id: int | None = None
        self.assets: dict[str, dict[str, Any]] = {}
        self.published = False
        self.verified = False
        self.facts: dict[str, Any] = {}

    def _run(self) -> int:
        p = self.p
        self.started_at = utc_iso(self.clock())
        marker = {"schema": RECEIPT_SCHEMA, "started_at": self.started_at,
                  "repository": self.plan.full_name, "repository_id": self.plan.repository_id,
                  "tag": self.plan.tag, "target_commitish": self.plan.target,
                  "plan_core_sha256": p.plan_core_sha256, "review_sha256": p.review_sha256,
                  "publisher_sha256": p.publisher_sha256}
        try:
            # The exclusive marker and journal exist before any secret is read.
            self.state.create(MARKER, canonical(marker) + b"\n")
            self.journal = self.state.open_journal()
            self.journal.append("started", "start", plan_core_sha256=p.plan_core_sha256)
        except PublishError as exc:
            emit({"ready": False, "error": exc.code, **exc.details})
            return EXIT_REFUSED
        stop: BaseException | None = None
        try:
            try:
                self.signals.arm()
                self._steps()
            finally:
                self.signals.disarm()
        except BaseException as exc:  # noqa: BLE001 - every stop must still clean up
            stop = exc
        # Signals are deferred from here, and each stage is contained: a stop
        # record cut short skips neither the revocation nor the receipt.
        if stop is not None:
            self._contain("stop_record", lambda: self._stopped(stop))
        self._promote_inflight()
        self._contain("revocation", self._revoke)
        return self._finish()

    def _contain(self, stage: str, step: Callable[[], None]) -> None:
        try:
            step()
        except BaseException as exc:  # noqa: BLE001 - recorded in the receipt
            self.facts.setdefault("cleanup_faults", []).append(
                {"stage": stage, "error": _stop_code(exc)})

    def _promote_inflight(self) -> bool:
        """A write sent but not durably confirmed is uncertain; idempotent."""
        if self.inflight is None or self.inflight in self.uncertain:
            return False
        self.uncertain.append(self.inflight)
        return True

    def _write(self, phase: str, call: Callable[[], Any],
               accept: Callable[[Any], dict[str, Any]]) -> dict[str, Any]:
        """Durable intent, exactly one attempt, then a validated, durable confirmation."""
        self.phase = phase
        self.journal.append("intent", phase)
        self.writes_started = True
        self.inflight = phase
        try:
            response = call()
        except Rejected:
            self.inflight = None  # a definitive 4xx: GitHub applied nothing
            raise
        details = accept(response)
        self.journal.append("confirmed", phase, **details)
        self.inflight = None
        return details

    def _check(self, phase: str, step: Callable[[], None]) -> None:
        self.phase = phase
        step()
        self.journal.append("verified", phase)

    def _steps(self) -> None:
        plan, client, notes = self.plan, self.client, self.p.notes
        self.phase = "credential"
        jwt = open_app_session(client, plan, self.key_reader, self.jwt_encoder, self.clock,
                               self.env)
        self._write("token", lambda: client.mint_token(jwt), self._accept_token)
        token = self.token

        def preconditions() -> None:
            repo = client.repository(token)
            _need(_int_eq(repo.get("id"), plan.repository_id)
                  and repo.get("full_name") == plan.full_name
                  and repo.get("node_id") == self.facts["repository_node_id"],
                  "repository_identity_mismatch")
            _need(client.commit(token).get("sha") == plan.target, "source_commit_mismatch")
            compare = client.compare(token)
            base = compare.get("merge_base_commit")
            _need(compare.get("status") in ("identical", "ahead")
                  and _int_eq(compare.get("behind_by"), 0)
                  and isinstance(base, dict) and base.get("sha") == plan.target,
                  "source_not_integrated")
            _need(client.tag_ref(token) is None, "tag_already_exists")
            _need(client.release_by_tag(token) is None, "release_already_exists")
            _need(not scan_releases(client, token, plan), "release_already_exists")
            check_latest(client, token, plan.latest_before)

        self._check("preconditions", preconditions)
        self._write("draft", lambda: client.create_draft(token, notes), self._accept_draft)
        rid = self.release_id

        def draft_readback() -> None:
            release = client.release(token, rid)
            check_release(release, plan, notes, draft=True, release_id=rid)
            _need(release["assets"] == [], "draft_not_empty")
            self.state.create("draft-readback.json", _evidence(release))

        self._check("draft_readback", draft_readback)
        for spec, data in self.p.assets:
            self._write("upload:" + spec.name,
                        lambda s=spec, d=data: client.upload(token, s, d),
                        lambda item, s=spec: self._accept_upload(item, s))

        def inventory() -> None:
            release = client.release(token, rid)
            check_release(release, plan, notes, draft=True, release_id=rid)
            check_inventory(release["assets"], plan, self.assets)
            check_inventory(client.release_assets(token, rid), plan, self.assets)

        def prepublish() -> None:
            # Immediately before the PATCH: the exact draft, no tag, no rival
            # release and the expected Latest.
            inventory()
            _need(client.tag_ref(token) is None, "tag_appeared_before_publication")
            rivals = scan_releases(client, token, plan)
            _need([(r["id"], r["tag_name"]) for r in rivals] == [(rid, plan.tag)],
                  "release_race_before_publication")
            check_latest(client, token, plan.latest_before)

        self._check("inventory", inventory)
        self._check("prepublish", prepublish)
        self._write("publish", lambda: client.publish(token, rid), self._accept_publish)

        def published_readback() -> None:
            release = client.release(token, rid)
            check_release(release, plan, notes, draft=False, release_id=rid)
            check_inventory(release["assets"], plan, self.assets)
            check_inventory(client.release_assets(token, rid), plan, self.assets)
            by_tag = client.release_by_tag(token)
            _need(by_tag is not None, "release_by_tag_missing")
            check_release(by_tag, plan, notes, draft=False, release_id=rid)
            check_tag_ref(client.tag_ref(token), plan)
            expected = (rid, plan.tag) if plan.make_latest == "true" else plan.latest_before
            self.facts["latest_after"] = check_latest(client, token, expected)
            self.facts["html_url"] = release["html_url"]
            self.facts["immutable"] = release.get("immutable")
            self.state.create("published-readback.json", _evidence(release))

        self._check("published_readback", published_readback)
        self.verified = True

    def _accept_token(self, envelope: Any) -> dict[str, Any]:
        token = token_from_envelope(envelope)
        _need(token is not None, "token_missing")
        self.token = token
        self.inflight = None  # holding the token proves issuance; cleanup revokes it
        expires, node_id = validate_token_envelope(envelope, self.plan, self.clock())
        self.token_expires = expires
        self.facts["repository_node_id"] = node_id
        return {"expires_at": expires}

    def _accept_draft(self, release: Any) -> dict[str, Any]:
        if isinstance(release, dict) and _pos_int(release.get("id")):
            self.observed_release_id = release["id"]
        rid = check_release(release, self.plan, self.p.notes, draft=True)
        _need(release["assets"] == [], "draft_not_empty")
        self.client.bind_release(rid)
        self.release_id = rid
        return {"release_id": rid}

    def _accept_upload(self, item: Any, spec: AssetSpec) -> dict[str, Any]:
        info = check_asset(item, spec, self.plan)
        self.assets[spec.name] = info
        return {"asset_id": info["id"], "server_digest": info["server_digest"]}

    def _accept_publish(self, release: Any) -> dict[str, Any]:
        check_release(release, self.plan, self.p.notes, draft=False, release_id=self.release_id)
        self.published = True
        return {"release_id": self.release_id}

    def _journal(self, event: str, phase: str, **details: Any) -> None:
        """Best-effort record after a stop; the receipt still carries the facts."""
        try:
            self.journal.append(event, phase, **details)
        except PersistenceFailure:
            self.facts["journal_incomplete"] = True

    def _stopped(self, exc: BaseException) -> None:
        code = _stop_code(exc)
        details = dict(exc.details) if isinstance(exc, PublishError) else {}
        if isinstance(exc, Interrupted):
            details["signal"] = exc.signal
        self.error = {"code": code, "phase": self.phase, **details}
        # A write still in flight (sent, but not yet validated and durably
        # confirmed) is uncertain whatever stopped it, including a failed
        # confirmation fsync. A failed intent record never reaches the write.
        if self._promote_inflight():
            self._journal("uncertain", self.inflight, code=code,
                          observed_release_id=self.observed_release_id)
        self._journal("stopped", self.phase, code=code)

    def _revoke(self) -> None:
        if self.token is None:
            if "token" in self.uncertain:
                self.cleanup = "token_issuance_uncertain_expiry_limited"
            return
        try:
            self.client.revoke(self.token)
            self.cleanup = "token_revoked"
        except BaseException as exc:  # noqa: BLE001 - recorded, never hidden
            self.cleanup = "revocation_failed"
            self.facts["revocation_error"] = (
                exc.code if isinstance(exc, PublishError) else type(exc).__name__)
        finally:
            self.token = None
        self._journal("cleanup", "cleanup", result=self.cleanup)

    def _outcome(self) -> str:
        if self.uncertain:
            return "uncertain"
        if self.verified:
            return ("published_verified" if self.cleanup == "token_revoked"
                    else "published_cleanup_uncertain")
        return "published_unverified" if self.published else "stopped"

    def _finish(self) -> int:
        plan, p = self.plan, self.p
        if self.signals.received:
            self.facts["signals"] = list(self.signals.received)
        receipt = {
            "schema": RECEIPT_SCHEMA, "route": ROUTE, "repository": plan.full_name,
            "repository_id": plan.repository_id, "tag": plan.tag,
            "target_commitish": plan.target, "make_latest": plan.make_latest,
            "plan_core_sha256": p.plan_core_sha256, "review_sha256": p.review_sha256,
            "publisher_sha256": p.publisher_sha256, "started_at": self.started_at,
            "finished_at": utc_iso(self.clock()), "outcome": self._outcome(),
            "stopped_phase": None if self.verified else self.phase, "error": self.error,
            "uncertain_phases": list(self.uncertain),
            "effects": {"release_id": self.release_id,
                        "observed_release_id": self.observed_release_id,
                        "assets": self.assets, "published": self.published},
            "facts": {k: v for k, v in self.facts.items() if k != "repository_node_id"},
            "cleanup": {"token": self.cleanup, "expires_at": self.token_expires},
            "independent_download_verification": "required_before_task_completion",
        }
        try:
            self.state.create(RECEIPT, _evidence(receipt))
            persisted = True
        except BaseException:  # noqa: BLE001 - an unpersisted receipt is reported
            persisted = False
            if self.writes_started:
                # Failed post-effect receipt persistence is never success.
                self.uncertain.append("receipt_persistence")
                receipt["uncertain_phases"] = list(self.uncertain)
                receipt["outcome"] = "uncertain"
        emit({**receipt, "receipt_persisted": persisted})
        if receipt["outcome"] == "published_verified":
            return EXIT_OK
        if receipt["outcome"] == "uncertain":
            return EXIT_UNCERTAIN
        if receipt["outcome"] == "published_unverified":
            return EXIT_PUBLISHED_UNVERIFIED
        if self.cleanup == "revocation_failed":
            return EXIT_CLEANUP
        return EXIT_STOPPED


# --------------------------------------------------------------------------
# Reconciliation: GitHub reads plus its own token; never repairs or deletes
# a release, asset or tag.
# --------------------------------------------------------------------------

def read_journal(state_dir: str) -> dict[str, Any]:
    """Summarise the journal; a torn final line (crash mid-append) is reported."""
    try:
        data = read_path(os.path.join(state_dir, JOURNAL), limit=MAX_JOURNAL_BYTES, private=True)
    except Refusal as exc:
        return {"readable": False, "error": exc.code}
    lines = data.split(b"\n")
    events, torn = [], False
    for index, line in enumerate(lines):
        if not line:
            continue
        try:
            record = strict_json(line)
        except (ValueError, RecursionError):
            if index == len(lines) - 1:
                torn = True
                continue
            return {"readable": False, "error": "journal_corrupt"}
        if isinstance(record, dict):
            events.append(record)
    confirmed = [e for e in events if e.get("event") == "confirmed"]
    release_ids = [e.get("release_id") for e in confirmed if e.get("phase") == "draft"]
    return {
        "readable": True, "torn_final_record": torn, "events": len(events),
        "last": {k: events[-1].get(k) for k in ("event", "phase")} if events else None,
        "release_id": release_ids[0] if release_ids else None,
        "confirmed_phases": [e.get("phase") for e in confirmed],
        "uncertain_phases": [e.get("phase") for e in events if e.get("event") == "uncertain"],
    }


def classify(plan: Plan, notes: str, journal: Mapping[str, Any],
             observed: Mapping[str, Any]) -> tuple[str, dict[str, Any]]:
    """Name the remote state exactly; anything unexplained is "ambiguous"."""
    matches, ref = observed["matches"], observed["tag_ref"]
    ref_object = ref.get("object") if isinstance(ref, dict) else None
    facts: dict[str, Any] = {
        "release_ids": [m["id"] for m in matches],
        "tag_ref_sha": ref_object.get("sha") if isinstance(ref_object, dict) else None,
        "latest_id": observed["latest_id"], "by_tag_id": observed["by_tag_id"]}
    if not matches:
        return ("no_release" if ref is None else "tag_without_release"), facts
    if len(matches) > 1:
        return "ambiguous_multiple_releases", facts
    release, listed, rid = observed["release"], observed["assets"], matches[0]["id"]
    issues, present, extra, mismatched = [], [], [], []
    draft = release.get("draft") if isinstance(release, dict) else None
    try:
        check_release(release, plan, notes, draft=draft is not False, release_id=rid)
    except Refusal as exc:
        issues.append(exc.code)
    expected = {spec.name: spec for spec in plan.assets}
    for item in listed if isinstance(listed, list) else []:
        name = item.get("name") if isinstance(item, dict) else None
        if name not in expected:
            extra.append(str(name)[:128])
            continue
        try:
            check_asset(item, expected[name], plan)
            present.append(name)
        except Refusal:
            mismatched.append(name)
    if not isinstance(listed, list) or len(present) != len(set(present)):
        issues.append("asset_inventory_malformed")
    if journal.get("release_id") not in (None, rid):
        issues.append("journal_release_id_mismatch")
    missing = sorted(set(expected) - set(present) - set(mismatched))
    facts.update(draft=draft, present=sorted(set(present)), missing=missing, extra=extra,
                 mismatched=mismatched, issues=issues)
    if issues or extra or mismatched:
        return "ambiguous", facts
    if draft is True:
        return ("draft_partial" if missing else "draft_complete"), facts
    expected_latest = rid if plan.make_latest == "true" else (plan.latest_before or (None,))[0]
    latest_ok = expected_latest is not None and observed["latest_id"] == expected_latest
    try:
        check_tag_ref(ref, plan)
        tag_ok = True
    except Refusal:
        tag_ok = False
    complete = not missing and tag_ok and latest_ok and observed["by_tag_id"] == rid
    return ("published_complete" if complete else "published_incomplete"), facts


class Reconciliation(_Runner):
    """No release, asset or tag writes: the client refuses every write but its
    own token mint and revocation. The only local write is one report."""

    def _run(self) -> int:
        plan, client = self.plan, self.client
        report: dict[str, Any] = {
            "schema": RECONCILE_SCHEMA, "at": utc_iso(self.clock()), "repository": plan.full_name,
            "tag": plan.tag, "plan_core_sha256": self.p.plan_core_sha256,
            "journal": read_journal(plan.state_dir), "state": "unreadable", "error": None,
            "action": "none taken; any repair or deletion is a release-authority decision"}
        token, cleanup = None, "no_token_minted"
        try:
            try:
                self.signals.arm()
                jwt = open_app_session(client, plan, self.key_reader, self.jwt_encoder,
                                       self.clock, self.env)
                try:
                    envelope = client.mint_token(jwt)
                    token = token_from_envelope(envelope)
                except (Uncertain, KeyboardInterrupt):
                    if token is None:
                        cleanup = "token_issuance_uncertain_expiry_limited"
                    raise
                _need(token is not None, "token_missing")
                validate_token_envelope(envelope, plan, self.clock())
                matches = scan_releases(client, token, plan)
                observed: dict[str, Any] = {"matches": matches,
                                            "tag_ref": client.tag_ref(token),
                                            "release": None, "assets": None}
                if len(matches) == 1:
                    observed["release"] = client.release(token, matches[0]["id"])
                    observed["assets"] = client.release_assets(token, matches[0]["id"])
                by_tag = client.release_by_tag(token)
                latest = client.latest(token)
                observed["by_tag_id"] = by_tag.get("id") if by_tag else None
                observed["latest_id"] = latest.get("id") if latest else None
                report["state"], report["facts"] = classify(plan, self.p.notes,
                                                            report["journal"], observed)
            finally:
                self.signals.disarm()
        except BaseException as exc:  # noqa: BLE001 - reported, then cleaned up
            report["error"] = _stop_code(exc)
        if token is not None:
            try:
                client.revoke(token)
                cleanup = "token_revoked"
            except BaseException:  # noqa: BLE001 - recorded in the report
                cleanup = "revocation_failed"
        report["cleanup"] = cleanup
        if self.signals.received:
            report["signals"] = list(self.signals.received)
        persisted = False
        for index in range(1, 1000):
            name = "reconcile-%03d.json" % index
            if os.path.lexists(os.path.join(plan.state_dir, name)):
                continue
            try:
                self.state.create(name, _evidence(report))
                persisted = True
            except BaseException:  # noqa: BLE001 - reported as not persisted
                pass
            break
        emit({**report, "report_persisted": persisted})
        if report["state"] == "published_complete" and cleanup == "token_revoked" and persisted:
            return EXIT_OK
        if report["state"] in ("unreadable", "ambiguous", "ambiguous_multiple_releases"):
            return EXIT_UNCERTAIN
        return EXIT_STOPPED


# --------------------------------------------------------------------------
# Plan helper and command line.
# --------------------------------------------------------------------------

def write_plan(template_path: str, out_path: str, script_path: str) -> int:
    """Fill sizes, hashes and the publisher binding; nothing is hand-copied."""
    raw = _load_json(read_path(template_path, limit=MAX_PLAN_BYTES), "template_not_json")
    _need(isinstance(raw, dict) and not {"publisher", "review"} & set(raw), "template_invalid")
    plan = json.loads(json.dumps(raw))
    try:
        bundle = plan["bundle_dir"]
        check_directory(bundle, private=False, code="bundle_dir")

        def digest(relative: str) -> tuple[int, str]:
            fd = open_beneath(bundle, relative)
            try:
                data = read_fd(fd, limit=MAX_ASSET_BYTES)
            finally:
                os.close(fd)
            return len(data), sha256_hex(data)

        notes = plan["release"]["notes"]
        _need(set(notes) == {"path"}, "template_invalid")
        notes["sha256"] = digest(notes["path"])[1]
        for asset in plan["assets"]:
            _need(set(asset) == {"name", "path", "content_type"}, "template_invalid")
            asset["size"], asset["sha256"] = digest(asset["path"])
    except (KeyError, TypeError, AttributeError):
        raise Refusal("template_invalid") from None
    plan["publisher"] = {"sha256": sha256_hex(read_path(script_path, limit=MAX_SCRIPT_BYTES)),
                         "runtime": current_runtime()}
    parse_plan(plan)
    parent = os.path.dirname(out_path)
    _need(os.path.realpath(parent) == parent, "out_path_not_canonical")
    try:
        fd = os.open(out_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | O_CLOEXEC,
                     0o644)
        try:
            _write_all(fd, _evidence(plan))
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        raise Refusal("plan_write_failed") from None
    emit({"plan": out_path, "plan_core_sha256": plan_core_sha256(plan),
          "publisher_sha256": plan["publisher"]["sha256"],
          "next": "obtain a review binding both digests, then add plan.review {path, sha256}"})
    return EXIT_OK


MODES = ("--preflight", "--publish", "--reconcile", "--write-plan")
VALUED = ("--plan", "--template", "--out")


def parse_args(argv: list[str]) -> tuple[str, dict[str, str]]:
    """Exact grammar: one mode, each option once, no abbreviations or '=' forms."""
    mode, options, index = None, {}, 0
    while index < len(argv):
        token = argv[index]
        if token in MODES:
            if mode is not None:
                raise Refusal("usage_multiple_modes")
            mode = token
            index += 1
        elif token in VALUED:
            if token in options:
                raise Refusal("usage_duplicate_option")
            if index + 1 >= len(argv) or not argv[index + 1] or argv[index + 1].startswith("-"):
                raise Refusal("usage_missing_value")
            options[token] = os.path.abspath(argv[index + 1])
            index += 2
        else:
            raise Refusal("usage_unknown_argument")
    required = {"--template", "--out"} if mode == "--write-plan" else {"--plan"}
    if mode is None or set(options) != required:
        raise Refusal("usage_invalid")
    return mode, options


def check_startup(flags: Any) -> None:
    # Validation never relies on assert, but -O still signals an unreviewed
    # interpreter configuration; -I keeps PYTHON* variables and user site out.
    if flags.optimize:
        raise Refusal("optimized_startup_refused")
    if not flags.isolated:
        raise Refusal("isolated_startup_required")
    if not flags.dont_write_bytecode:
        raise Refusal("bytecode_writes_must_be_disabled")


def main(argv: list[str] | None = None, *, transport: Transport | None = None,
         key_reader: Callable[..., bytes] | None = None,
         jwt_encoder: Callable[..., Any] | None = None, clock: Callable[[], float] = time.time,
         env: Mapping[str, str] | None = None, flags: Any = None,
         fsync: Callable[[int], None] | None = None,
         key_check: Callable[[Mapping[str, str]], Any] | None = None,
         tls_check: Callable[[], Any] | None = None) -> int:
    script_path = os.path.abspath(__file__)
    env = os.environ if env is None else env
    try:
        check_startup(sys.flags if flags is None else flags)
        mode, options = parse_args(list(sys.argv[1:] if argv is None else argv))
        if mode == "--write-plan":
            return write_plan(options["--template"], options["--out"], script_path)
        prepared = prepare(options["--plan"], mode=mode.removeprefix("--"),
                           script_path=script_path)
        if mode == "--publish":
            # After the start marker any local failure spends the reviewed
            # plan, so what can be checked without the secret is checked now.
            (key_check or check_private_key_file)(env)
            (tls_check or check_tls_trust)()
    except PublishError as exc:
        emit({"ready": False, "error": exc.code, **exc.details})
        return EXIT_REFUSED
    plan = prepared.plan
    if mode == "--preflight":
        emit({"ready": True, "repository": plan.full_name, "tag": plan.tag,
              "target_commitish": plan.target, "make_latest": plan.make_latest,
              "latest_before": plan.latest_before, "plan_core_sha256": prepared.plan_core_sha256,
              "review_sha256": prepared.review_sha256,
              "publisher_sha256": prepared.publisher_sha256, "notes_sha256": plan.notes_sha256,
              "assets": [{"name": s.name, "size": s.size, "sha256": s.sha256,
                          "content_type": s.content_type} for s, _ in prepared.assets]})
        return EXIT_OK
    client = GitHubClient(plan, transport or UrllibTransport(), readonly=mode == "--reconcile")
    state = StateDir(plan.state_dir, fsync=fsync or os.fsync, clock=clock)
    runner = Publication if mode == "--publish" else Reconciliation
    return runner(prepared, client, state, key_reader=key_reader or read_private_key,
                  jwt_encoder=jwt_encoder or default_jwt_encoder, clock=clock,
                  env=env).run()


if __name__ == "__main__":
    raise SystemExit(main())
