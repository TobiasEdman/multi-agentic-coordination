# Durable governed merge outcome recovery

Status: implemented locally for task 0033; production and two-host acceptance
remain pending. The full collaboration goal is still active.

## Problem

The governed merge path validates the current assignment, policy, quorum,
candidate, pull request and required checks before it advances the protected
branch with an exact compare-and-swap. GitHub and PostgreSQL cannot participate
in one transaction. If the ref update succeeds and its response is lost, or if
the enclosing governance transaction later rolls back, GitHub contains the
merge while the service still contains an unused authorization. After that
authorization or worker session expires, replaying the old operation cannot
safely record the result.

Recovery must answer one historical question: did GitHub apply the exact merge
that the service had already authorized? It must never turn uncertainty into a
second permission to change GitHub.

## Invariants

1. The existing `record_merge` path remains the only merge executor. Recovery
   has no method that can update a ref, publish a status, create a staging ref
   or merge a branch.
2. A PostgreSQL attempt is committed on a separate connection immediately
   before the protected-ref CAS. It binds the immutable authorization source,
   candidate SHA/tree/parents, original integrator provenance, repository
   numeric/node identity and pull request numeric/node identity.
3. The first committed attempt alone receives `may_execute=true`. A repeated
   request, concurrent process or restarted process receives the same fence
   with `may_execute=false` and must observe.
4. Authorization expiry, worker exit, staging cleanup and later target movement
   do not alter the saved historical subject. They also confer no new authority.
5. Historical observation uses a GitHub installation token narrowed to
   `contents:read`, `metadata:read` and `pull_requests:read`. Its transport
   allowlist accepts only the exact merged-PR GraphQL query and exact commit
   GET. The process cannot call the CAS method.
6. Observation verifies the exact repository IDs, PR IDs, PR head/base/merge
   SHA and merge time, then the exact commit SHA, tree and ordered parents
   `[original target, reviewed head]`. Current branch tip, current CI and a
   surviving staging ref are not evidence for this historical question.
7. Settlement runs under the normal project advisory lock. It records the
   observed result only while the workflow is still the exact original
   `merge_authorized` state, including when a delayed success response has
   already cleared the expired authorization object. It rechecks the current
   service policy, repository registration, recovery configuration and saved
   observation inside that transaction. If a new round, target move or another
   merge has intervened, the evidence is retained as `historical` and does not
   alter the current workflow or the latest-merge index.
8. Recovery audit uses the configured service identity with no human principal.
   It never reconstructs or impersonates the expired integration worker.

## Durable records and states

Migration 0008 adds:

- `merge_recovery_projects`: owner-provisioned repository and App binding;
- `merge_effect_subjects`: immutable governance source and historical subject,
  written in the same transaction as the authorization snapshot;
- `merge_effect_attempts`: the independently committed pre-CAS fence,
  observation, retry state and terminal disposition.

Attempt states are monotonic:

| State | Meaning | Visible next action |
|---|---|---|
| `armed` | CAS may have been attempted; outcome unknown | `observe_exact_merge` |
| `returned` | the online path received the exact merge SHA | `observe_exact_merge` |
| `observed` | exact GitHub PR and commit evidence is persisted | `settle_governance_history` |
| `settled` | the exact governed workflow now records the merge | `monitor_recorded_merge` |
| `historical` | exact external evidence exists but newer workflow state won | `review_current_workflow_conflict` |

`armed` and `returned` remain explicitly uncertain until the independent
observer confirms GitHub. Retriable errors and retry time are returned in
authenticated `approval_status.merge_recovery`.

Subjects, fences and observations cannot be changed or removed. Terminal
states cannot move backward. Downgrade refuses any configured project or
history. Provisioning requires a clean cutover with no pre-existing merge
authorization. Once configured, a snapshot writer-generation marker rejects
older service binaries. The new producer writes subjects before its marked
snapshot in the same database transaction.

## Process and authority boundaries

The normal governance process owns current authorization and CAS execution.
The optional `merge-observer` process uses
`AGENTIC_PROCESS_MODE=dispatch-merges`. It restores committed service history,
checks the current signed policy and repository registration, releases the
project lock, performs bounded GitHub reads, persists the observation, then
settles under the project lock. It requires no live worker credential and
launches no model.

Policy or registration loss, emergency stop, config mismatch and shutdown stop
observation. They do not delete an attempt or change its subject. A later valid
cycle continues from the committed state. Journaled failures and backoff remain
visible in authenticated status. Three consecutive unexpected process-level
cycle failures make the process exit nonzero for deployment supervision.

## Activation and verification boundary

The example configuration in `deploy/README.md` is deliberately invalid until
the owner replaces the repository node ID and integration App ID, chooses an
explicit UTC `authorized_after` cutover and reviews `enabled`. The repository,
service, App and cutover binding become immutable after first provisioning;
only `enabled` may toggle. `compose.merge-recovery.yaml` is an optional reviewed
overlay and publishes no TCP port.

Local unit and real PostgreSQL tests use simulated GitHub responses. They prove
code and transaction behavior, including lost response, outer rollback,
expiry, concurrency and process reconstruction. They do not prove installation
permissions against the real private repository, production supervision or
operation across Tobias's and Colleague B's physical computers. Those remain named
pilot acceptance steps in `two-person-collaboration.md`.

### Local verification record

Source commit `c7ff357bc3d7c0471ce98b6938b5c2b5add66277` was verified on
2026-09-11 before any pilot activation:

- the task-focused suite passed on Python 3.11 and 3.14: 370 passed and 26
  PostgreSQL-only tests skipped on each version;
- the PostgreSQL integration suite passed 97 tests against a clean local
  PostgreSQL 17 container pinned to image digest
  `sha256:18cfe3ef5e6815560c98237d6216d1e5119702fb0f3894c8785dd58b8bbe5d73`;
- the source-bound recovery smoke suite passed 24 tests after the commit;
- Ruff passed for every changed Python file, the task record validated, and
  Docker Compose parsed the inactive recovery overlay;
- an independent same-vendor reviewer passed 292 focused tests and reproduced
  the time-of-check, denied-proof and exact-witness failure cases against the
  final source. The reviewer found no remaining source blocker.

No real GitHub merge, pilot deployment or physical two-host test was performed.
Colleague B's installation, App permission validation, process supervision and an
interrupted-session exercise remain operational acceptance work.
