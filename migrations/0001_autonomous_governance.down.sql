BEGIN;
DROP TABLE IF EXISTS audit_events, coordination_snapshots, idempotency_records, reverts, merge_results,
    merge_authorizations, quorum_decisions, adjudications, review_attestations,
    review_assignments, submissions, handoffs, messages, claim_paths, claims,
    tasks, sessions, worker_registrations, credentials, agent_principals, repository_clones,
    operator_authorizations,
    repositories, devices, memberships, human_principals, organizations CASCADE;
DROP FUNCTION IF EXISTS reject_immutable_change();
DELETE FROM schema_migrations WHERE version = 1;
COMMIT;
