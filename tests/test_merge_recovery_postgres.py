"""Durable merge recovery through real PostgreSQL transactions."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json
import os
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit
from uuid import uuid4

import pytest

from agentic_task import coordination, governance_backend, pilot_service as pilot
from agentic_task.github_integration import HistoricalMergeObservation
from agentic_task.merge_recovery import (
    MergeRecoveryConfig,
    MergeRecoveryDispatcher,
    MergeRecoveryError,
    MergeRecoveryRegistry,
    provision_merge_recovery,
)
from agentic_task.postgres import PostgresStore
from tests.test_governance_backend import (
    Fixture,
    FakeDeliveryGateway,
    PROJECT,
    SHA,
    authorize_merge,
    reach_integration,
    record_merge,
)


DSN = os.environ.get("AGENTIC_TEST_POSTGRES_DSN")
pytestmark = pytest.mark.skipif(not DSN, reason="AGENTIC_TEST_POSTGRES_DSN not configured")
ROOT = Path(__file__).parents[1]


class JournalGateway:
    def __init__(self, delegate, registry: MergeRecoveryRegistry, verifier) -> None:
        self.delegate = delegate
        self.registry = registry
        self.verifier = verifier

    def __getattr__(self, name):
        return getattr(self.delegate, name)

    def verify_submission(self, request):
        return self.verifier.verify_submission(request)

    def merge(self, request):
        attempt = self.registry.arm(request)
        if not attempt.may_execute:
            raise RuntimeError("existing merge attempt requires observation")
        self.registry.require_execution_authority(attempt)
        request.pre_cas_guard()
        result = self.delegate.merge(request)
        self.registry.mark_returned(attempt)
        return result


class Observer:
    def __init__(self, merged_at: str, observed_at: str) -> None:
        self.merged_at = merged_at
        self.observed_at = observed_at
        self.calls = 0
        self.mutations = 0

    def observe_merge(self, *, project_id, subject, guard):
        assert project_id == PROJECT
        for _ in range(3):
            guard()
        self.calls += 1
        return HistoricalMergeObservation(subject, self.merged_at, self.observed_at)


@pytest.fixture(params=[False, True], ids=["snapshot", "indexed"])
def case(monkeypatch, request):
    import psycopg
    from psycopg import sql

    fixture = Fixture()
    monkeypatch.setattr(governance_backend, "_utc_now", fixture.clock)
    monkeypatch.setattr(coordination, "_utc_now", fixture.clock)
    catalog = pilot.PilotCatalog(
        raw_hash="merge-recovery-fixture",
        clones=(),
        coordination_identities=(),
        human_principals={
            identity.principal_id: "human-" + name for name, identity in fixture.identities.items()
        },
        principals=fixture.backend._principal_catalog,
        workers=(),
        allowed_model_families=frozenset(),
    )
    name = "merge_recovery_" + uuid4().hex
    with psycopg.connect(DSN, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    dsn = urlsplit(DSN)._replace(path="/" + name).geturl()
    try:
        store = PostgresStore(dsn)
        store.apply_migrations(ROOT / "migrations")
        with store.transaction() as cursor:
            cursor.execute("INSERT INTO organizations(id,name) VALUES ('pilot-org','Fixture')")
            cursor.execute(
                "INSERT INTO repositories(project_id,organization_id,canonical_remote,"
                "git_host_repository_id,service_identity,target_branch,enabled,"
                "active_policy_commit,active_policy_hash,policy_version) "
                "VALUES (%s,'pilot-org',%s,%s,'governance-pilot-service','main',true,%s,%s,'1')",
                (
                    PROJECT,
                    pilot.BOOTSTRAP_CANONICAL_REMOTE,
                    pilot.EXPECTED_GIT_HOST_REPOSITORY_ID,
                    SHA["policy"],
                    "2" * 64,
                ),
            )
        base_factory = pilot.GovernanceBackendFactory(
            catalog,
            b"approval-selection-secret-0000000",
            assignment_credential_issuer=fixture.issuer,
            git_host_gateway=fixture.gateway,
            monitor_signal_gateway=fixture.gateway,
            worker_attestation_verifier=fixture.worker_attestor,
            delivery_gateway=FakeDeliveryGateway(),
            active_binding_signing_key=fixture.active_binding_key,
            autonomous_watcher_principals=("agent-proposer", "agent-correct"),
            canonical_remote=pilot.BOOTSTRAP_CANONICAL_REMOTE,
        )
        seed = {
            "state_version": "2",
            "worker_catalog_hash": catalog.raw_hash,
            "repository_binding_hash": base_factory.repository_binding_hash,
            "backend": fixture.backend.export_state(),
        }
        store.mutate_snapshot(PROJECT, lambda _: (seed, None))
        recovery_config = MergeRecoveryConfig(
            project_id=PROJECT,
            service_identity="governance-pilot-service",
            owner="TobiasEdman",
            repository="example-consumer",
            repository_id=int(pilot.EXPECTED_GIT_HOST_REPOSITORY_ID),
            repository_node_id="R_exampleConsumerPilot",
            target_branch="main",
            integration_app_id=4242,
            authorized_after="2026-08-21T00:00:00Z",
            enabled=True,
        )
        provision_merge_recovery(store, recovery_config)
        registry = MergeRecoveryRegistry(PostgresStore(dsn), PROJECT, clock=fixture.clock)
        gateway = JournalGateway(fixture.gateway, registry, fixture.submission_verifier)
        factory = pilot.GovernanceBackendFactory(
            catalog,
            b"approval-selection-secret-0000000",
            assignment_credential_issuer=fixture.issuer,
            git_host_gateway=gateway,
            monitor_signal_gateway=gateway,
            worker_attestation_verifier=fixture.worker_attestor,
            delivery_gateway=FakeDeliveryGateway(),
            active_binding_signing_key=fixture.active_binding_key,
            autonomous_watcher_principals=("agent-proposer", "agent-correct"),
            canonical_remote=pilot.BOOTSTRAP_CANONICAL_REMOTE,
        )

        def fresh():
            recovery = MergeRecoveryRegistry(PostgresStore(dsn), PROJECT, clock=fixture.clock)
            return pilot.PostgresSnapshotBackend(
                PostgresStore(dsn),
                PROJECT,
                factory,
                indexed_sessions=request.param,
                merge_recovery=recovery,
            )

        fixture.backend = fresh()
        fixture.prove_runtime_watchers()
        yield SimpleNamespace(
            fixture=fixture,
            store=store,
            dsn=dsn,
            registry=registry,
            config=recovery_config,
            fresh=fresh,
        )
    finally:
        with psycopg.connect(DSN, autocommit=True) as admin:
            admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))


def policy(case):
    now = int(case.fixture.clock().timestamp())
    return {
        **case.fixture.policy(),
        "integration_app_id": 4242,
        "verified_at": now,
        "expires_at": now + 300,
    }


def recover(case):
    observer = Observer(
        "2026-08-21T12:00:30Z",
        case.fixture.clock().isoformat().replace("+00:00", "Z"),
    )
    dispatcher = MergeRecoveryDispatcher(
        MergeRecoveryRegistry(PostgresStore(case.dsn), PROJECT, clock=case.fixture.clock),
        case.fresh(),
        observer,
        lambda: policy(case),
        clock=case.fixture.clock,
    )
    assert dispatcher.once()
    return observer


@pytest.mark.parametrize("failure", ["lost_response", "outer_rollback"])
def test_effect_survives_failure_expiry_and_restart(case, failure) -> None:
    fixture = case.fixture
    submission_id, _, integration = reach_integration(fixture)
    authorized = authorize_merge(fixture, submission_id, integration)
    if failure == "lost_response":
        fixture.gateway.lose_first_merge_response = True
        failed = record_merge(
            fixture, submission_id, integration, authorized, request_id="lost-effect"
        )
        assert failed["error"]["code"] == "git_host_unavailable"
    else:
        fixture.backend._publications.materialize = lambda *_: (_ for _ in ()).throw(
            RuntimeError("rollback after effect")
        )
        with pytest.raises(RuntimeError, match="rollback after effect"):
            record_merge(
                fixture, submission_id, integration, authorized, request_id="rolled-back-effect"
            )
    assert fixture.gateway.remote_merge_applied is True
    with case.store.transaction() as cursor:
        cursor.execute(
            "SELECT status FROM merge_effect_attempts WHERE project_id=%s",
            (PROJECT,),
        )
        assert cursor.fetchone()[0] == ("armed" if failure == "lost_response" else "returned")
    fixture.clock.advance(360)

    observer = recover(case)

    assert observer.calls == 1 and observer.mutations == 0
    restarted = case.fresh()
    status = restarted.approval_status(
        {**fixture.actor("proposer"), "submission_id": submission_id}
    )
    assert status["ok"] is True
    assert status["state"] == "monitoring"
    assert status["merge_recovery"][0]["status"] == "settled"
    assert status["merge_recovery"][0]["next_action"] == "monitor_recorded_merge"
    merge = restarted.read_publication_context(
        lambda _cursor, backend: backend._approval.merge_record(submission_id)
    )
    assert merge.merged_at.isoformat() == "2026-08-21T12:00:30+00:00"


def test_settlement_rechecks_policy_inside_project_transaction(case) -> None:
    fixture = case.fixture
    submission_id, _, integration = reach_integration(fixture)
    authorized = authorize_merge(fixture, submission_id, integration)
    fixture.gateway.lose_first_merge_response = True
    failed = record_merge(
        fixture,
        submission_id,
        integration,
        authorized,
        request_id="lost-before-policy-race",
    )
    assert failed["error"]["code"] == "git_host_unavailable"
    delegate = case.fresh()

    class PolicyRaceBackend:
        def read_publication_context(self, reader):
            return delegate.read_publication_context(reader)

        def settle_merge_recovery(self, *args, **kwargs):
            with case.store.transaction() as cursor:
                cursor.execute(
                    "UPDATE repositories SET active_policy_hash=%s WHERE project_id=%s",
                    ("f" * 64, PROJECT),
                )
            return delegate.settle_merge_recovery(*args, **kwargs)

    observer = Observer(
        "2026-08-21T12:00:30Z",
        "2026-08-21T12:00:31Z",
    )
    dispatcher = MergeRecoveryDispatcher(
        MergeRecoveryRegistry(PostgresStore(case.dsn), PROJECT, clock=fixture.clock),
        PolicyRaceBackend(),
        observer,
        lambda: policy(case),
        clock=fixture.clock,
    )

    assert dispatcher.once()
    assert observer.calls == 1
    with case.store.transaction() as cursor:
        cursor.execute(
            "SELECT status,last_error FROM merge_effect_attempts WHERE project_id=%s",
            (PROJECT,),
        )
        assert cursor.fetchone() == ("observed", "merge_recovery_authority_changed")
    merge = delegate.read_publication_context(
        lambda _cursor, backend: backend._approval.merge_record(submission_id)
    )
    assert merge is None


def test_concurrent_admission_has_one_mutation_fence(case) -> None:
    fixture = case.fixture
    submission_id, _, integration = reach_integration(fixture)
    authorize_merge(fixture, submission_id, integration)
    source = fixture.backend.read_publication_context(
        lambda _cursor, backend: backend.merge_effect_sources()[0]
    )
    authorization = source["authorization"]
    submission = source["submission"]
    current = fixture.backend.read_publication_context(
        lambda _cursor, backend: backend._approval.submission(submission_id)
    )
    authority = json.loads(dict(current.trusted_context)["claim_authority_json"])
    from agentic_task.governance_backend import MergeExecutionRequest

    request = MergeExecutionRequest(
        candidate_id=authorization["candidate_id"],
        repository_id=submission["repository_id"],
        target_branch=submission["target_branch"],
        head_sha=authorization["head_sha"],
        target_sha=authorization["target_sha"],
        prospective_merge_sha=authorization["prospective_merge_sha"],
        prospective_tree_sha=authorization["prospective_tree_sha"],
        staging_ref=authorization["staging_ref"],
        authorization_id=source["authorization_id"],
        goal_sha256=authorization["goal_sha256"],
        policy_version=authorization["policy_version"],
        policy_commit=authorization["policy_commit"],
        policy_hash=authorization["policy_hash"],
        required_ci_sha256=authorization["required_ci_sha256"],
        required_check_apps=tuple(map(tuple, authorization["required_check_apps"])),
        successful_check_results=tuple(map(tuple, authorization["successful_check_results"])),
        pull_request_number=authorization["pull_request_number"],
        pull_request_node_id=authorization["pull_request_node_id"],
        reviewer_system_policy_version=authorization["reviewer_system_policy_version"],
        reviewer_system_policy_sha256=authorization["reviewer_system_policy_sha256"],
        task_id=authorization["task_id"],
        coordination_metadata_paths=tuple(authorization["coordination_metadata_paths"]),
        claim_authority=authority,
        claim_authority_sha256=authorization["claim_authority_sha256"],
        submission_kind=authorization["submission_kind"],
    )

    def arm(_):
        return MergeRecoveryRegistry(
            PostgresStore(case.dsn), PROJECT, clock=case.fixture.clock
        ).arm(request)

    with ThreadPoolExecutor(max_workers=2) as pool:
        attempts = list(pool.map(arm, range(2)))
    assert sorted(attempt.may_execute for attempt in attempts) == [False, True]
    assert len({attempt.fence for attempt in attempts}) == 1
    assert all(attempt.subject == attempts[0].subject for attempt in attempts)
    fixture.clock.advance(301)
    with pytest.raises(MergeRecoveryError, match="merge_execution_authority_changed"):
        case.registry.require_execution_authority(attempts[0])


def test_provisioning_cannot_retarget_repository_after_activation(case) -> None:
    provision_merge_recovery(case.store, replace(case.config, enabled=False))
    with pytest.raises(Exception, match="merge_recovery_config_immutable"):
        provision_merge_recovery(case.store, replace(case.config, repository="elsewhere"))
