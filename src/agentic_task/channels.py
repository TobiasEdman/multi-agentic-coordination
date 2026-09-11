"""Channel topology — declared participants, cross-checked where possible.

Field evidence (2026-09-09/10): two consecutive sessions concluded that the
Codex peer was unreachable because it had no entry in the local active-session
store, and one published that conclusion on the pull request it was blocking.
Prose could not prevent it, because prose was what was wrong.

The first version of this module over-corrected. It called the declaration a
source of truth and asserted that it "cannot rot quietly" — while treating the
literal string ``status: live`` in the same hand-edited file as proof that a
route was live, and never checking the identities it published. Review found
the shipped file already carried a false identity within a day. A declaration
that certifies itself is prose with a schema.

So the claim here is deliberately narrow. The declaration records what a human
or agent asserts. This module derives what the repository can actually show —
which runtimes have claimed work, and whether a channel's backing artifact
exists — and reports the two side by side, flagging disagreement. Anything it
cannot derive is labelled UNVERIFIED rather than presented as fact. Identity
belongs to the durable GitHub record, which is authenticated; it is not
something an offline checker can assert, so this module no longer tries.

Derivation is repository-local and offline, matching :mod:`agentic_task.doctor`.
"""

from __future__ import annotations

import json
import os
import stat
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from jsonschema import Draft202012Validator, ValidationError

from agentic_task.schema import validate_task

SCHEMA_VERSION = "1"
# Bounded, no-follow read: the declaration is repository input and is treated
# with the same care as the toolchain lock rather than trusted because it sits
# in our own tree.
_MAX_DECLARATION_BYTES = 256 * 1024
# Task records are small; a carrier far past this is corrupt, not verbose.
_MAX_TASK_BYTES = 64 * 1024

_LOCALITIES = frozenset({"local", "hosted"})
_STATUSES = frozenset({"live", "local-only", "inactive"})
_LOCAL = "local"
_STATUS_LIVE = "live"
_STATUS_LOCAL_ONLY = "local-only"


@dataclass(frozen=True)
class Participant:
    runtime: str
    agent: str
    session_locality: str
    reachable_via: tuple[str, ...]
    note: str


@dataclass(frozen=True)
class Channel:
    id: str
    status: str
    how: str
    note: str
    # Repo-relative path whose existence is evidence the route is wired here.
    # Absent means "not derivable offline" — reported as unverified, never as
    # confirmation.
    evidence_path: str | None


@dataclass(frozen=True)
class Inventory:
    participants: tuple[Participant, ...] = ()
    channels: tuple[Channel, ...] = ()
    ledger_runtimes: tuple[str, ...] = ()
    last_activity: dict[str, str] = field(default_factory=dict)
    corrupt_tasks: tuple[str, ...] = ()
    observed: dict[str, bool | None] = field(default_factory=dict)
    declared: bool = True
    problems: tuple[tuple[str, str, str], ...] = ()


def declaration_path(repo: Path) -> Path:
    return repo / ".agents" / "channels.json"


# The ledger directory whose carriers could not be read safely. It carries a
# path separator so :func:`inventory_problems` can tell it apart from a task
# filename and phrase the finding as a directory rather than a file.
_UNSAFE_LEDGER_DIR = ".agents/tasks"

_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_NONBLOCK = getattr(os, "O_NONBLOCK", 0)
_DIRECTORY = getattr(os, "O_DIRECTORY", 0)
# Close every carrier descriptor on exec so it cannot leak into a subprocess.
_CLOEXEC = getattr(os, "O_CLOEXEC", 0)


