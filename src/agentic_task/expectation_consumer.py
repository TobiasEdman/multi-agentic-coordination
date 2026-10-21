"""Session progress for existing expectations; never an effect executor.

The ledger remains the source of work. This private journal supplies routing,
explicit acceptance and a durable attempt identity. Declared runtime/session
identities and outcome reports are local claims, not authenticated authority.
"""

from __future__ import annotations

import copy
import fcntl
import hashlib
import json
import os
import re
import stat
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from agentic_task import comms_protocol as protocol
from agentic_task.continuity import (
    ContinuityError,
    _atomic_write_at,
    _open_nofollow_directory_fd,
    _private_wake_file,
    _read_wake_json,
    _recipient_component,
    _session_component,
    migrate_repository_key,
    repository_identity,
    send_message,
    store_identity,
)

KEY_MIGRATED = ("was issued before this repository's continuity key changed from the "
                "local path key to the forge key; re-read 'comms consumer status' and "
                "retry with the new token")


class ConsumerError(ValueError):
    """Unknown, stale or inconsistent local progress must be reconciled."""


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ConsumerError(message)


def _digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"))
                          .encode()).hexdigest()


def _session(runtime: str, session: str) -> str:
    _require(runtime in ("claude", "codex", "mistral"), "unsupported consumer runtime")
    _require(isinstance(session, str) and
             re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,255}", session) is not None,
             "invalid session id")
    # Accept the derived id agents see as well as the native id; never re-hash.
    return _recipient_component(runtime, session)


def _action(records: list[dict], expectation_id: str) -> dict:
    # Lazy import keeps the existing CLI summary as the single role derivation.
    from agentic_task.comms_cli import expectation_summary

    summary = expectation_summary(records, datetime.now(timezone.utc))
    row = next((r for r in summary["expectations"]
                if r["expectation_id"] == expectation_id), None)
    _require(row is not None, "expectation absent; recover its ledger history")
    events = [r for r in records if r["kind"] == "expectation"
              and r["expectation_id"] == expectation_id]
    registration = events[0]
    return {
        **row,
        "registrant": registration["from_runtime"],
        "fingerprint": _digest({"registration": registration, "latest": events[-1],
                                "pending_flips": sorted(row["pending_flip_ids"])}),
    }


def _validate_binding(binding: object) -> None:
    _require(isinstance(binding, dict), "invalid consumer binding")
    try:
        # Journals written before derived ids were accepted may store a second
        # hash of a derived id. They stay readable, and notify now reaches the
        # real session, but that session cannot see or accept the binding
        # (status/accept compare against the stored double hash): rebind it.
        _require(binding["session"] in (
            _session(binding["runtime"], binding["native_session"]),
            _session_component(binding["runtime"], binding["native_session"]),
        ), "consumer session mismatch")
        protocol.validate_work_object(binding["work_object"])
        _require(binding["registrant"] in protocol.KNOWN_RUNTIMES, "invalid registrant")
        for key, pattern in (("generation", r"[0-9a-f]{32}"),
                             ("action_fingerprint", r"[0-9a-f]{64}")):
            _require(isinstance(binding[key], str) and
                     re.fullmatch(pattern, binding[key]) is not None, "invalid binding identity")
        _require(binding["step"] in ("address", "verify_result", "rearm"), "invalid step")
        state = binding["state"]
        _require(state in ("bound", "accepted", "started", "observed"), "invalid progress state")
        if state in ("started", "observed"):
            _require(isinstance(binding["attempt_id"], str) and
                     re.fullmatch(r"[0-9a-f]{32}", binding["attempt_id"]) is not None,
                     "started action lacks attempt identity")
        else:
            _require(binding["attempt_id"] is None and binding["observation"] is None,
                     "unstarted action carries an outcome")
        if binding["observation"] is not None:
            _validate_observation(binding["observation"], binding)
        if state == "observed":
            _require(binding["observation"] is not None and
                     binding["observation"]["outcome"] != "uncertain",
                     "observed action lacks a terminal report")
        if state == "started" and binding["observation"] is not None:
            _require(binding["observation"]["outcome"] == "uncertain",
                     "started action carries a terminal report")
    except (KeyError, TypeError, ContinuityError) as error:
        raise ConsumerError("invalid consumer binding; recover history") from error


