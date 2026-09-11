"""Reviewed service process wiring, separate App and bounded shutdown."""

from contextlib import contextmanager
from dataclasses import asdict, replace
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest

from agentic_task import pilot_publication, pilot_service as pilot
from agentic_task.publication import PublicationJobs
from tests.test_publication import config


def keys(tmp_path):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    result = {}
    for field in ("AGENTIC_COMMENT_APP_PRIVATE_KEY_FILE", "AGENTIC_GITHUB_APP_PRIVATE_KEY_FILE"):
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        path = tmp_path / field
        path.write_bytes(
            key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
        )
        path.chmod(0o600)
        result[field] = str(path)
    return {**result, "AGENTIC_GITHUB_APP_ID": "100", "AGENTIC_COMMENT_INSTALLATION_ID": "44"}


class Store:
    @contextmanager
    def transaction(self):
        yield None


def test_builder_uses_only_explicit_active_profile_and_separate_comment_app(tmp_path, monkeypatch):
    env = keys(tmp_path)
    monkeypatch.setattr(PublicationJobs, "config", lambda *_: config())
    dispatcher = pilot_publication.build_dispatcher(env, Store(), object(), lambda: {})
    try:
        assert dispatcher.publisher.transport._access_profile == "effect-comment"
        assert dispatcher.publisher.journal.reserve_guard == dispatcher.reserve_allowed
    finally:
        dispatcher.publisher.transport.close()
    monkeypatch.setattr(PublicationJobs, "config", lambda *_: config(enabled=False))
    with pytest.raises(pilot.ConfigurationError, match="owner-provisioned"):
        pilot_publication.build_dispatcher(env, Store(), object(), lambda: {})
    monkeypatch.setattr(PublicationJobs, "config", lambda *_: config(publisher_app_id=100))
    with pytest.raises(pilot.ConfigurationError, match="separate"):
        pilot_publication.build_dispatcher(env, Store(), object(), lambda: {})
    monkeypatch.setattr(PublicationJobs, "config", lambda *_: config())
    env["AGENTIC_COMMENT_APP_PRIVATE_KEY_FILE"] = env["AGENTIC_GITHUB_APP_PRIVATE_KEY_FILE"]
    with pytest.raises(pilot.ConfigurationError, match="distinct"):
        pilot_publication.build_dispatcher(env, Store(), object(), lambda: {})


def test_service_entrypoint_dispatches_without_starting_http_or_models(monkeypatch):
    marker = object()
    monkeypatch.setenv("AGENTIC_PROCESS_MODE", "dispatch-comments")
    seen = []
    monkeypatch.setattr(
        pilot, "build_application", lambda env: SimpleNamespace(publication_dispatcher=marker)
    )
    monkeypatch.setattr(pilot_publication, "run", lambda dispatcher: seen.append(dispatcher) or 0)
    assert pilot.main() == 0 and seen == [marker]


@pytest.mark.parametrize("fails", [False, True])
def test_process_closes_transport_and_restores_handlers_on_exit(fails):
    import signal

    closed = []

    def cycle():
        if fails:
            raise RuntimeError("private database detail")
        return False

    dispatcher = SimpleNamespace(
        once=cycle,
        publisher=SimpleNamespace(transport=SimpleNamespace(close=lambda: closed.append(True))),
    )
    before = signal.getsignal(signal.SIGTERM)
    assert pilot_publication.run(dispatcher, once=True) == (1 if fails else 0)
    assert closed == [True] and signal.getsignal(signal.SIGTERM) == before


def test_dispatcher_db_waits_are_bounded_without_affecting_service_defaults(tmp_path):
    secret = tmp_path / "db-password"
    secret.write_text("test-only-password-123456")
    env = {"AGENTIC_DB_PASSWORD_FILE": str(secret)}
    assert "connect_timeout" not in pilot.database_dsn(env)
    env["AGENTIC_PROCESS_MODE"] = "dispatch-comments"
    query = parse_qs(urlsplit(pilot.database_dsn(env)).query)
    assert query["connect_timeout"] == ["5"]
    assert query["options"] == ["-c statement_timeout=10000 -c lock_timeout=3000"]


