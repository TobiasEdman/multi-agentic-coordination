"""Assignment responsibility and delivery commit together in real PostgreSQL."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import pytest

from agentic_task import governance_backend, coordination, pilot_service as pilot
from agentic_task.postgres import PostgresStore
from tests.test_assignment_delivery import actor, selector, review_fixture
from tests.test_governance_backend import PROJECT, SHA, assert_error

DSN = os.environ.get("AGENTIC_TEST_POSTGRES_DSN")
pytestmark = pytest.mark.skipif(not DSN, reason="AGENTIC_TEST_POSTGRES_DSN not configured")


@pytest.mark.parametrize("indexed", [False, True])
def test_atomic_materialization_replay_rollback_and_fresh_service(monkeypatch, indexed):
    import psycopg
    from psycopg import sql

    f, assignment = review_fixture()
    monkeypatch.setattr(governance_backend, "_utc_now", f.clock)
    monkeypatch.setattr(coordination, "_utc_now", f.clock)
    catalog = pilot.PilotCatalog(
        raw_hash="assignment-delivery-test",
        clones=(),
        coordination_identities=(),
        human_principals={
            value.principal_id: "human-" + key for key, value in f.identities.items()
        },
        principals=f.backend._principal_catalog,
        workers=(),
        allowed_model_families=frozenset(),
    )

    def factory():
        return pilot.GovernanceBackendFactory(
            catalog,
            b"approval-selection-secret-0000000",
            assignment_credential_issuer=pilot.assignment_credential_issuer(
                b"assignment-delivery-postgres-signing-32-bytes", catalog
            ),
            git_host_gateway=f.gateway,
            worker_attestation_verifier=f.worker_attestor,
            active_binding_signing_key=f.active_binding_key,
            autonomous_watcher_principals=("agent-proposer", "agent-correct"),
            canonical_remote=pilot.BOOTSTRAP_CANONICAL_REMOTE,
        )

    initial_factory = factory()
    database = "agentic_assignment_" + uuid4().hex
    with psycopg.connect(DSN, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(database)))
    dsn = urlsplit(DSN)._replace(path="/" + database).geturl()
    try:
        store = PostgresStore(dsn)
        store.apply_migrations(Path(__file__).parents[1] / "migrations")
        with store.transaction() as cursor:
            cursor.execute(
                "INSERT INTO organizations(id,name) VALUES ('assignment-test','Assignment test')"
            )
            cursor.execute(
                "INSERT INTO repositories(project_id,organization_id,canonical_remote,service_identity,"
                "target_branch,enabled) VALUES (%s,'assignment-test',%s,'fixture','main',true)",
                (PROJECT, pilot.BOOTSTRAP_CANONICAL_REMOTE),
            )
        state = {
            "state_version": "2",
            "worker_catalog_hash": catalog.raw_hash,
            "repository_binding_hash": initial_factory.repository_binding_hash,
            "backend": f.backend.export_state(),
        }
        store.mutate_snapshot(PROJECT, lambda _: (state, None))
        backend = pilot.PostgresSnapshotBackend(
            store, PROJECT, initial_factory, indexed_sessions=indexed
        )
        request = {**actor(f, assignment), "assignment_delivery": True, "limit": 1}

        # Abort after production materialization but before the DB commit.
        def rollback(snapshot):
            transient = initial_factory.restore(snapshot["backend"])
            response = transient.read_deliveries({**request, "request_id": "rolled-back-poll"})
            assert response["ok"] and len(response["deliveries"]) == 1
            snapshot["backend"] = transient.export_state()
            raise RuntimeError("injected rollback")

        with pytest.raises(RuntimeError, match="injected rollback"):
            store.mutate_snapshot(PROJECT, rollback)
        assert store.latest_snapshot(PROJECT) == state

        def poll(_):
            independent = pilot.PostgresSnapshotBackend(
                PostgresStore(dsn), PROJECT, initial_factory, indexed_sessions=indexed
            )
            result = independent.read_deliveries({**request, "request_id": "poll-" + uuid4().hex})
            assert result["ok"], result
            assert len(result["deliveries"]) == 1
            return result["deliveries"][0]

        with ThreadPoolExecutor(max_workers=4) as executor:
            received = list(executor.map(poll, range(4)))
        assert len({item["delivery_id"] for item in received}) == 1
        delivery = received[0]
        accepted_request = {
            **f.accept_request(assignment, "accept-initial"),
            **selector(delivery),
        }
        initial = backend.assignment_accept(accepted_request)
        assert initial["ok"], initial
        for attempt in range(5):
            f.clock.advance(1)
            restarted = pilot.PostgresSnapshotBackend(
                PostgresStore(dsn), PROJECT, factory(), indexed_sessions=indexed
            )
            response = restarted.assignment_accept(
                {**accepted_request, "request_id": f"restart-{attempt}"}
            )
            assert response["ok"], response
            assert response["credential"] == initial["credential"]
            assert response["acceptance"] == initial["acceptance"]
            denied = restarted.acknowledge_delivery(
                {
                    **actor(f, assignment),
                    **selector(delivery),
                    "request_id": f"early-ack-{attempt}",
                }
            )
            assert_error(denied, "assignment_work_pending")
        final = restarted.approval_status(
            {
                **actor(f, assignment),
                "submission_id": assignment["submission_id"],
            }
        )
        assert final["ok"] and len(final["assignment_obligations"]) == 1
        assert final["assignment_obligations"][0]["delivery_ids"] == [delivery["delivery_id"]]
        current_assignment = initial["assignment"]
        name = assignment["identity"]["principal_id"].removeprefix("agent-")
        reviewed = restarted.record_review(
            {
                **f.actor(name, scoped_assignment=current_assignment),
                "request_id": "review-after-restarts",
                "submission_id": assignment["submission_id"],
                "assignment_id": assignment["assignment_id"],
                "head_sha": SHA["head"],
                "verdict": "approve",
                "checks": ["pytest"],
                "review_evidence": ["verified fixture review"],
                "goal_acknowledgement": f.goal_review_ack(
                    assignment["submission_id"], head_sha=SHA["head"], verdict="approve"
                ),
            }
        )
        assert reviewed["ok"], reviewed
        integration = next(
            item for item in reviewed["assignments"] if item["purpose"] == "integration"
        )
        disposition = restarted.assignment_next(
            {
                **actor(f, assignment),
                **selector(delivery),
                "request_id": "resolve-reviewed",
                "include_accepted": True,
                "resume_merge": True,
            }
        )
        assert (
            disposition["ok"]
            and disposition["delivery_resolution"]["outcome"] == "no_longer_actionable"
        )
        ack = {**actor(f, assignment), **selector(delivery), "request_id": "final-ack"}
        assert restarted.acknowledge_delivery(ack)["ok"]
        again = pilot.PostgresSnapshotBackend(
            PostgresStore(dsn), PROJECT, factory(), indexed_sessions=indexed
        )
        assert again.acknowledge_delivery(ack)["ok"]
        successor = again.read_deliveries({**request, "request_id": "successor"})
        assert successor["ok"] and len(successor["deliveries"]) == 1
        exact = again.assignment_next(
            {**actor(f, assignment), **selector(successor["deliveries"][0]), "resume_merge": True}
        )
        assert exact["assignment"]["assignment_id"] == integration["assignment_id"]
    finally:
        with psycopg.connect(DSN, autocommit=True) as admin:
            admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(database)))
