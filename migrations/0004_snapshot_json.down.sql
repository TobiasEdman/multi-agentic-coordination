BEGIN;

-- Conversion refuses atomically if a snapshot contains values jsonb cannot
-- represent (including NUL). Never discard or rewrite authoritative records
-- to make a downgrade succeed.
ALTER TABLE coordination_snapshots
    ALTER COLUMN state TYPE jsonb USING state::jsonb;

DELETE FROM schema_migrations WHERE version = 4;
COMMIT;