@pytest.mark.parametrize("stopped", [False, True])
def test_production_builder_restarts_publisher_with_expired_or_stopped_workers(
    tmp_path, monkeypatch, stopped
):
    root = Path(__file__).parents[1]
    path = root / "deploy/worker-catalog.example.json"
    catalog = pilot.load_worker_catalog(path, canonical_remote=pilot.BOOTSTRAP_CANONICAL_REMOTE)
    now = int(datetime.now(timezone.utc).timestamp())
    evidence = {
        "organization_id": pilot.EXPECTED_ORGANIZATION_ID,
        "project_id": pilot.EXPECTED_PROJECT_ID,
        "service_identity": pilot.EXPECTED_SERVICE_IDENTITY,
        "canonical_remote": pilot.BOOTSTRAP_CANONICAL_REMOTE,
        "git_host_repository_id": pilot.EXPECTED_GIT_HOST_REPOSITORY_ID,
        "target_branch": "main",
        "policy_version": "1",
        "policy_commit": "a" * 40,
        "policy_hash": "b" * 64,
        "active": True,
        "protected_branch_verified": True,
        "registration_matches": True,
        "verified_at": now,
        "expires_at": now + 300,
    }
    checked_live = []

    class Cursor:
        def execute(self, query, params=()):
            self.query, self.params = query, params

        def fetchone(self):
            if "FROM pg_roles" in self.query:
                return ("agentic_runtime", False, False, False, False, False, True, False)
            if "FROM audit_events" in self.query:
                return (pilot.EXPECTED_ORGANIZATION_ID, {"worker_catalog_hash": catalog.raw_hash})
            if "FROM repository_clones" in self.query:
                clone = next(item for item in catalog.clones if item["clone_id"] == self.params[0])
                return (pilot.EXPECTED_PROJECT_ID, clone["device_id"], clone["worktree_id"])
            if "FROM publication_projects" in self.query:
                return (
                    asdict(replace(config(), service_identity=pilot.EXPECTED_SERVICE_IDENTITY)),
                )
            raise AssertionError(self.query)

        def fetchall(self):
            assert "JOIN credentials" in self.query
            checked_live.append(True)
            p = next(
                p for p in catalog.principal_records if p["agent_principal_id"] == self.params[0]
            )
            scope = {
                "organization_id": pilot.EXPECTED_ORGANIZATION_ID,
                "project_id": pilot.EXPECTED_PROJECT_ID,
                "human_principal_id": p["human_principal_id"],
                "agent_principal_id": p["agent_principal_id"],
                "delegation_root_id": p["delegation_root_id"],
                "session_id": "old-session",
                "credential_id": "old-credential",
                "roles": p["roles"],
            }
            return [
                (
                    pilot.EXPECTED_ORGANIZATION_ID,
                    p["human_principal_id"],
                    p["device_id"],
                    p["delegation_root_id"],
                    p["delegation_lineage"][-1] if p["delegation_lineage"] else None,
                    p["runtime"],
                    p["model_family"],
                    True,
                    None,
                    None,
                    "old-credential",
                    p["human_principal_id"],
                    pilot.EXPECTED_PROJECT_ID,
                    p["delegation_root_id"],
                    "old-session",
                    p["roles"],
                    pilot._canonical_hash(scope),
                    None,
                    stopped,
                    pilot.EXPECTED_PROJECT_ID,
                    p["clone_id"],
                    p["agent_principal_id"],
                    "old-credential",
                    p["runtime"],
                    p["model"],
                    p["roles"],
                    "2026-09-01" if stopped else None,
                )
            ]

    class Database:
        @contextmanager
        def transaction(self):
            yield Cursor()

    env = {
        **keys(tmp_path),
        "AGENTIC_DB_USER": "agentic_runtime",
        "AGENTIC_GITHUB_INSTALLATION_ID": "101",
        "AGENTIC_WORKER_CATALOG_FILE": str(path),
        "AGENTIC_REGISTRATION_FILE": "unused",
        "AGENTIC_POLICY_BUNDLE_FILE": "unused",
    }
    for name in (
        "DB_PASSWORD",
        "SIGNING_KEY",
        "SELECTION_SECRET",
        "POLICY_EVIDENCE_KEY",
        "WORKER_ATTESTATION_KEY",
    ):
        secret = tmp_path / name
        secret.write_text((name + "-test-only-") * 4)
        env["AGENTIC_" + name + "_FILE"] = str(secret)
    monkeypatch.setattr(pilot, "PostgresStore", lambda _: Database())
    monkeypatch.setattr(pilot, "require_runtime_database_privileges", lambda _: None)
    monkeypatch.setattr(pilot, "load_registration", lambda _: {})
    monkeypatch.setattr(
        pilot,
        "require_existing_registration",
        lambda *_: {"enabled": True, "canonical_remote": pilot.BOOTSTRAP_CANONICAL_REMOTE},
    )
    monkeypatch.setattr(pilot, "derive_policy_evidence", lambda *_a, **_k: (evidence, {}))
    monkeypatch.setattr(pilot, "policy_evidence_resolver", lambda *_a, **_k: lambda: evidence)
    monkeypatch.setattr(pilot, "build_worker_attestation_verifier", lambda *_: None)
    with pytest.raises(pilot.ConfigurationError, match="principal differs"):
        pilot.build_application(env)
    assert checked_live == [True]
    checked_live.clear()
    app = pilot.build_application({**env, "AGENTIC_PROCESS_MODE": "dispatch-comments"})
    try:
        assert app.publication_dispatcher.backend._factory.catalog.raw_hash == catalog.raw_hash
        assert checked_live == []
        assert app.publication_dispatcher.publisher.transport._access_profile == "effect-comment"
    finally:
        app.publication_dispatcher.publisher.transport.close()
