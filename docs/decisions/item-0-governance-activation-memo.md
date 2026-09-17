# Item 0 — activate the governance service, or not

Decision memo for Tobias, 2026-09-11. Written at his request. No action taken.

**Revised 2026-09-12** against merged `6294ce7`, after review found the technical
section describing a pre-#77/#82 tree. The revision separates code availability from
package publication from operator activation, and records that reductions of
task0019's acceptance criteria need a decision from you. The recommendation is
unchanged.

**Revised 2026-09-14:** one item added under "What stays blocked" — merge queue is
also organisation-only, verified against this repository. Nothing else changed.

**Decided 2026-09-15.** The organisation question is answered: the repository stays
on the private account, option A is taken, option D declined, task 0019 narrowed.
See the "Outcome" section and the
[decision record](repository-hosting-private-account-2026-09-15.md). The package
row in the technical table is updated to the published `v0.7.1`.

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

**Technical — separate three things that are easy to conflate**

The distinction matters because work landed since this memo was drafted moved the
first of them and none of the others. *Code exists in reviewed main* is not *a
package exists*, and neither is *an operator has activated anything*. Verified at
merged `6294ce7`:

| | State | Evidence |
|---|---|---|
| Code availability | **Moved.** Source is 0.7.1; macOS supervision shipped; acceptance commands dispatch through the verified launcher. | `pyproject.toml:3`; `deploy/launchd/`; #77, #82 |
| Published package | **Moved (2026-09-15).** `v0.7.1` published at `ce102a6`; wheel `1f23d1b3…`, detached receipt, standalone verifier; verified in 16 fresh prefixes on both platforms. | Release `v0.7.1`, 2026-09-15T15:10:42Z; PR #89 |
| Operator activation | **Unchanged.** Nothing is running. | items 1–5 and 8–10 below |

6. A real service image. `deploy/compose.env.example:6` now pins
   `invalid.local/multi-agentic-governance-pilot:**0.7.1**@sha256:0000…`. The
   version moved with the source; it is still the same deliberate fail-closed
   sentinel — an invalid registry host and a 64-zero digest — not a build.
7. A published **0.7.1 wheel**. One release has ever shipped, `v0.6.0`. The version
   pin advanced to 0.7.1 in `toolchain-lock.json` (`package.version`), but the
   binding that would make it runnable did not: `package.reviewed_source.commit` is
   still 40 zeros, and both `package.wheel.sha256` and
   `package.wheel.embedded_lock_sha256` are still 64 zeros. A lock naming a version
   it cannot verify is not a verified path, so the conclusion is unchanged —
   **neither platform has a runnable verified path today** — even though the number
   in it changed.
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
12. A supervised watcher per receiver principal. The platform gap is closed;
    the recovery gap is not. `deploy/launchd/` ships a macOS supervisor alongside
    the systemd unit, and #80 keyed it by principal rather than runtime, so "both
    of you are on macOS and only Linux is supported" is no longer the blocker.
    What remains is the limit `deploy/launchd/README.md:28` states directly: *an
    expired or stopped session stays unusable — the watcher cannot create a
    session on its own.* Recovery needs the service to rebind outstanding
    obligations, which returns to item 9. Supervision is available; unattended
    recovery is not.

## What stays blocked if you do not activate

- Items 2–5 of the two-person implementation order, all of which presuppose the
  service.
- Most of the ten-row acceptance table — every row about restart, recovery,
  session replacement, credential expiry or two-host operation.
- Colleague B's participation beyond reading and reviewing. He cannot receive an
  assignment through the service, and his install is separately blocked on the
  unpublished 0.7.1 wheel — a package gate, not a code gate, and one that a
  publication decision alone would clear.
- A forge-side merge queue. It is the platform mechanism that would handle base
  advancement and shared heads for any published check, and it is organisation-only
  too: "available in any public repository owned by an organization, or in private
  repositories owned by organizations using GitHub Enterprise Cloud". Verified
  2026-09-14 for this `User`-owned private repository. A second, independent reason
  the organisation question dominates.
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

> **Constraint on A and D.** Both narrow what counts as done, and neither is mine to
> apply. Task0019's acceptance criteria currently include PostgreSQL delivery and
> recovery and a real two-host run; those remain the standing goal until **you**
> decide otherwise. Nothing below authorises relabelling an acceptance row, and this
> memo does not itself change scope. If you pick A or D, the scope reduction is a
> separate, explicit decision recorded against task0019 — not a consequence of
> choosing an option here.

**A. Park it explicitly.** Decide the service stays inactive. On your decision — see
the constraint above — the affected acceptance rows in the two-person spec are
relabelled out of scope so nobody builds against a service that is not coming, and
the plan is rewritten around what the forge already enforces. Cost: near zero. Loses
service-mediated assignment and delivery, and gives up the PostgreSQL and two-host
evidence rather than deferring it.

**B. Answer only the organisation question now, defer the rest.** Decide whether the
repo moves to a Team/Enterprise org. If no, that *is* option A and everything
downstream is settled in one sentence. If yes, activation becomes a sequenced
project rather than an open question. Cost: one decision, no work.

**C. Activate.** Commit to the transfer, the org, the paid plan, publishing a
reviewed 0.7.1 release, provisioning credentials, and standing up PostgreSQL plus
HTTPS. Unblocks the full arc. Cost: real operator work, a cost window, and an
infrastructure dependency you will own. Note this is now the only option that keeps
task0019's acceptance criteria intact as written.

**D. Minimal single-host activation for evidence only.** Stand the service up on one
machine with throwaway credentials purely to run the acceptance tests, never
carrying real authority, and keep the pilot registration disabled. Buys the evidence
without the organisational commitment. Cost: moderate; risk of it quietly becoming
production. Single-host by definition does not produce the two-host evidence, so
choosing it means deciding — explicitly, per the constraint above — that the two-host
row is deferred or dropped.

## Recommendation

**B, and I expect the answer to be A.** The organisational step is the real gate and
it is the cheapest thing to resolve — one sentence from you settles the entire
downstream question, whereas leaving it open keeps generating plan items that
presuppose an answer nobody has given.

The evidence for that expectation has strengthened since this memo was drafted: the
GitHub-side loop has since carried the whole #77–#82 integration to `main` without a
service running. That is a reason to *expect* A, not permission to act on it — the
recommendation is still B, and narrowing the spec remains subject to the constraint
above rather than following from this paragraph.

If you want the evidence without the commitment, **D** is defensible, but only with a
written expiry — an "evidence only" service that survives a month becomes production
by default.

## Outcome — decided 2026-09-15

Tobias answered the organisation question: **the repository stays on his private
account** [user-stated 2026-09-15]. That is option **A**: the governance service is
parked. Option D (an evidence-only service with a written expiry) was offered and
declined. The reduction of task 0019's acceptance criteria was put to him as a
separate, explicit decision and taken the same day; the rows are relabelled in the
[decision record](repository-hosting-private-account-2026-09-15.md) and in the
two-person spec's "Acceptance checks".

What this changes in the lists above: item 7 is closed — the reviewed wheel exists;
items 1–5, 6 and 8–12 are no longer blocked, they are *not pursued*. The service
code stays in the repository, inactive behind its fail-closed sentinels, relevant
only if a target repository is ever organisation-hosted. Nothing operational
followed from the decision: no installation, deployment, activation or credential
change.

## What I have not verified

Whether an approved Team/Enterprise organisation exists or is available to you, what
it would cost, and whether a repository transfer is acceptable for a private pilot.
Those are the inputs I cannot supply and they dominate the decision.