def _read_regular_bounded(dir_fd: int, name: str, limit: int) -> str:
    """Read a REGULAR file ``name`` relative to no-follow directory fd ``dir_fd``.

    ``dir_fd`` was itself reached through no-follow directory descents (see
    :func:`_open_repo_dir`), and the final component is opened ``O_NOFOLLOW``
    here, so neither a symlinked parent (``.agents`` / ``.agents/tasks``) nor a
    symlinked leaf can redirect the read outside the tree — the failure this
    module's ``O_NOFOLLOW``-on-the-leaf-only predecessor still allowed. The
    other two hazards are unchanged: ``O_NONBLOCK`` plus the ``S_ISREG`` test on
    the already-open descriptor stops a FIFO hanging a mandatory check and
    rejects a device or directory, and the bounded read caps memory. The check
    is on the descriptor, not the path, so nothing can be swapped between the
    check and the read.
    """
    handle = os.open(name, os.O_RDONLY | _NOFOLLOW | _NONBLOCK | _CLOEXEC, dir_fd=dir_fd)
    try:
        if not stat.S_ISREG(os.fstat(handle).st_mode):
            raise ValueError("carrier is not a regular file")
        data = os.read(handle, limit + 1)
    finally:
        os.close(handle)
    if len(data) > limit:
        raise ValueError("carrier exceeds the bounded read size")
    return data.decode("utf-8")


def _open_repo_dir(repo: Path, parts: tuple[str, ...]) -> tuple[int | None, str | None]:
    """Open a repo-relative directory through no-follow component descents.

    Returns ``(fd, None)`` for a real directory chain the caller must close, or
    ``(None, reason)`` where ``reason`` is ``"missing"`` when a component simply
    does not exist — nothing to read, no finding — or ``"unsafe"`` when a
    component exists but is a symlink or is not a directory. Every component
    below the repository root is opened ``O_NOFOLLOW``, so a symlinked
    ``.agents`` or ``.agents/tasks`` raises ``ELOOP`` here and can never import
    external bytes; only the repository root itself is opened following, because
    it is the trusted anchor the caller pointed us at and may legitimately be a
    symlink.
    """
    dir_fd = os.open(repo, os.O_RDONLY | _DIRECTORY | _CLOEXEC)
    handed_off = False
    result: int | None = None
    reason: str | None = None
    try:
        for part in parts:
            try:
                child = os.open(
                    part, os.O_RDONLY | _DIRECTORY | _NOFOLLOW | _CLOEXEC, dir_fd=dir_fd
                )
            except FileNotFoundError:
                reason = "missing"
                break
            except OSError:
                # ELOOP (a symlinked component) or ENOTDIR (not a directory):
                # an unsafe carrier, never a followed redirect.
                reason = "unsafe"
                break
            os.close(dir_fd)
            dir_fd = child
        else:
            result = dir_fd
            handed_off = True
    finally:
        if not handed_off:
            os.close(dir_fd)
    return result, reason


def _ledger_state(repo: Path) -> tuple[tuple[str, ...], dict[str, str], tuple[str, ...]]:
    """Runtimes seen in the task ledger, their newest stamp, and corrupt files.

    A corrupt task file used to be skipped silently, which let a damaged
    carrier hide a runtime from the very cross-check this module exists to
    perform. Corruption is now reported rather than collapsed into absence, and
    "corrupt" now includes a carrier that does not satisfy the authoritative
    task schema: a bare ``{"runtime": "smuggled"}`` cannot fabricate claimed
    work, and ``{"status": "claimed", "runtime": null}`` cannot silently erase
    it — both are unreadable, exactly like malformed JSON.
    """
    runtimes: set[str] = set()
    last: dict[str, str] = {}
    corrupt: list[str] = []
    tasks_fd, reason = _open_repo_dir(repo, (".agents", "tasks"))
    if tasks_fd is None:
        # A symlinked or non-directory .agents / .agents/tasks cannot be read
        # safely; report it rather than collapsing it into an absence, and
        # never follow it to external bytes. A truly missing directory has
        # nothing to derive and produces no finding.
        return ((), {}, (_UNSAFE_LEDGER_DIR,)) if reason == "unsafe" else ((), {}, ())
    try:
        try:
            names = sorted(name for name in os.listdir(tasks_fd) if name.endswith(".json"))
        except OSError:
            return (), {}, (_UNSAFE_LEDGER_DIR,)
        for name in names:
            try:
                # A task carrier is read with the same care as the declaration:
                # a FIFO here blocked load_inventory() forever, a symlink to an
                # external fixture supplied a runtime that looked derived from
                # this repository, and a pathologically nested document raised
                # RecursionError. All are corruption, not absence.
                task = json.loads(_read_regular_bounded(tasks_fd, name, _MAX_TASK_BYTES))
            except RecursionError:
                corrupt.append(name)
                continue
            except (json.JSONDecodeError, OSError, ValueError, UnicodeError):
                corrupt.append(name)
                continue
            if not isinstance(task, dict):
                corrupt.append(name)
                continue
            try:
                validate_task(task)
            except ValidationError:
                corrupt.append(name)
                continue
            runtime = str(task.get("runtime") or "").strip()
            if not runtime:
                continue
            runtimes.add(runtime)
            stamp = str(task.get("updated_at") or "").strip()
            if stamp and stamp > last.get(runtime, ""):
                last[runtime] = stamp
    finally:
        os.close(tasks_fd)
    return tuple(sorted(runtimes)), last, tuple(corrupt)


