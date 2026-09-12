BEGIN;
LOCK TABLE publication_projects,publication_jobs,publication_exclusions,coordination_snapshots IN ACCESS EXCLUSIVE MODE;
DO $$ BEGIN
    IF EXISTS (SELECT 1 FROM publication_projects) OR EXISTS (SELECT 1 FROM publication_jobs) THEN
        RAISE EXCEPTION 'publication activation/history prevents downgrade';
    END IF;
END $$;
DROP TRIGGER publication_writer_guard ON coordination_snapshots;
DROP FUNCTION guard_publication_writer();
ALTER TABLE coordination_snapshots DROP COLUMN publication_writer;
DROP TABLE publication_jobs;
DROP TABLE publication_exclusions;
DROP FUNCTION guard_publication_job();
DROP TABLE publication_projects;
DELETE FROM schema_migrations WHERE version=7;
COMMIT;
