"""Actual independent PostgreSQL commits with simulated GitHub HTTPS effects."""

from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace
import os
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import pytest

from agentic_task.github_effects import (
    CommentIntent,
    EffectError,
    GitHubCommentPublisher,
    PostgresEffectJournal,
)
from agentic_task.github_integration import GitHubError
from agentic_task.postgres import PostgresStore
from tests.test_github_app import make_transport
from tests.test_github_effects import GitHub, intent, request, observation

DSN = os.environ.get("AGENTIC_TEST_POSTGRES_DSN")
pytestmark = pytest.mark.skipif(not DSN, reason="AGENTIC_TEST_POSTGRES_DSN not configured")


@pytest.fixture
def database():
    import psycopg
    from psycopg import sql

    name = "agentic_effect_" + uuid4().hex
    with psycopg.connect(DSN, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    dsn = urlsplit(DSN)._replace(path="/" + name).geturl()
    try:
        store = PostgresStore(dsn)
        store.apply_migrations(Path(__file__).parents[1] / "migrations")
        with store.transaction() as cur:
            cur.execute("INSERT INTO organizations(id,name) VALUES ('effect-test','Effect test')")
            cur.execute(
                "INSERT INTO repositories(project_id,organization_id,canonical_remote,service_identity,"
                "target_branch,enabled) VALUES ('example-consumer','effect-test',"
                "'https://github.com/TobiasEdman/example-consumer.git','fixture','main',true)"
            )
        yield store, dsn
    finally:
        with psycopg.connect(DSN, autocommit=True) as admin:
            admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))


def component(store, remote, value):
    # The later production resolver is deliberately not simulated by accepting
    # request bodies: select only the separately committed immutable source.
    def committed(req):
        snapshot = store.latest_snapshot(req.project_id)
        if snapshot is None or snapshot.get("intent") != asdict(value):
            raise EffectError("committed_authority_required")
        return CommentIntent(**snapshot["intent"])

    return GitHubCommentPublisher(
        make_transport(remote, access_profile="effect-comment"),
        PostgresEffectJournal(store),
        committed,
    )


def test_external_success_survives_outer_snapshot_rollback(database):
    store, dsn = database
    value = intent()
    remote = GitHub(value)
    req = request(value)
    original = {"intent": asdict(value), "deliveries": []}
    store.mutate_snapshot(value.project_id, lambda _: (original, None))
    publisher = component(store, remote, value)

    def rollback(snapshot):
        # mutate_snapshot holds the real project advisory lock here; the
        # publisher's journal uses a different connection and does not deadlock.
        submitted = publisher.submit(req)
        assert submitted.artifact_id == "19"
        snapshot["deliveries"].append(req.delivery_id)
        raise RuntimeError("rollback after external effect")

    with pytest.raises(RuntimeError, match="rollback after external effect"):
        store.mutate_snapshot(value.project_id, rollback)
    assert store.latest_snapshot(value.project_id) == original
    fresh = component(PostgresStore(dsn), remote, value)
    result = fresh.submit(request(value))
    assert fresh.observe(observation(req, result)).artifact_id == "19"
    assert remote.posts == 1
    assert fresh.journal.lookup(req.project_id, req.delivery_id).state == "observed"


def test_uncommitted_source_is_not_publishable(database):
    store, dsn = database
    value = intent()
    remote = GitHub(value)
    publisher = component(store, remote, value)

    def uncommitted(snapshot):
        with pytest.raises(EffectError, match="committed_authority_required"):
            publisher.submit(request(value))
        return {"intent": asdict(value)}, None

    store.mutate_snapshot(value.project_id, uncommitted)
    assert remote.posts == 0
    with store.transaction() as cur:
        cur.execute("SELECT count(*) FROM external_effect_attempts")
        assert cur.fetchone()[0] == 0


