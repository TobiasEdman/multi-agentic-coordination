BEGIN;

-- Snapshots are opaque JSON documents read whole by Python. Internal clone
-- and claim keys contain escaped NUL delimiters, which jsonb cannot store.
-- Preserve existing content, hashes, sequence numbers and immutable guards.
ALTER TABLE coordination_snapshots
    ALTER COLUMN state TYPE json USING state::json;

INSERT INTO schema_migrations(version) VALUES (4);
COMMIT;