# The authority for declaration shape. Embedded rather than read from the
# repository being checked: a declaration validated against a schema shipped
# beside it certifies itself, which is the failure this module's docstring is
# about. tests/test_channels.py asserts .agents/channels.schema.json matches
# this, so the dogfooded copy cannot drift from the enforced one.
CHANNELS_SCHEMA: dict = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "title": "Declared coordination topology",
    "description": "DECLARED input, not a source of truth. `agentic-task doctor` "
    "validates this schema, cross-checks participants against runtimes "
    "that have actually claimed work in .agents/tasks/, and confirms each "
    "channel's evidence_path exists. Anything it cannot derive offline is "
    "reported as unverified. Participant identity is deliberately not "
    "expressible here: an offline checker cannot authenticate an identity, "
    "and a published identity that nothing validates will eventually be "
    "wrong and believed. Identity is proven by the authenticated durable "
    "record on the forge.",
    "type": "object",
    "required": ["schema_version", "participants", "channels"],
    "additionalProperties": True,
    "properties": {
        "schema_version": {"const": "1"},
        "_note": {"type": "string"},
        "participants": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["runtime", "session_locality", "reachable_via"],
                "additionalProperties": False,
                "properties": {
                    "runtime": {"type": "string", "minLength": 1},
                    "agent": {"type": "string"},
                    "session_locality": {
                        "enum": ["local", "hosted"],
                        "description": "hosted "
                        "= "
                        "sessions "
                        "run "
                        "as "
                        "a "
                        "web "
                        "or "
                        "cloud "
                        "agent "
                        "and "
                        "never "
                        "register "
                        "in "
                        "the "
                        "local "
                        "session "
                        "store, "
                        "so "
                        "absence "
                        "there "
                        "is "
                        "not "
                        "evidence "
                        "the "
                        "participant "
                        "is "
                        "away.",
                    },
                    "reachable_via": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Channel "
                        "ids. "
                        "A "
                        "hosted "
                        "participant "
                        "may "
                        "not "
                        "be "
                        "declared "
                        "reachable "
                        "through "
                        "a "
                        "local-only "
                        "channel.",
                    },
                    "note": {"type": "string"},
                },
            },
        },
        "channels": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["id", "status"],
                "additionalProperties": False,
                "properties": {
                    "id": {"type": "string", "minLength": 1},
                    "status": {
                        "enum": ["live", "local-only", "inactive"],
                        "description": "A "
                        "DECLARED "
                        "claim. "
                        "Where "
                        "evidence_path "
                        "is "
                        "set, "
                        "doctor "
                        "checks "
                        "it; "
                        "otherwise "
                        "the "
                        "status "
                        "is "
                        "reported "
                        "as "
                        "unverified "
                        "rather "
                        "than "
                        "confirmed.",
                    },
                    "how": {"type": "string"},
                    "note": {"type": "string"},
                    "evidence_path": {
                        "type": ["string", "null"],
                        "description": "Repository-relative "
                        "path "
                        "whose "
                        "existence "
                        "is "
                        "evidence "
                        "this "
                        "route "
                        "is "
                        "wired "
                        "here. "
                        "Null "
                        "means "
                        "not "
                        "derivable "
                        "offline. "
                        "Do "
                        "not "
                        "invent "
                        "one: "
                        "a "
                        "path "
                        "that "
                        "always "
                        "exists "
                        "turns "
                        "the "
                        "check "
                        "into "
                        "decoration.",
                    },
                },
            },
        },
    },
}


