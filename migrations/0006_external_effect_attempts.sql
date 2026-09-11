BEGIN;

-- Independent from snapshot authority; never delete/recreate from a snapshot.
-- No repository/project advisory lock: callers can hold it in another connection.
CREATE TABLE external_effect_attempts (
    project_id text NOT NULL,
    effect_id text NOT NULL,
    intent json NOT NULL,
    intent_sha256 text NOT NULL CHECK (intent_sha256 ~ '^[0-9a-f]{64}$'),
    fence text NOT NULL CHECK (fence ~ '^[0-9a-f]{32}$'),
    state text NOT NULL DEFAULT 'may_have_submitted'
        CHECK (state IN ('may_have_submitted','submitted','observed')),
    artifact_id text,
    artifact_node_id text,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY(project_id,effect_id),
    CHECK ((state='may_have_submitted' AND artifact_id IS NULL AND artifact_node_id IS NULL)
        OR (state IN ('submitted','observed') AND artifact_id IS NOT NULL AND artifact_id ~ '^[1-9][0-9]*$'
            AND artifact_node_id IS NOT NULL))
);
CREATE TABLE external_effect_deliveries (
    project_id text NOT NULL,
    delivery_id text NOT NULL,
    effect_id text NOT NULL,
    PRIMARY KEY(project_id,delivery_id),
    FOREIGN KEY(project_id,effect_id) REFERENCES external_effect_attempts(project_id,effect_id)
);
CREATE FUNCTION guard_external_effect_attempt() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF ROW(NEW.project_id,NEW.effect_id,NEW.intent::text,NEW.intent_sha256,NEW.fence,NEW.created_at)
       IS DISTINCT FROM ROW(OLD.project_id,OLD.effect_id,OLD.intent::text,OLD.intent_sha256,OLD.fence,OLD.created_at)
       OR (OLD.artifact_id IS NOT NULL AND ROW(NEW.artifact_id,NEW.artifact_node_id)
           IS DISTINCT FROM ROW(OLD.artifact_id,OLD.artifact_node_id))
       OR (OLD.state='observed' AND NEW.state <> 'observed')
       OR (OLD.state='submitted' AND NEW.state='may_have_submitted') THEN
        RAISE EXCEPTION 'external effect binding and submission history are immutable';
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER external_effect_attempt_guard BEFORE UPDATE ON external_effect_attempts
    FOR EACH ROW EXECUTE FUNCTION guard_external_effect_attempt();
CREATE FUNCTION reject_external_effect_history_removal() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'external effect history cannot be removed';
END;
$$;
CREATE TRIGGER external_effect_attempt_no_delete BEFORE DELETE OR TRUNCATE ON external_effect_attempts
    FOR EACH STATEMENT EXECUTE FUNCTION reject_external_effect_history_removal();
CREATE TRIGGER external_effect_delivery_no_delete BEFORE DELETE OR TRUNCATE ON external_effect_deliveries
    FOR EACH STATEMENT EXECUTE FUNCTION reject_external_effect_history_removal();
GRANT SELECT, INSERT, UPDATE ON external_effect_attempts TO agentic_runtime;
GRANT SELECT, INSERT ON external_effect_deliveries TO agentic_runtime;
INSERT INTO schema_migrations(version) VALUES (6);
COMMIT;
