# Private example-consumer pilot deployment

This deployment is scoped to the single registered project
`example-consumer-pilot`, immutable GitHub repository ID `1000000001`, repository
name `example-consumer`, and protected target branch `main`. The checked-in
bootstrap remote is `https://github.com/TobiasEdman/example-consumer.git`. Its
owner component may change only once, before first activation/use, through the
audited repository-identity rebind below; it is never taken from an environment
variable or a GitHub redirect.

The checked-in registration template is deliberately disabled. The one-shot
`migrate` container applies database migrations and may seed only that disabled
identity binding before the long-running service starts. It does not activate
governance, change GitHub settings, or enrol another repository. The migration
owner and restricted runtime are different PostgreSQL roles and passwords; the
long-running service cannot migrate, provision identities, change registrations,
or rewrite audit records. Activation remains a separate audited provisioning
operation that must bind the protected-branch policy commit and content hash.
The default protected-policy bundle is also inactive: it contains neither a
commit nor policy content. An inactive process cannot be hot-activated: after
constitutional activation it must restart so the repository-bound GitHub App
gateway exists before any authority route can succeed.

## Validate locally

Create secret files as described in `deploy/secrets/README.md`, then render the
fully resolved Compose model before starting anything:

```bash
docker compose --env-file deploy/compose.env.example config --quiet
docker compose --env-file deploy/compose.env.example build governance
```

No deployment was performed when these files were authored. Starting it is a
separate deliberate action:

```bash
docker compose --env-file deploy/compose.env.example up -d
docker compose --env-file deploy/compose.env.example ps
```

The API is always published only on `127.0.0.1:8443`; Compose has no public or
Tailscale-IP bind override. Tailscale Serve terminates HTTPS and proxies to that
loopback listener. Tailscale reachability is not application identity, so all
authority routes still require short-lived scoped bearer credentials.

After Tailscale is installed, authenticated, and HTTPS is enabled for the
tailnet, configure the private ingress deliberately:

```bash
tailscale serve --bg --https=443 http://127.0.0.1:8443
tailscale serve status --json
pilot_dns_name="$(tailscale status --json | python3 -c \
  'import json,sys; print(json.load(sys.stdin)["Self"]["DNSName"].rstrip("."))')"
curl --fail --silent --show-error "https://${pilot_dns_name}/healthz"
export AGENTIC_GOVERNANCE_URL="https://${pilot_dns_name}"
```

`curl` performs normal certificate and hostname verification. Do not use
`--insecure`, an `http://` client URL, Tailscale Funnel, or a `0.0.0.0` Docker
publish. `RemoteCoordinationBackend` rejects non-HTTPS service URLs.

To remove precisely this ingress and stop the containers without deleting the
PostgreSQL volume:

```bash
tailscale serve --https=443 off
docker compose --env-file deploy/compose.env.example down
```

`/healthz` is an unauthenticated liveness/readiness probe that returns no
repository, credential, or policy data. Every coordination route remains
authenticated and project-bound.

The default empty worker catalog is safe for infrastructure validation but
cannot satisfy a review quorum. Replace the bind-mounted catalog with the
audited, non-secret worker registration file during constitutional
provisioning. Credentials and signing material never belong in that catalog.
`deploy/worker-catalog.example.json` documents the exact accepted shape. Add
one principal record per persistent agent and one clone record per registered
workspace. A proposer has `worker_roles: []` and `worker_id: null`; reviewer,
adjudicator, integration, monitor, and rollback workers list only their
pre-provisioned roles. The live higher-risk quorum still needs distinct
persistent principals, delegation roots, active credentials, sessions, and
verified model families. The example deliberately keeps
`model_family_verified` false; only trusted worker provisioning may set it
true.

The catalog carries only stable constitutional identity and provenance:
principal/root/lineage, device and clone, runtime, exact currently allowed
model, model family, roles, and worker registration. It deliberately omits
live session and credential IDs. At active startup the service binds each
catalog principal to the unique current, unrevoked PostgreSQL base credential;
the worker reads its current session binding only from its freshly loaded
bearer file.