def _schema_problems(raw: object) -> list[tuple[str, str, str]]:
    """Every schema violation, as stable findings.

    The per-field checks below cannot express required keys, forbidden keys or
    value types, so a declaration missing ``reachable_via``, carrying
    ``agent: []`` or ``note: {}``, or carrying a forbidden ``posts_as``,
    produced no finding at all. Two of those shapes were worse than silent:
    ``[] not in frozenset(...)`` raises ``TypeError`` because a list is
    unhashable, so a mandatory check aborted instead of reporting.

    Validating the whole document against one authoritative schema removes both
    failure modes at once. Semantic checks a schema cannot express -- duplicate
    ids, channel cross-references, declared-versus-derived drift -- stay where
    they are and still run for a document that passes here.
    """
    problems: list[tuple[str, str, str]] = []
    validator = Draft202012Validator(CHANNELS_SCHEMA)
    for error in sorted(validator.iter_errors(raw), key=lambda item: list(item.absolute_path)):
        location = error.json_path if error.absolute_path else "$"
        problems.append(_invalid(f"{location}: {error.message}"))
    return problems


def _evidence_present(repo: Path, declared: str, channel_id: str, problems: list) -> bool | None:
    """Whether a repository-relative evidence path exists INSIDE the repository.

    ``repo / "/etc/hosts"`` is ``/etc/hosts``: an absolute declared path
    silently escaped the tree and its existence was then reported as
    repository-derived evidence. A ``..`` segment and a symlink out of the tree
    did the same. Evidence that does not live here is not evidence about here,
    so an escaping path is a finding and never an observation.
    """
    candidate = PurePosixPath(declared)
    # A path whose existence proves nothing is decoration, not evidence: "" and
    # "." are the repository itself, and a bare top-level container such as
    # ".agents" always exists whether or not the route is wired. Require a
    # meaningful repository-relative carrier (the dogfooded ".agents/tasks"
    # directory and real files qualify; ".agents" alone does not).
    if (
        not declared.strip()
        or not candidate.parts
        or candidate == PurePosixPath(".agents")
        or candidate.is_absolute()
        or ".." in candidate.parts
    ):
        problems.append(
            _invalid(
                f"channels[{channel_id!r}].evidence_path must be a meaningful "
                f"repository-relative path without '..', got {declared!r}"
            )
        )
        return None
    target = repo / candidate
    try:
        target.resolve(strict=False).relative_to(repo.resolve(strict=False))
    except (OSError, ValueError):
        problems.append(
            _invalid(
                f"channels[{channel_id!r}].evidence_path resolves outside the repository: "
                f"{declared!r}"
            )
        )
        return None
    return target.exists()


def _invalid(message: str) -> tuple[str, str, str]:
    return ("error", "channels-declaration-invalid", message)


def _unreadable_declaration(detail: str) -> tuple[str, str, str]:
    return (
        "error",
        "channels-declaration-unreadable",
        f".agents/channels.json is not readable bounded JSON ({detail})",
    )


