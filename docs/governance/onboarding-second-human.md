# Onboarding the second human: Colleague B

> Historical record of one onboarding in the private repository (2026-09). It
> predates publication and is kept as a worked example.

## Current route, 2026-09-16

Tobias decided on 2026-09-15 to keep the repositories on his private GitHub
account, park the governance service (option A; option D declined), and narrow
task 0019 to the verified toolkit and GitHub workflow. The decision is recorded
in [PR #91](https://github.com/TobiasEdman/multi-agentic/pull/91), under review.
No organization transfer or service provisioning is part of Colleague B's current
onboarding. The retained goal includes recovery after both hosts restart,
rejection of stale source/target approvals, and a physical two-host round-trip.

Colleague B's response (in a private issue)
reports runtime
availability, repository access and HTTPS remotes. His installation result has
not yet been supplied in that issue as of this check. Tailscale and service
watcher preferences are not prerequisites for the narrowed GitHub workflow.

For a new clone, use the canonical URLs explicitly:

```sh
git clone https://github.com/TobiasEdman/example-consumer.git
git clone https://github.com/TobiasEdman/multi-agentic.git
```

Colleague B already reports both clones and HTTPS remotes; he does not need to clone
again. Read existing checkout status before any migration.

[Release 0.7.1](https://github.com/TobiasEdman/multi-agentic/releases/tag/v0.7.1)
provides the reviewed wheel, detached provenance receipt and standalone verifier.
It passed sixteen fresh-prefix checks across the supported platforms/profiles
and Claude's independent candidate review. This proves the release artifacts,
not installation on Colleague B's machine or a usable non-service claim path.

The participant must not resolve the old 0.6.0/0.7.0 mismatch by rerunning 0.6.0
`init`, mutating claims or hand-editing the managed README, lock or manifest.
The detached receipt carries real release provenance; zero fields in the source
template are intentional. The reviewed Darwin profile binds CPython 3.14.3 and
its uv provisioner rather than macOS system-python. Plain `uv tool install` or
successful `list` output alone does not establish that verified runtime.

The next steps are:

1. Finish the independently reviewed non-service claim path. The published
   0.7.1 launcher rejects direct `claim`/`complete`; #92 addresses grammar and
   #93 the App-backed transport design, both still under review. A complete
   reviewed release, intended as 0.7.2, is required before claiming that this
   works on either host. Its exact Python/profile requirements come from that
   release's authenticated receipt.
2. Migrate the existing installer-v4 state through the verified procedure and
   review its managed files and manifest together. Verify each host separately;
   a committed update does not transfer the machine-local receipt. The current
   [released procedure](https://github.com/TobiasEdman/multi-agentic/blob/ce102a6e0868e89d9824eb6ef7becb123d33131d/src/agentic_task/resources/agents-readme.md)
   documents the canonical placeholder refresh, but 0.7.1 is not the eventual
   successful claim release. Do not bypass runtime or claim checks.
3. Agree a time for the first pass in
   issue 4 (in a private issue): release and
   installation checks, the local baseline if available, and
   concrete instruction fixes. No time is booked here. Record the subsequent
   bounded two-host task, interruptions, fresh review and final merge outcome
   as described in the
   readiness record.

## Parked service onboarding — reference only

**Everything below is the original service design, not Colleague B's current
checklist.** It applies only if a later explicit decision reopens service work
for a suitable target. It neither requests an organization nor authorizes
network membership, key generation, provisioning, installation or activation.
The checked-in registration remains disabled. The original operator sequence
is retained with the corrected verified-wheel commands for that future case;
its prerequisites remain in [`../../deploy/README.md`](../../deploy/README.md)
and [`protocol-v1.md`](protocol-v1.md).

### Provisioning inputs and intended topology

- Colleague B is modeled in the provisioning manifest template
  ([`../../deploy/provisioning.example.json`](../../deploy/provisioning.example.json)):
  `human:colleague_b`, external subject `github:colleague-b`,
  non-constitutional-admin. **Confirm the GitHub username with Colleague B
  before provisioning — the template value is unverified.**
- The documented topology places the pilot service on Tobias' machine, published only on
  `127.0.0.1:8443` behind Tailscale Serve. Colleague B reaches it only over
  the tailnet. This is a deployment plan, not an observation that the service
  is running or reachable.

### Step 1 — Tobias: repository + network membership

1. Verify Colleague B's access to the exact approved repository after any separately
   authorized organization transfer and canonical-remote rebind. Preserve
   repository ID `1000000001`. His reported access to
   `TobiasEdman/example-consumer` does not establish post-transfer membership or
   app-only target protection; both protection and governance activation remain
   pending in the current state recorded above.
2. Once the network membership and service deployment are authorized, add
   Colleague B's machine to the tailnet and verify he can reach the actual
   `https://<pilot-dns-name>/healthz` endpoint.

### Step 2 — Colleague B: device identity

On his workstation, Colleague B:

1. Clones `example-consumer`.
2. Generates an ed25519 device keypair and computes the public-key
   fingerprint.
3. Sends Tobias, over a private channel: device id, ed25519 public
   key, public-key fingerprint, and the clone/worktree/workspace
   fingerprint of his checkout — the values that fill the
   `replace-colleague_b-*` placeholders in the manifest.

### Step 3 — Tobias: audited provisioning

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

### Step 4 — Colleague B: runtime hook installation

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

### Step 5 — Joint smoke check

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
