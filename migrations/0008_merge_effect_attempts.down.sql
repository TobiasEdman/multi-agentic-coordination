BEGIN;
LOCK TABLE merge_recovery_projects,merge_effect_subjects,merge_effect_attempts,
    coordination_snapshots IN ACCESS EXCLUSIVE MODE;
DO $$ BEGIN
    IF EXISTS (SELECT 1 FROM merge_recovery_projects)
       OR EXISTS (SELECT 1 FROM merge_effect_subjects)
       OR EXISTS (SELECT 1 FROM merge_effect_attempts) THEN
        RAISE EXCEPTION 'merge recovery activation/history prevents downgrade';
    END IF;
END $$;
DROP TRIGGER merge_recovery_writer_guard ON coordination_snapshots;
DROP FUNCTION guard_merge_recovery_writer();
ALTER TABLE coordination_snapshots DROP COLUMN merge_recovery_writer;
DROP TABLE merge_effect_attempts;
DROP TABLE merge_effect_subjects;
DROP FUNCTION guard_merge_effect_attempt();
DROP FUNCTION guard_merge_effect_subject();
DROP TABLE merge_recovery_projects;
DELETE FROM schema_migrations WHERE version=8;
COMMIT;
