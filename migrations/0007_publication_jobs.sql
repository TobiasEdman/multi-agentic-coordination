BEGIN;

-- Owner-provisioned activation. Runtime cannot opt into or retarget publishing.
CREATE TABLE publication_projects (
    project_id text PRIMARY KEY REFERENCES repositories(project_id),
    config json NOT NULL
);
CREATE TABLE publication_jobs (
    project_id text NOT NULL REFERENCES publication_projects(project_id),
    effect_id text NOT NULL,
    submission_id text NOT NULL,
    source json NOT NULL,
    source_sha256 text NOT NULL CHECK (source_sha256 ~ '^[0-9a-f]{64}$'),
    intent json NOT NULL,
    intent_sha256 text NOT NULL CHECK (intent_sha256 ~ '^[0-9a-f]{64}$'),
    status text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','uncertain','observed','blocked')),
    attempts integer NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    next_attempt_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    last_error text,
    artifact_id text,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY(project_id,effect_id),
    CHECK ((status='observed') = (artifact_id IS NOT NULL))
);
CREATE INDEX publication_due ON publication_jobs(project_id,next_attempt_at,effect_id)
    WHERE status IN ('pending','uncertain');
CREATE TABLE publication_exclusions (
    project_id text NOT NULL REFERENCES publication_projects(project_id),
    attestation_id text NOT NULL,
    submission_id text NOT NULL,
    source_sha256 text NOT NULL CHECK (source_sha256 ~ '^[0-9a-f]{64}$'),
    reason text NOT NULL CHECK (reason='legacy_review_without_goal'),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY(project_id,attestation_id)
);
CREATE TRIGGER publication_exclusion_no_removal BEFORE UPDATE OR DELETE OR TRUNCATE ON publication_exclusions
    FOR EACH STATEMENT EXECUTE FUNCTION reject_external_effect_history_removal();
ALTER TABLE coordination_snapshots ADD COLUMN publication_writer integer NOT NULL DEFAULT 0;
CREATE FUNCTION guard_publication_writer() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.publication_writer <> 1 AND EXISTS (
        SELECT 1 FROM publication_projects WHERE project_id=NEW.project_id
    ) THEN
        RAISE EXCEPTION 'publication producer required for this project';
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER publication_writer_guard BEFORE INSERT ON coordination_snapshots
    FOR EACH ROW EXECUTE FUNCTION guard_publication_writer();
CREATE FUNCTION guard_publication_job() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF ROW(NEW.project_id,NEW.effect_id,NEW.submission_id,NEW.source::text,NEW.source_sha256,
           NEW.intent::text,NEW.intent_sha256,NEW.created_at)
       IS DISTINCT FROM ROW(OLD.project_id,OLD.effect_id,OLD.submission_id,OLD.source::text,OLD.source_sha256,
           OLD.intent::text,OLD.intent_sha256,OLD.created_at)
       OR (OLD.status IN ('observed','blocked') AND NEW.status <> OLD.status)
       OR (OLD.artifact_id IS NOT NULL AND NEW.artifact_id IS DISTINCT FROM OLD.artifact_id)
       OR NEW.attempts < OLD.attempts THEN
        RAISE EXCEPTION 'publication source and terminal outcome are immutable';
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER publication_job_guard BEFORE UPDATE ON publication_jobs
    FOR EACH ROW EXECUTE FUNCTION guard_publication_job();
CREATE TRIGGER publication_job_no_delete BEFORE DELETE OR TRUNCATE ON publication_jobs
    FOR EACH STATEMENT EXECUTE FUNCTION reject_external_effect_history_removal();
CREATE TRIGGER publication_project_no_delete BEFORE DELETE OR TRUNCATE ON publication_projects
    FOR EACH STATEMENT EXECUTE FUNCTION reject_external_effect_history_removal();
GRANT SELECT ON publication_projects TO agentic_runtime;
GRANT SELECT, INSERT, UPDATE ON publication_jobs TO agentic_runtime;
GRANT SELECT, INSERT ON publication_exclusions TO agentic_runtime;
INSERT INTO schema_migrations(version) VALUES (7);
COMMIT;