def test_concurrent_factories_and_new_envelopes_have_one_post(database):
    store, dsn = database
    value = intent()
    remote = GitHub(value)
    store.mutate_snapshot(value.project_id, lambda _: ({"intent": asdict(value)}, None))

    def attempt(_):
        publisher = component(PostgresStore(dsn), remote, value)
        try:
            publisher.submit(request(value))
        except EffectError as exc:
            assert exc.code == "effect_outcome_uncertain"

    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(attempt, range(6)))
    assert remote.posts == 1
    with store.transaction() as cur:
        cur.execute("SELECT count(*) FROM external_effect_attempts")
        assert cur.fetchone()[0] == 1
        cur.execute("SELECT count(*) FROM external_effect_deliveries")
        assert cur.fetchone()[0] == 6
    assert component(PostgresStore(dsn), remote, value).submit(request(value)).artifact_id == "19"
    assert remote.posts == 1


@pytest.mark.parametrize(
    "window", ["reserve_commit", "post_response", "result_commit", "before_post"]
)
def test_crash_windows_preserve_uncertainty_across_new_connections(database, window):
    store, dsn = database
    value = intent()
    remote = GitHub(value)
    req = request(value)
    store.mutate_snapshot(value.project_id, lambda _: ({"intent": asdict(value)}, None))

    class AmbiguousCommitStore(PostgresStore):
        fail = False

        @contextmanager
        def transaction(self):
            with super().transaction() as cur:
                yield cur
            if self.fail:
                self.fail = False
                raise RuntimeError("commit succeeded but receipt lost")

    journal_store = AmbiguousCommitStore(dsn)
    publisher = component(store, remote, value)
    publisher.journal = PostgresEffectJournal(journal_store)
    if window == "reserve_commit":
        # Trigger the ambiguous commit in reserve, after its earlier read-only lookup.
        original = publisher.journal.reserve

        def reserve(*args):
            journal_store.fail = True
            return original(*args)

        publisher.journal.reserve = reserve
    elif window == "post_response":
        remote.lose_response = True
    elif window == "result_commit":
        original = publisher.journal.record

        def record(*args, **kwargs):
            journal_store.fail = True
            return original(*args, **kwargs)

        publisher.journal.record = record
    else:
        publisher.journal.reserve(value, req.delivery_id)
    if window != "before_post":
        with pytest.raises((RuntimeError, GitHubError)):
            publisher.submit(req)
    fresh = component(PostgresStore(dsn), remote, value)
    remote.hidden = True
    # Known result IDs may immediately verify by GET even when list is delayed.
    if window == "result_commit":
        assert fresh.submit(request(value)).artifact_id == "19"
    else:
        with pytest.raises(EffectError, match="effect_outcome_uncertain"):
            fresh.submit(request(value))
    expected = 1 if window in {"post_response", "result_commit"} else 0
    assert remote.posts == expected
    remote.hidden = False
    if expected:
        assert fresh.submit(request(value)).artifact_id == "19"
    assert remote.posts == expected


def test_intent_delivery_fences_database_privileges_and_downgrade(database):
    import psycopg

    store, dsn = database
    value = intent()
    journal = PostgresEffectJournal(store)
    first = journal.reserve(value, "delivery-1")
    assert first.may_post
    assert not journal.reserve(value, "delivery-2").may_post
    with pytest.raises(EffectError, match="effect_intent_conflict"):
        journal.reserve(replace(value, content="changed"), "delivery-3")
    with pytest.raises(EffectError, match="effect_delivery_conflict"):
        journal.reserve(replace(value, attestation_id="different"), "delivery-1")
    with pytest.raises(EffectError, match="effect_completion_conflict"):
        journal.record(replace(first, fence="a" * 32), "19", "COMMENT_node_19", observed=True)
    journal.record(first, "19", "COMMENT_node_19", observed=True)
    with pytest.raises(EffectError, match="effect_completion_conflict"):
        journal.record(first, "20", "COMMENT_node_20", observed=True)
    for statement in (
        "DELETE FROM external_effect_attempts",
        "TRUNCATE external_effect_attempts CASCADE",
        "UPDATE external_effect_deliveries SET effect_id='another'",
        "UPDATE external_effect_attempts SET intent_sha256=repeat('a',64)",
        "UPDATE external_effect_attempts SET state='submitted'",
    ):
        with pytest.raises(psycopg.Error):
            with store.transaction() as cur:
                cur.execute("SET LOCAL ROLE agentic_runtime")
                cur.execute(statement)
    migration = (
        Path(__file__).parents[1] / "migrations/0006_external_effect_attempts.down.sql"
    ).read_text()
    with pytest.raises(psycopg.Error, match="history cannot be discarded"):
        with store.transaction() as cur:
            cur.execute(migration.replace("BEGIN;", "").replace("COMMIT;", ""))
    assert journal.lookup(value.project_id, "delivery-1").state == "observed"


