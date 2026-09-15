"""Authenticated startup recovery through real PostgreSQL and app restart."""

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import threading
import time
from typing import Any

import pytest

from agentic_task import pilot_service as pilot, session_persistence
from agentic_task.pilot_worker import WorkerConfigurationError, _confirm_live_session
from agentic_task.remote import BearerCredential, RemoteAPIError, RemoteCoordinationBackend
from agentic_task.service import CoordinationASGIApp
from agentic_task.session_persistence import IndexedSessionPersistence
from tests.test_credential_fencing import ORG, PROJECT, claims, production as production_fixture
from tests.test_delivery import ASGITransport
from tests.test_indexed_sessions import counts, session


@pytest.fixture
def production(tmp_path: Path) -> Any:
    yield from production_fixture.__wrapped__(tmp_path)


def _start(p: Any, monkeypatch: Any) -> tuple[dict, dict, dict]:
    app = p.old._transport.app
    evidence = dict(app._policy_evidence_resolver())
    evidence["verified_at"] -= 2
    evidence["expires_at"] -= 2
    monkeypatch.setattr(app, "_policy_evidence_resolver", lambda: dict(evidence))
    request = {**p.start, "request_id": "lost-start", "idempotency_key": "lost-start"}
    response = p.old.start_session(request)
    assert response["ok"]
    evidence["verified_at"] += 1
    evidence["expires_at"] += 1
    return request, response, evidence


@pytest.mark.parametrize("legacy", [False, True])
def test_startup_recovers_original_response_after_app_restart(
    production: Any, monkeypatch: Any, legacy: bool,
) -> None:
    p = production
    if not legacy:
        p.backend._indexed_sessions = IndexedSessionPersistence(p.backend)
    request, original, evidence = _start(p, monkeypatch)
    if legacy:
        fingerprint = p.store.latest_snapshot(PROJECT)["backend"]["coordination"][
            "idempotency"
        ]["lost-start"]["fingerprint"]
    else:
        with p.store.transaction() as cursor:
            cursor.execute("SELECT record FROM coordination_replay WHERE request_id='lost-start'")
            fingerprint = cursor.fetchone()[0]["fingerprint"]

    backend = pilot.PostgresSnapshotBackend(
        p.store, PROJECT, p.factory, credential_authority=p.authority,
    )
    backend._indexed_sessions = IndexedSessionPersistence(backend)
    app = CoordinationASGIApp(
        backend, p.verifier, organization_id=ORG, project_id=PROJECT,
        policy_binding=p.old._transport.app._policy_binding,
        policy_evidence_resolver=lambda: dict(evidence),
    )
    remote = RemoteCoordinationBackend(
        "https://coordination.example",
        lambda: BearerCredential(p.token, time.time() + 300),
        transport=ASGITransport(app),
    )
    backend.capabilities()  # Materialize legacy records before measuring replay effects.
    before = counts(p), session(p)
    assert remote.start_session(request) == original
    assert (counts(p), session(p)) == before
    with p.store.transaction() as cursor:
        cursor.execute("SELECT record FROM coordination_replay WHERE request_id='lost-start'")
        assert cursor.fetchone()[0]["fingerprint"] == fingerprint
    assert json.loads(fingerprint)["_service_policy_evidence"]["verified_at"] != evidence["verified_at"]
    _confirm_live_session(remote, claims(p.token).session_id)
    remote.stop_session({})
    with pytest.raises(WorkerConfigurationError, match="not live"):
        _confirm_live_session(remote, claims(p.token).session_id)


@pytest.mark.parametrize(
    "change,code",
    [("inactive", "governance_inactive"), ("stale", "policy_evidence_stale"),
     ("rotated", "authentication_failed")],
)
def test_cached_startup_cannot_bypass_current_authorization(
    production: Any, monkeypatch: Any, change: str, code: str,
) -> None:
    p = production
    p.backend._indexed_sessions = IndexedSessionPersistence(p.backend)
    request, _, evidence = _start(p, monkeypatch)
    if change == "inactive":
        evidence["active"] = False
    elif change == "stale":
        evidence["verified_at"] -= 301
        evidence["expires_at"] -= 301
    else:
        p.old.stop_session({})
        p.rotate()
    before = counts(p), session(p)
    with pytest.raises(RemoteAPIError) as failure:
        p.old.start_session(request)
    assert failure.value.code == code
    assert (counts(p), session(p)) == before


def test_cached_startup_waiting_for_lock_is_fenced_after_rotation(
    production: Any, monkeypatch: Any,
) -> None:
    p = production
    p.backend._indexed_sessions = IndexedSessionPersistence(p.backend)
    request, _, _ = _start(p, monkeypatch)
    reached, release = threading.Event(), threading.Event()
    original_lock = session_persistence.lock_project

    def pause(cursor: Any, project: str) -> None:
        if threading.current_thread().name.startswith("stale-start"):
            reached.set()
            assert release.wait(5)
        original_lock(cursor, project)

    monkeypatch.setattr(session_persistence, "lock_project", pause)
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="stale-start") as pool:
        future = pool.submit(p.old.start_session, request)
        try:
            assert reached.wait(5)
            p.old.stop_session({})
            p.rotate()
            before = counts(p), session(p)
        finally:
            release.set()
        with pytest.raises(RemoteAPIError) as failure:
            future.result(timeout=5)
        assert failure.value.code == "authentication_failed"
    assert (counts(p), session(p)) == before
