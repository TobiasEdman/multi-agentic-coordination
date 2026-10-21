"""Local consumer of the existing expectation ledger, without execution authority.

This CLI records coordination facts and derives the next protocol step. It
neither dispatches an external effect nor treats local closure as verified work.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import typer

from agentic_task import comms_protocol as protocol
from agentic_task.continuity import (
    ContinuityError,
    migrate_repository_key,
    repository_identity,
    store_identity,
)
from agentic_task.expectation_consumer import ExpectationConsumer

comms_app = typer.Typer(
    help="Record and inspect addressed expectations in the shared continuity ledger.",
    no_args_is_help=True,
    add_completion=False,
)
consumer_app = typer.Typer(help="Bind and consume existing expectations; no effect authority.",
                           no_args_is_help=True, add_completion=False)
comms_app.add_typer(consumer_app, name="consumer")


def expectation_summary(records: list[dict], now: datetime) -> dict:
    """Derive ownership without conflating an acknowledgement with execution."""
    states = protocol.replay_expectations(records)
    registrations = {}
    last_event = {}
    flips = {}
    rearmed = set()
    for record in records:
        if record["kind"] == "actionability_flip":
            flips[record["flip_id"]] = record
        elif record["kind"] == "expectation":
            eid = record["expectation_id"]
            last_event[eid] = record
            if record["event"] == "registered":
                registrations[eid] = record
            elif record["event"] == "rearmed":
                rearmed.add((eid, record["flip_id"]))
    rows = []
    for eid, registration in registrations.items():
        state = states[eid]
        terminal = state in protocol.TERMINAL_EXPECTATION_EVENTS
        pending_flips = [
            flip_id for flip_id, flip in flips.items()
            if not terminal
            and flip["work_object"] == registration["work_object"]
            and protocol.parse_ts(flip["ts"]) >= protocol.parse_ts(registration["ts"])
            and (eid, flip_id) not in rearmed
        ]
        if terminal:
            role, owner, step = None, None, None
        elif pending_flips:
            role, owner, step = "registrant", registration["from_runtime"], "rearm"
        elif state == "addressed":
            role, owner, step = "registrant", registration["from_runtime"], "verify_result"
        else:
            role, owner, step = "addressee", registration["addressee_runtime"], "address"
        rows.append({
            "expectation_id": eid,
            "work_object": registration["work_object"],
            "what": registration["what"],
            "since": registration["ts"],
            "state": state,
            "last_event_at": last_event[eid]["ts"],
            "next_role": role,
            "next_runtime": owner,
            "next_protocol_step": step,
            "pending_flip_ids": pending_flips,
            "completion_verified": False,
        })
    return {
        "expectations": rows,
        "missed_rearms": protocol.detect_missed_rearms(records, now),
    }


def _path(repo: Path) -> tuple[Path, dict]:
    identity = store_identity(repository_identity(repo), protocol.CONTINUITY_ROOT)
    # A path-keyed ledger is folded into the forge key before it is written.
    migrate_repository_key(identity, protocol.CONTINUITY_ROOT, need=("comms-protocol",))
    return protocol.ledger_path(protocol.CONTINUITY_ROOT, identity["key"]), identity


def _read_path(repo: Path) -> tuple[Path, dict, str | None]:
    """Locate the ledger for a read without migrating or writing anything.

    Status stays read-only. Until the first writer (or hook) folds the
    path-keyed ledger into the forge key, status reads the legacy ledger
    and says so; its watermark is then refused by the next write with a
    re-read instruction. Two unreconciled ledgers are reported, not chosen.
    """
    identity = store_identity(repository_identity(repo), protocol.CONTINUITY_ROOT)
    path = protocol.ledger_path(protocol.CONTINUITY_ROOT, identity["key"])
    legacy = identity.get("legacy_key") or identity["key"]
    legacy_path = protocol.ledger_path(protocol.CONTINUITY_ROOT, legacy)
    if legacy == identity["key"] or not legacy_path.exists():
        return path, identity, None
    if path.exists():
        raise protocol.ProtocolError(
            f"ledgers exist under both the local path key {legacy} and the forge key "
            f"{identity['key']}; history is unknown until a comms write or continuity "
            "hook combines them. If combining fails, the write names the conflict; "
            "reconcile the two ledgers by hand"
        )
    return legacy_path, identity, "pending"


def _refuse_pre_migration_watermark(path: Path, identity: dict, watermark: str) -> None:
    """Name the key migration when a token was issued for the legacy ledger.

    The watermark binds the ledger path, so a token observed before the
    path-keyed ledger moved to the forge key can never match again. It is
    refused like any stale token, but with the reason and the remedy.
    """
    legacy = identity.get("legacy_key") or identity["key"]
    if legacy == identity["key"]:
        return
    records = protocol.load_ledger(path)
    if watermark == protocol.ledger_watermark(records, path=path):
        return
    legacy_path = protocol.ledger_path(protocol.CONTINUITY_ROOT, legacy)
    if watermark == protocol.ledger_watermark(records, path=legacy_path):
        raise protocol.ProtocolError(
            "if-watermark was issued before this repository's continuity key changed from "
            f"the local path key {legacy} to the forge key {identity['key']}; re-read "
            "'comms status' and retry with the new watermark"
        )


def _fail(error: Exception) -> None:
    typer.echo(f"comms: {error}", err=True)
    raise typer.Exit(2)


@comms_app.command("status")
def status(repo: Path = typer.Argument(...)) -> None:
    """Read local coordination state. Missing history is unknown, never clear."""
    try:
        path, identity, key_migration = _read_path(repo)
        present = path.exists()
        records = protocol.load_ledger(path)
        now = datetime.now(timezone.utc)
        summary = expectation_summary(records, now)
        result = {
            "repository_key": identity["key"],
            "source": str(path),
            "observed_at": now.isoformat(),
            "ledger_state": "present" if records else ("empty" if present else "missing"),
            "record_count": len(records),
            "watermark": protocol.ledger_watermark(records, path=path) if records else None,
            "initial_watermark": protocol.ledger_watermark([], path=path) if not records else None,
            "authority": "local-coordination-only",
            **summary,
        }
        if key_migration is not None:
            result["key_migration"] = key_migration
            result["legacy_key"] = identity["legacy_key"]
    except (OSError, ValueError, ContinuityError) as error:
        _fail(error)
    typer.echo(json.dumps(result, ensure_ascii=False, sort_keys=True))
    if not records:
        raise typer.Exit(2)


@comms_app.command("record")
def record(
    repo: Path = typer.Argument(...),
    record_file: Path = typer.Option(..., "--record", help="One existing protocol record as JSON."),
    runtime: str = typer.Option(..., help="Declaring runtime; must match from_runtime."),
    if_watermark: str = typer.Option(..., help="Watermark from the observation being acted on."),
    initialize: bool = typer.Option(False, help="Explicitly start a new ledger if absent or empty."),
) -> None:
    """Append with a compare-and-swap check; print the committed record identity.

    After a lost response, inspect status and the ledger before retrying. An
    unchanged command cannot append twice against the same watermark.
    """
    try:
        if runtime not in protocol.KNOWN_RUNTIMES:
            raise protocol.ProtocolError("unknown declaring runtime")
        if protocol.SHA256_RE.fullmatch(if_watermark) is None:
            raise protocol.ProtocolError("if-watermark must be a SHA-256 digest")
        payload = json.loads(record_file.read_text(encoding="utf-8"))
        protocol.validate_record(payload)
        if payload["from_runtime"] != runtime:
            raise protocol.ProtocolError("record from_runtime does not match --runtime")
        path, identity = _path(repo)
        _refuse_pre_migration_watermark(path, identity, if_watermark)
        protocol.append_record(
            path, payload, expected_watermark=if_watermark, initialize=initialize
        )
    except (OSError, ValueError, ContinuityError) as error:
        _fail(error)
    typer.echo(json.dumps({
        "repository_key": identity["key"],
        "source": str(path),
        "record": payload,
        "prior_watermark": if_watermark,
        "local_record_fingerprint": protocol.local_record_fingerprint(payload),
        "durable_local_append": True,
        "execution_verified": False,
    }, ensure_ascii=False, sort_keys=True))


def _consumer_call(repo: Path, method: str, **kwargs) -> None:
    try:
        result = getattr(ExpectationConsumer(repo), method)(**kwargs)
    except (OSError, ValueError, ContinuityError) as error:
        _fail(error)
    typer.echo(json.dumps(result, ensure_ascii=False, sort_keys=True))


@consumer_app.command("initialize")
def consumer_initialize(
    repo: Path = typer.Argument(...),
    if_watermark: str = typer.Option(...),
) -> None:
    """Create progress history; pre-existing expectations remain recovery-only."""
    _consumer_call(repo, "initialize", watermark=if_watermark)


@consumer_app.command("status")
def consumer_status(
    repo: Path = typer.Argument(...), runtime: str = typer.Option(...),
    session: str = typer.Option(...),
) -> None:
    """Read this exact session's progress, including stale unresolved attempts."""
    _consumer_call(repo, "status", runtime=runtime, session=session)


