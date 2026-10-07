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

Materialize one external deployment root before Compose reads any authority
input. The checked-in examples are inert templates; they are never mounted
from the candidate checkout. Replace the single `/absolute/operator` prefix in
the copied Compose env file, then replace all remaining fail-closed IDs and
image-digest sentinels. Never `source` a Compose env file: Compose and POSIX
shell assignment grammars differ. Host-side operator arguments are the
separate, explicit exports below; the private env file is passed only to
`docker compose --env-file`.

```bash
set -eu
umask 077
export AGENTIC_DEPLOY_ROOT=/absolute/operator
export AGENTIC_COMPOSE_ENV_FILE="$AGENTIC_DEPLOY_ROOT/config/compose.env"
export OPERATOR_RELEASE_ROOT="$AGENTIC_DEPLOY_ROOT/release"
export AGENTIC_OPERATOR_DATA_ROOT="$AGENTIC_DEPLOY_ROOT/operator-data"
export AGENTIC_OPERATOR_AUTH_DIR="$AGENTIC_OPERATOR_DATA_ROOT/operator-authorizations"
export AGENTIC_PRIVATE_OUTPUT_DIR="$AGENTIC_DEPLOY_ROOT/private-output"
export AGENTIC_ACTIVE_BINDING_OUTPUT_DIR="$AGENTIC_OPERATOR_DATA_ROOT/active-bindings"
export AGENTIC_OPERATOR_PRIVATE_KEY_FILE="$AGENTIC_OPERATOR_DATA_ROOT/secrets/operator-ed25519.pem"
export AGENTIC_TOBIAS_DEVICE_ID=replace-with-provisioned-device-id
export AGENTIC_PROVISIONING_MANIFEST_FILE="$AGENTIC_OPERATOR_DATA_ROOT/config/provisioning.json"
export AGENTIC_POLICY_BUNDLE_DIR="$AGENTIC_DEPLOY_ROOT/policy-output"
export AGENTIC_POLICY_BUNDLE_NAME=protected-policy-bundle.json
export AGENTIC_SERVICE_SECRET_ROOT="$AGENTIC_DEPLOY_ROOT/service-secrets"
export AGENTIC_POSTGRES_SECRET_ROOT="$AGENTIC_DEPLOY_ROOT/postgres-secrets"
export AGENTIC_POSTGRES_BOOTSTRAP_PASSWORD_FILE="$AGENTIC_POSTGRES_SECRET_ROOT/postgres_bootstrap_password"
export AGENTIC_POSTGRES_MIGRATION_PASSWORD_FILE="$AGENTIC_SERVICE_SECRET_ROOT/postgres_migration_password"
export AGENTIC_POSTGRES_RUNTIME_PASSWORD_FILE="$AGENTIC_SERVICE_SECRET_ROOT/postgres_runtime_password"
export AGENTIC_SIGNING_KEY_FILE="$AGENTIC_SERVICE_SECRET_ROOT/service_signing_key"
export AGENTIC_SELECTION_SECRET_FILE="$AGENTIC_SERVICE_SECRET_ROOT/selection_secret"
export AGENTIC_POLICY_EVIDENCE_KEY_FILE="$AGENTIC_SERVICE_SECRET_ROOT/policy_evidence_key"
export AGENTIC_WORKER_ATTESTATION_KEY_FILE="$AGENTIC_SERVICE_SECRET_ROOT/worker_attestation_key"
export AGENTIC_GITHUB_APP_PRIVATE_KEY_FILE="$AGENTIC_SERVICE_SECRET_ROOT/github_app_private_key.pem"
export AGENTIC_OPERATOR_POLICY_EVIDENCE_KEY_FILE="$OPERATOR_RELEASE_ROOT/policy-evidence.key"
export AGENTIC_GITHUB_APP_ID=replace-with-positive-integer
export AGENTIC_GITHUB_INSTALLATION_ID=replace-with-positive-integer
export AGENTIC_POLICY_VERIFIER_APP_ID=replace-with-positive-integer
export AGENTIC_POLICY_VERIFIER_INSTALLATION_ID=replace-with-positive-integer
for path in \
  "$AGENTIC_DEPLOY_ROOT" \
  "$AGENTIC_COMPOSE_ENV_FILE" \
  "$AGENTIC_OPERATOR_DATA_ROOT/config/provisioning.json" \
  "$AGENTIC_DEPLOY_ROOT/private-output/worker-catalog.json" \
  "$AGENTIC_DEPLOY_ROOT/policy-output/protected-policy-bundle.json"; do
  test ! -e "$path"
done
mkdir -m 0700 "$AGENTIC_DEPLOY_ROOT"
install -d -m 0700 "$AGENTIC_DEPLOY_ROOT/config" \
  "$AGENTIC_DEPLOY_ROOT/private-output" "$AGENTIC_DEPLOY_ROOT/policy-output" \
  "$AGENTIC_ACTIVE_BINDING_OUTPUT_DIR" \
  "$AGENTIC_DEPLOY_ROOT/secrets" "$OPERATOR_RELEASE_ROOT" \
  "$AGENTIC_OPERATOR_DATA_ROOT" "$AGENTIC_OPERATOR_DATA_ROOT/config" \
  "$AGENTIC_OPERATOR_DATA_ROOT/secrets" "$AGENTIC_OPERATOR_AUTH_DIR"
install -m 0600 deploy/compose.env.example "$AGENTIC_COMPOSE_ENV_FILE"
install -m 0600 deploy/provisioning.example.json \
  "$AGENTIC_OPERATOR_DATA_ROOT/config/provisioning.json"
# Edit only the private copies; replace every placeholder before activation.
${EDITOR:?Set EDITOR} "$AGENTIC_COMPOSE_ENV_FILE" \
  "$AGENTIC_OPERATOR_DATA_ROOT/config/provisioning.json"
test "$AGENTIC_PROVISIONING_MANIFEST_FILE" = \
  "$AGENTIC_OPERATOR_DATA_ROOT/config/provisioning.json"
test "$AGENTIC_POLICY_BUNDLE_DIR" = "$AGENTIC_DEPLOY_ROOT/policy-output"
test "$AGENTIC_POLICY_BUNDLE_NAME" = protected-policy-bundle.json
test "$AGENTIC_ACTIVE_BINDING_OUTPUT_DIR" = \
  "$AGENTIC_OPERATOR_DATA_ROOT/active-bindings"
test "$AGENTIC_OPERATOR_POLICY_EVIDENCE_KEY_FILE" = \
  "$OPERATOR_RELEASE_ROOT/policy-evidence.key"
docker compose --env-file "$AGENTIC_COMPOSE_ENV_FILE" config --quiet
```