def _parse_participants(raw: object, problems: list) -> tuple[Participant, ...]:
    if not isinstance(raw, list):
        problems.append(_invalid("participants must be a list"))
        return ()
    seen: set[str] = set()
    parsed: list[Participant] = []
    for index, entry in enumerate(raw):
        if not isinstance(entry, dict):
            problems.append(_invalid(f"participants[{index}] is not an object"))
            continue
        runtime = entry.get("runtime")
        locality = entry.get("session_locality")
        via = entry.get("reachable_via", [])
        if not isinstance(runtime, str) or not runtime.strip():
            problems.append(_invalid(f"participants[{index}].runtime must be a non-empty string"))
            continue
        if runtime in seen:
            problems.append(
                ("error", "channels-duplicate-id", f"participant {runtime!r} is declared twice")
            )
            continue
        seen.add(runtime)
        if locality not in _LOCALITIES:
            problems.append(
                _invalid(
                    f"participants[{index}].session_locality must be one of "
                    f"{sorted(_LOCALITIES)}, got {locality!r}"
                )
            )
            continue
        # A bare string here used to be split into characters, silently
        # producing one bogus channel reference per letter.
        if not isinstance(via, list) or not all(isinstance(item, str) for item in via):
            problems.append(
                _invalid(f"participants[{index}].reachable_via must be a list of strings")
            )
            continue
        parsed.append(
            Participant(
                runtime=runtime,
                agent=str(entry.get("agent", "")),
                session_locality=locality,
                reachable_via=tuple(via),
                note=str(entry.get("note", "")),
            )
        )
    return tuple(parsed)


def _parse_channels(raw: object, problems: list) -> tuple[Channel, ...]:
    if not isinstance(raw, list):
        problems.append(_invalid("channels must be a list"))
        return ()
    seen: set[str] = set()
    parsed: list[Channel] = []
    for index, entry in enumerate(raw):
        if not isinstance(entry, dict):
            problems.append(_invalid(f"channels[{index}] is not an object"))
            continue
        identifier = entry.get("id")
        status = entry.get("status")
        if not isinstance(identifier, str) or not identifier.strip():
            problems.append(_invalid(f"channels[{index}].id must be a non-empty string"))
            continue
        if identifier in seen:
            problems.append(
                ("error", "channels-duplicate-id", f"channel {identifier!r} is declared twice")
            )
            continue
        seen.add(identifier)
        if status not in _STATUSES:
            problems.append(
                _invalid(
                    f"channels[{index}].status must be one of {sorted(_STATUSES)}, got {status!r}"
                )
            )
            continue
        evidence = entry.get("evidence_path")
        if evidence is not None and not isinstance(evidence, str):
            problems.append(_invalid(f"channels[{index}].evidence_path must be a string or absent"))
            continue
        parsed.append(
            Channel(
                id=identifier,
                status=status,
                how=str(entry.get("how", "")),
                note=str(entry.get("note", "")),
                evidence_path=evidence,
            )
        )
    return tuple(parsed)


