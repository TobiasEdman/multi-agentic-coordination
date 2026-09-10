BEGIN;

-- Issuance registry sessions are not live coordination leases. These records
-- become canonical only when a validated v2 checkpoint is promoted to v3.
ALTER TABLE coordination_snapshots ADD COLUMN storage_version integer NOT NULL DEFAULT 2
    CHECK (storage_version IN (2,3));

CREATE TABLE coordination_heads (
    project_id text PRIMARY KEY REFERENCES repositories(project_id),
    state_version text NOT NULL CHECK (state_version = '3'),
    snapshot_sequence bigint NOT NULL,
    snapshot_hash text NOT NULL,
    config json NOT NULL,
    audit_counter bigint NOT NULL CHECK (audit_counter >= 0)
);
CREATE TABLE coordination_records (
    project_id text NOT NULL REFERENCES coordination_heads(project_id),
    collection text NOT NULL CHECK (collection IN (
        'sessions', 'identities', 'credential_index', 'revoked_credentials',
        'assignment_credentials'
    )),
    record_id text NOT NULL,
    state json NOT NULL,
    PRIMARY KEY (project_id, collection, record_id)
);
CREATE TABLE coordination_replay (
    project_id text NOT NULL REFERENCES coordination_heads(project_id),
    request_id text NOT NULL,
    record json NOT NULL,
    PRIMARY KEY (project_id, request_id)
);
CREATE TABLE coordination_audit (
    project_id text NOT NULL REFERENCES coordination_heads(project_id),
    sequence bigint NOT NULL,
    audit_id text COLLATE "C" NOT NULL,
    event_type text NOT NULL,
    event json NOT NULL,
    PRIMARY KEY (project_id, sequence),
    UNIQUE (project_id, audit_id)
);
CREATE INDEX coordination_audit_type_cursor
    ON coordination_audit(project_id, event_type, audit_id COLLATE "C");
CREATE TRIGGER coordination_replay_immutable BEFORE UPDATE OR DELETE ON coordination_replay
    FOR EACH ROW EXECUTE FUNCTION reject_immutable_change();
CREATE TRIGGER coordination_audit_immutable BEFORE UPDATE OR DELETE ON coordination_audit
    FOR EACH ROW EXECUTE FUNCTION reject_immutable_change();

CREATE FUNCTION guard_coordination_record() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE field text;
BEGIN
    IF NEW.project_id <> OLD.project_id OR NEW.collection <> OLD.collection
       OR NEW.record_id <> OLD.record_id THEN
        RAISE EXCEPTION 'coordination record identity is immutable';
    END IF;
    IF OLD.collection IN ('identities','credential_index','revoked_credentials')
       AND OLD.state::text <> NEW.state::text THEN
        RAISE EXCEPTION 'coordination registration is immutable';
    END IF;
    IF OLD.collection = 'sessions' THEN
        FOREACH field IN ARRAY ARRAY[
            'session_id','project_id','agent_principal_id','credential_id','clone_id',
            'worktree_id','human_principal_id','delegation_root_id','device_id',
            'roles','runtime','model','started_at'
        ] LOOP
            IF (OLD.state -> field)::text IS DISTINCT FROM (NEW.state -> field)::text THEN
                RAISE EXCEPTION 'coordination session binding is immutable';
            END IF;
        END LOOP;
        IF OLD.state ->> 'status' = 'stopped' AND NEW.state ->> 'status' <> 'stopped' THEN
            RAISE EXCEPTION 'stopped coordination sessions cannot be revived';
        END IF;
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER coordination_record_guard BEFORE UPDATE ON coordination_records
    FOR EACH ROW EXECUTE FUNCTION guard_coordination_record();

-- Old binaries must not append v2 state after canonical authority activation.
-- No session key is retained in a v3 snapshot: old provisioners fail closed.
CREATE FUNCTION guard_coordination_snapshot_version() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF EXISTS (SELECT 1 FROM coordination_heads WHERE project_id=NEW.project_id)
       AND NEW.storage_version <> 3 THEN
        RAISE EXCEPTION 'indexed coordination authority requires v3 writer';
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER coordination_snapshot_version BEFORE INSERT ON coordination_snapshots
    FOR EACH ROW EXECUTE FUNCTION guard_coordination_snapshot_version();

GRANT SELECT, INSERT, UPDATE ON coordination_heads, coordination_records TO agentic_runtime;
GRANT SELECT, INSERT ON coordination_replay, coordination_audit TO agentic_runtime;

INSERT INTO schema_migrations(version) VALUES (5);
COMMIT;