Do not start Compose yet. After the verified operator runtime below is present,
create and publish the external secret files exactly as described in
`deploy/secrets/README.md`.
`AGENTIC_SERVICE_IMAGE` must be the reviewed `0.7.6` linux/arm64 image by full
digest; its SBOM and provenance receipt are release inputs, not values inferred
from a mutable tag. Compose never builds an authority image from the live
checkout.

### Separate service-image release profile

The service image is a separate trust profile from the collaborator/operator
CLI wheel. Its only supported target is `linux/arm64` with CPython `3.12.14`.
The Dockerfile pins that platform's Python base manifest and the uv `0.11.16`
binary image by full manifest digest, installs the exact frozen lock
non-editably, runs as UID/GID 10001 on a read-only filesystem, and uses the
absolute image-internal noneditable venv interpreter. This interpreter belongs
only to the digest-bound service-image profile; it is not the operator CLI
launcher. Build only from the exact reviewed source commit in
an isolated release checkout. Publish the image plus BuildKit's SBOM and
maximal provenance attestations, then record the immutable image digest and
source revision in the authenticated release receipt:

```bash
export AGENTIC_RELEASE_SOURCE_COMMIT=replace-with-reviewed-40-hex-commit
export AGENTIC_SERVICE_IMAGE_REPOSITORY=registry.example.invalid/multi-agentic-governance-pilot
export AGENTIC_SERVICE_IMAGE_TAG="$AGENTIC_SERVICE_IMAGE_REPOSITORY:0.7.6"
export AGENTIC_SERVICE_BUILD_METADATA="$AGENTIC_DEPLOY_ROOT/release/service-image-metadata.json"
export OPERATOR_RUNTIME_ROOT="$AGENTIC_DEPLOY_ROOT/runtime-profile"
export OPERATOR_PYTHON="$OPERATOR_RUNTIME_ROOT/local/bin/python3.12"
test -x "$OPERATOR_PYTHON"
test ! -e "$AGENTIC_SERVICE_BUILD_METADATA"
test "$(git rev-parse --verify HEAD)" = "$AGENTIC_RELEASE_SOURCE_COMMIT"
test -z "$(git status --porcelain=v1 --untracked-files=all)"
docker buildx build --platform linux/arm64 \
  --build-arg SOURCE_COMMIT="$AGENTIC_RELEASE_SOURCE_COMMIT" \
  --provenance=mode=max --sbom=true \
  --metadata-file "$AGENTIC_SERVICE_BUILD_METADATA" \
  --tag "$AGENTIC_SERVICE_IMAGE_TAG" --push .
AGENTIC_SERVICE_IMAGE_DIGEST="$(
  "$OPERATOR_PYTHON" -I -S -B -c \
    'import json,sys; print(json.load(open(sys.argv[1], encoding="utf-8"))["containerimage.digest"])' \
    "$AGENTIC_SERVICE_BUILD_METADATA"
)"
case "$AGENTIC_SERVICE_IMAGE_DIGEST" in
  sha256:[0-9a-f][0-9a-f]*) ;;
  *) exit 2 ;;
esac
test "${#AGENTIC_SERVICE_IMAGE_DIGEST}" -eq 71
case "${AGENTIC_SERVICE_IMAGE_DIGEST#sha256:}" in *[!0-9a-f]*) exit 2 ;; esac
export AGENTIC_SERVICE_IMAGE="$AGENTIC_SERVICE_IMAGE_REPOSITORY@$AGENTIC_SERVICE_IMAGE_DIGEST"
docker buildx imagetools inspect "$AGENTIC_SERVICE_IMAGE"
# Put this mechanically derived immutable value in the private env file. Never
# re-resolve the mutable release tag to choose the deployment image.
printf '%s\n' "$AGENTIC_SERVICE_IMAGE"
${EDITOR:?Set EDITOR} "$AGENTIC_COMPOSE_ENV_FILE"
AGENTIC_SERVICE_IMAGE_DIGEST=${AGENTIC_SERVICE_IMAGE##*@sha256:}
test "$AGENTIC_SERVICE_IMAGE_DIGEST" != "$AGENTIC_SERVICE_IMAGE"
test "${#AGENTIC_SERVICE_IMAGE_DIGEST}" -eq 64
case "$AGENTIC_SERVICE_IMAGE_DIGEST" in *[!0-9a-f]*) exit 2 ;; esac
docker run --rm --network none --read-only --platform linux/arm64 \
  --entrypoint /app/.venv/bin/python "$AGENTIC_SERVICE_IMAGE" -I -c \
  'import importlib.metadata,os,platform,sys; assert sys.version_info[:3] == (3,12,14); assert platform.machine() == "aarch64"; assert importlib.metadata.version("multi-agentic") == "0.7.6"; assert os.environ["AGENTIC_SERVICE_SOURCE_COMMIT"] == sys.argv[1]' \
  "$AGENTIC_RELEASE_SOURCE_COMMIT"
```

The runtime smoke is networkless and reads no checkout path. Retain the
metadata receipt and registry attestations with the final image digest. A
different platform, source revision, package version, missing attestation, or
mutable tag is a new release and cannot reuse this activation evidence.

### Verified external operator runtime