def test_real_runtime_role_passes_startup_and_can_only_append_valid_effect_history(database):
    import psycopg
    from agentic_task.pilot_service import require_runtime_database_privileges

    store, dsn = database

    def runtime_connection(url):
        connection = psycopg.connect(url)
        connection.execute("SET ROLE agentic_runtime")
        return connection

    runtime_store = PostgresStore(dsn, connect=runtime_connection)
    require_runtime_database_privileges(runtime_store)
    value = intent()
    journal = PostgresEffectJournal(runtime_store)
    attempt = journal.reserve(value, "runtime-delivery")
    assert attempt.may_post
    journal.record(attempt, "19", "COMMENT_node_19", observed=True)
    assert journal.lookup(value.project_id, "runtime-delivery").state == "observed"
    assert not journal.reserve(value, "runtime-new-delivery").may_post
    # Even the migration owner cannot accidentally erase armed history.
    for query in (
        "DELETE FROM external_effect_attempts",
        "TRUNCATE external_effect_attempts CASCADE",
    ):
        with pytest.raises(psycopg.Error, match="history cannot be removed"):
            with store.transaction() as cur:
                cur.execute(query)


def test_empty_downgrade_fences_concurrent_reservation_before_post_permission(database):
    import threading
    import psycopg

    store, dsn = database
    # Reverse later schema first; its history guards depend on migration 0006.
    from agentic_task.postgres import _transaction_body
    with store.transaction() as cur:
        cur.execute(_transaction_body((Path(__file__).parents[1] / "migrations/0008_merge_effect_attempts.down.sql").read_text()))
        cur.execute(_transaction_body((Path(__file__).parents[1] / "migrations/0007_publication_jobs.down.sql").read_text()))
    value = intent()
    migration = (
        Path(__file__).parents[1] / "migrations/0006_external_effect_attempts.down.sql"
    ).read_text()
    checked, remaining = (
        migration.replace("BEGIN;", "")
        .replace("COMMIT;", "")
        .split("DROP TABLE external_effect_deliveries;", 1)
    )
    # Execute the actual migration through its empty-journal check, then hold
    # its transaction while a publisher on an independent connection arrives.
    with psycopg.connect(dsn) as connection:
        connection.execute(checked)
        started = threading.Event()
        finished = threading.Event()

        def reserve():
            started.set()
            try:
                return PostgresEffectJournal(PostgresStore(dsn)).reserve(value, "racing-delivery")
            finally:
                finished.set()

        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(reserve)
            assert started.wait(2)
            assert not finished.wait(0.2)
            connection.execute("DROP TABLE external_effect_deliveries;" + remaining)
            connection.commit()
            with pytest.raises(psycopg.Error):
                future.result(timeout=3)
    # The publisher never received may_post. A fresh empty schema can be
    # installed; no successful reservation or historical effect was discarded.
    assert store.apply_migrations(Path(__file__).parents[1] / "migrations") == [6, 7, 8]