def _validate_observation(value: object, binding: dict) -> None:
    _require(isinstance(value, dict), "observation must be an object")
    _require(value.get("attempt_id") == binding["attempt_id"] and
             value.get("work_object") == binding["work_object"], "observation identity mismatch")
    _require(value.get("outcome") in ("effect-present", "terminal-no-effect", "uncertain"),
             "invalid outcome")
    _require(isinstance(value.get("source_url"), str) and
             value["source_url"].startswith("https://"), "primary source URL required")
    _require(isinstance(value.get("response_sha256"), str) and
             protocol.SHA256_RE.fullmatch(value["response_sha256"]) is not None,
             "primary response digest required")
    protocol.parse_ts(value.get("observed_at"))


class ExpectationConsumer:
    def __init__(self, repo: Path, *, root: Path | None = None):
        self.repo = repo
        self.root = protocol.CONTINUITY_ROOT if root is None else root
        self.identity = store_identity(repository_identity(repo), self.root)
        # Fold path-keyed stores into the forge key before any token is read.
        migrate_repository_key(self.identity, self.root,
                               need=("comms-protocol", "expectation-consumers"))
        self.ledger = protocol.ledger_path(self.root, self.identity["key"])
        self.legacy_ledger = protocol.ledger_path(
            self.root, self.identity.get("legacy_key") or self.identity["key"])
        self.directory = self.root / "expectation-consumers"
        self.filename = self.identity["key"] + ".json"

    @contextmanager
    def _journal(self, *, create: bool):
        fd = _open_nofollow_directory_fd(self.directory, create=create)
        try:
            marker = os.fstat(fd)
            _require(marker.st_uid == os.geteuid() and stat.S_IMODE(marker.st_mode) & 0o077 == 0,
                     "unsafe consumer journal directory")
            lock = _private_wake_file(fd, self.filename + ".lock", os.O_RDWR | os.O_CREAT)
            try:
                deadline = time.monotonic() + 5
                while True:
                    try:
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError as error:
                        if time.monotonic() >= deadline:
                            raise ConsumerError("consumer journal busy; inspect active writer") from error
                        time.sleep(0.05)
                yield fd
            finally:
                os.close(lock)
        finally:
            os.close(fd)

    def _read(self, fd: int) -> dict | None:
        missing = object()
        value = _read_wake_json(fd, self.filename, missing)
        if value is missing:
            return None
        _require(isinstance(value, dict) and value.get("schema_version") == 1 and
                 value.get("repository_key") == self.identity["key"] and
                 isinstance(value.get("bindings"), dict) and isinstance(value.get("history"), list)
                 and isinstance(value.get("recovery_required"), list),
                 "invalid consumer journal; recover history")
        _require(all(isinstance(eid, str) and eid for eid in value["recovery_required"]),
                 "invalid recovery identities")
        protocol.parse_ts(value.get("initialized_at"))
        for eid, binding in value["bindings"].items():
            _require(isinstance(eid, str) and bool(eid), "invalid expectation identity")
            _validate_binding(binding)
        for retired in value["history"]:
            _require(isinstance(retired, dict) and isinstance(retired.get("expectation_id"), str),
                     "invalid retired binding")
            _validate_binding(retired.get("binding"))
        return value

    def _records(self, watermark: str | None = None) -> list[dict]:
        records = protocol.load_ledger(self.ledger)
        _require(bool(records), "ledger missing or empty; recover history")
        if watermark is not None:
            self._check_watermark(records, watermark)
        return records

    def _check_watermark(self, records: list[dict], watermark: str) -> None:
        if watermark == protocol.ledger_watermark(records, path=self.ledger):
            return
        # The watermark binds the ledger path, which the key migration moved.
        _require(self.legacy_ledger == self.ledger or
                 watermark != protocol.ledger_watermark(records, path=self.legacy_ledger),
                 "ledger watermark " + KEY_MIGRATED)
        raise ConsumerError("ledger changed since observation; reload before acting")

    def _check_revision(self, value: dict, revision: str) -> None:
        if revision == _digest(value):
            return
        legacy = self.identity.get("legacy_key") or self.identity["key"]
        _require(legacy == self.identity["key"] or
                 revision != _digest({**value, "repository_key": legacy}),
                 "consumer revision " + KEY_MIGRATED)
        raise ConsumerError("consumer revision changed; reload")

    def _result(self, value: dict, records: list[dict], **extra) -> dict:
        return {"repository_key": self.identity["key"], "revision": _digest(value),
                "watermark": protocol.ledger_watermark(records, path=self.ledger),
                "authority": "local-coordination-only", "completion_verified": False, **extra}

    def _write(self, fd: int, value: dict) -> None:
        raw = json.dumps(value, sort_keys=True).encode() + b"\n"
        _require(len(raw) <= 1024 * 1024, "consumer journal full; retain and reconcile history")
        _atomic_write_at(fd, self.filename, raw)

    def initialize(self, *, watermark: str) -> dict:
        """Establish new progress history without erasing unknown earlier work.

        Every expectation predating initialization is recovery-only. In
        particular, deleting and recreating the journal never makes an old
        attempt eligible to run again. Restore intact history to resume it.
        """
        with protocol.ledger_write_lock(self.ledger), self._journal(create=True) as fd:
            records = protocol.load_ledger(self.ledger)
            self._check_watermark(records, watermark)
            _require(self._read(fd) is None, "consumer journal already exists; do not reinitialize")
            recovery = sorted(protocol.replay_expectations(records))
            value = {"schema_version": 1, "repository_key": self.identity["key"],
                     "bindings": {}, "history": [], "recovery_required": recovery,
                     "initialized_at": datetime.now(timezone.utc).isoformat()}
            self._write(fd, value)
            return self._result(value, records, recovery_required=recovery)

    def status(self, runtime: str, session: str) -> dict:
        receiver = _session(runtime, session)
        records = self._records()
        try:
            with self._journal(create=False) as fd:
                value = self._read(fd)
        except FileNotFoundError:
            value = None
        _require(value is not None, "consumer history missing; recover or explicitly initialize")
        pending = []
        for eid, binding in value["bindings"].items():
            if binding["session"] != receiver:
                continue
            action = _action(records, eid)
            matches = action["next_runtime"] is not None and (
                binding["action_fingerprint"] == action["fingerprint"])
            pending.append({"expectation_id": eid, **binding, "current_action_matches": matches,
                            "history_unknown": self._history_unknown(value, action),
                            "reconcile_only": binding["state"] in ("started", "observed"),
                            "ledger_state": action["state"]})
        return self._result(value, records, bindings=pending)

    @staticmethod
    def _history_unknown(value: dict, action: dict) -> bool:
        registered = protocol.parse_ts(action["since"])
        return (action["expectation_id"] in value["recovery_required"] or
                registered <= protocol.parse_ts(value["initialized_at"]) or
                registered > datetime.now(timezone.utc))

    def bind(self, expectation_id: str, *, runtime: str, recipient_runtime: str,
             recipient_session: str, watermark: str, revision: str) -> dict:
        recipient = _session(recipient_runtime, recipient_session)
        # Same lock order as every mutation: ledger, then local progress.
        with protocol.ledger_write_lock(self.ledger), self._journal(create=False) as fd:
            records = self._records(watermark)
            action = _action(records, expectation_id)
            _require(runtime == action["registrant"], "only registrant may bind an expectation")
            _require(action["next_runtime"] == recipient_runtime, "recipient is not next runtime")
            value = self._read(fd)
            _require(value is not None, "consumer history missing; recover or explicitly initialize")
            self._check_revision(value, revision)
            _require(not any(
                entry["expectation_id"] == expectation_id
                and entry["binding"]["action_fingerprint"] == action["fingerprint"]
                and entry["binding"]["attempt_id"] is not None
                for entry in value["history"]
            ), "action previously attempted; reconcile retained history")
            old = value["bindings"].get(expectation_id)
            if old:
                same = old["action_fingerprint"] == action["fingerprint"]
                if same and old["session"] == recipient:
                    return self._result(value, records, binding=old, changed=False)
                _require(old["state"] != "started", "unresolved attempt; reconcile before rebinding")
                _require(not (same and old["state"] == "observed"),
                         "action already observed; do not repeat it")
                value["history"].append({"expectation_id": expectation_id, "binding": old})
            binding = {"generation": uuid4().hex, "action_fingerprint": action["fingerprint"],
                       "work_object": action["work_object"], "step": action["next_protocol_step"],
                       "registrant": runtime, "runtime": recipient_runtime,
                       "native_session": recipient_session, "session": recipient,
                       "state": "bound", "attempt_id": None, "observation": None}
            value["bindings"][expectation_id] = binding
            self._write(fd, value)
            return self._result(value, records, binding=binding, changed=True)

    def progress(self, event: str, expectation_id: str, *, runtime: str, session: str,
                 generation: str, watermark: str, observation: dict | None = None) -> dict:
        _require(event in ("accept", "begin", "observe"), "unknown consumer event")
        receiver = _session(runtime, session)
        with protocol.ledger_write_lock(self.ledger), self._journal(create=False) as fd:
            records = self._records(watermark)
            value = self._read(fd)
            _require(value is not None, "consumer history missing; recover before acting")
            binding = value["bindings"].get(expectation_id)
            _require(binding is not None, "expectation is not bound")
            _require(binding["session"] == receiver and binding["generation"] == generation,
                     "wrong recipient or superseded generation")
            before = copy.deepcopy(binding)
            first_attempt = False
            if event == "observe":
                # Recovery must stay possible even after terminal ledger progress.
                _require(binding["state"] in ("started", "observed"), "no attempt to reconcile")
                _validate_observation(observation, binding)
                _require(binding["state"] != "observed" or binding["observation"] == observation,
                         "terminal observation already recorded; retain history")
                binding["observation"] = observation
                binding["state"] = ("started" if observation["outcome"] == "uncertain"
                                    else "observed")
            else:
                action = _action(records, expectation_id)
                _require(action["next_runtime"] == runtime and
                         action["fingerprint"] == binding["action_fingerprint"],
                         "expectation advanced or closed; reconcile the old attempt")
                if event == "accept" and binding["state"] == "bound":
                    binding["state"] = "accepted"
                elif event == "begin":
                    _require(not self._history_unknown(value, action),
                             "prior execution unknown; restore consumer history before acting")
                    _require(binding["state"] != "bound", "explicit acceptance required")
                    if binding["state"] == "accepted":
                        binding["state"] = "started"
                        binding["attempt_id"] = uuid4().hex
                        first_attempt = True
            if binding != before:
                self._write(fd, value)
            return self._result(value, records, binding=binding, first_attempt=first_attempt,
                                reconcile_only=binding["state"] in ("started", "observed")
                                and not first_attempt)

    def notify(self, expectation_id: str, *, runtime: str, session: str,
               generation: str, watermark: str) -> dict:
        _session(runtime, session)
        # The sender id is derived from a native id inside send_message; a
        # derived id here would be hashed again into a sender nobody knows.
        _require(_session(runtime, session) != session,
                 "notify --session must be the sender's native session id, not a derived id")
        with protocol.ledger_write_lock(self.ledger), self._journal(create=False) as fd:
            records = self._records(watermark)
            value = self._read(fd)
            _require(value is not None, "consumer history missing")
            binding = value["bindings"].get(expectation_id)
            _require(binding is not None and binding["generation"] == generation,
                     "missing or superseded binding")
            _require(runtime == binding["registrant"], "only registrant may notify")
            action = _action(records, expectation_id)
            _require(action["next_runtime"] is not None and
                     action["fingerprint"] == binding["action_fingerprint"],
                     "expectation advanced or closed")
        # Do not hold ledger locks while contacting a native runtime. A stale
        # notification cannot accept/begin a superseded generation.
        pointer = json.dumps({"expectation_id": expectation_id, "generation": generation,
                              "work_object": binding["work_object"]}, sort_keys=True)
        message = ("Existing expectation requires attention. Read agentic-task comms consumer "
                   "status for this repo/runtime/native session; verify the current work object "
                   "and authorization before accepting or acting. Local routing is not authority. "
                   + pointer)
        receipt = send_message(self.repo, runtime, session, message, root=self.root,
                               recipient_runtime=binding["runtime"],
                               recipient_session=binding["native_session"],
                               # The registrant's binding is the explicit address;
                               # an idle recipient picks it up at its next hook.
                               allow_offline=True)
        return self._result(value, records, delivery=receipt, accepted=False, execution_verified=False)