Every host-side authority command below runs from the reviewed noneditable
wheel through the exact external runtime profile; no repository shim, ambient
`python`, `uv`, `gh`, console-script lookup, or virtualenv interpreter is an
operator entrypoint. Derive each relative executable path from the signed
Linux-aarch64 profile in `toolchain-lock.json`; the values below are that
profile's exact layout. The separate policy-verifier App key is downloaded once
through the approved GitHub App administration channel, stored as the direct
owner-only release-root child `policy-app.pem`, and never enters the repository
or service container:

```bash
export OPERATOR_RUNTIME_ROOT="$AGENTIC_DEPLOY_ROOT/runtime-profile"
export OPERATOR_PYTHON="$OPERATOR_RUNTIME_ROOT/local/bin/python3.12"
export OPERATOR_GIT="$OPERATOR_RUNTIME_ROOT/bin/git"
export OPERATOR_PREFIX="$AGENTIC_DEPLOY_ROOT/noneditable-venv"
export OPERATOR_SITE="$OPERATOR_PREFIX/lib/python3.12/site-packages"
export OPERATOR_VERIFIER="$OPERATOR_SITE/agentic_task/verified_toolchain.py"
export RELEASE_LOCK="$OPERATOR_RELEASE_ROOT/toolchain-lock.json"
export OPERATOR_WHEEL="$OPERATOR_RELEASE_ROOT/multi_agentic-0.7.6-py3-none-any.whl"
export AGENTIC_POLICY_VERIFIER_PRIVATE_KEY_FILE="$OPERATOR_RELEASE_ROOT/policy-app.pem"
export PILOT_REPO=/absolute/collaborator/example-consumer
export POLICY_OUTPUT_ROOT="$AGENTIC_DEPLOY_ROOT/policy-output"
export AGENTIC_OPERATOR_POLICY_EVIDENCE_KEY_FILE="$OPERATOR_RELEASE_ROOT/policy-evidence.key"
export OPERATOR_NAME='Tobias Edman'
export OPERATOR_EMAIL='operator@example.invalid'
chmod 0600 "$AGENTIC_POLICY_VERIFIER_PRIVATE_KEY_FILE"
test -x "$OPERATOR_PYTHON"
test -x "$OPERATOR_GIT"
test -f "$OPERATOR_VERIFIER"
test -f "$RELEASE_LOCK"
test -f "$OPERATOR_WHEEL"
test -f "$AGENTIC_POLICY_VERIFIER_PRIVATE_KEY_FILE"
test "$POLICY_OUTPUT_ROOT" = "$AGENTIC_POLICY_BUNDLE_DIR"
test "$AGENTIC_POLICY_BUNDLE_NAME" = protected-policy-bundle.json
test "$AGENTIC_PROVISIONING_MANIFEST_FILE" = \
  "$AGENTIC_OPERATOR_DATA_ROOT/config/provisioning.json"
test "$AGENTIC_OPERATOR_POLICY_EVIDENCE_KEY_FILE" = \
  "$OPERATOR_RELEASE_ROOT/policy-evidence.key"

agentic_verified() {
  "$OPERATOR_PYTHON" -I -S -B \
    -X pycache_prefix=/dev/null/agentic-toolchain-pycache-disabled \
    "$OPERATOR_VERIFIER" \
    --repo "$PILOT_REPO" \
    --operator-prefix "$OPERATOR_PREFIX" \
    --install-profile operator \
    --runtime-root "$OPERATOR_RUNTIME_ROOT" \
    --git "$OPERATOR_GIT" \
    --trust-root "$OPERATOR_RELEASE_ROOT" \
    --release-lock "$RELEASE_LOCK" \
    --wheel "$OPERATOR_WHEEL" \
    --author-name "$OPERATOR_NAME" --author-email "$OPERATOR_EMAIL" \
    "$@"
}
```

No deployment was performed when these files were authored. Before initial
policy verification and identity provisioning, start only the database and
run the one-shot migration. The final worker catalog and active policy bundle
remain absent until their reviewed producers publish them atomically:

```bash
docker compose --env-file "$AGENTIC_COMPOSE_ENV_FILE" up -d postgres
docker compose --env-file "$AGENTIC_COMPOSE_ENV_FILE" run --rm migrate
docker compose --env-file "$AGENTIC_COMPOSE_ENV_FILE" ps
```

The API is always published only on `127.0.0.1:8443`; Compose has no public or
Tailscale-IP bind override. Tailscale Serve terminates HTTPS and proxies to that
loopback listener. Tailscale reachability is not application identity, so all
authority routes still require short-lived scoped bearer credentials.

After Tailscale is installed, authenticated, and HTTPS is enabled for the
tailnet, start the governance container first — with the default inactive
registration it serves only `/healthz` and rejects every authority operation —
then configure the private ingress deliberately. The health probe below fails
until governance is running, which is the intended order:

```bash
docker compose --env-file "$AGENTIC_COMPOSE_ENV_FILE" up -d governance
docker compose --env-file "$AGENTIC_COMPOSE_ENV_FILE" ps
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
docker compose --env-file "$AGENTIC_COMPOSE_ENV_FILE" down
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
`AGENTIC_GOVERNANCE_ACTIVE_BINDING_FILE` created only by the wheel-owned
`agentic-active-binding` command through the verified `operator` profile. The
repository `deploy/create_active_binding.py` file is a refusal shim. The host
command authenticates to the coordination service, binds the exact protected
registration/policy, local clone, reviewed Git path/digest, installed prewrite
module, principal/session/credential, expiry, and revocation state, then
atomically writes the service-signed mode-`0600` receipt under
`$AGENTIC_OPERATOR_DATA_ROOT/active-bindings`. Manual binding JSON is invalid.
The signing secret never leaves the service.

The exact full argument vector and managed-hook template are in
`deploy/hooks/README.md`. In outline, after provisioning the direct-child
governance origin/token files and starting the authenticated proposer session:

```bash
export AGENTIC_GOVERNANCE_URL=https://governance.tailnet.example
export AGENTIC_GOVERNANCE_CREDENTIAL_ROOT=/absolute/operator/governance-credentials
export AGENTIC_GOVERNANCE_ORIGIN_FILE="$AGENTIC_GOVERNANCE_CREDENTIAL_ROOT/origin.txt"
export AGENTIC_GOVERNANCE_TOKEN_FILE="$AGENTIC_GOVERNANCE_CREDENTIAL_ROOT/governance.token"
export ACTIVE_BINDING_FILE="$AGENTIC_ACTIVE_BINDING_OUTPUT_DIR/example-consumer-REPLACE_WITH_UNIQUE_NONCE.json"
test ! -e "$ACTIVE_BINDING_FILE"

