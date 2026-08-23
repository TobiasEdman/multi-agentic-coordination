BEGIN;

ALTER TABLE operator_authorizations
    DROP CONSTRAINT operator_authorizations_operation_check;
ALTER TABLE operator_authorizations
    ADD CONSTRAINT operator_authorizations_operation_check CHECK (operation IN (
        'pilot.identity.provision',
        'pilot.policy.activate',
        'pilot.credentials.rotate',
        'pilot.repository.rebind'
    ));

INSERT INTO schema_migrations(version) VALUES (3);
COMMIT;
