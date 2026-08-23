from pathlib import Path


ROOT = Path(__file__).parents[1]
MIGRATION = (ROOT / "migrations/0001_autonomous_governance.sql").read_text()
DOWN = (ROOT / "migrations/0001_autonomous_governance.down.sql").read_text()
RUNTIME_GRANTS = (ROOT / "migrations/0002_runtime_role_privileges.sql").read_text()
RUNTIME_DOWN = (ROOT / "migrations/0002_runtime_role_privileges.down.sql").read_text()
REBIND = (ROOT / "migrations/0003_repository_identity_rebind.sql").read_text()
REBIND_DOWN = (ROOT / "migrations/0003_repository_identity_rebind.down.sql").read_text()


def test_migration_covers_authoritative_state() -> None:
    required_tables = {
        "organizations",
        "human_principals",
        "memberships",
        "devices",
        "repositories",
        "repository_clones",
        "agent_principals",
        "credentials",
        "worker_registrations",
        "sessions",
        "tasks",
        "claims",
        "claim_paths",
        "messages",
        "handoffs",
        "submissions",
        "review_assignments",
        "review_attestations",
        "adjudications",
        "quorum_decisions",
        "merge_authorizations",
        "merge_results",
        "reverts",
        "idempotency_records",
        "audit_events",
        "operator_authorizations",
        "coordination_snapshots",
    }
    for table in required_tables:
        assert f"CREATE TABLE {table}" in MIGRATION


def test_authority_records_have_immutable_or_single_use_guards() -> None:
    assert "audit_events_immutable" in MIGRATION
    assert "attestations_immutable" in MIGRATION
    assert "handoffs_immutable" in MIGRATION
    assert "coordination_snapshots_immutable" in MIGRATION
    assert "one_live_claim_per_task" in MIGRATION
    assert "one_live_merge_authorization" in MIGRATION
    assert "UNIQUE (submission_id, agent_principal_id)" in MIGRATION
    assert "UNIQUE (submission_id, delegation_root_id)" in MIGRATION
    assert "scope_hash text NOT NULL" in MIGRATION
    assert "worktree_id text NOT NULL" in MIGRATION


def test_migration_has_forward_recovery_and_downgrade_pair() -> None:
    assert "INSERT INTO schema_migrations(version) VALUES (1)" in MIGRATION
    assert "DELETE FROM schema_migrations WHERE version = 1" in DOWN


def test_runtime_role_has_only_service_data_privileges() -> None:
    assert "REVOKE ALL ON ALL TABLES IN SCHEMA public FROM agentic_runtime" in RUNTIME_GRANTS
    assert "GRANT INSERT ON coordination_snapshots TO agentic_runtime" in RUNTIME_GRANTS
    assert "GRANT SELECT ON" in RUNTIME_GRANTS
    assert "audit_events" in RUNTIME_GRANTS
    assert "GRANT UPDATE" not in RUNTIME_GRANTS
    assert "GRANT DELETE" not in RUNTIME_GRANTS
    assert "INSERT INTO schema_migrations(version) VALUES (2)" in RUNTIME_GRANTS
    assert "DELETE FROM schema_migrations WHERE version = 2" in RUNTIME_DOWN


def test_repository_rebind_operation_has_forward_and_down_migration() -> None:
    assert "'pilot.repository.rebind'" in REBIND
    assert "INSERT INTO schema_migrations(version) VALUES (3)" in REBIND
    assert "'pilot.repository.rebind'" not in REBIND_DOWN
    assert "DELETE FROM schema_migrations WHERE version = 3" in REBIND_DOWN