agentic_verified \
  --governance-url "$AGENTIC_GOVERNANCE_URL" \
  --governance-credential-root "$AGENTIC_GOVERNANCE_CREDENTIAL_ROOT" \
  --governance-origin-file "$AGENTIC_GOVERNANCE_ORIGIN_FILE" \
  --governance-token-file "$AGENTIC_GOVERNANCE_TOKEN_FILE" \
  --operator-data-root "$AGENTIC_OPERATOR_DATA_ROOT" \
  agentic-active-binding -- \
  --target-branch main \
  --request-id active-binding-REPLACE_WITH_UNIQUE_NONCE \
  --allowed-read-tool Read --allowed-read-tool Glob \
  --allowed-read-tool Grep --allowed-read-tool view_image \
  --allowed-read-tool update_plan \
  --output "$ACTIVE_BINDING_FILE"
```

The guard's dual opt-in is repository-specific: unrelated repositories no-op.
After a protected policy plus exact local origin opts this pilot in, the parent
session must supply the live governance URL/token file, target branch, session,
task, and fencing token. Missing or stale context, service/registration drift,
generic shell execution, or a denied path fails closed before the tool runs.
Do not start an active proposer with hooks disabled, bypass-hook trust, an
unhooked mutation-capable MCP/tool, or a runtime that ignores a synchronous
`permissionDecision: deny`. Repo-local hooks may add defense in depth but must
not be the only copy. Every Bash call and every direct console-script broker is
denied. Active sessions use only repo-scoped intrinsic read tools and governed
structured edit calls; publishing from an autonomous proposer session remains
unsupported until a separately reviewed structured publisher exists.

## Run the autonomous workers

Workers run as trusted host controllers, not as another Compose service. This
keeps the governance container away from the Docker socket and keeps model,
Git, bearer, policy-evidence, and attestation secrets out of the networkless
verification container. The verified launcher ultimately replaces itself with
the wheel-owned `agentic-pilot-worker` console script; the repository
`scripts/run_pilot_worker.py` file is a development-only shim and is never a
production execution path. The controller always uses
`DirectModelJSONAdapter` and never launches a model subprocess.

The worker has a separate root-owned Linux arm64/CPython 3.12.14 runtime
profile at `/opt/multi-agentic-worker-runtime`: exact reviewed base runtime,
Git, and Docker client under `runtime/`, the detached lock and wheel under
`release/`, plus a noneditable wheel installation with both `operator` and
`service` extras under `venv/`. Provision that tree from the
same authenticated wheel/lock/wheelhouse release flow as the operator profile,
then make it recursively non-writable by every worker account. Do not install
or execute a repository checkout, a mutable tag, an editable package, or a
checkout-local `.venv`. The systemd unit invokes the profile-bound base CPython
with `-I -S -B`, the absolute wheel-owned verifier module, detached release
lock, wheel, runtime root, and worker credential root. After every binding
passes, the verifier uses `execve` to start the worker; it is intentionally not
wrapped in the bounded short-command runner. The worker environment binds Git
and Docker to exact runtime-profile executables plus their reviewed digests;
neither executable is resolved through `PATH`.
`deploy/systemd/multi-agentic-pilot-worker@.service` is the hardened supervisor
template and `deploy/worker.env.example` documents its complete non-secret
configuration.

Create one dedicated Unix account and one owner-controlled state tree per
constitutional worker. The example unit instance `correctness-a` runs as
`agentic-correctness-a`, reads
`/etc/multi-agentic/workers/correctness-a/worker.env`, and writes only under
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

A worker can only be enabled after its identity exists: run the
constitutional provisioning described below first, so the worker's principal,
credential, and session claim are present in PostgreSQL and its base bearer
has been transferred into the worker's private directory. Enabling the unit
before provisioning fail-closes on startup with no session. Then render the
worker's private environment from the example, replace every placeholder,
verify file ownership/modes and the immutable image digest/command against
the signed policy, and run:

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

### Runtime watchers — a hard precondition for autonomy

`deploy/systemd/multi-agentic-runtime-watcher@.service` supervises one
`agentic-pilot-watcher` per required receiver principal. Use a distinct instance
name, OS user, credential directory and journal for each principal, including
two principals using the same runtime. The runtime itself is set in that
instance's environment. The watcher
authenticates with its own bearer, polls the signed delivery outbox on a
bounded cadence, invokes the host-configured wake command per delivery
(fail-closed: a non-zero exit leaves the delivery unacknowledged for
redelivery), and maintains the durable handled journal.

The verified launcher takes `agentic-pilot-watcher -- --environment-file
ABSOLUTE_PATH`. The configuration must be a direct child of the already verified
credential root, owned by that watcher's OS user with mode 0600 and no links.
`deploy/watcher.env.example` lists the exact accepted keys. It is parsed as data;
unknown keys, duplicate entries, shell `export` syntax and mismatched launcher
bindings are refused. Ambient watcher variables are discarded. The launcher
executes the watcher in place after verification, so it retains the supervised
PID and signal delivery without the short-command runner's 120-second limit.

Create the journal and `TMPDIR` directories before starting the unit, both
current-owner mode 0700. They must be disjoint from one another, the repository,
Git metadata, credential root, release trust root and verified runtime. The wake
adapter remains an operator-configured executable on a read-only path; parsing
its absolute argv does not itself establish receiver acceptance or code trust.
The same explicit environment-file interface is available to the macOS
supervisor owned by task 0021; this launcher change does not install that service.

The supervisor requires the service capability `bound_session_heartbeat`. It
starts the bearer-bound session or resumes that exact live session only when
clone, worktree, role, runtime and model match. It renews before polls and ACKs,
during idle waits and while a wake command runs, at one third of the reported
session lease or 60 seconds, whichever is shorter. A long polling interval
therefore does not by itself expire the five-minute session.

A failed renewal stops the active wake process group and leaves the delivery
unacknowledged. A separate watchdog enforces the command deadline and shutdown
while renewal I/O is blocked; the supervisor still waits for that I/O's transport
timeout to unwind (10 seconds by default). Command children must remain in that
process group. Remote errors are logged by type without response bodies, retried
with bounded backoff, and stop the supervisor after ten consecutive failures.

Session heartbeats do not extend bearer expiry or reactivate an expired/stopped
session. After host sleep or credential failure, the watcher reloads its credential
file and can start an externally provisioned replacement session. The supervised
credential rotation procedure below remains required: the watcher has no signing
key and cannot issue its own replacement. Generic deliveries stay addressed to
their original receiver session. When assignment delivery is explicitly enabled,
the watcher requests `recover_previous_sessions=true`; the service can then rebind
an outstanding service-owned obligation from a dead session to the authorized
replacement without creating another assignment. These recovery paths are tested
locally; actual two-host operation and managed macOS startup remain unverified.

### Physical two-host acceptance evidence

Once the reviewed 0.7 release and task-0019 stack are installed, run
`agentic-task acceptance <command> <absolute-repository> ...` through the verified
coordination launcher for `capture-session`, `record-provenance`, `capture-service`
and `verify-online`. This supplies the checked repository, runtime, origin and
credential bindings. Local `capture-host`, `assemble` and `verify` still use
`python -m agentic_task.two_host_acceptance` from that coordination profile.
Together these commands capture each host's redacted release/session/log digests,
export the authenticated service audit and terminal status, and check the complete
interruption/recovery workflow. The exact agent-operated sequence and evidence
boundary are in
[`docs/specs/two-host-acceptance.md`](../docs/specs/two-host-acceptance.md).

A simulation can validate the schema but never sets `physical_acceptance`.
Each physical host uses `record-provenance` with its live base-session bearer to
store the redacted observation digest as an immutable PostgreSQL-backed service
audit event. The service derives the device, clone, worktree, runtime, model and
session binding; neither agent receives a signing key. The command reopens the
reviewed installed release and accepts only its exact pinned project and HTTPS
origin together with the verified credential root and owner-only token path.
Environment variables, JSON configuration and the external origin-lock file only
repeat the release pin; a local agent can rewrite them, so they are not a trust
anchor. The command rejects a changed origin before reading the bearer and rejects
a wrong live principal before the immutable mutation. Offline
verification still remains non-physical. Only `verify-online`, after one fresh
authenticated `acceptance_snapshot` binds the complete audit and terminal status
inside the PostgreSQL project transaction, can set `physical_acceptance: true`.
The source currently pins the reserved, non-routable
`https://governance.tailnet.example` origin. A separate reviewed activation
change must pin the provisioned service origin and build the installed release.
That release step and the absence of a Tobias/Colleague B run remain explicit blockers;
these commands do not activate the pilot.

