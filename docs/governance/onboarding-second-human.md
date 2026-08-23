# Onboarding the second human: Colleague B

Operator sequence for adding Colleague B to the `example-consumer-pilot`
governance domain. Two-person pilot, one service, agent-governed
routine collaboration; humans keep only provisioning, membership, and
the kill switch (see
[`../../../lessons-repo/SPEC_MULTI_USER_AGENT_GOVERNANCE.md`](../../../lessons-repo/SPEC_MULTI_USER_AGENT_GOVERNANCE.md)
§Authority model, and [`protocol-v1.md`](protocol-v1.md)).

Nothing here activates governance. The checked-in registration is
disabled; activation is the separate audited provisioning step in
[`../../deploy/README.md`](../../deploy/README.md) and must not happen
before the acceptance review of `wip/multi-user-governance` is closed.

## Preconditions (already true or in this branch)

- Colleague B is modeled in the provisioning manifest template
  ([`../../deploy/provisioning.example.json`](../../deploy/provisioning.example.json)):
  `human:colleague_b`, external subject `github:colleague-b`,
  non-constitutional-admin. **Confirm the GitHub username with Colleague B
  before provisioning — the template value is unverified.**
- The pilot service runs on Tobias' machine, published only on
  `127.0.0.1:8443` behind Tailscale Serve. Colleague B reaches it only over
  the tailnet.

## Step 1 — Tobias: repository + network membership

1. Invite Colleague B as a collaborator on the private GitHub repo
   `TobiasEdman/example-consumer` (write access; protected `main` means
   merges still go through the governance service).
2. Add Colleague B's machine to the tailnet and verify he can reach
   `https://<pilot-dns-name>/healthz`.

## Step 2 — Colleague B: device identity

On his workstation, Colleague B:

1. Clones `example-consumer`.
2. Generates an ed25519 device keypair and computes the public-key
   fingerprint.
3. Sends Tobias, over a private channel: device id, ed25519 public
   key, public-key fingerprint, and the clone/worktree/workspace
   fingerprint of his checkout — the values that fill the
   `replace-colleague_b-*` placeholders in the manifest.

## Step 3 — Tobias: audited provisioning

1. Copy `deploy/provisioning.example.json` to a private manifest
   outside the repo and fill Colleague B's real device/clone/principal
   values.
2. Sign the operator authorization with
   `scripts/sign_pilot_operator_authorization.py`.
3. Run `scripts/provision_pilot_identity.py --manifest <file>
   --db-password-file <file> --token-directory <private-dir> …`
   against the pilot PostgreSQL. Raw bearer credentials are written
   only to private files; nothing is printed or stored in the DB.
4. Update the audited worker catalog
   (`deploy/worker-catalog.example.json` shape) with any new
   principals and restart the service so it binds them.
5. Deliver Colleague B's bearer-token file to him over a private channel
   (never through the repo, chat logs, or email).

## Step 4 — Colleague B: runtime hook installation

Per the operator checklist in
[`../../deploy/hooks/README.md`](../../deploy/hooks/README.md):

1. Install the reviewed `agentic-task` wheel under an
   administrator-owned, wheel-SHA-256-named prefix outside the clone.
2. Register the pre-write guard in the operator-controlled runtime
   config — `~/.claude/settings.json` (Claude) and/or
   `~/.codex/hooks.json` (Codex). The repo-local copies are examples
   only and grant no trust.
3. Receive the active-binding latch created by
   `deploy/create_active_binding.py` (mode 0600, outside the clone).
   Manual binding JSON is invalid operationally.
4. Set `AGENTIC_GOVERNANCE_URL` to the Tailscale HTTPS name.

## Step 5 — Joint smoke check

1. Colleague B starts a governed session in his clone; verifies a write
   inside the repo without a claim is **denied**, and generic shell is
   denied (only the pinned `agentic-task governance …` broker passes).
2. Tobias watches the service audit log for Colleague B's session identity.
3. Both confirm an end-to-end claim → write → publish round-trip on a
   scratch path.

Not in this document: constitutional activation, GitHub App
installation, and protected-policy signing — those follow the
acceptance flow in the spec (§Pilot acceptance flow) and
`deploy/README.md`, after review findings are resolved.
