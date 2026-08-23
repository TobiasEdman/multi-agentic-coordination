BEGIN;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'agentic_runtime') THEN
        EXECUTE 'CREATE ROLE agentic_runtime NOLOGIN NOSUPERUSER NOCREATEDB '
            'NOCREATEROLE NOREPLICATION NOINHERIT';
    END IF;
    EXECUTE format('REVOKE CONNECT ON DATABASE %I FROM PUBLIC', current_database());
    EXECUTE format(
        'GRANT CONNECT ON DATABASE %I TO agentic_runtime',
        current_database()
    );
END;
$$;

REVOKE CREATE ON SCHEMA public FROM PUBLIC;
REVOKE ALL ON SCHEMA public FROM agentic_runtime;
REVOKE ALL ON ALL TABLES IN SCHEMA public FROM agentic_runtime;
REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM agentic_runtime;
REVOKE ALL ON ALL FUNCTIONS IN SCHEMA public FROM agentic_runtime;

GRANT USAGE ON SCHEMA public TO agentic_runtime;
GRANT SELECT ON
    repositories,
    repository_clones,
    agent_principals,
    credentials,
    worker_registrations,
    human_principals,
    devices,
    sessions,
    audit_events,
    coordination_snapshots
TO agentic_runtime;
GRANT INSERT ON coordination_snapshots TO agentic_runtime;
GRANT USAGE, SELECT ON SEQUENCE coordination_snapshots_sequence_seq TO agentic_runtime;

INSERT INTO schema_migrations(version) VALUES (2);
COMMIT;