## Install the synchronous proposer write guard

An active proposer session must run the canonical
`agentic-task governance pre-write-hook` as a synchronous `PreToolUse` guard.
The reviewed templates and operator checklist are in `deploy/hooks/README.md`.
Install the reviewed wheel and runtime configuration outside every
example-consumer checkout under an administrator-owned, wheel-SHA-256-named
prefix. Codex uses an operator-controlled `~/.codex/hooks.json` or managed
requirements; Claude uses an operator-controlled `~/.claude/settings.json`.
The repository-local copies are examples only and grant no trust.

The managed matcher must be `*`, and the launch profile must set the owner-only
`AGENTIC_GOVERNANCE_ACTIVE_BINDING_FILE` created only by
`deploy/create_active_binding.py` from the exact PostgreSQL registration,
provisioned catalog, fresh signed protected policy, local clone, installed
adapter hash, and pinned `agentic-task`. The generated latch lives outside the
clone, is mode `0600`, is never overwritten, and contains no generic Bash
executable allowlist. Manual binding JSON is invalid operationally. Once active,
loss or drift of origin, protected `main`, policy, adapter, executable, or
binding denies; it cannot silently fall back to the inactive no-op state.

The guard's dual opt-in is repository-specific: unrelated repositories no-op.
After a protected policy plus exact local origin opts this pilot in, the parent
session must supply the live governance URL/token file, target branch, session,
task, and fencing token. Missing or stale context, service/registration drift,
generic shell execution, or a denied path fails closed before the tool runs.
Do not start an active proposer with hooks disabled, bypass-hook trust, an
unhooked mutation-capable MCP/tool, or a runtime that ignores a synchronous
`permissionDecision: deny`. Repo-local hooks may add defense in depth but must
not be the only copy. Generic Bash is not an active read or write path and
cannot run Git. Active sessions use only repo-scoped intrinsic read tools plus
the exact pinned `agentic-task governance workspace-status` and combined
`agentic-task governance workspace-publish --subject ...` brokers once the
publisher is present and verified. Until then, publishing from an autonomous
proposer session remains intentionally unsupported.

## Run the autonomous workers

Workers run as trusted host controllers, not as another Compose service. This
keeps the governance container away from the Docker socket and keeps model,
Git, bearer, policy-evidence, and attestation secrets out of the networkless
verification container. The production entry point is
`scripts/run_pilot_worker.py`; it always uses `DirectModelJSONAdapter` and
never launches a model subprocess. `deploy/systemd/multi-agentic-pilot-worker@.service`
is the hardened supervisor template and `deploy/worker.env.example` documents
its complete non-secret configuration.

Install the reviewed checkout and locked environment at `/opt/multi-agentic`,
then create one dedicated Unix account and one owner-controlled state tree per
constitutional worker. The example unit instance `correctness-a` runs as
`agentic-correctness-a`, reads
`/etc/multi-agentic/workers/correctness-a.env`, and writes only under
`/var/lib/multi-agentic/correctness-a`. Create its `tmp` directory there so
temporary exact-commit archives remain visible to the local Docker daemon.
Do not enable an instance until that account can invoke the local Docker API;
membership in a rootful `docker` group is host-root-equivalent and must be an
explicit deployment decision. A rootless, account-bound Docker daemon is
preferred when supported.

Each worker checkout must be an absolute canonical path, owned against
untrusted writes, and have the exact origin in the current signed policy
evidence. Each worker gets
distinct current-user-owned `0600` files for its governance bearer,
policy-evidence key copy, attestation key copy, model-provider key, and
short-lived GitHub contents-read installation token. A rollback worker alone
also gets a distinct short-lived contents-write token; the launcher rejects
that path for every other role. No worker receives the GitHub App private key,
database credentials, or another worker's files. Git credentials are reread
for every exact canonical-remote operation and are injected only through a
per-process Git configuration header, never command arguments or model input.
The governance bearer and model key are likewise reread at their request
boundaries. An approved credential broker must atomically replace expiring
GitHub installation-token files; this repository does not hold the App key in
a worker-side broker.

