"""Production persistence and automatic comment path in disposable PostgreSQL."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import os
from pathlib import Path
from types import SimpleNamespace
from threading import Event
from urllib.parse import urlsplit
from uuid import uuid4

import pytest

from agentic_task import governance_backend, coordination, pilot_service as pilot
from agentic_task.github_effects import (
    CommentIntent,
    EffectError,
    GitHubCommentPublisher,
    PostgresEffectJournal,
)
from agentic_task.postgres import PostgresStore
from agentic_task.publication import PublicationJobs, PublicationDispatcher, provision_publication
from tests.test_assignment_delivery import review_fixture, actor
from tests.test_governance_backend import PROJECT, SHA
from tests.test_github_app import make_transport
from tests.test_publication import config, Remote

DSN = os.environ.get("AGENTIC_TEST_POSTGRES_DSN")
pytestmark = pytest.mark.skipif(not DSN, reason="AGENTIC_TEST_POSTGRES_DSN not configured")
ROOT = Path(__file__).parents[1]


@pytest.fixture(params=[False, True], ids=["snapshot", "indexed"])
def case(monkeypatch, request):
    import psycopg
    from psycopg import sql

    f, assignment = review_fixture()
    assignment = f.accept(assignment, request_id="accept-publication-review")
    name = assignment["identity"]["principal_id"].removeprefix("agent-")
    review_request = {
        **f.actor(name, scoped_assignment=assignment),
        "request_id": "durable-review",
        "submission_id": assignment["submission_id"],
        "assignment_id": assignment["assignment_id"],
        "head_sha": SHA["head"],
        "verdict": "approve",
        "checks": ["pytest"],
        "review_evidence": ["publication acceptance test"],
        "goal_acknowledgement": f.goal_review_ack(
            assignment["submission_id"], head_sha=SHA["head"], verdict="approve"
        ),
    }
    monkeypatch.setattr(governance_backend, "_utc_now", f.clock)
    monkeypatch.setattr(coordination, "_utc_now", f.clock)
    catalog = pilot.PilotCatalog(
        raw_hash="publication-fixture",
        clones=(),
        coordination_identities=(),
        human_principals={
            value.principal_id: "human-" + key for key, value in f.identities.items()
        },
        principals=f.backend._principal_catalog,
        workers=(),
        allowed_model_families=frozenset(),
    )
    factory = pilot.GovernanceBackendFactory(
        catalog,
        b"approval-selection-secret-0000000",
        assignment_credential_issuer=pilot.assignment_credential_issuer(
            b"publication-test-signing-key-32bytes", catalog
        ),
        git_host_gateway=f.gateway,
        worker_attestation_verifier=f.worker_attestor,
        active_binding_signing_key=f.active_binding_key,
        autonomous_watcher_principals=("agent-proposer", "agent-correct"),
        canonical_remote=pilot.BOOTSTRAP_CANONICAL_REMOTE,
    )
    db = "publication_" + uuid4().hex
    with psycopg.connect(DSN, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(db)))
    dsn = urlsplit(DSN)._replace(path="/" + db).geturl()
    try:
        store = PostgresStore(dsn)
        store.apply_migrations(ROOT / "migrations")
        with store.transaction() as cur:
            cur.execute(
                "INSERT INTO organizations(id,name) VALUES ('pilot-org','Publication fixture')"
            )
            cur.execute(
                "INSERT INTO repositories(project_id,organization_id,canonical_remote,git_host_repository_id,"
                "service_identity,target_branch,enabled,active_policy_commit,active_policy_hash,policy_version) "
                "VALUES (%s,'pilot-org',%s,'1000000001','governance-pilot-service','main',true,%s,%s,'1')",
                (PROJECT, pilot.BOOTSTRAP_CANONICAL_REMOTE, SHA["policy"], "2" * 64),
            )
        seed = {
            "state_version": "2",
            "worker_catalog_hash": catalog.raw_hash,
            "repository_binding_hash": factory.repository_binding_hash,
            "backend": f.backend.export_state(),
        }
        store.mutate_snapshot(PROJECT, lambda _: (seed, None))

        def fresh():
            return pilot.PostgresSnapshotBackend(
                PostgresStore(dsn), PROJECT, factory, indexed_sessions=request.param
            )

        c = SimpleNamespace(
            f=f,
            assignment=assignment,
            review=review_request,
            store=store,
            dsn=dsn,
            fresh=fresh,
            backend=fresh(),
            jobs=PublicationJobs(store, PROJECT),
        )

        def policy():
            return {
                **f.policy(),
                "verified_at": int(f.clock().timestamp()),
                "expires_at": int(f.clock().timestamp()) + 300,
            }

        c.policy = policy
        yield c
    finally:
        with psycopg.connect(DSN, autocommit=True) as admin:
            admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(db)))


def accepted(c, *, verdict="approve"):
    provision_publication(c.store, config())
    request = dict(c.review)
    if verdict == "reject":
        request.update(
            verdict="reject",
            findings=[{"finding_id": "blocker", "summary": "Fix evidence", "blocking": True}],
        )
        request["goal_acknowledgement"] = c.f.goal_review_ack(
            request["submission_id"], head_sha=SHA["head"], verdict="reject"
        )
    response = c.backend.record_review(request)
    assert response["ok"], response
    with c.store.transaction() as cur:
        cur.execute("SELECT intent FROM publication_jobs")
        value = cur.fetchone()[0]
    return CommentIntent(**value)


def dispatcher(c, remote, *, policy=None):
    jobs = PublicationJobs(PostgresStore(c.dsn), PROJECT)
    publisher = GitHubCommentPublisher(
        make_transport(remote, access_profile="effect-comment"),
        PostgresEffectJournal(jobs.store, reserve_guard=jobs.reserve_allowed),
        lambda _: pytest.fail("worker resolver"),
        clock=c.f.clock,
    )
    return PublicationDispatcher(jobs, c.fresh(), publisher, policy or c.policy, clock=c.f.clock)


def retry_now(c):
    with c.store.transaction() as cur:
        cur.execute(
            "UPDATE publication_jobs SET next_attempt_at=clock_timestamp()-interval '1 second'"
        )


def status(c):
    with c.store.transaction() as cur:
        return c.jobs.status(cur, c.assignment["submission_id"])[0]


@pytest.mark.parametrize("verdict", ["approve", "reject"])
def test_accepted_review_automatically_publishes_after_worker_exit(case, verdict):
    c = case
    value = accepted(c, verdict=verdict)
    assert status(c)["status"] == "pending"
    public = c.backend.approval_status(
        {**actor(c.f, c.assignment), "submission_id": c.assignment["submission_id"]}
    )
    assert public["ok"] and public["publications"][0]["effect_id"] == value.effect_id
    c.f.clock.advance(1000)  # review session/assignment no longer needed
    remote = Remote(value)
    assert dispatcher(c, remote).once()
    assert status(c)["status"] == "observed" and remote.posts == 1, (status(c), remote.calls)
    assert f"Result: {verdict}" in remote.comments[0]["body"]
    assert not dispatcher(c, remote).once()


def test_projection_failure_rolls_back_review_and_replay_then_retries(case, monkeypatch):
    c = case
    provision_publication(c.store, config())
    before = c.store.latest_snapshot(PROJECT)
    original = c.backend._publications.materialize

    def broken(cur, backend):
        original(cur, backend)
        raise RuntimeError("producer interrupted after insert")

    monkeypatch.setattr(c.backend._publications, "materialize", broken)
    with pytest.raises(RuntimeError, match="producer interrupted"):
        c.backend.record_review(c.review)
    assert c.store.latest_snapshot(PROJECT) == before
    with c.store.transaction() as cur:
        cur.execute("SELECT count(*) FROM publication_jobs")
        assert cur.fetchone()[0] == 0
    assert c.fresh().record_review(c.review)["ok"]
    assert status(c)["status"] == "pending"


def test_uncertain_post_result_projection_failure_restart_and_policy_move(case, monkeypatch):
    c = case
    value = accepted(c)
    remote = Remote(value)
    remote.lose_response = True
    first = dispatcher(c, remote)
    with monkeypatch.context() as patch:
        patch.setattr(
            first.jobs,
            "finish",
            lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("result lost")),
        )
        with pytest.raises(RuntimeError, match="result lost"):
            first.once()
    assert remote.posts == 1 and status(c)["status"] == "pending"
    c.f.clock.advance(7200)
    with c.store.transaction() as cur:
        cur.execute(
            "UPDATE repositories SET active_policy_commit=%s,active_policy_hash=%s",
            ("3" * 40, "4" * 64),
        )

    def new_policy():
        return {**c.policy(), "policy_commit": "3" * 40, "policy_hash": "4" * 64}

    retry_now(c)
    assert dispatcher(c, remote, policy=new_policy).once()
    assert status(c)["status"] == "observed" and remote.posts == 1


def test_concurrent_daemons_backfill_and_immutable_intent(case):
    c = case
    # Review committed before activation: bounded startup backfill catches it.
    assert c.backend.record_review(c.review)["ok"]
    provision_publication(c.store, config())
    c.backend.backfill_publications()
    with c.store.transaction() as cur:
        cur.execute("SELECT intent FROM publication_jobs")
        value = CommentIntent(**cur.fetchone()[0])
    provision_publication(c.store, config(ttl_seconds=7200))
    remote = Remote(value)
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda _: dispatcher(c, remote).once(), range(4)))
    assert any(results) and remote.posts == 1
    with c.store.transaction() as cur:
        assert c.jobs.read(cur, value.effect_id)[1] == value
    assert status(c)["status"] == "observed"


def test_activation_fences_running_legacy_writers_and_grants_are_exact(case):
    import psycopg

    c = case
    pilot.require_runtime_database_privileges(c.store)
    # This connection represents a process already alive before activation.
    with psycopg.connect(c.dsn) as old:
        provision_publication(c.store, config())
        with pytest.raises(psycopg.Error, match="publication producer required"):
            old.execute(
                "INSERT INTO coordination_snapshots(project_id,state,state_hash) VALUES (%s,'{}','legacy')",
                (PROJECT,),
            )
    assert c.backend.record_review(c.review)["ok"]
    with c.store.transaction() as cur:
        cur.execute("SET ROLE agentic_runtime")
        with pytest.raises(psycopg.Error):
            cur.execute("UPDATE publication_projects SET config='{}'")


def test_terminal_block_fences_late_reservation_even_after_policy_restoration(case):
    c = case
    value = accepted(c)
    remote = Remote(value)
    d = dispatcher(c, remote)
    original = d.publisher.journal.reserve

    def late(*args):
        c.jobs.finish(value.effect_id, error="publication_policy_superseded", permanent=True)
        return original(*args)

    d.publisher.journal.reserve = late
    assert d.once()
    assert status(c)["status"] == "blocked" and remote.posts == 0
    with pytest.raises(EffectError, match="publication_job_not_publishable"):
        dispatcher(c, remote).authorize(value.effect_id, True)
    assert not dispatcher(c, remote).once()


def test_disabled_and_emergency_stop_deny_all_remote_calls(case):
    c = case
    value = accepted(c)
    remote = Remote(value)
    with c.store.transaction() as cur:
        cur.execute("UPDATE repositories SET emergency_stopped_at=clock_timestamp()")
    assert dispatcher(c, remote).once()
    assert status(c)["status"] == "uncertain" and remote.calls == []


def test_cutover_skips_old_sources_and_expiry_never_posts(case):
    c = case
    assert c.backend.record_review(c.review)["ok"]
    provision_publication(
        c.store,
        config(
            accepted_after=(c.f.clock() + timedelta(seconds=1)).isoformat().replace("+00:00", "Z")
        ),
    )
    c.backend.backfill_publications()
    with c.store.transaction() as cur:
        cur.execute("SELECT count(*) FROM publication_jobs")
        assert cur.fetchone()[0] == 0
    provision_publication(c.store, config())
    c.backend.backfill_publications()
    with c.store.transaction() as cur:
        cur.execute("SELECT intent FROM publication_jobs")
        value = CommentIntent(**cur.fetchone()[0])
    c.f.clock.advance(7200)
    remote = Remote(value)
    assert dispatcher(c, remote).once()
    assert status(c)["status"] == "blocked" and remote.calls == []


def test_github_wait_does_not_hold_project_lock(case):
    c = case
    value = accepted(c)
    entered, release = Event(), Event()

    class SlowRemote(Remote):
        def __call__(self, method, url, *args):
            if method == "POST" and not url.endswith("/access_tokens"):
                entered.set()
                assert release.wait(5)
            return super().__call__(method, url, *args)

    remote = SlowRemote(value)
    with ThreadPoolExecutor(max_workers=2) as pool:
        pending = pool.submit(dispatcher(c, remote).once)
        try:
            assert entered.wait(5)
            independent = pool.submit(
                c.fresh().read_publication_context,
                lambda _cur, backend: backend.publication_sources(),
            )
            assert len(independent.result(timeout=2)) == 1
        finally:
            release.set()
        assert pending.result(timeout=5)
    assert status(c)["status"] == "observed" and remote.posts == 1


def test_block_waiting_for_reservation_keeps_uncertain_reconciliation(case):
    c = case
    value = accepted(c)
    journal = PostgresEffectJournal(c.store, reserve_guard=c.jobs.reserve_allowed)
    held, release = Event(), Event()
    real_guard = journal.reserve_guard

    def guard(cur, intent):
        real_guard(cur, intent)
        held.set()
        assert release.wait(5)

    journal.reserve_guard = guard
    with ThreadPoolExecutor(max_workers=2) as pool:
        reserving = pool.submit(journal.reserve, value, "publication:" + value.effect_id)
        try:
            assert held.wait(5)
            blocking = pool.submit(
                c.jobs.finish,
                value.effect_id,
                error="publication_policy_superseded",
                permanent=True,
            )
        finally:
            release.set()
        assert reserving.result(timeout=5).may_post
        blocking.result(timeout=5)
    assert status(c)["status"] == "uncertain"


def test_accepted_review_via_authenticated_asgi_then_unattended_publication(case):
    from agentic_task.auth import CredentialIssuer, CredentialVerifier
    from agentic_task.service import create_app, POLICY_BINDING_FIELDS, RESERVED_REQUEST_FIELDS
    from agentic_task.remote import OPERATION_PATHS
    from tests.test_service import asgi_request

    c = case
    provision_publication(c.store, config())
    key = b"publication-asgi-test-key-32-bytes"

    def clock():
        return c.f.clock().timestamp()

    identity = c.review["_authenticated_actor"]
    token = CredentialIssuer(key, clock=clock).issue(
        organization_id="pilot-org",
        project_id=PROJECT,
        **{
            k: identity[k]
            for k in (
                "human_principal_id",
                "agent_principal_id",
                "delegation_root_id",
                "session_id",
                "credential_id",
                "roles",
            )
        },
        submission_id=c.assignment["submission_id"],
        assignment_id=c.assignment["assignment_id"],
    )
    app = create_app(
        c.backend,
        CredentialVerifier(key, clock=clock),
        organization_id="pilot-org",
        project_id=PROJECT,
        policy_binding={k: v for k, v in c.policy().items() if k in POLICY_BINDING_FIELDS},
        policy_evidence_resolver=c.policy,
        clock=clock,
    )
    body = {k: v for k, v in c.review.items() if k not in RESERVED_REQUEST_FIELDS and k != "roles"}
    body["protocol_version"] = "1.0"
    body["request_id"] = "request-1"
    body["idempotency_key"] = "accepted-via-api"
    result = asgi_request(
        app,
        "POST",
        OPERATION_PATHS["record_review"],
        token=token,
        body=body,
        idempotency_key="accepted-via-api",
    )
    assert result.status == 200 and result.body["ok"], result.body
    c.f.clock.advance(1000)
    with c.store.transaction() as cur:
        cur.execute("SELECT intent FROM publication_jobs")
        value = CommentIntent(**cur.fetchone()[0])
    remote = Remote(value)
    assert dispatcher(c, remote).once()
    assert status(c)["status"] == "observed" and remote.posts == 1
    denied = asgi_request(app, "POST", "/v1/dispatch-comments", token=token, body={})
    assert denied.status in {401, 403, 404}


def test_legacy_review_is_visible_without_poisoning_valid_queue(case):
    c = case
    assert c.f.backend.record_review(c.review)["ok"]
    c.f.submission_verifier.goal_contract = None
    _, submitted = c.f.submit(task_id="legacy", request_id="legacy-submit")
    assert submitted["ok"], submitted
    assignment = c.f.accept(submitted["assignments"][0], request_id="accept-legacy")
    reviewer = c.f.actor(
        assignment["identity"]["principal_id"].removeprefix("agent-"), scoped_assignment=assignment
    )
    result = c.f.backend.record_review(
        {
            **reviewer,
            "request_id": "legacy-review",
            "submission_id": assignment["submission_id"],
            "assignment_id": assignment["assignment_id"],
            "head_sha": SHA["head"],
            "verdict": "approve",
            "checks": ["pytest"],
        }
    )
    assert result["ok"], result
    seed = c.store.latest_snapshot(PROJECT)
    seed["backend"] = c.f.backend.export_state()
    c.store.mutate_snapshot(PROJECT, lambda _: (seed, None))
    provision_publication(c.store, config())
    c.backend.backfill_publications()
    with c.store.transaction() as cur:
        cur.execute("SELECT intent FROM publication_jobs")
        value = CommentIntent(**cur.fetchone()[0])
        excluded = c.jobs.status(cur, assignment["submission_id"])
    assert excluded[0]["status"] == "excluded"
    assert excluded[0]["last_error"] == "legacy_review_without_goal"
    remote = Remote(value)
    assert dispatcher(c, remote).once()
    assert status(c)["status"] == "observed" and remote.posts == 1


def test_activation_and_history_prevent_destructive_downgrade(case):
    import psycopg
    from agentic_task.postgres import _transaction_body

    c = case
    down = _transaction_body((ROOT / "migrations/0007_publication_jobs.down.sql").read_text())
    with c.store.transaction() as cur:
        cur.execute(down)
    assert c.store.apply_migrations(ROOT / "migrations") == [7]
    accepted(c)
    with pytest.raises(psycopg.Error, match="prevents downgrade"), c.store.transaction() as cur:
        cur.execute(down)
    for statement in ("DELETE FROM publication_jobs", "TRUNCATE publication_projects CASCADE"):
        with pytest.raises(psycopg.Error), c.store.transaction() as cur:
            cur.execute(statement)
    assert status(c)["status"] == "pending"


def test_policy_expiring_during_context_wait_denies_external_io(case, monkeypatch):
    c = case
    value = accepted(c)
    remote = Remote(value)
    d = dispatcher(c, remote)
    real = d.backend.read_publication_context

    def delayed(reader):
        result = real(reader)
        c.f.clock.advance(301)
        return result

    monkeypatch.setattr(d.backend, "read_publication_context", delayed)
    assert d.once()
    assert status(c)["last_error"] == "publication_policy_unavailable" and remote.calls == []


def test_stop_while_waiting_for_job_lock_does_not_arm_or_lose_work(case, monkeypatch):
    c = case
    value = accepted(c)
    preflight, returned, reserving = Event(), Event(), Event()
    stopping = Event()

    class PausedRemote(Remote):
        def __call__(self, method, url, *args):
            result = super().__call__(method, url, *args)
            if "/pulls/" in url and not preflight.is_set():
                preflight.set()
                assert returned.wait(5)
            return result

    remote = PausedRemote(value)
    d = dispatcher(c, remote)
    d.stopped = stopping.is_set
    real = d.jobs.reserve_allowed

    def waiting(cur, intent):
        reserving.set()
        real(cur, intent)

    monkeypatch.setattr(d.jobs, "reserve_allowed", waiting)
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(d.once)
        try:
            assert preflight.wait(5)
            with c.store.transaction() as cur:
                cur.execute("SELECT effect_id FROM publication_jobs FOR UPDATE")
                returned.set()
                assert reserving.wait(5)
                stopping.set()
        finally:
            returned.set()
        assert pending.result(timeout=5)
    assert remote.posts == 0 and d.publisher.journal.find(value) is None
    stopping.clear()
    retry_now(c)
    assert dispatcher(c, remote).once()
    assert status(c)["status"] == "observed" and remote.posts == 1