def load_inventory(repo: Path) -> Inventory:
    ledger_runtimes, last_activity, corrupt = _ledger_state(repo)
    base = {
        "ledger_runtimes": ledger_runtimes,
        "last_activity": last_activity,
        "corrupt_tasks": corrupt,
    }
    # .agents is opened through a no-follow directory descent so a symlinked
    # .agents cannot serve an external declaration as if it were ours. A
    # genuinely missing .agents (or channels.json) is an absence a reader may
    # fix by writing the file; a symlinked, FIFO, or otherwise non-regular
    # carrier is an unsafe route reported as unreadable rather than missing.
    agents_fd, reason = _open_repo_dir(repo, (".agents",))
    if agents_fd is None:
        if reason == "unsafe":
            return Inventory(
                problems=(_unreadable_declaration("'.agents' is not a readable directory"),),
                **base,
            )
        return Inventory(declared=False, **base)
    try:
        try:
            text = _read_regular_bounded(agents_fd, "channels.json", _MAX_DECLARATION_BYTES)
        except FileNotFoundError:
            return Inventory(declared=False, **base)
        except (OSError, ValueError, UnicodeError) as error:
            return Inventory(problems=(_unreadable_declaration(str(error)),), **base)
    finally:
        os.close(agents_fd)
    try:
        raw = json.loads(text)
    except RecursionError:
        # A pathologically nested document is corruption, not a value: translate
        # it to the same stable unreadable finding rather than letting it escape
        # as an uncaught crash on Python 3.11.
        return Inventory(
            problems=(_unreadable_declaration("nesting is too deep to parse safely"),),
            **base,
        )
    except (json.JSONDecodeError, ValueError, UnicodeError) as error:
        return Inventory(problems=(_unreadable_declaration(str(error)),), **base)
    problems: list[tuple[str, str, str]] = []
    if not isinstance(raw, dict):
        return Inventory(problems=(_invalid("declaration must be a JSON object"),), **base)
    # One authoritative schema, before any object is constructed: the parsers
    # below assume shapes it guarantees, and two of them crashed on shapes it
    # rejects. schema_version is covered by the schema's const, so it is no
    # longer checked separately here.
    schema_problems = _schema_problems(raw)
    if schema_problems:
        return Inventory(problems=tuple(schema_problems), **base)
    participants = _parse_participants(raw["participants"], problems)
    channels = _parse_channels(raw["channels"], problems)

    # Derived, not declared: does the backing artifact actually exist here?
    observed: dict[str, bool | None] = {}
    for channel in channels:
        if channel.evidence_path is None:
            observed[channel.id] = None  # not derivable offline
            continue
        observed[channel.id] = _evidence_present(repo, channel.evidence_path, channel.id, problems)

    return Inventory(
        participants=participants,
        channels=channels,
        observed=observed,
        problems=tuple(problems),
        **base,
    )


def inventory_problems(inventory: Inventory) -> list[tuple[str, str, str]]:
    """Return ``(severity, code, message)`` triples for drift and invalidity."""
    problems: list[tuple[str, str, str]] = list(inventory.problems)
    for name in inventory.corrupt_tasks:
        if name == _UNSAFE_LEDGER_DIR:
            message = (
                f"{_UNSAFE_LEDGER_DIR} is not a readable task directory; a symlinked "
                "or non-directory ledger path can hide every runtime from this "
                "cross-check and could import external bytes, so it is an error "
                "rather than an absence"
            )
        else:
            message = (
                f".agents/tasks/{name!r} is not a readable task object; a corrupt "
                "carrier can hide a runtime from this cross-check, so it is an error "
                "rather than an absence"
            )
        problems.append(("error", "channels-ledger-unreadable", message))
    if problems and any(code.startswith("channels-declaration") for _, code, _ in problems):
        return problems
    if not inventory.declared:
        if len(inventory.ledger_runtimes) > 1:
            problems.append(
                (
                    "warning",
                    "channels-undeclared",
                    "the task ledger shows runtimes "
                    f"{', '.join(inventory.ledger_runtimes)} but .agents/channels.json is "
                    "missing; how to reach each participant is undiscoverable",
                )
            )
        return problems

    known = {channel.id: channel for channel in inventory.channels}
    declared_runtimes = {participant.runtime for participant in inventory.participants}

    for runtime in inventory.ledger_runtimes:
        if runtime not in declared_runtimes:
            # ERROR, not warning: both AGENTS.md and .agents/README.md state
            # that doctor fails when the declaration disagrees with the
            # ledger. It exited 0 while saying so, which is the drift the
            # check exists to catch, in the check itself.
            problems.append(
                (
                    "error",
                    "channels-participant-undeclared",
                    f"runtime {runtime!r} has claimed work in .agents/tasks/ but is not "
                    "declared in .agents/channels.json",
                )
            )

    for channel in inventory.channels:
        seen = inventory.observed.get(channel.id)
        if channel.status == _STATUS_LIVE and seen is False:
            problems.append(
                (
                    "error",
                    "channels-evidence-missing",
                    f"channel {channel.id!r} is declared live but its evidence path "
                    f"{channel.evidence_path!r} does not exist in this repository",
                )
            )

    for participant in inventory.participants:
        for channel_id in participant.reachable_via:
            channel = known.get(channel_id)
            if channel is None:
                problems.append(
                    (
                        "error",
                        "channels-unknown-reference",
                        f"participant {participant.runtime!r} declares reachability via "
                        f"unknown channel {channel_id!r}",
                    )
                )
                continue
            if channel.status == _STATUS_LIVE:
                continue
            if channel.status == _STATUS_LOCAL_ONLY:
                if participant.session_locality == _LOCAL:
                    continue
                problems.append(
                    (
                        "error",
                        "channels-hosted-via-local-channel",
                        f"participant {participant.runtime!r} is "
                        f"{participant.session_locality!r} but declares reachability via "
                        f"{channel_id!r}, which only reaches locally registered sessions",
                    )
                )
                continue
            problems.append(
                (
                    "error",
                    "channels-unusable-reference",
                    f"participant {participant.runtime!r} declares reachability via "
                    f"{channel_id!r}, whose status is {channel.status!r}",
                )
            )
    return problems


