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
from agentic_task.continuity import ContinuityError, repository_identity

comms_app = typer.Typer(
    help="Record and inspect addressed expectations in the shared continuity ledger.",
    no_args_is_help=True,
    add_completion=False,
)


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
    identity = repository_identity(repo)
    return protocol.ledger_path(protocol.CONTINUITY_ROOT, identity["key"]), identity


def _fail(error: Exception) -> None:
    typer.echo(f"comms: {error}", err=True)
    raise typer.Exit(2)


@comms_app.command("status")
def status(repo: Path = typer.Argument(...)) -> None:
    """Read local coordination state. Missing history is unknown, never clear."""
    try:
        path, identity = _path(repo)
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
