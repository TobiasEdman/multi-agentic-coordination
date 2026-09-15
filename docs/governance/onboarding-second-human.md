# Onboarding the second human: Colleague B

Operator sequence for adding Colleague B to the `example-consumer-pilot`
governance domain. Two-person pilot, one service, agent-governed
routine collaboration; humans keep only provisioning, membership, and
the kill switch (see
[`../../../lessons-repo/SPEC_MULTI_USER_AGENT_GOVERNANCE.md`](../../../lessons-repo/SPEC_MULTI_USER_AGENT_GOVERNANCE.md)
§Authority model, and [`protocol-v1.md`](protocol-v1.md)).

Nothing here activates governance. The checked-in registration is
disabled; activation follows the audited provisioning sequence in
[`../../deploy/README.md`](../../deploy/README.md) after the repository,
release, identity and protected-policy prerequisites are verified.

## Current state, 2026-09-15

[Release 0.7.1](https://github.com/TobiasEdman/multi-agentic/releases/tag/v0.7.1)
now provides the reviewed wheel, detached provenance receipt and standalone
verifier. It passed sixteen fresh-prefix checks across the two supported
platforms and four install profiles, plus Claude's independent candidate review.
This is release evidence; installation on Colleague B's machine is still unverified.
Ordinary `uv tool install` or successful `authority`/`list` output alone does
not establish the verified-runtime contract.

Colleague B's onboarding response (in a private issue)
reports runtime
availability, repository access and HTTPS remotes. His installation result,
Tailscale reachability and first-run watcher startup preference have not yet
been supplied in that issue as of this check.

The published release intentionally retains a non-routable acceptance-service
origin. A reviewed release binding the actual origin, service and worker image
evidence, protected repository policy and provisioned identities are still
required before the physical run. The exact release references, current GitHub
state and remaining inputs are in
[`../specs/two-host-readiness-2026-09-15.md`](../specs/two-host-readiness-2026-09-15.md).

## Provisioning inputs and intended topology

- Colleague B is modeled in the provisioning manifest template
  ([`../../deploy/provisioning.example.json`](../../deploy/provisioning.example.json)):
  `human:colleague_b`, external subject `github:colleague-b`,
  non-constitutional-admin. **Confirm the GitHub username with Colleague B
  before provisioning — the template value is unverified.**
- The documented topology places the pilot service on Tobias' machine, published only on
  `127.0.0.1:8443` behind Tailscale Serve. Colleague B reaches it only over
  the tailnet. This is a deployment plan, not an observation that the service
  is running or reachable.

## Step 1 — Tobias: repository + network membership

1. Verify Colleague B's access to the exact approved repository after any separately
   authorized organization transfer and canonical-remote rebind. Preserve
   repository ID `1000000001`. His reported access to
   `TobiasEdman/example-consumer` does not establish post-transfer membership or
   app-only target protection; both protection and governance activation remain
   pending in the current state recorded above.
2. Once the network membership and service deployment are authorized, add
   Colleague B's machine to the tailnet and verify he can reach the actual
   `https://<pilot-dns-name>/healthz` endpoint.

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
2. Follow the verified external operator runtime and signing sequence in
   `deploy/README.md`; its authority commands execute the reviewed installed
   wheel, not scripts from the working checkout.
3. Provision against the pilot PostgreSQL through that verified operator
   profile using the private manifest. Raw bearer credentials are written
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
3. Receive the mode-0600 active-binding latch outside the clone, created by the
   reviewed wheel's `agentic-active-binding` command through the verified
   operator profile. The checkout's `deploy/create_active_binding.py` is a
   refusal shim; manual binding JSON is invalid operationally.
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
