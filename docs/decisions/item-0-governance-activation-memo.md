# Item 0 — activate the governance service, or not

Decision memo for Tobias, 2026-09-11. Written at his request. No action taken.

## The short version

**This is not an engineering decision. It is an organisational one.**
`deploy/README.md:849-859` states the binding constraint: the repository is owned
by the personal `TobiasEdman` account, and activation requires naming *an approved
Team/Enterprise organisation*, authorising a repository transfer to it, installing
the exact GitHub App there, configuring app-bound branch protection, and protecting
a policy naming the new canonical remote. Until those exist, the instruction is
explicit: **keep the pilot inactive.**

So the first question is not "should we turn it on" but "are we moving this
repository into an organisation". Everything else follows from that answer.

## What activation actually requires

**Organisational, and gating everything else**

1. Name an approved Team/Enterprise organisation. Likely a paid GitHub plan.
2. Authorise the repository transfer. Immutable repository ID `1000000001` must
   match throughout — the README warns never to infer the owner from GitHub's
   redirect.
3. Install the exact GitHub App in that organisation.
4. Configure and verify app-bound branch protection there.
5. Protect a policy naming the new canonical remote.

**Technical, all currently placeholders**

6. A real service image. `deploy/compose.env.example` pins
   `invalid.local/multi-agentic-governance-pilot:0.7.0@sha256:0000…` — a
   deliberate fail-closed sentinel, not a build.
7. A published **0.7.0 wheel**. One release has ever shipped, `v0.6.0`. Both the
   systemd watcher unit and example-consumer's `toolchain-lock.json` pin 0.7.0, and
   that lock carries 40 zeros for `reviewed_source.commit` and 64 for
   `wheel.sha256`. So neither platform has a runnable verified path today.
8. Around twenty secrets and config values: three separate PostgreSQL passwords
   (bootstrap/migration/runtime), an operator signing key, a selection secret, a
   policy evidence key, a worker attestation key, a provisioning manifest, a worker
   catalog, and the policy bundle — currently `protected-policy-bundle.inactive.json`
   and `worker-catalog.empty.json`.
9. A host running PostgreSQL and an HTTPS endpoint. `deploy/secrets/` holds only a
   `.gitignore` and a README.
10. `deploy/registrations/example-consumer-pilot.json` is `enabled: false` with
    `active_policy_commit`, `active_policy_hash` and `policy_version` all null.

**Operational**

11. An autonomy and cost window. The spec lists "paid model runs" among the things
    activation implies, and the initial autonomy scope is recorded as still open.
12. A supervised watcher per receiver principal. Neither participant can currently
    run one: the only shipped supervisor is systemd (Linux), both of you are on
    macOS, and #59 added a documented macOS supervisor that explicitly cannot
    recover a session on its own.

## What stays blocked if you do not activate

- Items 2–5 of the two-person implementation order, all of which presuppose the
  service.
- Most of the ten-row acceptance table — every row about restart, recovery,
  session replacement, credential expiry or two-host operation.
- Colleague B's participation beyond reading and reviewing. He cannot receive an
  assignment through the service, and his install is separately blocked on the
  unpublished 0.7.0 wheel.
- Autonomous merge end to end. The two preconditions I found (#57 H1/H2) are being
  fixed in the stack, but they can only be *acceptance-tested* against a running
  service.

## What still works without it

More than you might expect, and worth weighing:

- The whole GitHub-side collaboration loop: PR authorship via the Coordinator App,
  durable SHA-bound verdicts, cross-vendor review, the task-claim protocol with its
  compare-and-swap refs, and the merge gate in `comms_protocol.py` — which now
  works, and correctly denied a same-runtime merge on #52.
- Five pull requests merged today through exactly that machinery, with no service.
- Colleague B can review, comment, claim tasks and open PRs today.

The spec's own non-goals forbid *replacing* the service with GitHub-only
coordination. But the observed evidence is that GitHub-only coordination carried a
real day of two-runtime work.

## Options

**A. Park it explicitly.** Decide the service stays inactive. I relabel the affected
acceptance rows in the two-person spec as out of scope so nobody builds against a
service that is not coming, and the plan is rewritten around what the forge already
enforces. Cost: near zero. Loses service-mediated assignment and delivery.

**B. Answer only the organisation question now, defer the rest.** Decide whether the
repo moves to a Team/Enterprise org. If no, that *is* option A and everything
downstream is settled in one sentence. If yes, activation becomes a sequenced
project rather than an open question. Cost: one decision, no work.

**C. Activate.** Commit to the transfer, the org, the paid plan, publishing a
reviewed 0.7.0 release, provisioning credentials, and standing up PostgreSQL plus
HTTPS. Unblocks the full arc. Cost: real operator work, a cost window, and an
infrastructure dependency you will own.

**D. Minimal single-host activation for evidence only.** Stand the service up on one
machine with throwaway credentials purely to run the acceptance tests, never
carrying real authority, and keep the pilot registration disabled. Buys the evidence
without the organisational commitment. Cost: moderate; risk of it quietly becoming
production.

## Recommendation

**B, and I expect the answer to be A.** The organisational step is the real gate and
it is the cheapest thing to resolve — one sentence from you settles the entire
downstream question, whereas leaving it open keeps generating plan items that
presuppose an answer nobody has given. Five merges landed today without the service;
that is evidence the GitHub-side loop is load-bearing on its own, and it argues for
narrowing the spec to what the forge enforces rather than for building toward a
service that needs a repository transfer to exist.

If you want the evidence without the commitment, **D** is defensible, but only with a
written expiry — an "evidence only" service that survives a month becomes production
by default.

## What I have not verified

Whether an approved Team/Enterprise organisation exists or is available to you, what
it would cost, and whether a repository transfer is acceptable for a private pilot.
Those are the inputs I cannot supply and they dominate the decision.
