# Decision — the repository stays on the private account

> Historical record. It predates publication: the toolkit is now the public
> repository `multi-agentic-coordination`, still under the personal account, so
> the organisation-only constraints below still apply.

Decided by Tobias on 2026-09-15, in conversation, after the 0.7.1 release was
published and verified. Recorded by Claude; the decision text is his, the
consequences below are derived from documents already in this repository and
are cited so they can be checked.

## The decision

> We will continue to be on my private GIT.  [user-stated 2026-09-15]

Both repositories this affects stay under the personal `TobiasEdman` account:
the toolkit `TobiasEdman/multi-agentic` (repository ID `1222489521`) and the
pilot target `TobiasEdman/example-consumer` (repository ID `1000000001`, the
identity the activation memo and `deploy/README.md` bind). No Team/Enterprise
organisation is named and no repository transfer is authorised for either.

Two follow-on choices were put to Tobias explicitly and answered the same day
[user-stated 2026-09-15]:

1. **Park the governance service** — option A of
   [`item-0-governance-activation-memo.md`](item-0-governance-activation-memo.md).
   Option D (an evidence-only throwaway service with a written expiry) was
   offered and declined.
2. **Narrow task 0019 now** — the acceptance rows that presuppose the active
   service leave scope; every row the verified toolkit and GitHub enforce
   stays, including the physical two-host round-trip with Colleague B.

## Why it settles more than the hosting

- The pilot baseline requires app-bound branch `restrictions` with zero users
  and zero teams (`policy_verifier.py:130-142`). Branch restrictions are an
  organisation-only GitHub feature. On a personal account the baseline is
  unsatisfiable, so activation *as designed* cannot happen here — the memo's
  binding constraint (`deploy/README.md:849-859`) is now a permanent fact
  rather than an open question.
- GitHub merge queue is organisation-only as well. The forge-side observer
  experiment in
  the governance-quorum plan (not published)
  remains the only forge-side design; nothing is planned toward a required
  status check or a merge queue.
- The governance service code stays what it is: correct, tested, inactive
  behind fail-closed sentinels (`deploy/registrations/example-consumer-pilot.json`
  `enabled: false`; the `.example` governance origin is deliberately
  non-routable). It is not removed. It would become relevant only for a
  *target* repository hosted in an organisation, which is a separate decision
  nobody has taken.

## What continues, unchanged

