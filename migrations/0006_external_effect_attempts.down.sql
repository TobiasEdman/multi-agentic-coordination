BEGIN;
-- An attempt may have reached GitHub even if no response was recorded.
-- Refuse downgrade with any durable responsibility, including observed history.
-- Serialize the emptiness check with reservations before dropping authority.
LOCK TABLE external_effect_attempts, external_effect_deliveries IN ACCESS EXCLUSIVE MODE;
DO $$ BEGIN
    IF EXISTS (SELECT 1 FROM external_effect_attempts) THEN
        RAISE EXCEPTION 'external effect history cannot be discarded';
    END IF;
END $$;
DROP TABLE external_effect_deliveries;
DROP TABLE external_effect_attempts;
DROP FUNCTION guard_external_effect_attempt();
DROP FUNCTION reject_external_effect_history_removal();
DELETE FROM schema_migrations WHERE version=6;
COMMIT;