# C0 controls (including newline and carriage return), DEL, the C1 range,
# Unicode line/paragraph separators, and lone UTF-16 surrogates. The first four
# can forge physical lines or smuggle terminal control sequences; the last can
# make an otherwise printable result fail UTF-8 encoding at the CLI sink.
_UNSAFE_CODEPOINTS = (
    frozenset(range(0x00, 0x20))
    | {0x7F, 0x2028, 0x2029}
    | frozenset(range(0x80, 0xA0))
    | frozenset(range(0xD800, 0xE000))
)


def _one_line(value: str) -> str:
    """Flatten a repository-controlled value to one terminal-safe physical line.

    Every string interpolated into the orientation block is repository input —
    a declaration field, or a task-derived activity stamp — so each is stripped
    of terminal-unsafe code points before it reaches the terminal. The schema
    constrains shapes and value types; rendering is the total safety chokepoint
    for the accepted strings themselves.
    """
    return "".join("�" if ord(ch) in _UNSAFE_CODEPOINTS else ch for ch in value)


def render_inventory(inventory: Inventory) -> str:
    """Orientation block. Declared claims and derived observations, labelled."""
    if not inventory.declared:
        return "channels: not declared (.agents/channels.json is missing)\n"
    if any(code.startswith("channels-declaration") for _, code, _ in inventory.problems):
        return "channels: .agents/channels.json is invalid; see findings below\n"

    lines = ["participants (DECLARED — identity is proven by the durable GitHub record):"]
    for participant in inventory.participants:
        seen = inventory.last_activity.get(participant.runtime)
        locality = _one_line(participant.session_locality) or "?"
        lines.append(
            f"  {_one_line(participant.runtime):<8} {locality:<7}"
            + (f" last ledger activity {_one_line(seen)}" if seen else " no ledger activity")
        )
        via = ", ".join(_one_line(ref) for ref in participant.reachable_via) or "(none)"
        lines.append(f"           via: {via}")
        if participant.note:
            lines.append(f"           {_one_line(participant.note)}")
    lines.append("channels (status is DECLARED; evidence is DERIVED from this repo):")
    for channel in inventory.channels:
        seen = inventory.observed.get(channel.id)
        evidence = (
            "evidence present"
            if seen is True
            else "EVIDENCE MISSING"
            if seen is False
            else "not verifiable offline"
        )
        lines.append(f"  {_one_line(channel.id):<20} {_one_line(channel.status):<11} [{evidence}]")
        lines.append(f"           {_one_line(channel.how)}")
    return "\n".join(lines) + "\n"
