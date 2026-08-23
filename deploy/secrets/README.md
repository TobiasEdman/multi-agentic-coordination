# Local pilot secrets

This directory is intentionally empty in Git and excluded from the Docker
build context. Compose mounts each value as a read-only Docker secret. Never
put secret values in `compose.yaml`, an env file, the registration template,
or the worker catalog.

Before a local deployment, create distinct migration-owner and restricted-
runtime database passwords, four owner-readable service secrets, plus an empty
owner-only placeholder for the inactive GitHub App mount:

```bash
umask 077
openssl rand -base64 36 > deploy/secrets/postgres_migration_password
openssl rand -base64 36 > deploy/secrets/postgres_runtime_password
openssl rand -base64 48 > deploy/secrets/service_signing_key
openssl rand -base64 48 > deploy/secrets/selection_secret
openssl rand -base64 48 > deploy/secrets/policy_evidence_key
openssl rand -base64 48 > deploy/secrets/worker_attestation_key
install -m 600 /dev/null deploy/secrets/github_app_private_key.pem
```

Activation requires replacing that empty placeholder with the existing private
key downloaded for the dedicated repository-scoped GitHub App. Keep it
owner-only; do not generate or substitute another key locally:

```bash
chmod 600 deploy/secrets/github_app_private_key.pem
```

The two database passwords and the signing, selection, policy-evidence, and
worker-attestation secrets are distinct authority domains and must not reuse
values. The long-running service receives only the restricted runtime database
password; the migration-owner password is limited to the one-shot migration
and operator containers. The worker-attestation key is shared only between the
credential-owning worker controller and the governance verifier; it is never
provided to a model or isolated verification container. Production
provisioning should replace local files with the approved platform secret
store. The inactive service does not read the worker attestation or GitHub key,
but Compose still mounts the configured files so activation cannot silently
fall back to ambient authority.

Host workers do not mount this Compose secret directory. Provision a separate
owner-only directory for each dedicated worker Unix account and follow
`deploy/worker.env.example`. Copy the policy-evidence and attestation key into
separate `0600` inodes owned by that account; never hard-link them or reuse an
inode for its bearer, provider key, or Git token. Transfer the provisioned base
bearer directly into that directory. A trusted broker must atomically replace
the worker's short-lived contents-read GitHub installation token before it
expires. Only the rollback account receives a separate contents-write token.
Workers never receive the GitHub App private key or either PostgreSQL password.

Provider keys are selected out of band for the exact protected model profile
and stored only in the worker's `AGENTIC_MODEL_API_KEY_FILE`. The launcher
rereads that file for each provider call. It does not copy the value into an
environment variable, subprocess, Git command, event, or usage ledger.
