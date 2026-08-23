BEGIN;
REVOKE ALL ON ALL TABLES IN SCHEMA public FROM agentic_runtime;
REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM agentic_runtime;
REVOKE ALL ON ALL FUNCTIONS IN SCHEMA public FROM agentic_runtime;
REVOKE ALL ON SCHEMA public FROM agentic_runtime;
DO $$
BEGIN
    EXECUTE format('REVOKE CONNECT ON DATABASE %I FROM agentic_runtime', current_database());
END;
$$;
DELETE FROM schema_migrations WHERE version = 2;
COMMIT;