Everything that carried this week's work: PR authorship and durable SHA-bound
verdicts through the Coordinator App, cross-runtime review with the
fail-closed merge gate (`comms_protocol.py`, live-base read since #84), the
task-claim protocol, the verified toolkit released as `v0.7.1` at
`ce102a6e0868e89d9824eb6ef7becb123d33131d` (wheel
`1f23d1b32e34d39c80a8d32cdc846af76dcf37d8f1b612c05f50dbd6f702e007`), the
installer-v4 migration (#79) that unblocks consumer-f#3,
consumer-e#12, consumer-d#2 and consumer-c, and Colleague B's
onboarding steps 4–5 (install the reviewed wheel; claim → write → publish).

## What leaves scope

Service-mediated collaboration: assignment delivery through the service,
session recovery through the service, credential-expiry handling through the
service, and autonomous merge authority constructed by the service. These are
parked with the service, not judged unnecessary.

### Task 0019 acceptance rows, relabelled

Source table: `docs/specs/two-person-collaboration.md`, "Acceptance checks".

| Row | Scenario | After this decision |
|---|---|---|
| 1 | Two people both run Claude and Codex — correct principal receives each task | **Out of scope** (service delivery) |
| 2 | One participant is offline — another's poll cannot mark that receiver available | **Out of scope** (service leases) |
| 3 | Crash after wake, before local receipt — retry causes no duplicate | **Out of scope** (service delivery) |
| 4 | Lost delivery/acceptance response — retry reconciles the same ID | **Out of scope** (service delivery) |
| 5 | Session replaced — validated recovery preserves the obligation | **Out of scope** (service recovery) |
| 6 | Session/credential expires — recovery stays inside prior authority | **Out of scope** (service recovery) |
| 7 | Task unblocks or deadline expires — responsible agent receives a recorded next action | **Out of scope** as service-recorded; the GitHub durable record remains the next-action surface |
| 8 | Head or target changes after review — old approval rejected | **Kept.** Enforced by the merge gate; #84/#85 fixed the base half |
| 9 | Service/network restarts — persisted state recovers | **Out of scope** (service state) |
| 10 | Both hosts restart during a task — end-to-end result reconciles; humans do not relay | **Kept, narrowed:** reconciliation through the GitHub durable record and the verified toolkit; no service |
| new | Physical two-host round-trip — Colleague B and Tobias each on their own machine, running a reviewed release that contains the supported non-service claim path (planned 0.7.2), completing claim → write → publish through the gate | **Added.** This is the operational completion criterion. `v0.7.1` is installation evidence only: its launcher rejects a direct claim, and the grammar change in #92 alone supplies no private-remote authentication |

**The task record is the claimant's to revise.** `validate_task` requires a
claimed goal task to carry a `writer_goal_acknowledgement` that binds the
current goal hash; only the claimant (Codex, `te-codex`) can produce one, and
this record does not forge it. This PR therefore leaves the task 0019 record
untouched and valid. The claimant revises the goal in its own commit, renews
the acknowledgement against the resulting `goal_sha256`, and may narrow
`goal.scope`. The revision this decision calls for, verbatim so it survives
review:

- *objective:* "Enable recoverable agent collaboration for Tobias and Colleague B
  across separate machines using the verified toolkit and GitHub as the durable
  record; the PostgreSQL-backed pilot service is parked by decision 2026-09-15."
- *acceptance_criteria:* (1) "Changes to reviewed head or base invalidate prior
  approval, enforced by the merge gate against the live target ref." (2) "Both
  hosts restarting during a task reconciles through the GitHub durable record
  and the verified toolkit; humans do not relay messages." (3) "A separately
  documented real two-host run, Tobias and Colleague B each on their own machine
  running a reviewed release that contains the supported non-service claim path
  (planned 0.7.2; v0.7.1 is installation evidence only), completes claim, write
  and publish through the gate before operational completion is claimed."
- *non_goals:* replace *"Replace the PostgreSQL-backed service with local inbox
  files or GitHub-only coordination"* with *"Activate the PostgreSQL-backed pilot
  service or transfer the repository to an organisation (decision 2026-09-15)"*;
  keep the other two.
- *constraints:* unchanged.

## Open consequence — the claim path under the verified launcher

Surfaced the same afternoon by the first fleet migration (consumer-c,
installed to `v0.7.1` through verified `init`; lock bound to `ce102a6`, wheel
`1f23d1b3…`, installer v4 — verified from bytes). The verified launcher forwards
only service-oriented `agentic-task` commands
(`verified_toolchain.py:6010-6040`: `governance claim`, `assignment accept`,
`merge authorize`, …). The local compare-and-swap task claim
(`cli.py:214`, the `.agents/tasks` protocol that GitHub carries) is not in that
allowlist. With the service parked, a verified install therefore has **no
supported claim path** once the 2026-08-31 interim rule expires with task 0011.

Until this is resolved, the interim rule stands — task 0011 has not been marked
complete — and fleet rollout beyond the repositories that already need the
installer-v4 migration should wait. Candidate resolution, requiring Tobias's
authorisation and a reviewed source change: extend the verified launcher's
allowlist to the local, non-service coordination commands. Not performed here.

## What this decision does not authorise

Nothing operational: no installation into any fleet repository, no service
deployment, no credential provisioning, no branch-protection change. Task 0011
completion (ledger transition, expiry of the 2026-08-31 interim rule) remains
the claimant's step.

## Provenance

- Decision and both follow-on choices: Tobias, 2026-09-15, in session
  `claude-session-7` with Claude; echoed back and confirmed before this
  record was written.
- Evidence for the consequences: the activation memo (revised 2026-09-12 and
  2026-09-14), PR #74 as merged at `236e6d7`, the `v0.7.1` release and its
  verification on PR #89, and the cited source lines at `ce102a6`.