The protected policy must contain a non-null `model_usage.profiles` object with
one exact profile for every `model_families` key. A worker selects only the
profile named by its authenticated constitutional `model`, checks the policy's
provider/runtime pairing (`openai`/`codex` or `anthropic`/`claude`), and sends
the exact per-call output ceiling to the provider. No provider, model, budget,
or price is inferred. Each per-call input ceiling must also cover the exact
request-body UTF-8 size plus the provider client's fixed 4096-token framing
headroom. Anthropic input rates must conservatively cover the
highest applicable ordinary, cache-write, or cache-read input price because
all reported input categories are added to the accounted total. The current
example-consumer policy intentionally has `model_usage: null`, so every worker
remains fail-inactive until reviewed profiles are protected and signed.

Model usage uses one persistent owner-only ledger per assignment-cost authority;
every process sharing that authority must use the same file. Start activation
with a fresh empty ledger: prototype event-only lines are intentionally
incompatible with the production reservation/settlement format. Before each
provider request, the sink atomically reserves and fsyncs the full per-call
maxima, then settles the observed usage afterward. A crash reservation is
replayed and never refunded, so a per-assignment budget intended for `N` calls
must fund at least `N` times every per-call maximum. The launcher validates and
replays the complete content-addressed ledger before the first call, preserving
totals across restarts; a corrupt, truncated, non-monotonic, or insecure ledger
stops startup. Back up and retain it as governance evidence. Constructing the
direct adapter once outside session rebinding prevents a live session restart
from resetting its in-memory budget.

For correctness, security, and integration assignments, the trusted parent
materializes the exact service-bound commit and runs only the policy-pinned
image and canonical command in a read-only, unprivileged, networkless Docker
container. The parent signs the bounded output hash with the separate
attestation key. After the service verifies that signature, the GitHub App
publishes the candidate's isolated-verification check before candidate check
verification. Rollback uses the controller-owned deterministic inverse-commit
executor and publishes only `refs/heads/agentic-revert/<assignment>` with its
separate write token. Neither model can access either Git credential.

Before enabling a worker, render its private environment from the example,
replace every placeholder, verify file ownership/modes and the immutable
image digest/command against the signed policy, and run:

```bash
sudo systemd-analyze verify \
  /etc/systemd/system/multi-agentic-pilot-worker@.service
sudo systemctl enable --now multi-agentic-pilot-worker@correctness-a.service
sudo systemctl status multi-agentic-pilot-worker@correctness-a.service
```

The daemon emits only allowlisted JSON status events. It starts a session from
the session claim in the freshly loaded base bearer, heartbeats at less than
the five-minute lease, reacquires a binding after session/credential failure,
and gracefully stops the session on shutdown. The offline authorization and
supervised rotation procedure below must issue a new bearer/session before a
stopped or expired worker restarts; there is deliberately no unattended holder
of Tobias's operator key.

`deploy/provisioning.example.json` is the exact constitutional input shape for
the pilot and already names Tobias and Colleague B's GitHub subjects. Replace every
`replace-*` value with audited device, clone, session, credential and worker
identifiers. The provisioner requires a proposer, all constitutional worker
roles, unique worker delegation roots, and at least two verified model
families. It inserts or verifies humans, memberships, devices, clones, agent
principals, base polling credentials, sessions, and worker registrations in
one PostgreSQL transaction and appends an immutable audit event.

Every provisioning, repository rebind, activation, and rotation mutation requires a separate
short-lived Ed25519 operator authorization. Its canonical JSON payload is bound
to the exact operation, canonical manifest SHA-256, Tobias's constitutional-
admin principal and registered device, integer `issued_at`/`expires_at` epochs
(at most 300 seconds), and a unique nonce. Sign the canonical payload offline
with the registered device key using the domain prefix
`multi-agentic-operator-authorization-v1\0`, then add the base64 signature as
`ed25519:<base64>`. The private operator key must never enter a container or the
repository. PostgreSQL verifies the same public key and device binding and
transactionally rejects authorization-hash or nonce replay.