Handled receipts are written to a private temporary file, fsynced, and published
with an exclusive hard link before syncing the directory. A process exit during
writing therefore cannot expose a torn final receipt. Retries revalidate and sync
an existing receipt before ACK; competing receipts are never overwritten. Orphaned
temporary files are ignored. Existing malformed final receipts still fail closed
and require reconciliation; the service must not silently treat them as handled.
This protects the journal boundary. A wake followed by a crash or journal failure
can still repeat, so receiver acceptance and effects must be reconciled by delivery
ID. A successful wake command alone does not establish agent acceptance.

Every authenticated poll refreshes that principal and session's watcher lease in the
governance service. The backend refuses `authorize_merge` and `record_merge`
with `autonomous_stack_unavailable` unless **all** of the following are live:
the Git-host merge gateway, the signed delivery outbox, its
external-observation gateway, and a fresh lease (default 900 s) for every
required principal, plus the configured runtime coverage. The default required
set is every principal in the operator-owned worker catalogue. The factory's
`autonomous_watcher_principals` argument can select an explicit non-empty subset
for a deployment with optional workers; unknown and duplicate IDs are rejected.
The shipped entrypoint uses the full catalogue. An empty bootstrap catalogue
permits setup but never autonomous readiness. Requests and stored snapshots
cannot choose or reduce the required set.

Proofs retain their project, principal, session and credential binding. An
expired/stopped session, revoked credential or expired bearer no longer counts,
even while the watcher lease remains fresh. Production reuses the credential
verifier's revocation check on each readiness calculation and fails closed if
that authority cannot be read. A different person's agent of the same runtime
cannot satisfy the missing principal. `live_watcher_sessions` exposes the
validated session proofs; `live_runtime_watchers` is only an aggregate diagnostic.
This does not transfer deliveries addressed to an old session; obligation
reconciliation remains a separate requirement of task 0019.

Leases are persisted with the current service startup ID,
so they survive separate database transactions. A new service factory generates
a new ID independently of the stored snapshot: after restart each watcher must
poll again before autonomy resumes. Run one active service process per project,
as the shipped `workers=1` entrypoint does. Multiple overlapping instances are
unsupported: their distinct startup IDs invalidate one another's leases.
Running a watcher for every required principal is a deployment precondition for
autonomous merge. Runtime-only snapshots require fresh participant polls.

