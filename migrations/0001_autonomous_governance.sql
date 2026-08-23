BEGIN;

CREATE TABLE IF NOT EXISTS schema_migrations (
    version integer PRIMARY KEY,
    applied_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE TABLE organizations (
    id text PRIMARY KEY,
    name text NOT NULL UNIQUE,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE TABLE human_principals (
    id text PRIMARY KEY,
    organization_id text NOT NULL REFERENCES organizations(id),
    external_subject text NOT NULL,
    display_name text NOT NULL,
    disabled_at timestamptz,
    UNIQUE (organization_id, external_subject)
);

CREATE TABLE memberships (
    organization_id text NOT NULL REFERENCES organizations(id),
    human_principal_id text NOT NULL REFERENCES human_principals(id),
    constitutional_admin boolean NOT NULL DEFAULT false,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (organization_id, human_principal_id)
);

CREATE TABLE devices (
    id text PRIMARY KEY,
    human_principal_id text NOT NULL REFERENCES human_principals(id),
    ed25519_public_key text NOT NULL,
    public_key_fingerprint text NOT NULL UNIQUE,
    label text NOT NULL,
    revoked_at timestamptz
);

CREATE TABLE repositories (
    project_id text PRIMARY KEY,
    organization_id text NOT NULL REFERENCES organizations(id),
    canonical_remote text NOT NULL,
    git_host_repository_id text,
    service_identity text NOT NULL,
    target_branch text NOT NULL,
    enabled boolean NOT NULL DEFAULT false,
    active_policy_commit text,
    active_policy_hash text,
    policy_version text,
    emergency_stopped_at timestamptz,
    UNIQUE (organization_id, canonical_remote)
);

CREATE TABLE operator_authorizations (
    authorization_hash text PRIMARY KEY CHECK (authorization_hash ~ '^[0-9a-f]{64}$'),
    nonce text NOT NULL UNIQUE,
    organization_id text NOT NULL REFERENCES organizations(id),
    project_id text NOT NULL REFERENCES repositories(project_id),
    human_principal_id text NOT NULL REFERENCES human_principals(id),
    device_id text NOT NULL REFERENCES devices(id),
    operation text NOT NULL CHECK (operation IN (
        'pilot.identity.provision', 'pilot.policy.activate', 'pilot.credentials.rotate'
    )),
    manifest_hash text NOT NULL CHECK (manifest_hash ~ '^[0-9a-f]{64}$'),
    issued_at timestamptz NOT NULL,
    expires_at timestamptz NOT NULL,
    consumed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    CHECK (expires_at > issued_at AND expires_at <= issued_at + interval '5 minutes')
);

CREATE TABLE repository_clones (
    id text PRIMARY KEY,
    project_id text NOT NULL REFERENCES repositories(project_id),
    device_id text NOT NULL REFERENCES devices(id),
    worktree_id text NOT NULL,
    workspace_fingerprint text NOT NULL,
    registered_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (project_id, device_id, worktree_id),
    UNIQUE (project_id, device_id, workspace_fingerprint)
);

CREATE TABLE agent_principals (
    id text PRIMARY KEY,
    organization_id text NOT NULL REFERENCES organizations(id),
    human_principal_id text NOT NULL REFERENCES human_principals(id),
    device_id text NOT NULL REFERENCES devices(id),
    delegation_root_id text NOT NULL,
    parent_agent_principal_id text REFERENCES agent_principals(id),
    registered_runtime text NOT NULL,
    registered_model_family text NOT NULL,
    enabled boolean NOT NULL DEFAULT true,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE INDEX agent_principals_delegation_root_idx ON agent_principals(delegation_root_id);

CREATE TABLE credentials (
    id text PRIMARY KEY,
    agent_principal_id text NOT NULL REFERENCES agent_principals(id),
    human_principal_id text NOT NULL REFERENCES human_principals(id),
    project_id text NOT NULL REFERENCES repositories(project_id),
    delegation_root_id text NOT NULL,
    token_session_id text NOT NULL,
    roles jsonb NOT NULL CHECK (
        jsonb_typeof(roles) = 'array' AND jsonb_array_length(roles) > 0
    ),
    scope_hash text NOT NULL CHECK (scope_hash ~ '^[0-9a-f]{64}$'),
    issued_at timestamptz NOT NULL,
    expires_at timestamptz NOT NULL,
    revoked_at timestamptz,
    CHECK (expires_at > issued_at)
);

CREATE TABLE worker_registrations (
    id text PRIMARY KEY,
    project_id text NOT NULL REFERENCES repositories(project_id),
    agent_principal_id text NOT NULL REFERENCES agent_principals(id),
    device_id text NOT NULL REFERENCES devices(id),
    runtime text NOT NULL,
    model text NOT NULL,
    model_family text NOT NULL,
    roles jsonb NOT NULL CHECK (
        jsonb_typeof(roles) = 'array' AND jsonb_array_length(roles) > 0
    ),
    model_family_verified boolean NOT NULL DEFAULT false,
    available boolean NOT NULL DEFAULT false,
    registered_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (project_id, agent_principal_id)
);

CREATE TABLE sessions (
    id text PRIMARY KEY,
    project_id text NOT NULL REFERENCES repositories(project_id),
    clone_id text NOT NULL REFERENCES repository_clones(id),
    agent_principal_id text NOT NULL REFERENCES agent_principals(id),
    credential_id text NOT NULL REFERENCES credentials(id),
    runtime text NOT NULL,
    model text NOT NULL,
    roles jsonb NOT NULL,
    started_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    heartbeat_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    stopped_at timestamptz
);

CREATE TABLE tasks (
    id text NOT NULL,
    project_id text NOT NULL REFERENCES repositories(project_id),
    subject text NOT NULL,
    status text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (project_id, id)
);

CREATE TABLE claims (
    id text PRIMARY KEY,
    project_id text NOT NULL,
    task_id text NOT NULL,
    session_id text NOT NULL REFERENCES sessions(id),
    fencing_token bigint NOT NULL,
    lease_expires_at timestamptz NOT NULL,
    released_at timestamptz,
    takeover_reason text,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    FOREIGN KEY (project_id, task_id) REFERENCES tasks(project_id, id),
    UNIQUE (project_id, fencing_token)
);
CREATE UNIQUE INDEX one_live_claim_per_task
    ON claims(project_id, task_id) WHERE released_at IS NULL;

CREATE TABLE claim_paths (
    claim_id text NOT NULL REFERENCES claims(id),
    path_pattern text NOT NULL,
    PRIMARY KEY (claim_id, path_pattern)
);

CREATE TABLE messages (
    id text PRIMARY KEY,
    project_id text NOT NULL REFERENCES repositories(project_id),
    sender_session_id text NOT NULL REFERENCES sessions(id),
    recipient_agent_principal_id text NOT NULL REFERENCES agent_principals(id),
    body jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    delivered_at timestamptz,
    acknowledged_at timestamptz
);

CREATE TABLE handoffs (
    id text PRIMARY KEY,
    project_id text NOT NULL,
    task_id text NOT NULL,
    source_session_id text NOT NULL REFERENCES sessions(id),
    fencing_token bigint NOT NULL,
    code_commit_sha text NOT NULL,
    content jsonb NOT NULL,
    content_hash text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    FOREIGN KEY (project_id, task_id) REFERENCES tasks(project_id, id),
    UNIQUE (project_id, task_id, code_commit_sha, content_hash)
);

CREATE TABLE submissions (
    id text PRIMARY KEY,
    project_id text NOT NULL,
    task_id text NOT NULL,
    proposer_session_id text NOT NULL REFERENCES sessions(id),
    proposer_agent_principal_id text NOT NULL REFERENCES agent_principals(id),
    proposer_delegation_root_id text NOT NULL,
    head_sha text NOT NULL,
    base_sha text NOT NULL,
    target_branch text NOT NULL,
    target_sha text NOT NULL,
    policy_version text NOT NULL,
    policy_hash text NOT NULL,
    risk_tier text NOT NULL CHECK (risk_tier IN ('ordinary', 'security_governance')),
    review_round integer NOT NULL DEFAULT 1,
    state text NOT NULL,
    verification jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    FOREIGN KEY (project_id, task_id) REFERENCES tasks(project_id, id),
    UNIQUE (project_id, head_sha, review_round)
);

CREATE TABLE review_assignments (
    id text PRIMARY KEY,
    submission_id text NOT NULL REFERENCES submissions(id),
    role text NOT NULL CHECK (role IN (
        'correctness', 'security', 'adjudicator', 'integration', 'monitor', 'rollback'
    )),
    slot integer NOT NULL,
    attempt integer NOT NULL DEFAULT 1 CHECK (attempt BETWEEN 1 AND 2),
    agent_principal_id text NOT NULL REFERENCES agent_principals(id),
    delegation_root_id text NOT NULL,
    credential_id text NOT NULL REFERENCES credentials(id),
    session_id text REFERENCES sessions(id),
    model_family text NOT NULL,
    cohort_id text NOT NULL,
    nonce_commitment text NOT NULL,
    eligibility_hash text NOT NULL,
    input_bundle_hash text NOT NULL,
    status text NOT NULL,
    assigned_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    expires_at timestamptz NOT NULL,
    UNIQUE (submission_id, role, slot, attempt),
    UNIQUE (submission_id, agent_principal_id),
    UNIQUE (submission_id, delegation_root_id)
);

CREATE TABLE review_attestations (
    id text PRIMARY KEY,
    assignment_id text NOT NULL UNIQUE REFERENCES review_assignments(id),
    submission_id text NOT NULL REFERENCES submissions(id),
    head_sha text NOT NULL,
    target_sha text NOT NULL,
    verdict text NOT NULL CHECK (verdict IN ('approve', 'reject')),
    findings jsonb NOT NULL,
    evidence jsonb NOT NULL,
    integrity_hash text NOT NULL UNIQUE,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE TABLE adjudications (
    id text PRIMARY KEY,
    submission_id text NOT NULL REFERENCES submissions(id),
    review_round integer NOT NULL,
    assignment_id text NOT NULL UNIQUE REFERENCES review_assignments(id),
    decisions jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (submission_id, review_round)
);

CREATE TABLE quorum_decisions (
    id text PRIMARY KEY,
    submission_id text NOT NULL REFERENCES submissions(id),
    head_sha text NOT NULL,
    target_sha text NOT NULL,
    policy_hash text NOT NULL,
    satisfied boolean NOT NULL,
    counted_attestation_ids jsonb NOT NULL,
    reason jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE TABLE merge_authorizations (
    id text PRIMARY KEY,
    submission_id text NOT NULL REFERENCES submissions(id),
    head_sha text NOT NULL,
    target_sha text NOT NULL,
    prospective_merge_sha text NOT NULL,
    integration_attestation_id text NOT NULL REFERENCES review_attestations(id),
    expires_at timestamptz NOT NULL,
    used_at timestamptz,
    invalidated_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE UNIQUE INDEX one_live_merge_authorization
    ON merge_authorizations(submission_id)
    WHERE used_at IS NULL AND invalidated_at IS NULL;

CREATE TABLE merge_results (
    id text PRIMARY KEY,
    authorization_id text NOT NULL UNIQUE REFERENCES merge_authorizations(id),
    merge_commit_sha text NOT NULL UNIQUE,
    recorded_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE TABLE reverts (
    id text PRIMARY KEY,
    merge_result_id text NOT NULL REFERENCES merge_results(id),
    monitor_assignment_id text NOT NULL REFERENCES review_assignments(id),
    rollback_agent_principal_id text NOT NULL REFERENCES agent_principals(id),
    trigger_type text NOT NULL CHECK (trigger_type IN (
        'required_ci_failure', 'branch_integrity_failure', 'deployment_health_failure'
    )),
    trigger_evidence jsonb NOT NULL,
    revert_submission_id text REFERENCES submissions(id),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE TABLE idempotency_records (
    project_id text NOT NULL REFERENCES repositories(project_id),
    request_id text NOT NULL,
    operation text NOT NULL,
    request_hash text NOT NULL,
    response jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (project_id, request_id)
);

CREATE TABLE coordination_snapshots (
    project_id text NOT NULL REFERENCES repositories(project_id),
    sequence bigint GENERATED ALWAYS AS IDENTITY,
    state jsonb NOT NULL,
    state_hash text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (project_id, sequence),
    UNIQUE (project_id, state_hash)
);

CREATE TABLE audit_events (
    sequence bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    event_id text NOT NULL UNIQUE,
    organization_id text NOT NULL REFERENCES organizations(id),
    project_id text REFERENCES repositories(project_id),
    human_principal_id text REFERENCES human_principals(id),
    agent_principal_id text REFERENCES agent_principals(id),
    session_id text REFERENCES sessions(id),
    request_id text,
    event_type text NOT NULL,
    object_type text NOT NULL,
    object_id text,
    data jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE OR REPLACE FUNCTION reject_immutable_change() RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION '% is append-only', TG_TABLE_NAME;
END;
$$ LANGUAGE plpgsql;

CREATE TRIGGER audit_events_immutable
    BEFORE UPDATE OR DELETE ON audit_events
    FOR EACH ROW EXECUTE FUNCTION reject_immutable_change();
CREATE TRIGGER attestations_immutable
    BEFORE UPDATE OR DELETE ON review_attestations
    FOR EACH ROW EXECUTE FUNCTION reject_immutable_change();
CREATE TRIGGER handoffs_immutable
    BEFORE UPDATE OR DELETE ON handoffs
    FOR EACH ROW EXECUTE FUNCTION reject_immutable_change();
CREATE TRIGGER coordination_snapshots_immutable
    BEFORE UPDATE OR DELETE ON coordination_snapshots
    FOR EACH ROW EXECUTE FUNCTION reject_immutable_change();
CREATE TRIGGER operator_authorizations_immutable
    BEFORE UPDATE OR DELETE ON operator_authorizations
    FOR EACH ROW EXECUTE FUNCTION reject_immutable_change();

INSERT INTO schema_migrations(version) VALUES (1);
COMMIT;