Create each authorization on the offline operator device with the pilot-bound
signer. The private key must be an unencrypted Ed25519 PEM owned by the current
user with exact mode `0600`; its public key and fingerprint must already match
the named constitutional-admin device in the exact manifest. The output
directory must be owner-only. The signer performs no network or database
operation, refuses to follow key symlinks or replace an existing artifact, and
atomically publishes a new `0600` file:

```bash
chmod 0600 "$AGENTIC_OPERATOR_PRIVATE_KEY_FILE"
mkdir -m 0700 "$AGENTIC_OPERATOR_AUTH_DIR"
python scripts/sign_pilot_operator_authorization.py \
  --manifest deploy/provisioning.json \
  --private-key-file "$AGENTIC_OPERATOR_PRIVATE_KEY_FILE" \
  --output "$AGENTIC_OPERATOR_AUTH_DIR/provision.json" \
  --operation pilot.identity.provision \
  --human-principal-id human:tobias \
  --device-id "$AGENTIC_TOBIAS_DEVICE_ID"
```

Use a new output filename and a freshly generated authorization for every
provisioning, repository-rebind, activation, or rotation mutation. Select the
corresponding exact operation: `pilot.identity.provision`,
`pilot.repository.rebind`, `pilot.policy.activate`, or
`pilot.credentials.rotate`. The default lifetime is 300 seconds and cannot be
extended past that limit.

Run provisioning through the opt-in, short-lived `operator` Compose profile so
PostgreSQL stays on its internal network and the long-running service never
receives migration-owner authority. `AGENTIC_OPERATOR_AUTH_DIR` must be a
private directory containing `provision.json`; `AGENTIC_PRIVATE_OUTPUT_DIR`
must be an owner-only directory outside every Git checkout. Raw tokens are
never printed or stored in PostgreSQL:

```bash
docker compose --env-file deploy/compose.env.example --profile operator run --rm \
  --volume "$AGENTIC_OPERATOR_AUTH_DIR:/run/operator-authorizations:ro" \
  --volume "$AGENTIC_PRIVATE_OUTPUT_DIR:/run/operator-output" \
  operator \
  --manifest /run/config/provisioning.json \
  --signing-key-file /run/secrets/service_signing_key \
  --provision-authorization /run/operator-authorizations/provision.json \
  --worker-catalog-output /run/operator-output/worker-catalog.json \
  --token-directory /run/operator-output/tokens \
  --ttl-seconds 3600 \
  --db-password-file /run/secrets/postgres_migration_password \
  --db-host postgres --db-user agentic_migrator --db-sslmode disable
```

Copy only the non-secret worker catalog to `deploy/runtime/`, and transfer each
owner-only token file directly to its named human/device through the approved
private channel. Preserve mode `0600`. Set `AGENTIC_WORKER_CATALOG_FILE` to the
generated catalog and restart the service. Exact reruns are idempotent. A
revoked or expired base credential is never resurrected.

Before an unrevoked credential expires, gracefully stop every worker and let
its daemon persist `stop_session` (or wait until the five-minute heartbeat
lease is observably expired). A freshly signed
`pilot.credentials.rotate` authorization then rotates every opaque bearer
onto a fresh session ID while retaining its provisioned credential ID. The
transaction refuses a prior session that is still live in the latest immutable
coordination snapshot, stops its PostgreSQL session, inserts the fresh session,
rebinds the exact scope, and atomically replaces each owner-only token file.
Restarting a worker reloads that file, authenticates the new session claim,
and calls `start_session`. This is a supervised one-shot interface; no online
operator-key holder or unattended rotation broker is included:

```bash
docker compose --env-file deploy/compose.env.example --profile operator run --rm \
  --volume "$AGENTIC_OPERATOR_AUTH_DIR:/run/operator-authorizations:ro" \
  --volume "$AGENTIC_PRIVATE_OUTPUT_DIR:/run/operator-output" \
  operator \
  --manifest /run/config/provisioning.json \
  --signing-key-file /run/secrets/service_signing_key \
  --rotate-credentials \
  --rotation-authorization /run/operator-authorizations/rotation.json \
  --token-directory /run/operator-output/tokens \
  --ttl-seconds 3600 \
  --db-password-file /run/secrets/postgres_migration_password \
  --db-host postgres --db-user agentic_migrator --db-sslmode disable
```