The watcher environment file
(`/etc/multi-agentic/watchers/<principal-instance>/watcher.env`) sets
`AGENTIC_WATCHER_PROJECT_ID`, `AGENTIC_WATCHER_JOURNAL_ROOT`,
`AGENTIC_WATCHER_WAKE_COMMAND_JSON` (absolute-path argv on a read-only path),
`AGENTIC_WATCHER_CLONE_ID`, `AGENTIC_WATCHER_WORKTREE_ID`,
`AGENTIC_WATCHER_ROLE`, `AGENTIC_WATCHER_RUNTIME`, `AGENTIC_WATCHER_MODEL`,
and optionally `AGENTIC_WATCHER_POLL_SECONDS` (5–300, default 60) and
`AGENTIC_WATCHER_WAKE_TIMEOUT_SECONDS`. The watcher receives no Git
credential, no database access, and no App key. The legacy `tell` inbox is
not connected to this authenticated machinery and can never satisfy the lease
or carry an approval. Its separate same-machine convenience path may wake an
idle Claude session through `asyncRewake` or queue a body-free pointer to a
registered Codex task. Those notifications remain self-declared, UNTRUSTED
coordination data; they neither refresh watcher liveness nor replace signed
delivery, external observation, GitHub checks, or SHA-bound review.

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
test -d "$AGENTIC_OPERATOR_AUTH_DIR"
agentic_verified --operator-data-root "$AGENTIC_OPERATOR_DATA_ROOT" \
  agentic-operator-sign -- \
  --manifest "$AGENTIC_PROVISIONING_MANIFEST_FILE" \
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
docker compose --env-file "$AGENTIC_COMPOSE_ENV_FILE" --profile operator run --rm \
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

Keep the non-secret worker catalog at the external
`$AGENTIC_DEPLOY_ROOT/private-output/worker-catalog.json` path already mounted
by `AGENTIC_WORKER_CATALOG_FILE`, and transfer each owner-only token file
directly to its named human/device through the approved private channel.
Preserve mode `0600` and restart the service. Reconciliation may be repeated
only with a new short-lived authorization and a new nonce; replaying the exact
authorization is deliberately rejected. Existing output bytes must either be
identical or use a separately reviewed versioned output path. A revoked or
expired base credential is never resurrected.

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
export ROTATION_AUTHORIZATION="$AGENTIC_OPERATOR_AUTH_DIR/rotation-REPLACE_WITH_UNIQUE_NONCE.json"
test ! -e "$ROTATION_AUTHORIZATION"
agentic_verified --operator-data-root "$AGENTIC_OPERATOR_DATA_ROOT" \
  agentic-operator-sign -- \
  --manifest "$AGENTIC_PROVISIONING_MANIFEST_FILE" \
  --private-key-file "$AGENTIC_OPERATOR_PRIVATE_KEY_FILE" \
  --output "$ROTATION_AUTHORIZATION" \
  --operation pilot.credentials.rotate \
  --human-principal-id human:tobias \
  --device-id "$AGENTIC_TOBIAS_DEVICE_ID"
docker compose --env-file "$AGENTIC_COMPOSE_ENV_FILE" --profile operator run --rm \
  --volume "$AGENTIC_OPERATOR_AUTH_DIR:/run/operator-authorizations:ro" \
  --volume "$AGENTIC_PRIVATE_OUTPUT_DIR:/run/operator-output" \
  operator \
  --manifest /run/config/provisioning.json \
  --signing-key-file /run/secrets/service_signing_key \
  --rotate-credentials \
  --rotation-authorization "/run/operator-authorizations/${ROTATION_AUTHORIZATION##*/}" \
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
different immutable repository ID. Run only the verifier installed in the
reviewed wheel through the verified launcher. The repository shim refuses to
run, and neither ``PATH``, ``uv``, nor ``gh`` is part of this authority path.
Every path below is an absolute path from the reviewed operator release; the
`OPERATOR_PYTHON` value is the profile-bound base interpreter recorded in the
release lock (never the virtual environment interpreter); the
policy key and GitHub App key are direct owner-only children of the external
release trust root, and the output root is a distinct external owner-only
directory:

```bash
test "$AGENTIC_GITHUB_APP_ID" -gt 0
test "$AGENTIC_GITHUB_INSTALLATION_ID" -gt 0
test "$AGENTIC_POLICY_VERIFIER_APP_ID" -gt 0
test "$AGENTIC_POLICY_VERIFIER_INSTALLATION_ID" -gt 0

agentic_verified agentic-policy-verify -- \
  --trust-root "$OPERATOR_RELEASE_ROOT" \
  --key-file "$AGENTIC_OPERATOR_POLICY_EVIDENCE_KEY_FILE" \
  --github-app-private-key-file "$AGENTIC_POLICY_VERIFIER_PRIVATE_KEY_FILE" \
  --output-root "$POLICY_OUTPUT_ROOT" \
  --output "$POLICY_OUTPUT_ROOT/rebind-policy-bundle.json" \
  --repository "<approved-org>/example-consumer" \
  --github-app-id "$AGENTIC_POLICY_VERIFIER_APP_ID" \
  --github-installation-id "$AGENTIC_POLICY_VERIFIER_INSTALLATION_ID" \
  --integration-app-id "$AGENTIC_GITHUB_APP_ID"

agentic_verified --operator-data-root "$AGENTIC_OPERATOR_DATA_ROOT" \
  agentic-operator-sign -- \
  --manifest "$AGENTIC_PROVISIONING_MANIFEST_FILE" \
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
docker compose --env-file "$AGENTIC_COMPOSE_ENV_FILE" --profile operator run --rm \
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
policy bundle with evidence produced by the wheel-installed
`agentic-policy-verify` command through the verified launcher. That utility
uses authenticated, read-only GitHub App API calls to verify repository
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
installation IDs in the sourced private `$AGENTIC_COMPOSE_ENV_FILE` plus the owner-only App key
described in `deploy/secrets/README.md`. The service constructs a
repository-ID/branch-bound transport only after policy activation and passes
it through a narrow merge adapter; no app token or merge authorization token
is exposed to an agent. With the default inactive registration, that Git-host
authority is not constructed and every authority operation remains rejected.
The repository-scoped installation must grant exactly `contents: write`,
`statuses: write`, `checks: write`, `metadata: read`, and
`pull_requests: read`. Pull-request read access is required to bind the exact
private-repository PR before merge and to reconcile a lost response after an
already-applied compare-and-swap; no pull-request write grant is required.

```bash
agentic_verified agentic-policy-verify -- \
  --trust-root "$OPERATOR_RELEASE_ROOT" \
  --key-file "$AGENTIC_OPERATOR_POLICY_EVIDENCE_KEY_FILE" \
  --github-app-private-key-file "$AGENTIC_POLICY_VERIFIER_PRIVATE_KEY_FILE" \
  --output-root "$POLICY_OUTPUT_ROOT" \
  --output "$POLICY_OUTPUT_ROOT/protected-policy-bundle.json" \
  --repository "<approved-org>/example-consumer" \
  --github-app-id "$AGENTIC_POLICY_VERIFIER_APP_ID" \
  --github-installation-id "$AGENTIC_POLICY_VERIFIER_INSTALLATION_ID" \
  --integration-app-id "$AGENTIC_GITHUB_APP_ID"