@consumer_app.command("bind")
def consumer_bind(
    repo: Path = typer.Argument(...), expectation: str = typer.Option(...),
    runtime: str = typer.Option(...), to_runtime: str = typer.Option(...),
    to_session: str = typer.Option(...), if_watermark: str = typer.Option(...),
    if_revision: str = typer.Option(...),
) -> None:
    """Registrant binds the next action to a session (derived or native id) with two-store CAS."""
    _consumer_call(repo, "bind", expectation_id=expectation, runtime=runtime,
                   recipient_runtime=to_runtime, recipient_session=to_session,
                   watermark=if_watermark, revision=if_revision)


@consumer_app.command("notify")
def consumer_notify(
    repo: Path = typer.Argument(...), expectation: str = typer.Option(...),
    runtime: str = typer.Option(...), session: str = typer.Option(...),
    generation: str = typer.Option(...), if_watermark: str = typer.Option(...),
) -> None:
    """Send a pointer through the existing inbox; delivery does not imply acceptance."""
    _consumer_call(repo, "notify", expectation_id=expectation, runtime=runtime, session=session,
                   generation=generation, watermark=if_watermark)


@consumer_app.command("accept")
def consumer_accept(
    repo: Path = typer.Argument(...), expectation: str = typer.Option(...),
    runtime: str = typer.Option(...), session: str = typer.Option(...),
    generation: str = typer.Option(...), if_watermark: str = typer.Option(...),
) -> None:
    """Designated session explicitly accepts its current action."""
    _consumer_call(repo, "progress", event="accept", expectation_id=expectation,
                   runtime=runtime, session=session, generation=generation, watermark=if_watermark)


@consumer_app.command("begin")
def consumer_begin(
    repo: Path = typer.Argument(...), expectation: str = typer.Option(...),
    runtime: str = typer.Option(...), session: str = typer.Option(...),
    generation: str = typer.Option(...), if_watermark: str = typer.Option(...),
) -> None:
    """Persist an attempt before acting; repeats require primary-source reconciliation."""
    _consumer_call(repo, "progress", event="begin", expectation_id=expectation,
                   runtime=runtime, session=session, generation=generation, watermark=if_watermark)


@consumer_app.command("observe")
def consumer_observe(
    repo: Path = typer.Argument(...), expectation: str = typer.Option(...),
    runtime: str = typer.Option(...), session: str = typer.Option(...),
    generation: str = typer.Option(...), if_watermark: str = typer.Option(...),
    observation: Path = typer.Option(..., help="Local report of an independently read primary result."),
) -> None:
    """Record a primary-readback report; never grants completion or retry authority."""
    try:
        value = json.loads(observation.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        _fail(error)
    _consumer_call(repo, "progress", event="observe", expectation_id=expectation,
                   runtime=runtime, session=session, generation=generation,
                   watermark=if_watermark, observation=value)
