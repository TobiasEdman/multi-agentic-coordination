BEGIN;

-- Owner-provisioned immutable GitHub/repository binding. Runtime reads only.
CREATE TABLE merge_recovery_projects (
    project_id text PRIMARY KEY REFERENCES repositories(project_id),
    config json NOT NULL
);

-- A generation marker fences every older snapshot writer after cutover. The
-- new writer materializes subjects before inserting the marked snapshot in
-- the same transaction; PostgreSQL json cannot safely inspect the snapshot's
-- intentional escaped-NUL coordination keys.
ALTER TABLE coordination_snapshots
    ADD COLUMN merge_recovery_writer integer CHECK (merge_recovery_writer = 1);

-- Written in the same project transaction as merge authorization.
CREATE TABLE merge_effect_subjects (
    project_id text NOT NULL REFERENCES merge_recovery_projects(project_id),
    authorization_id text NOT NULL,
    submission_id text NOT NULL,
    source json NOT NULL,
    source_sha256 text NOT NULL CHECK (source_sha256 ~ '^[0-9a-f]{64}$'),
    subject json NOT NULL,
    subject_sha256 text NOT NULL CHECK (subject_sha256 ~ '^[0-9a-f]{64}$'),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY(project_id,authorization_id)
);

-- Committed independently immediately before the protected-ref CAS.
CREATE TABLE merge_effect_attempts (
    project_id text NOT NULL,
    authorization_id text NOT NULL,
    subject_sha256 text NOT NULL CHECK (subject_sha256 ~ '^[0-9a-f]{64}$'),
    fence text NOT NULL CHECK (fence ~ '^[0-9a-f]{32}$'),
    status text NOT NULL DEFAULT 'armed'
        CHECK (status IN ('armed','returned','observed','settled','historical')),
    observation json,
    observation_sha256 text CHECK (observation_sha256 ~ '^[0-9a-f]{64}$'),
    attempts integer NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    next_attempt_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    last_error text,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    returned_at timestamptz,
    observed_at timestamptz,
    settled_at timestamptz,
    PRIMARY KEY(project_id,authorization_id),
    FOREIGN KEY(project_id,authorization_id)
        REFERENCES merge_effect_subjects(project_id,authorization_id),
    CHECK ((status IN ('observed','settled','historical')) = (observation IS NOT NULL)),
    CHECK ((observation IS NULL) = (observation_sha256 IS NULL))
);
CREATE INDEX merge_effect_due
    ON merge_effect_attempts(project_id,next_attempt_at,authorization_id)
    WHERE status IN ('armed','returned','observed');

CREATE FUNCTION guard_merge_effect_subject() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF ROW(NEW.project_id,NEW.authorization_id,NEW.submission_id,NEW.source::text,
           NEW.source_sha256,NEW.subject::text,NEW.subject_sha256,NEW.created_at)
       IS DISTINCT FROM ROW(OLD.project_id,OLD.authorization_id,OLD.submission_id,OLD.source::text,
           OLD.source_sha256,OLD.subject::text,OLD.subject_sha256,OLD.created_at) THEN
        RAISE EXCEPTION 'merge effect subject is immutable';
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER merge_effect_subject_guard BEFORE UPDATE ON merge_effect_subjects
    FOR EACH ROW EXECUTE FUNCTION guard_merge_effect_subject();

CREATE FUNCTION guard_merge_effect_attempt() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF ROW(NEW.project_id,NEW.authorization_id,NEW.subject_sha256,NEW.fence,NEW.created_at)
       IS DISTINCT FROM ROW(OLD.project_id,OLD.authorization_id,OLD.subject_sha256,OLD.fence,OLD.created_at)
       OR NEW.attempts < OLD.attempts
       OR (OLD.observation IS NOT NULL AND ROW(NEW.observation::text,NEW.observation_sha256)
           IS DISTINCT FROM ROW(OLD.observation::text,OLD.observation_sha256))
       OR (OLD.status IN ('settled','historical') AND NEW.status <> OLD.status)
       OR (OLD.status='observed' AND NEW.status NOT IN ('observed','settled','historical'))
       OR (OLD.status='returned' AND NEW.status='armed')
       OR (OLD.returned_at IS NOT NULL AND NEW.returned_at IS DISTINCT FROM OLD.returned_at)
       OR (OLD.observed_at IS NOT NULL AND NEW.observed_at IS DISTINCT FROM OLD.observed_at)
       OR (OLD.settled_at IS NOT NULL AND NEW.settled_at IS DISTINCT FROM OLD.settled_at) THEN
        RAISE EXCEPTION 'merge effect attempt history is immutable';
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER merge_effect_attempt_guard BEFORE UPDATE ON merge_effect_attempts
    FOR EACH ROW EXECUTE FUNCTION guard_merge_effect_attempt();

CREATE TRIGGER merge_recovery_project_no_delete BEFORE DELETE OR TRUNCATE
    ON merge_recovery_projects FOR EACH STATEMENT
    EXECUTE FUNCTION reject_external_effect_history_removal();
CREATE TRIGGER merge_effect_subject_no_removal BEFORE DELETE OR TRUNCATE
    ON merge_effect_subjects FOR EACH STATEMENT
    EXECUTE FUNCTION reject_external_effect_history_removal();
CREATE TRIGGER merge_effect_attempt_no_removal BEFORE DELETE OR TRUNCATE
    ON merge_effect_attempts FOR EACH STATEMENT
    EXECUTE FUNCTION reject_external_effect_history_removal();

-- A configured project rejects older writers that commit an authorization
-- without its same-transaction recovery subject. Both v2 and v3 snapshots
-- retain merge_authorizations inside state.backend.
CREATE FUNCTION guard_merge_recovery_writer() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF EXISTS (SELECT 1 FROM merge_recovery_projects WHERE project_id=NEW.project_id)
       AND NEW.merge_recovery_writer IS DISTINCT FROM 1 THEN
        RAISE EXCEPTION 'merge recovery producer required for this project';
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER merge_recovery_writer_guard BEFORE INSERT ON coordination_snapshots
    FOR EACH ROW EXECUTE FUNCTION guard_merge_recovery_writer();

GRANT SELECT ON merge_recovery_projects TO agentic_runtime;
GRANT SELECT, INSERT ON merge_effect_subjects TO agentic_runtime;
GRANT SELECT, INSERT, UPDATE ON merge_effect_attempts TO agentic_runtime;
INSERT INTO schema_migrations(version) VALUES (8);
COMMIT;