```

The policy-verifier App installation grants exactly `administration: read`,
`contents: read`, and `metadata: read`; it has no write permission. The utility
only reads GitHub and writes the named descriptor-bound local bundle. It does
not change branch protection or activate the database registration. The same
authenticated verifier must refresh the file at least once inside each
300-second window. Before every refresh, hash the current file with the
profile-bound base interpreter and pass that exact value as
`--replace-if-sha256`; a stale scheduler cannot overwrite a bundle another
operator has promoted. Use a supervised host scheduler whose failure alerts
an operator. Mount the external output directory, not the individual file, as
the service policy-bundle directory so atomic refreshes are visible inside the
container. The service intentionally becomes inactive when refresh stops:

```bash
CURRENT_POLICY_SHA256="$(
  "$OPERATOR_PYTHON" -I -S -B -c \
    'import hashlib,sys; print(hashlib.file_digest(open(sys.argv[1], "rb"), "sha256").hexdigest())' \
    "$POLICY_OUTPUT_ROOT/protected-policy-bundle.json"
)"
agentic_verified agentic-policy-verify -- \
  --trust-root "$OPERATOR_RELEASE_ROOT" \
  --key-file "$AGENTIC_OPERATOR_POLICY_EVIDENCE_KEY_FILE" \
  --github-app-private-key-file "$AGENTIC_POLICY_VERIFIER_PRIVATE_KEY_FILE" \
  --output-root "$POLICY_OUTPUT_ROOT" \
  --output "$POLICY_OUTPUT_ROOT/protected-policy-bundle.json" \
  --replace-if-sha256 "$CURRENT_POLICY_SHA256" \
  --repository "<approved-org>/example-consumer" \
  --github-app-id "$AGENTIC_POLICY_VERIFIER_APP_ID" \
  --github-installation-id "$AGENTIC_POLICY_VERIFIER_INSTALLATION_ID" \
  --integration-app-id "$AGENTIC_GITHUB_APP_ID"
```

After protection, the GitHub App installation, identities, and a fresh bundle
all exist, create a distinct activation authorization and run the reviewed
one-shot operator job on PostgreSQL's internal network:

```bash
export ACTIVATION_AUTHORIZATION="$AGENTIC_OPERATOR_AUTH_DIR/activation-REPLACE_WITH_UNIQUE_NONCE.json"
test ! -e "$ACTIVATION_AUTHORIZATION"
agentic_verified --operator-data-root "$AGENTIC_OPERATOR_DATA_ROOT" \
  agentic-operator-sign -- \
  --manifest "$AGENTIC_PROVISIONING_MANIFEST_FILE" \
  --private-key-file "$AGENTIC_OPERATOR_PRIVATE_KEY_FILE" \
  --output "$ACTIVATION_AUTHORIZATION" \
  --operation pilot.policy.activate \
  --human-principal-id human:tobias \
  --device-id "$AGENTIC_TOBIAS_DEVICE_ID"
docker compose --env-file "$AGENTIC_COMPOSE_ENV_FILE" --profile operator run --rm \
  --volume "$AGENTIC_OPERATOR_AUTH_DIR:/run/operator-authorizations:ro" \
  operator \
  --manifest /run/config/provisioning.json \
  --signing-key-file /run/secrets/service_signing_key \
  --activate-policy-bundle /run/policy/protected-policy-bundle.json \
  --policy-evidence-key-file /run/secrets/policy_evidence_key \
  --integration-app-id "$AGENTIC_GITHUB_APP_ID" \
  --activation-authorization "/run/operator-authorizations/${ACTIVATION_AUTHORIZATION##*/}" \
  --db-password-file /run/secrets/postgres_migration_password \
  --db-host postgres --db-user agentic_migrator --db-sslmode disable
docker compose --env-file "$AGENTIC_COMPOSE_ENV_FILE" up -d governance
docker compose --env-file "$AGENTIC_COMPOSE_ENV_FILE" ps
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

## Optional accepted-review comment publisher

Task 0032 connects accepted goal-bound review records to a durable SQL queue.
Both approval and rejection results are historical notices. They grant no
native GitHub approval, quorum credit or merge authority. Legacy reviews
without a goal are recorded as `excluded: legacy_review_without_goal` in
authenticated `approval_status`; they do not block eligible publications.

The default deployment does not run this process. After separate activation
approval, an operator can include `compose.comments.yaml` from the reviewed
release and enable its `comments` profile (Compose >=2.24.0). The release owner
must include and verify this new overlay in the immutable release bundle;
an existing release receipt does not cover it. Do not mount candidate source.

Prepare an owner-controlled external copy of
`deploy/comment-publication.example.json`. Its zero App/user IDs deliberately
fail validation. Verify the numeric repository ID and GraphQL node ID, the
separate publisher App and exact bot user ID/node/login, and the approved
current repository owner. The App uses only `issues:write`,
`pull_requests:read`, and `metadata:read`; it must use a different App and RSA
key from the integration App. Configure the external file, key and installation
ID paths in the private Compose env file. No token or private key belongs in
the JSON configuration.