## Repository owner transfer and audited rebind

The approved organization name is an external user decision and is deliberately
not selected by this repository. Keep the governance service stopped and the
registration disabled while performing this sequence. The rebind is accepted
only before any coordination snapshot exists and while the registration has no
active policy or emergency-stop state.

After the user has chosen the organization, transfer the existing private
GitHub repository and configure its App installation, app-bound `main`
protection, and protected policy there. Those are explicit external operations;
none of the commands below performs them. In a private copy of the already
materialized provisioning manifest, change only
`repository.canonical_remote` to the exact form
`https://github.com/<approved-org>/example-consumer.git`. Update the protected
policy to that same exact remote and commit it on protected `main`.

Create a fresh evidence bundle by naming the approved owner explicitly. The
verifier refuses another repository name, a personal owner, a redirect, or a
different immutable repository ID:

```bash
uv run python deploy/verify_protected_policy.py \
  --key-file deploy/secrets/policy_evidence_key \
  --output deploy/runtime/rebind-policy-bundle.json \
  --repository "<approved-org>/example-consumer" \
  --integration-app-id "$AGENTIC_GITHUB_APP_ID"

python scripts/sign_pilot_operator_authorization.py \
  --manifest deploy/provisioning.json \
  --private-key-file "$AGENTIC_OPERATOR_PRIVATE_KEY_FILE" \
  --output "$AGENTIC_OPERATOR_AUTH_DIR/rebind.json" \
  --operation pilot.repository.rebind \
  --human-principal-id human:tobias \
  --device-id "$AGENTIC_TOBIAS_DEVICE_ID"
```

While both artifacts are still valid, apply only the local PostgreSQL rebind.
The transaction locks the exact pilot row, verifies repository ID
`1000000001`, verifies the new org-owned signed policy evidence against the
PostgreSQL clock, consumes the operator nonce once, changes only
`canonical_remote`, and appends `pilot.repository_rebound`. It also writes a
new owner-only catalog whose clone remotes match the audit. It does not call
GitHub or change any clone:

```bash
docker compose --env-file deploy/compose.env.example --profile operator run --rm \
  --volume "$AGENTIC_OPERATOR_AUTH_DIR:/run/operator-authorizations:ro" \
  --volume "$AGENTIC_PRIVATE_OUTPUT_DIR:/run/operator-output" \
  operator \
  --manifest /run/config/provisioning.json \
  --rebind-policy-bundle /run/policy/rebind-policy-bundle.json \
  --rebind-authorization /run/operator-authorizations/rebind.json \
  --rebind-worker-catalog-output /run/operator-output/worker-catalog.json \
  --policy-evidence-key-file /run/secrets/policy_evidence_key \
  --integration-app-id "$AGENTIC_GITHUB_APP_ID" \
  --db-password-file /run/secrets/postgres_migration_password \
  --db-host postgres --db-user agentic_migrator --db-sslmode disable
```

Then explicitly update every registered clone's `origin` to the audited remote,
install the new catalog, and produce another fresh bundle for activation. The
service and workers derive the owner from PostgreSQL plus that bundle; there is
no remote environment override. If the repository has already produced a
coordination snapshot, this one-time pre-activation path fails closed and a new
reviewed migration plan is required.

For activation, constitutional provisioning must also replace the inactive
policy bundle with evidence produced by `deploy/verify_protected_policy.py`.
That utility uses authenticated, read-only GitHub API calls to verify repository
ID, privacy, organization ownership, `main` branch protection, an unchanged
branch head, and the exact policy content at that immutable commit.

