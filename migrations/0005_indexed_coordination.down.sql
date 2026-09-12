BEGIN;

DO $$ BEGIN
    IF EXISTS (SELECT 1 FROM coordination_heads) THEN
        RAISE EXCEPTION 'cannot downgrade activated indexed coordination authority';
    END IF;
END; $$;
DROP TRIGGER coordination_snapshot_version ON coordination_snapshots;
DROP FUNCTION guard_coordination_snapshot_version();
ALTER TABLE coordination_snapshots DROP COLUMN storage_version;
DROP TABLE coordination_audit, coordination_replay, coordination_records, coordination_heads;
DROP FUNCTION guard_coordination_record();
DELETE FROM schema_migrations WHERE version=5;
COMMIT;