Set `accepted_after` to an explicit UTC cutover and `ttl_seconds` to the
maximum age at which a new notice may be posted (60–604800 seconds).
The deadline is acceptance time plus that TTL, never restart time. Existing
jobs retain their original target, publisher, content and deadline after
configuration changes. `enabled:false` keeps publication paused while the
producer records obligations. Migrator mode validates the optional
`AGENTIC_COMMENT_PUBLICATION_FILE` and saves its protected configuration in
`publication_projects`; the runtime role cannot change it. Migration without
that file preserves existing configuration.

Stop older service processes before this upgrade. Once a project publication
configuration exists, the database rejects snapshot writes from older
processes that cannot atomically create publication jobs. Both snapshot and
indexed writers require the new code; a disabled publication configuration
does not remove this fence. Start the reviewed governance service and, only
after activation is approved, the separate `comment-publisher` service. It
uses `AGENTIC_PROCESS_MODE=dispatch-comments`, publishes no TCP port, runs in
the foreground, and has deployment-managed restart and SIGTERM handling.
No model process is launched by this publisher.

The dispatcher uses short database transactions, then releases locks before
GitHub I/O. It configures libpq `connect_timeout=5`, `statement_timeout=10000`
and `lock_timeout=3000` (the last two are milliseconds). HTTP is bounded and
closed at process exit; stop is checked at publication request/page boundaries
and before POST. An in-flight request can
finish during shutdown, so any unknown outcome remains in the independent
attempt journal. Restart performs GET reconciliation, never a second POST.
After three consecutive cycle failures the process exits nonzero for the
deployment restart/log surface. Per-job errors and retry dates remain visible
in authenticated `approval_status.publications`; retries back off to one hour.

Use the current registered policy for publication. Superseded rounds, changed
policies and elapsed deadlines prevent new effects. Already armed historical
attempts may be reconciled under current same-project read authority even
after the worker credential or old policy expires. Disabled registration,
emergency stop or a mismatched publisher prevents external calls. Such history
stays visible and requires restoration of valid authority for reconciliation.
Publisher startup verifies the immutable provisioning audit and exact catalog
bytes, then restores committed source history without requiring active worker
credentials. The normal API service retains its live-worker admission checks.

Migration 0007 may be reversed only before any project publication
configuration exists. It locks the affected tables before checking emptiness.
Never delete publication or effect history to make a downgrade or retry work.
Production activation, real GitHub posting and acceptance on Tobias's and
Colleague B's physical machines remain separate from the simulated integration tests.

## Optional durable merge observer

Task 0033 closes the lost-merge-result gap described in
[`docs/specs/merge-effect-recovery.md`](../docs/specs/merge-effect-recovery.md).
The normal governance service remains the sole process that can advance the
protected branch. Immediately before its exact CAS, it commits an immutable
attempt on a separate database connection. A repeated or concurrent call with
that attempt can only enter recovery; it receives no second CAS permission.

The default deployment does not run recovery. Before a reviewed activation,
create this file in the owner-controlled external configuration directory:

```json
{
  "project_id": "example-consumer-pilot",
  "service_identity": "github-app:example-consumer-governance",
  "owner": "TobiasEdman",
  "repository": "example-consumer",
  "repository_id": 1000000001,
  "repository_node_id": "REPLACE_WITH_VERIFIED_REPOSITORY_NODE_ID",
  "target_branch": "main",
  "integration_app_id": 0,
  "authorized_after": "2026-09-11T00:00:00Z",
  "enabled": false
}
```

Replace the repository GraphQL node ID and integration App ID, set an explicit
UTC `authorized_after` cutover, and review `enabled`. The JSON contains no
private key. The migrator validates it through
`AGENTIC_MERGE_RECOVERY_FILE` and stores it in PostgreSQL. First provisioning
is refused if any merge authorization already exists. Repository, service,
App and cutover fields are immutable afterwards; only `enabled` may change.

Stop old governance processes before provisioning. Once a recovery project
exists, migration 0008 rejects snapshot writes from binaries that do not set
the new writer-generation marker. The current writer materializes every
authorization subject before it inserts the marked snapshot in the same
transaction. A disabled configuration keeps this compatibility fence while
denying CAS admission and observation.

After the release owner has included and verified the optional overlay, the
operator sequence is:

```sh
docker compose --env-file "$AGENTIC_COMPOSE_ENV_FILE" \
  -f compose.yaml -f compose.merge-recovery.yaml run --rm migrate
docker compose --env-file "$AGENTIC_COMPOSE_ENV_FILE" \
  -f compose.yaml -f compose.merge-recovery.yaml \
  --profile merge-recovery up -d governance merge-observer
```

The `merge-observer` process publishes no port and launches no model. Although
it uses the configured integration App installation, its installation token is
requested with only `contents:read`, `metadata:read` and
`pull_requests:read`. Its transport accepts only the exact merged-PR GraphQL
query and exact commit GET. The CAS API remains unavailable in this process.

The dispatcher checks current signed policy and repository registration before
and during observation. GitHub I/O occurs outside the project transaction.
It verifies the immutable PR plus commit SHA, tree and ordered parents; current
branch state, current CI and staging refs cannot substitute. It then settles
the result under the project lock. Expired worker credentials are irrelevant
to this historical read and are never impersonated.

Inspect authenticated `approval_status.merge_recovery`. `armed` or `returned`
means the outcome is still uncertain and the next action is
`observe_exact_merge`. `observed` waits for local settlement. `settled` creates
the ordinary monitor responsibility. `historical` preserves exact evidence
but reports that newer workflow state prevented settlement. Errors and retry
times remain visible; never delete journal rows to force another merge attempt.

Migration 0008 can be reversed only before any recovery configuration or
history exists. The downgrade locks recovery and snapshot tables and refuses
destructive removal. Production activation, real GitHub observation and
two-computer acceptance remain separate from the local tests.