Protection must have an empty legacy `contexts` list and the exact app-bound
`checks` set: `lint`, `project-build`, and `project-check` must have GitHub Actions App
ID `15368`; `agent-governance/quorum` must have the configured integration App
ID. The app-only restriction must bind both the exact integration App slug and
ID. Name-only contexts or a same-named check from another App fail closed.
Admin enforcement, blocked force-push/deletion, and an absent GitHub
pull-request review gate are also required. The service attestations are the
review authority; a GitHub review gate would block the integration App's
exact-SHA direct ref update.

The verifier signs the canonical bundle with a dedicated policy-evidence key.
`verified_at` and `expires_at` are integer epochs with a maximum 300-second
lifetime. The service rereads that file and requeries the exact PostgreSQL
registration on every request. Expiry, file replacement, policy drift,
registration disable, or emergency stop therefore fails on the next request.
A config or environment boolean cannot make the service active.

An active registration also requires the exact positive GitHub App and
installation IDs in `deploy/compose.env.example` plus the owner-only App key
described in `deploy/secrets/README.md`. The service constructs a
repository-ID/branch-bound transport only after policy activation and passes
it through a narrow merge adapter; no app token or merge authorization token
is exposed to an agent. With the default inactive registration, that Git-host
authority is not constructed and every authority operation remains rejected.

```bash
uv run python deploy/verify_protected_policy.py \
  --key-file deploy/secrets/policy_evidence_key \
  --output deploy/runtime/protected-policy-bundle.json \
  --repository "<approved-org>/example-consumer" \
  --integration-app-id "$AGENTIC_GITHUB_APP_ID"
```

The utility only reads GitHub and writes the named local bundle. It does not
change branch protection or activate the database registration. The same
authenticated verifier must refresh the file at least once inside each
300-second window using `--replace`; use a supervised host scheduler whose
failure alerts an operator. Mount the containing directory, not the individual
file, by setting `AGENTIC_POLICY_BUNDLE_DIR=./deploy/runtime` and
`AGENTIC_POLICY_BUNDLE_NAME=protected-policy-bundle.json`, so atomic refreshes
are visible inside the container. The service intentionally becomes inactive
when refresh stops.

After protection, the GitHub App installation, identities, and a fresh bundle
all exist, activate the database registration through the same provisioner by
adding these arguments to the provisioning command:

```bash
--activate-policy-bundle /run/policy/protected-policy-bundle.json \
--policy-evidence-key-file /run/secrets/policy_evidence_key \
--integration-app-id "$AGENTIC_GITHUB_APP_ID" \
--activation-authorization /run/operator-authorizations/activation.json
```

Activation is an exact, idempotent PostgreSQL transition with its own immutable
audit event naming the authorizing human, device, authorization hash, and
nonce. Protected-policy evidence is re-read and checked against the PostgreSQL
clock after the activation lock is held. Restart the governance container
immediately afterward. Do not run this activation form until GitHub protection
and the dedicated App have been independently verified.

The Git integration constructs merge commits itself on a unique full staging
ref, persists the exact tree and parent binding, verifies checks by App ID, and
uses a GraphQL `beforeOid` compare-and-swap for `main`. Changes to
`.github/workflows/**` or `.github/scripts/**` fail closed unless a trusted
isolated-verification check producer owned by the integration App is
configured on the submitted feature head. This deployment intentionally does
not provide that pre-submission producer, so CI-control mutations remain
unsupported and fail closed. That limitation is not a general pilot-activation
prerequisite: ordinary and other supported repository changes do not require
the pre-submission isolated check. The service-owned post-candidate publisher
is a separate gate and cannot authorize the earlier feature-head check.

Tailscale was not installed on the authoring host, so the Serve, certificate,
and cross-machine checks above remain live-pilot prerequisites rather than
claimed validation results.

## Remaining external activation boundary

The currently confirmed private repository is owned by the personal
`TobiasEdman` account. The local audited rebind path is implemented, but no
organization is selected here and no external state is changed. The user must
name an approved Team/Enterprise organization, authorize the repository
transfer, install the exact GitHub App, configure and verify app-bound branch
protection, and protect a policy naming the new canonical remote. Until those
external choices and checks exist, keep the pilot inactive. Never infer the
owner from GitHub's redirect; immutable repository ID `1000000001` must match
throughout.
