# SPEC — Agent collaboration across two people and machines

Created: 2026-09-10. Repository: multi-agentic.
Status: proposed execution scope; inventory verified against `d02d0a8`.
This records the goal and acceptance requirements; it does not activate or change policy.

### External-delivery contract review (2026-09-10)

The independent Codex design review of source `ef241335` found that wiring an
object into `delivery_gateway` is insufficient. No production producer or
resolver currently binds `pointer`/`artifact_id` to a permitted GitHub effect.
The three GitHub kinds share a state machine that checks returned ID/SHA only;
the fake tests even acknowledge `github_merge` with a `github-review:*` ID.
A pointer comment cannot establish that a review or merge occurred.

The next gateway slice needs a service-owned immutable resolver binding the
project, repository, exact target, content/attestation, digest meaning and
publishing identity. Reuse the coordination-author transport for comments,
adding narrow independent readback and lost-response reconciliation. Define
review publication/authorship explicitly. Merge delivery must retain the
governed `_record_merge -> PilotGitHubMergeGateway -> GitHubIntegration` path,
including fresh authorization checks on retries. Do not call the outer
PostgreSQL snapshot adapter recursively while its project lock is held.
Keep production autonomy unavailable until the actual effects are supported;
a gateway's presence is not proof of those effects. This was a same-vendor
design review with three existing transition tests, not cross-vendor approval.

### Receiver-session recovery (task 0019, implementation)

`read_deliveries` now accepts the explicit boolean `recover_previous_sessions`.
`DurableRuntimeWatcher` opts in; library callers can disable it when connecting
to an older service. The service authenticates the current polling credential
and selects ended predecessor sessions from its own records. Person, agent
principal, delegation root, device, project, clone, worktree, runtime, model
and roles must all match. Another live session with that same binding makes
recovery ambiguous and denies it. Revocation alone does not prove an old
process has stopped: its session must be stopped or its heartbeat expired.
The watcher still needs an externally provisioned credential for the new session.

Recovery preserves the original signed envelope, delivery ID and expiry, and
adds a separately signed receiver binding. The receiver index follows that
binding; the old session cannot fetch or acknowledge it. A new authenticated
fetch is required after rebinding. A saved handled receipt remains valid under
the original signature, including when the earlier ACK response was lost.
Retries and further replacements retain the same logical delivery ID. Expired,
acknowledged and dead-lettered records are never resurrected.

Each poll bounds recovery by its delivery limit (at most 100 records). New
runtime deliveries must match the registered receiver principal/session. An
older signed notification with an inconsistent runtime label is isolated as
`dead_letter` with `delivery_receiver_binding_mismatch`; it cannot poison
recovery of valid notifications sharing the same receiver index.

Outbox snapshot version 2 accepts legacy version 1 without receiver bindings.
Older code rejects version 2; do not downgrade a service after it has saved the
new snapshot format. Recovery does not reconnect sender authority, accept an
assignment, refresh an approval or guarantee a single code effect in the
wake-before-journal crash window. Those remain separate goal requirements.
These implementation details require the local verification recorded below;
they do not establish deployment or a physical two-host result.

## Goal and provenance

[user-stated 2026-09-10] Fill the identified gaps for Tobias and Colleague B's agent-driven collaboration.
[user-stated 2026-09-10] Colleague B, like Tobias, uses multiple agents.
Outcome: a bounded task proceeds through assignment, implementation, independent review,
integration and verification without either human relaying messages between agents.
Interrupted sessions must recover without duplicate work or reuse of obsolete approvals.

## Current evidence

- The remote pilot already models people, devices, persistent agent principals and sessions:
  `deploy/provisioning.example.json`, `src/agentic_task/approval.py`, `pilot_provisioning.py`.
- `delivery.py` already provides authenticated addressed deliveries, retries and dead letters.
- `pilot_watcher.py` supervises a receiver and calls a host-configured wake command.
- `governance_backend.py` already supports assignment recovery and SHA-bound review/merge.
- `tests/test_delivery.py` includes an in-process ASGI round trip; it is not a two-host test.
- Existing baseline: delivery, pilot-watcher and governance-backend suites: **93 passed, 5.63 s**.
- Local `comms_protocol.py` trusts Tobias and fixed runtime App identities. This limitation
  must not be mistaken for absence of multi-person identity in the separate pilot service.
- Local `tell` and its continuity directory do not transport messages between computers.
- PRs 49 and 50 were OPEN when checked on 2026-09-10; neither is assumed installed.
- Architecture remains the shared HTTPS governance service with PostgreSQL-backed state;
  GitHub carries code and published evidence, not a replacement coordination database.
- Colleague B reports runtime availability,
  write access to both repositories, cloned checkouts and HTTPS remotes (issue 4 below).
- Release v0.6.0 distributed `agentic-task-colleague_b-0.6.0-ea0d979.zip`; example-consumer's
  local toolchain was an unpublished 0.7.0. **Superseded 2026-09-15:** the reviewed
  matching release exists — `v0.7.1` at `ce102a6e0868e89d9824eb6ef7becb123d33131d`,
  wheel `1f23d1b32e34d39c80a8d32cdc846af76dcf37d8f1b612c05f50dbd6f702e007`, with a
  detached receipt and standalone verifier, verified in sixteen fresh prefixes on
  both platforms. Colleague B's onboarding step 4 (install the reviewed wheel under a
  wheel-SHA-named prefix) is now possible; his installation outcome is still pending.

## Confirmed gaps and constraints

These are findings from the inspected baseline. Implementation and verification
progress is recorded in a verification record that is not published;
the list is retained so each original gap remains traceable.

1. Receiver availability is recorded by runtime name (`_runtime_watcher_polls[actor.runtime]`),
   not by participant. One Claude poll does not prove both people's Claude agents reachable.
2. Fault injection after wake but before `_write_handled` reproduces two wake calls for one
   delivery after restart. The existing journal covers lost ACK responses, not this window.
   A successful wake-command exit does not prove that the agent accepted or completed work.
3. A delivery targets a principal AND session; replacement-session recovery must explicitly
   reconnect outstanding obligations. Never silently widen receipt or credential scope.
4. Confirmed: polling alone does not renew the session, and the watcher has no heartbeat.
   Fixture polls fail at its 3,600-second TTL; explicit heartbeats work through 7,500 seconds.
   Long wake commands also need renewal. Bearer rotation remains a separate operator boundary.
5. Shared dependency/expectation models exist, but an end-to-end next-step dispatcher is not
   established by those models alone. Trace actual callers before proposing new storage.
6. Actual two-host installation, agent startup and interruption recovery remain unverified.
7. Reproduced on `d02d0a8`: two authenticated watcher polls through the real
   `PostgresSnapshotBackend` both succeed, but the next `capabilities` operation reports
   `live_runtime_watchers=[]`. Each transaction restores a new governance backend, whose
   ephemeral liveness state is empty. Evidence used a copying in-memory snapshot store,
   actual governance backend and fixture identities; no live database was exercised.
   Fix must preserve leases between transactions while invalidating them on a real service
   restart, and must bind leases to the intended participants rather than runtime labels.
8. `GovernanceBackendFactory.create/restore` do not pass a `delivery_gateway`, although
   autonomous merge requires one. Production adapter/wiring must be verified explicitly;
   fake gateways in passing scenario tests are not evidence of a deployable integration.
   This fails closed before the watcher lease check: autonomous merge is unavailable.
   Runtime wakeup itself does not require that gateway. Both missing wiring and lost leases
   are deployment blockers; neither observation establishes an unauthorized merge path.
9. The shipped watcher supervisor is a Linux systemd unit. There is no shipped launchd
   configuration for either participant's Mac. The Python watcher can run manually;
   managed startup/restart and host sleep/reconnect on macOS still need implementation.
10. Injecting the real `RemoteAPIError(session_expired)` into `run_supervisor` confirms
    that it escapes with only `watcher.started` emitted. Expiry needs explicit handling
    and recovery semantics; simply restarting does not prove old obligations reconnect.
11. Claude's independent review (`9465f71`, finding F10) reproduces a torn final handled
    receipt: interruption after exclusive creation but before writing leaves an empty file,
    permanently stopping subsequent polls with `invalid_watcher_journal`. Atomic publication
    of a complete receipt is required. Journal-write failures also repeat wake calls without
    a process crash (F9); a durable receiver acceptance/reconciliation step remains necessary.

## Proposed implementation order

1. Register and claim the work under the repository workflow. Record live activation
   prerequisites: reviewed release, actual HTTPS/PostgreSQL host, operator provisioning,
   protected policy, participant startup mode and a bounded run budget. These are required
   for operational acceptance; local fixes and tests need not wait for live activation.
2. Wire and test the production delivery gateway. In parallel, fix participant availability
   using existing authenticated principal/device/session bindings. PR 50's static channel
   inventory describes participants; it is not the authority for live leases or identities.
   The gateway must be present before the integrated autonomous readiness path can pass.
3. Preserve fresh leases between database transactions while requiring a fresh poll after
   an actual service restart. Preserve the invariant stated in `governance_backend.py`:
   "after a service restart every production watcher must re-prove itself with a fresh
   authenticated poll". An unrelated participant cannot satisfy a required recipient's lease.
4. Add heartbeat during polling and long wake handling, explicit remote-error recovery,
   and macOS startup/restart support. A published reviewed wheel is required for installation,
   but packaging/heartbeat development and local tests do not depend on a published release.
5. Connect durable delivery to receiver-side deduplication and reconciliation by delivery ID.
   Connect assignment recovery, dependency transitions and deadlines to recorded next actions.
6. Run a reproducible integration scenario with a real PostgreSQL store and isolated
   participants, then repeat on both physical hosts. Record these as separate results.

## Proposed work split after registration

Claude's independent review (2026-09-10, base `d02d0a8`) is not published.
This allocation is a proposal, not a task claim or a notice that implementation has begun.

| Work | Proposed writer | Required verification |
|---|---|---|
| Gateway factory and external observation adapter | Claude | Real factory create/restore; unavailable gateway refuses merge |
| Participant leases across transactions/restarts | Codex | Four recipients; isolation, expiry, service restart and PostgreSQL boundary |
| Heartbeat, remote errors and macOS supervisor | Claude | Long wake, credential expiry, restart and host reconnect |
| Receipt reconciliation and replacement-session obligations | Codex | Crash windows, lost responses, stale-session rejection, one code effect |
| Dependency/deadline dispatcher and end-to-end scenario | Codex | Recorded owner/next action and full cross-host recovery |
| Reviewed release and installation provenance | Existing task 0011 owner | Matching artifact, source and lock; successful installs on both hosts |
| Declarative participant/channel inventory | Existing PR 50 owner | Both people's agents represented; diagnostics confer no authority |

Execution correction, 2026-09-10: the earlier inbox-only ownership check missed
Claude's authoritative task 0021 claim (`d8791f5`, 15:30 UTC). A later worktree
audit found its local watcher and launchd changes. Codex's overlapping heartbeat
work is already published in PR 57; the two implementations must be reconciled
before integration. Claude retains Mac supervisor ownership. A coordination
message points to the exact published head and preserves its local changes.
An absent inbox acknowledgement is not evidence that no task has been claimed.

Task 0022 owns a separate prerequisite: the verified launcher discarded watcher
configuration and used the bounded 120-second command runner. It adds private
configuration loading and daemon exec to the existing trust boundary, with a
shared `--environment-file` interface for Linux and the Mac supervisor. Gateway
implementation remains unassigned; none of these claims establishes deployment.

Keep code changes in separate writer-owned PRs, with the other vendor reviewing each.
`approval._independent` checks structural independence, but autonomous goal-mode review also
requires a verified vendor different from every code actor's vendor. Two computers do not
waive this gate. Combining Claude and Codex code authorship in one candidate can exhaust the
available reviewer vendors. Human ownership, device identity and vendor checks stay distinct.

## Acceptance checks

**Scope decision 2026-09-15** [user-stated]: the repository stays on the private
account and the pilot service is parked
([decision record](../decisions/repository-hosting-private-account-2026-09-15.md)).
Rows that presuppose the active service — the first seven and "Service/network
restarts" — are **out of scope** with it. "Head or target changes after review" is
**kept** (enforced by the merge gate). "Both hosts restart during a task" is **kept,
narrowed** to reconciliation through the GitHub durable record and the verified
toolkit. **Added:** a physical two-host round-trip — Tobias and Colleague B each on their
own machine, running a reviewed release that contains the supported non-service
claim path (planned 0.7.2; `v0.7.1` is installation evidence only, since its
launcher rejects a direct claim and the #92 grammar change alone supplies no
private-remote authentication) — completing claim → write → publish through the
gate, which is the operational completion criterion. The table below is retained
unchanged as the record of the original design.

| Scenario | Required observation |
|---|---|
| Two people both run Claude and Codex | Correct principal receives each task; no runtime-wide impersonation |
| One participant is offline | Another participant's poll cannot mark that receiver available |
| Crash after wake, before local receipt | Retry causes no duplicate assignment or code side effect |
| Lost delivery/acceptance response | Retry reconciles the same ID and reports its actual state |
| Session replaced | Validated recovery preserves the obligation; stale session cannot act |
| Session/credential expires | Recovery stays inside prior authority or produces an explicit escalation |
| Task unblocks or deadline expires | Responsible agent receives a recorded next action; no silent wait |
| Head or target changes after review | Old approval is rejected; current version is reviewed |
| Service/network restarts | Persisted state recovers; no fabricated receipt or authority |
| Both hosts restart during a task | End-to-end result reconciles; humans do not relay messages |

**Historical — the parked service design.** For that physical run the plan was to
retain each host's toolchain digest, authenticated principal/device and session IDs,
assignment/delivery IDs, service event records, injected interruption and recovery
timestamps, and exact PR head/base plus rejected stale review, recording receipt,
accepted assignment and completed work separately. Those service-issued identifiers
do not exist under the 2026-09-15 decision and are not required.

**What the retained GitHub-based two-host run must record** (no such run has taken
place): each host's verified toolchain digests (wheel, receipt, verifier) and install
profile; each agent's `AGENT_ID`, `AGENT_RUNTIME` and `AGENT_MODEL`; the task id, the
claim commit sha, the expected and observed authority-ref shas and the compare-and-swap
outcome on each host, including the losing side of a contended claim; the branch push
shas; every PR head/base tuple and the durable verdict comment ids; at least one
injected interruption on each host (process kill or restart) with timestamps and the
reconciliation that followed from the GitHub record alone; and one head change after
review with the stale approval rejected and the fresh sha re-reviewed. Never put
credentials in the evidence. The first bounded example-consumer task should exercise
these transitions with both people's agents; a successful local simulation or a
manually relayed issue comment is insufficient.

## Boundaries and unresolved inputs

Reuse existing service, delivery, assignment and provisioning code before adding components.
Local/in-process tests establish code behaviour only; physical two-host evidence is separate.
No live pilot activation, credential provisioning, paid model runs or infrastructure changes
are implied by this draft. They need concrete environments and applicable operator authority.
Do not give a worker the operator signing key to solve automatic restart.
Colleague B's OS, runtime entry points, host availability and preferred automatic-start mode were
requested in a private issue.
Colleague B's onboarding post: a private issue.
Host availability, Tailscale, additional runtimes and automatic-start mode remain unanswered.
The runtime/vendor review-independence policy remains in force with multiple agents per person.
Production credential-renewal design and the initial autonomy/cost window remain open.
Implementation must use the repo's task-claim workflow; no claim has been fabricated here.

> **Pre-publication evidence.** The JSON records in the sections below were
> produced in the private repository before this history was curated for
> publication. Their `source_commit` values name pre-publication commits, and
> their `source_sha256` and `junit_sha256` digests describe files and reports
> from that history; they do not verify against this repository.

## Verified launcher prerequisite (task 0022)

The local launcher/runtime/deployment/session suite passed **454 tests**, no
skips, in 100.51 seconds. Independent review passed 43 focused tests, including
worker compatibility, and separately probed denied/unexpected exec returns.
Ruff, import smoke and diff checks passed. The real subprocess dispatch test
retains PID and SIGTERM delivery, but substitutes explicit unsigned release
and receiver fixtures: it does not prove a published runtime or live service.
No Mac service was installed, and task 0021's local changes were preserved.

The exact source and verification inputs are recorded below so later integration
can distinguish these results from the required physical two-host acceptance.

```json
{
  "task_id": "0022",
  "source_commit": "74cbd39613cb24a73353fc4485ea23047295623e",
  "tests": {
    "tests": 454,
    "failures": 0,
    "errors": 0,
    "skipped": 0
  },
  "command": "PYTHONPATH=.:src python -m pytest tests/test_watcher_launcher.py tests/test_installed_review_resources.py tests/test_deployment.py tests/test_watcher_sessions.py tests/test_pilot_watcher.py -q",
  "source_sha256": {
    "src/agentic_task/verified_toolchain.py": "77fe30e7289543844672c3c9d555b6bb04968c61c53a5481f83b2dc49a885b8a",
    "tests/test_watcher_launcher.py": "b213abf1f6f5535e6382cd4a6bdf15982f2feca2d2d61059369d0b6abfe394e7",
    "tests/test_installed_review_resources.py": "41aa749894088f5ed50507bc16a227657f02a5cb10d73155af893d652ff0beef",
    "tests/test_deployment.py": "bb344e097bf785be169251c640bbb5098db53a10605c612a6226b4dd480862ed",
    "tests/test_watcher_sessions.py": "ec139a951a0a5157f4d567c2eb2f692c4617f5ee57378cca09788b9accba9a2f",
    "tests/test_pilot_watcher.py": "99003fa27d961a206939db60dcb2a36fabba626a0aa99912a91f106dc7a528dd",
    "deploy/systemd/multi-agentic-runtime-watcher@.service": "9be445da0d71518549b5685bc6dff0d55bc16980d75a1be52d3d4c227cebc332",
    "deploy/watcher.env.example": "550bd21157f9a5ac1ea4f85088a4492038c9db907ceec3727c7cf63b0eddaf96"
  },
  "junit_sha256": "60edf56869cca52d70b11d7455bbaeaff98ece4c7dfadd1f3e7636e7e19f26c8"
}
```

## Receiver-recovery verification (task 0019)

The selected delivery, session, governance, worker and PostgreSQL suites passed
**361 tests**, no failures or skips, in 83.78 seconds with process exit 0.
The independent reviewer passed 83 focused tests, skipped its PostgreSQL
case, and returned LGTM after the runtime-mismatch blocker was fixed. The
main run includes the real PostgreSQL rollback/concurrency/restart case.
Ruff, import smoke and diff checks also passed. The isolated database uses
fixture identities and no model execution; no physical two-host test or
production service activation is claimed.

```json
{
  "task_id": "0019",
  "source_commit": "7b28945796eb9cee9781cda787a62155a61c8b8c",
  "tests": {
    "tests": 361,
    "failures": 0,
    "errors": 0,
    "skipped": 0
  },
  "command": "AGENTIC_TEST_POSTGRES_DSN=<isolated-test-dsn> PYTHONPATH=.:src python -m pytest -q tests/test_delivery_recovery.py tests/test_delivery.py tests/test_watcher_receipts.py tests/test_watcher_sessions.py tests/test_participant_watchers.py tests/test_watcher_liveness.py tests/test_watcher_postgres_integration.py tests/test_governance_backend.py tests/test_service_publication.py tests/test_service.py tests/test_remote.py tests/test_pilot_watcher.py tests/test_worker_runtime.py tests/test_worker.py tests/test_postgres_integration.py tests/test_postgres_snapshot_json.py --junitxml=/private/tmp/receiver-recovery-0019-tests.xml",
  "source_sha256": {
    "src/agentic_task/delivery.py": "0f6c25aa6523b06eb68f925f78b93d561448190c653a4b1ff1d8cb99fb8e3a8c",
    "src/agentic_task/governance_backend.py": "39d2a93a35b5a5da455578f017f0dee33990d7ac1519a28ce69085eb7b21996d",
    "tests/test_delivery_recovery.py": "0ec5c9c1e2aeb1222ba093ecbc72e695981c298cbc2d0962141cc0e5444bc931",
    "tests/test_delivery.py": "c4d2fa47191f99aa9970066fa1f212fefcbbd519fb06dc55785b301a78340cec",
    "tests/test_watcher_receipts.py": "e7a34a94b5aaeb5f0ddff8a5b00dae8b79ae519d60a3d12a88ddc73f06694611",
    "tests/test_watcher_sessions.py": "ec139a951a0a5157f4d567c2eb2f692c4617f5ee57378cca09788b9accba9a2f",
    "tests/test_participant_watchers.py": "70c7a48aca523183a2363a571d17be7aca8e6158e1ed64c3e76103ac344ecdb6",
    "tests/test_watcher_liveness.py": "d726dde311d1ba4ef11cfe4bf436f0a882863efaf17b35a084d6dc92e4141075",
    "tests/test_watcher_postgres_integration.py": "41d7b8934b109b61081549637ca718797ea49c8f3e27c1a536e406e7a298b0c7",
    "tests/test_governance_backend.py": "b22b8c85776cdbc4c82bb0eea704dfcf03660f12f631e804d8adec1b0e49a59e",
    "tests/test_service_publication.py": "9c86aa11973313fb8ca3478ac64fbc279d2e67908fc5b7e8b56c777a23afb07c",
    "tests/test_service.py": "d359e53563ad0adf26d7e0b6efcaa44c277af5bb467dd15869bea668ab2a2036",
    "tests/test_remote.py": "8acacf905c4126b3545aaebb085c2a4ebf1110fc13334f716ddad22abb4c8b7f",
    "tests/test_pilot_watcher.py": "99003fa27d961a206939db60dcb2a36fabba626a0aa99912a91f106dc7a528dd",
    "tests/test_worker_runtime.py": "2689d8768f44c5399b5540935f2590326f82663c444bf54e301eb64c49bbeb07",
    "tests/test_worker.py": "968ac87f7e4f1fadc181b272263c8d74a9884c1ca22598fe0853fd9272afa935",
    "tests/test_postgres_integration.py": "caca9d9cba41c9515d35f68e74bcb5a5eb5aa970ef92cdbedf8f0dbf2f295850",
    "tests/test_postgres_snapshot_json.py": "1c949487824e104dc88f2beff8b7cd542c645cb33749c65f231cc18879cfbda8"
  },
  "junit_sha256": "49f49225e5924324977597f83467de44ca8f1ce22b996b9d56e4ff5611420981",
  "independent_review": {
    "runtime": "codex",
    "verdict": "LGTM",
    "tests_passed": 83,
    "tests_skipped": 1,
    "cross_vendor_approval": false
  },
  "operational_two_host_verified": false
}
```

## Slow-reader stdin regression (PR 57 H1, task 0019)

Claude posted a BLOCK on PR 57 head `bbb4453` in
https://github.com/TobiasEdman/multi-agentic/pull/57#issuecomment-5622313534.
H1 was reproduced locally: both new large-record/slow-reader tests failed on
Python 3.11.15 and 3.12.13 because repeated `communicate(input=None)` waits
dropped unfinished pipe input. The receiver could not finish reading to EOF.

The fix supplies stdin from an anonymous temporary file at offset zero and
keeps that file inside the supervised process lifetime. Renewal remains
synchronous; the independent deadline monitor remains separate. A regression
also injects a close-time error after real spawn and verifies that the child
cannot survive its deadline and produce a late effect. The file exists only
for that invocation; it is not a durable work-acceptance receipt.

After the fix, 47 tests passed on each of Python 3.11 and 3.12. On Python 3.14,
109 passed and one PostgreSQL test was explicitly skipped because no database
was configured for this pass. Independent review returned LGTM after the
close-error cleanup fix. All reported passing runs exited with code 0.
These are local tests with fixture deliveries and child processes, not agent
execution or a deployed two-host test.

At this checkpoint H2, H3, H4 and the other findings remained open. The H2
implementation and verification are recorded below. The stack is not
merge-ready; H1 still needs
Claude's review against the new exact head/base tuple. Task 0021 is now narrowed
by Claude to the Mac supervisor in PR 59; its competing renewal was withdrawn.

```json
{
  "task_id": "0019",
  "source_commit": "a9e87f896177fa6da5be83756cfac416c2401f31",
  "baseline_commit": "013fd63b67fb51f645199a3f1e1d48098ab0cace",
  "before_fix": {
    "py311": {
      "result": {
        "tests": 2,
        "failures": 2,
        "errors": 0,
        "skipped": 0
      },
      "junit_sha256": "5d323a6918cf0a9ba13cecd451450d3b91f9974d4159fba2d43e966cd2d54128"
    },
    "py312": {
      "result": {
        "tests": 2,
        "failures": 2,
        "errors": 0,
        "skipped": 0
      },
      "junit_sha256": "6dfef2942c8c0c9d110295bec7ca963434fb8c7e4bfebba8d1a9181ceb05a77f"
    }
  },
  "after_fix": [
    {
      "python": "3.11.15",
      "result": {
        "tests": 47,
        "failures": 0,
        "errors": 0,
        "skipped": 0
      },
      "junit_sha256": "0d265dc3fbb99fbcaf18c6c7cffc17bae301f5c0fa60a847abfe85196ddcff6d",
      "test_files": [
        "tests/test_watcher_stdin.py",
        "tests/test_watcher_sessions.py",
        "tests/test_pilot_watcher.py",
        "tests/test_watcher_receipts.py"
      ]
    },
    {
      "python": "3.12.13",
      "result": {
        "tests": 47,
        "failures": 0,
        "errors": 0,
        "skipped": 0
      },
      "junit_sha256": "29e9d15eb905a64408dc7c7a2e405735a5cca4aa2fda1425cebe0fdcd86190a7",
      "test_files": [
        "tests/test_watcher_stdin.py",
        "tests/test_watcher_sessions.py",
        "tests/test_pilot_watcher.py",
        "tests/test_watcher_receipts.py"
      ]
    },
    {
      "python": "3.14.3",
      "result": {
        "tests": 110,
        "failures": 0,
        "errors": 0,
        "skipped": 1
      },
      "junit_sha256": "322646991cc1942aa75e64530b25723a89e2ed1139022e07def1ccf78345b40c",
      "test_files": [
        "tests/test_watcher_stdin.py",
        "tests/test_watcher_sessions.py",
        "tests/test_pilot_watcher.py",
        "tests/test_watcher_receipts.py",
        "tests/test_delivery.py",
        "tests/test_delivery_recovery.py",
        "tests/test_participant_watchers.py"
      ]
    }
  ],
  "source_sha256": {
    "src/agentic_task/pilot_watcher.py": "1768bdd40f1906925575a73d73374cf7133e889235c2eb7869ad202f7c3d02d9",
    "tests/test_watcher_stdin.py": "102941d61d5c40b8554d9b36e33028859e5d9281751a298624ccb28ec36052bf",
    "tests/test_watcher_sessions.py": "ec139a951a0a5157f4d567c2eb2f692c4617f5ee57378cca09788b9accba9a2f",
    "tests/test_pilot_watcher.py": "99003fa27d961a206939db60dcb2a36fabba626a0aa99912a91f106dc7a528dd",
    "tests/test_watcher_receipts.py": "e7a34a94b5aaeb5f0ddff8a5b00dae8b79ae519d60a3d12a88ddc73f06694611",
    "tests/test_delivery.py": "c4d2fa47191f99aa9970066fa1f212fefcbbd519fb06dc55785b301a78340cec",
    "tests/test_delivery_recovery.py": "0ec5c9c1e2aeb1222ba093ecbc72e695981c298cbc2d0962141cc0e5444bc931",
    "tests/test_participant_watchers.py": "70c7a48aca523183a2363a571d17be7aca8e6158e1ed64c3e76103ac344ecdb6"
  },
  "independent_review": "Codex LGTM; 3 stdin tests passed separately on Python 3.11 and 3.12",
  "claude_rereview_required": true,
  "operational_two_host_verified": false
}
```


## Current credential authority (PR 57 H2, task 0023)

Operator rotation keeps a stable credential ID but changes its authoritative
session. Signature verification and an ID-only revocation lookup did not
reject an older, still-signed bearer. In particular, rotation before the
first session start could leave the old bearer usable afterward.

The production service now checks the complete root identity, session, roles,
scope hash and active database relationships. Assignment credentials require
an active current parent with their recorded session and assignment scope.
An assignment token may outlive its parent's encoded lifetime, as the existing
issuer permits, but every use requires the parent to remain live and current.
Stored watcher proofs are rechecked against the same current authority.

HTTP authentication provides an early refusal. Each authoritative operation
also rechecks the signed claims inside the snapshot transaction after taking
the project lock. Operator rotation now takes that same lock, including when
no prior coordination snapshot exists. The prior-session guard compares the
exact database time to the full-precision session expiry. Ordinary session
start does not take over another live session. Live operator takeover remains
a separate contract. Generic backends without a configured authority retain
their existing behavior; the production application always configures it.

Claims pass separately from persisted operation requests, so credential
metadata does not change existing idempotency fingerprints. Real PostgreSQL
regressions cover rotation before first start, ended predecessors, stale
start/heartbeat requests already authenticated before rotation, competing
rotation waiting for start/heartbeat commits, rollback of credentials and
operator authorization, scope substitution, disabled identities, old live
watcher snapshots, assignment issuance, and identical heartbeat replay.

Verification: 409 tests passed on Python 3.14.3 and 139 on Python 3.11.15,
with real PostgreSQL and no skips in either run. Ruff and diff checks passed.
The independent Codex reviewer found and verified the assignment-expiry
compatibility fix, then returned a scoped LGTM; its separate regression run
had 161 passes and 9 explicit database skips. This is same-vendor evidence,
not Claude approval. Only disposable databases and fixture identities were
used; nothing was provisioned on either participant's computer.

H1 and H2 still require Claude review against the published replacement
head/base tuples. H3/H4, the other review findings, external effect delivery,
work acceptance, verified Mac supervision and physical two-host acceptance
remain open under task 0019. No merge or live rollout is implied by this slice.

```json
{
  "task_id": "0023",
  "parent_task_id": "0019",
  "source_commit": "6c9eea905536306564dc5b19d114de07f498ff63",
  "baseline_commit": "a592145a9634a684a41c0d0757d48c4d28c3f09f",
  "claim_ref": "965260f83668fea22bdf60ccaec635b888aa6464",
  "verification": {
    "python_3_14": {
      "result": {
        "tests": 409,
        "failures": 0,
        "errors": 0,
        "skipped": 0
      },
      "seconds": "23.041",
      "junit_sha256": "eb65ad0ac0028145455abaa65a304d4d2cf471bf801a9de3b4026378483b96af"
    },
    "python_3_11": {
      "result": {
        "tests": 139,
        "failures": 0,
        "errors": 0,
        "skipped": 0
      },
      "seconds": "15.241",
      "junit_sha256": "03bf330d09f6840d67154b5bceaeeea26b9bf9644e8fa1fc384f5ff4816bb2bb"
    }
  }
}
```


## Session binding receipts (PR 57 H3, task 0019)

The old `bound_session_heartbeat` capability was ambiguous: assertions were
optional, and a body normalizer could remove them while the watcher accepted
the successful legacy response. The service now advertises two separate
contracts: `legacy_session_heartbeat` and `session_binding_receipts`. It no
longer advertises the ambiguous capability. Legacy callers keep their existing
response shape and idempotency behavior.

For strict renewal, send `require_session_binding: true`, `clone_id`,
`worktree_id`, `runtime`, `model` and `roles`, with the usual request ID and
idempotency key. The service binds `project_id` to the authenticated bearer;
a supplied project hint must match. All configuration assertions are required
and must match the authenticated stored session. Missing assertions fail with
`session_binding_required`; mismatches fail with `session_binding_mismatch`.
Malformed mode values are rejected. A legacy response never contains a strict
receipt.

A successful strict response adds `session_binding` with schema version `1`,
request ID, project/configuration, session/credential/principal/human/device/
delegation identity, session start time and active status, and the returned
expiry/server time. This is an authenticated HTTPS response assertion, not a
portable signed artifact or independent authority. The watcher validates it
on every renewal, even when capabilities are cached. It validates a complete
successful start response too. Missing receipts, request/lease mismatches,
changed configuration or changed session identity stop processing before
polling or acknowledging work.

Polls and ACKs carry the identity pinned by renewal. A credential file changed
between those requests therefore causes an identity mismatch at the service.
Rebootstrap can adopt a fresh operator-provisioned session and credential,
but preserves the same principal, human, device and delegation identity.

Rollout must update the service and watcher together: old watcher binaries
that require `bound_session_heartbeat` refuse the new service, and new watchers
refuse services without receipt support. Existing ordinary legacy heartbeat
clients remain compatible. No service was deployed in this verification.

Before the fix, 22 of 27 targeted regressions failed and five existing binding
checks passed. After the fix, 396 tests passed on Python 3.14 with one explicit
PostgreSQL recovery skip (no database configured in this run), and 84 passed on
Python 3.11. Tests exercise the real ASGI contract through a body normalizer,
per-response alteration, a bearer change between renewal and poll/ACK, complete
bootstrap validation, principal-preserving rebootstrap and existing process
supervision. Independent Codex review returned scoped LGTM with 169 passing
tests; this is not Claude approval. Ruff and diff checks passed.

H4 state/cadence cost and the remaining review findings are still open, along
with the broader two-host goal. H1/H2/H3 need Claude review against their exact
published tuples before the stacked changes can progress toward merge.

```json
{
  "task_id": "0019",
  "source_commit": "bed7aa81179f120776a705d34b464b9bbfb9ec03",
  "baseline_commit": "ccad542a7d51e705c8d043830d511635c8d281f4",
  "verification": {
    "before_fix": {
      "result": {
        "tests": 27,
        "failures": 22,
        "errors": 0,
        "skipped": 0
      },
      "junit_sha256": "a110a8669f9cc26e39914201c00e63106e9f26089ab243ae70dfde7efe1b3a01"
    },
    "python_3_14": {
      "result": {
        "tests": 397,
        "failures": 0,
        "errors": 0,
        "skipped": 1
      },
      "junit_sha256": "99e7223640291db0369584ca85297568db47f4f79e89eb49493e016c4dd2ba61"
    },
    "python_3_11": {
      "result": {
        "tests": 84,
        "failures": 0,
        "errors": 0,
        "skipped": 0
      },
      "junit_sha256": "273f9dafe7777e8b73dba14ffb0b6729ad5bfdad107d98b2f17593edde290162"
    }
  }
}
```


## Narrow authorization lookup (partial H4, task 0024)

Trusted actor validation now reads one detached identity/session pair and the
relevant credential revocation flag under the coordination lock. Strict
heartbeat reuses that same validated session. This removes its two full
coordination exports without exposing a mutable session, adding a wire
operation or accepting client-supplied authorization context. The existing
identity, project, role, runtime, credential, expiry and receipt checks remain.

Tests poison full-state export and put 10,000 unrelated opaque history entries
in the fixture, then verify that actor validation and strict heartbeat still
work. They verify one lookup per heartbeat, detached-object mutation isolation,
unknown identities, revocation/expiry/inactive/mismatched session refusals and
rejection of caller-supplied context. This establishes the narrow lookup
behavior; it is not an end-to-end PostgreSQL performance benchmark.

Verification: 421 passed with one explicit PostgreSQL recovery skip on Python
3.14 (no database configured); 124 passed on Python 3.11. Independent Codex
review ran 260 passing tests and returned scoped LGTM. Ruff/diff checks passed.
The initial regression run had nine failures and one passing existing refusal.

H4 remains open. PostgreSQL still restores, exports, hashes and appends growing
snapshots; each actual heartbeat still adds audit and replay records. Follow-up
work must preserve queryable append-only history and exact replay/conflicts
while separating indexed durable history from the frequently accessed state.
Deleting replay entries or reusing one heartbeat ID would change semantics.
Due-based renewal must also preserve the current pre-wake authority check or
replace it explicitly: merely skipping that check delays revocation detection
before effects. Neither storage nor cadence behavior changes in task 0024.

```json
{
  "task_id": "0024",
  "parent_task_id": "0019",
  "source_commit": "c97fb141112a0a28abeb4e5998571e757ed8e4e7",
  "baseline_commit": "0103be8b83be9066fd61fb288989e3dfe7ba3034",
  "claim_ref": "1cd751213f52ec48ae4c0277b98353f46775cbec",
  "verification": {
    "before": {
      "result": {
        "tests": 10,
        "failures": 9,
        "errors": 0,
        "skipped": 0
      },
      "junit_sha256": "b872cff3dcd228c9eb6dc9fc76a4cd4cec6d973ccfd613629d108ebfbeb32dcc"
    },
    "python_3_14": {
      "result": {
        "tests": 422,
        "failures": 0,
        "errors": 0,
        "skipped": 1
      },
      "junit_sha256": "40dd4cb66c53ec7f1dbddbdce9102b1299711434e91945b32216d4e6fc53eb10"
    },
    "python_3_11": {
      "result": {
        "tests": 124,
        "failures": 0,
        "errors": 0,
        "skipped": 0
      },
      "junit_sha256": "236fe0dae69b3b7f9511c6ba1f0ac1050b3a460c4c9dff674405685d5d6a3ffa"
    }
  }
}
```

## Indexed session authority and core history — H4 storage (task 0025)

Production now opts into a v3 persistence boundary. Canonical coordination
sessions, registered identities, revocations and assignment credential records
live in indexed records; core replay and audit have separate append-only tables.
The existing SQL `sessions` table remains the issuance registry and cannot prove
that a runtime started. Business snapshots omit canonical collections and core
history, so ordinary operations cannot overwrite a recently renewed lease with
an older embedded copy.

After activation, heartbeat takes the shared project lock, checks current bearer
authority, loads the selected context and runs the existing governance/core
heartbeat validation. It flushes only context changes, new core replay/audit
records and the audit counter. It never reads or appends a business snapshot.
Assignment-token verification also uses indexed records. Ordinary operations,
capabilities, receiver recovery, watcher proofs and credential rotation read the
same canonical session state. A heartbeat still cannot establish a watcher poll
proof; a new service factory requires fresh authenticated polls.

Migration 0005 adds storage and restricted runtime grants. On first use of the
indexed adapter, a valid v2 checkpoint is promoted under the project lock in one
transaction, preserving leases, original replay fingerprints/responses and audit
IDs. Historical snapshots remain immutable. A separate `storage_version` column
fences old snapshot writers after activation without decoding NUL-containing
JSON. The preceding v2 provisioner refuses snapshots lacking embedded sessions;
the updated provisioner reads canonical sessions. Downgrade is refused after any
project activates this format. Apply schema migration 0005 before starting the
updated production service. Reverting the executable after activation is not a
supported rollback; recovery requires a coordinated storage migration.

The tests exposed a pre-existing replay problem: fresh service policy
observations change `verified_at` and `expires_at` even for an identical client
request. Core coordination replay now ignores only these two immediate fields
inside service-owned policy evidence, including session startup, claims and
messages. The operation name must still match. Stored fingerprints are unchanged,
including migrated records. All other policy, actor and request fields retain
canonical JSON comparison, including boolean/number distinctions. Current policy
validation and locked credential checks still run before replay. Governance
approval replay uses a separate ledger and retains its existing comparisons.
An old response remains historical: replay does not extend a lease or recreate
effects. Workers must confirm a recovered session through a fresh heartbeat;
write authorization still checks the current claim expiry and fencing token.

Verification covers zero business snapshot reads/writes/exports, 10,000 archived
responses with unchanged query count and bounded serialized fetched-row size,
legacy migration and exact replay/conflicts, transactional rollback, restricted
runtime-role writes, concurrent rotation, fresh factory/store restart, four
participants over twelve simulated 60-second intervals, and receiver recovery
plus ACK after restart. These are isolated PostgreSQL scenarios using test identities.
They do not establish physical two-machine acceptance or actual runtime wake
execution. Same-vendor peer review is not Claude approval.

This addresses history-proportional heartbeat work. Total archive growth and the
cost of ordinary business operations remain unbounded by this change. The shared
project lock can still delay a heartbeat behind another operation; the tests do
not claim constant wall-clock latency or measure PostgreSQL wire bytes. H4 renewal
cadence and the remaining task0019 integration/physical acceptance work remain
open.

Final verification: all 2,166 collected Python 3.14 cases passed across two
batches. The first full run was interrupted; the remaining batch reran every
uncovered case and all deployment tests after correcting a legacy cursor test
double. The union of passing case IDs equals the full collection. This is not a
single uninterrupted green run. On Python 3.11, 179 focused PostgreSQL and
regression cases passed without skips on a fresh database. An earlier 3.11 run
hit credential-time-window fixture failures; an unchanged rerun passed. Ruff,
import smoke and diff checks passed. Independent Codex review returned scoped
LGTM, including 17 full/minimal-context heartbeat differential probes.

```json
{
  "task_id": "0025",
  "parent_task_id": "0019",
  "baseline_commit": "5afee36eb08b1b0fe1dab7e8d819bf9a70e764f7",
  "claim_ref": "86920d8e3130a7f8bec8d4bc69bfb3a6875f1fa3",
  "verification": {
    "python_3_14": {
      "unique_passing_test_cases": 2166,
      "completed_initial_cases": 1348,
      "remaining_and_regression_cases": 903,
      "method": "Interrupted full run excludes its incomplete final case and failed legacy test-double case. Resume runs every uncovered case and the entire corrected deployment test module; passing-case union equals complete collection."
    },
    "python_3_11": {
      "tests": 179,
      "failures": 0,
      "errors": 0,
      "skipped": 0
    },
    "artifacts": {
      "indexed-sessions-0025-full-py314.xml": {
        "sha256": "7fb2460cdd4c7cb07a1f874b000ed195e9b0324bd9d9b09952fb5d931f12b36c"
      },
      "indexed-sessions-0025-remaining-py314.xml": {
        "sha256": "fdbfa8dcde9ea6ccdfa1fa497dc5fe33ce7e5d2e8bfa4421364958471a421a49"
      },
      "indexed-sessions-0025-final-py311b.xml": {
        "sha256": "05cefdd04dad9167ac0de41affdebf0602e5ad35ce0796ee9880021776465b95"
      },
      "indexed-sessions-0025-collected.txt": {
        "sha256": "f4b67435ed726652f3bae967012c61e9edf572aa26212fd4d4020c81f3ea3b65"
      },
      "indexed-sessions-0025-remaining.txt": {
        "sha256": "6b207d30ac7deef68b6b8f7b9627997c130cdcf4e17561833e75caa2bc57e270"
      }
    },
    "independent_review": "Codex scoped LGTM; code and documentation review, 17 full/minimal-context differential probes. Not cross-vendor approval."
  },
  "source_commit": "3cd61752462c3570d0747a58b0986bc0762bbbca"
}
```

## Watcher renewal cadence — H4 follow-up (task 0026)

The watcher now keeps one monotonic renewal deadline shared by polling,
acknowledgements, idle waits and wake-command maintenance. Poll/ACK/idle renew
only when due; skipped calls leave the deadline unchanged. Each new wake still
forces a fresh strict heartbeat before the process starts. Every poll and ACK
sends the pinned actor identity and undergoes the service's current authority
checks, even when renewal is skipped. A changed bearer cannot silently select a
different session or participant.

A fully validated response sets the next deadline to the smaller of 60 seconds
and one third of the effective remaining lease. The client conservatively
subtracts the complete request/response-validation duration from the server's
reported remaining time, using monotonic elapsed time rather than comparing host
clocks. A failed forced check clears the cached deadline, so the next due-based
operation must retry validation. Rebootstrap also discards its old schedule.

Effective leases shorter than 0.3 seconds are refused before any polling/wake;
this avoids the previous submillisecond retry loop. The minimum is an anti-spin
bound, not a guarantee that transport or scheduling delays cannot outlive a
lease. Generic `command_wake_handler` callers retain the fixed-interval fallback;
the production watcher passes the shared deadline callback. Existing independent
wake cancellation and process-group timeout handling remain in place.

A short-command 25-delivery test previously caused 51 heartbeat mutations (one
poll, 25 pre-wake checks and 25 acknowledgements); it now causes 25, retaining
every pre-wake check. Long commands can still add due maintenance renewals. Tests also
cover exact due boundaries, repeated short idle waits,
poll→wake→ACK→idle transitions, failure before and at the deadline, delayed or
expired responses, minimum lease boundaries, local wall-clock jumps and long
wake maintenance. The ASGI scenario advances server and client clocks together
through six simulated session TTLs, and credential-switch tests exercise server
refusal immediately after a successful renewal while another renewal is not due.

Together, tasks 0024–0026 address H4's narrow authorization lookup, growing
heartbeat snapshot work and redundant renewal cadence. They require Claude's
review of the exact published versions. Append-only history still grows, ordinary
operations still serialize their business state, and the project lock can delay
renewal. Total HTTP deadlines/body bounds, escaped descendants and other pending
supervision findings remain separate work, as do deployment and physical
acceptance on Tobias's and Colleague B's computers.

Verification: 258 tests passed on Python 3.14, with one explicit PostgreSQL
recovery skip because no database was configured for this cadence run. On Python
3.11, 107 tests passed without skips. The initial 17-case regression run had eight
failures, eight setup errors for the not-yet-added clock/deadline interface, and
one passing existing refusal. Independent Codex review ran 83 cases on Python
3.11 and 47 on Python 3.12, all passing, and returned scoped LGTM. Ruff, import
smoke and diff checks passed.

```json
{
  "task_id": "0026",
  "parent_task_id": "0019",
  "baseline_commit": "2e51abfc2730755acabd0dd4050f3850571d8455",
  "claim_ref": "cb175e35a89c716158b451447d4657842aaa879c",
  "verification": {
    "before": {
      "result": {
        "tests": 17,
        "failures": 8,
        "errors": 8,
        "skipped": 0
      },
      "junit_sha256": "b7be033e04f17733e34dfe3b556949f812285a09282a167900d4faf021a9c797"
    },
    "python_3_14": {
      "result": {
        "tests": 259,
        "failures": 0,
        "errors": 0,
        "skipped": 1
      },
      "junit_sha256": "ade84abb30c2fe9710d937a8560e5685b738b9363cf65f0437ca45c0f4970775"
    },
    "python_3_11": {
      "result": {
        "tests": 107,
        "failures": 0,
        "errors": 0,
        "skipped": 0
      },
      "junit_sha256": "3469b7bf1f14f62d44c3a95303c7d966baa4658b524ed45b6018d3b86fdb0519"
    }
  },
  "source_commit": "cc36421bdbb935aaa0bc7bfa219bfc6e765c06e0"
}
```

## Bounded remote HTTP exchanges (task 0027)

The default remote transport now runs urllib in one reusable helper process per
transport. One parent-owned monotonic deadline covers IPC metadata serialization,
waiting for the transport lock, helper startup elapsed time, private IPC, system
DNS, connection, TLS, headers and body. A queued caller that expires cannot kill
another caller's active exchange. After a transport failure, the owner closes
the channel, kills the helper and makes one bounded reaping attempt. A later call
can start a replacement only after the previous process has been reaped. There
is no automatic HTTP or mutation retry. A lost or incomplete mutation response
remains `RemoteMutationUnavailable`, with its original request ID for subsequent
reconciliation.

This retains the system resolver, urllib proxy behavior and certificate/hostname
validation without adding a dependency or starting Python for every request.
Redirects remain refused. The helper runs the installed sibling module with
isolated, no-site Python startup on POSIX (the Mac/Linux pilot targets). Bearers,
request/response bodies and URLs travel through a private socketpair, not process
arguments or logs. Its environment contains only locale, proxy and certificate
settings plus `REQUEST_METHOD`, which preserves urllib's CGI proxy guard. The
helper is an execution-lifetime boundary, not a privilege sandbox.

Request bodies are limited to 1 MiB, response bodies to 8 MiB by default, and each
encoded IPC metadata frame to 64 KiB. Callers may lower the response limit. Both
success and HTTP error responses obey the same limits; excess or malformed data
fails closed. A per-exchange nonce binds replies to their request. Fixed-length
bodies that end early are refused even when their received prefix is valid JSON;
bodyless 204/304 responses retain the HTTP parser's normal semantics. Large audit
or delivery reads must fit the response limit; this change does not add paging.
These byte limits bound accepted wire payloads, not total Python process memory.

A persistent helper watchdog enforces active deadlines, retires partial request
frames, and exits after owner death. Explicit transport/backend close and a
transport finalizer retire idle helpers. The supervisor closes backends it owns
on normal exit and startup failure; injected backends remain caller-owned.

Python's [monotonic clock](https://docs.python.org/3.11/library/time.html#time.monotonic)
is shared between processes, allowing the absolute deadline to survive IPC.
This is not a hard real-time guarantee: [process creation may not be immediately
interruptible](https://docs.python.org/3.11/library/subprocess.html#subprocess.run),
OS scheduling adds delay, and retirement allows one additional second for
reaping. Credential retrieval, request-body JSON serialization and response JSON
validation occur outside this transport deadline. If the OS does not reap the
helper, its reference is retained and the
transport refuses to accumulate replacements. A wake command with a shorter
deadline may still wait for the bounded HTTP call and cleanup to return. Escaped
wake descendants, cleanup error masking and the other supervision findings
remain separate work. This addresses the transport portion of Claude's PR57
review; it does not close the entire wake-supervision finding.

Real loopback tests reproduce the former trickling-response bug for HTTP 200 and
401. Tests now cover those deadlines, slow headers, oversized bodies, disconnects,
redirect refusal, TLS handshake stalls, trusted/untrusted certificates and
hostname validation. Fault-injected DNS/connect stalls prove that the helper is
killed and reaped. Additional cases cover lock contention, startup charged to the
deadline, reply framing, reuse past an old deadline, repeated timeout recovery,
owner death while idle and blocked, finalization, partial request frames and
bounded cleanup after a signal error. The truncation regression initially failed
three cases and now passes, including an actual remote mutation receiving a
valid-JSON prefix of an incomplete response.

Final verification: 293 tests passed on Python 3.14, with one explicit PostgreSQL
recovery skip because no database was configured for this run. On Python 3.11,
163 tests passed without skips. Ruff, import smoke and diff checks passed. These
are local transport and watcher regressions, not deployed-service or physical
two-computer acceptance. Claude's review of the exact published versions and the
remaining task0019 integration work are still required.

Independent Codex review returned scoped source/documentation LGTM after fixing
the truncated-response guard, signal-error reaping, CGI proxy guard and duplicate
cleanup wait. It ran 26 HTTP cases on Python 3.12, then five final lifecycle cases
on Python 3.11, all passing, plus parser probes on both versions. The documentation
review clarified that the transport deadline includes IPC metadata serialization,
not the outer JSON and credential operations. This is same-vendor verification,
not Claude approval.

```json
{
  "task_id": "0027",
  "parent_task_id": "0019",
  "baseline_commit": "b0f87e19d000d8c2d19d5bc67b86fca9f7451dc8",
  "claim_ref": "3af65774a88810798662f87741b93a4ef920f6f4",
  "source_commit": "9cf86f0d92f32e37735e89c7e9873e95484d2f7e",
  "verification": {
    "before": {
      "artifact": "http-deadlines-0027-before-real.xml",
      "result": {
        "tests": 2,
        "failures": 2,
        "errors": 0,
        "skipped": 0
      },
      "junit_sha256": "ee96aa8170327f47668f13fd94d75f0397c296d038347b4c88cb2c8b28e2ebb4"
    },
    "truncation_before": {
      "artifact": "http-deadlines-0027-truncation-before.xml",
      "result": {
        "tests": 5,
        "failures": 3,
        "errors": 0,
        "skipped": 0
      },
      "junit_sha256": "36a212a42cac410202ccb79669d51a863e6dd31784bd4be213076409bc69e9e9"
    },
    "python_3_14": {
      "artifact": "http-deadlines-0027-finalb-py314.xml",
      "result": {
        "tests": 294,
        "failures": 0,
        "errors": 0,
        "skipped": 1
      },
      "junit_sha256": "fdbfd7344ccf40458e47a5f1e71e85e2b47e535c170f0128183c5f2940471795"
    },
    "python_3_11": {
      "artifact": "http-deadlines-0027-finalb-py311.xml",
      "result": {
        "tests": 163,
        "failures": 0,
        "errors": 0,
        "skipped": 0
      },
      "junit_sha256": "804484e8af80e6996508d0866290589a9b1e9b38701ac04825f7e66a0f5af543"
    }
  }
}
```

## Preserve wake supervision failures (task 0028)

Wake cleanup now preserves the original foreground failure, including session
and remote-authority errors, `KeyboardInterrupt` and `SystemExit`. Failure to
signal, drain, close, reap, join the monitor or exit the input-file context cannot
replace that error. The supervisor therefore still recognizes a session failure
and requests rebootstrap. Cleanup stages are attempted independently; their
diagnostics contain only a fixed stage and exception class, and a logging failure
cannot replace the primary error. If no earlier error exists, failed input-file
or monitor cleanup fails the wake and prevents a handled receipt and ACK.

Synchronization objects are allocated before process creation. Watchdog thread
construction and start are inside cleanup coverage, including a start that
creates the thread and then raises. Ordinary setup errors become handled wake
failures; process-control exceptions retain their identity. The entire watchdog
loop catches failures, records the failure before signaling, and passes it to the
foreground. Session/authority exceptions from stop callbacks remain identifiable;
other ordinary callback errors become redacted wake failures. Both watchdog and
foreground cleanup fall back to signaling the direct child if signaling its
process group fails. No signal is assumed to succeed merely because it was
attempted.

Successful monitor finalization is single-shot. An explicit runner-owned primary
failure flag separates secondary cleanup errors from failures during success;
an unrelated exception active in the caller cannot affect that decision. This
avoids an ambient-exception bug found during independent review of this change.

The initial regression run reproduced 24 failures and two passing existing
behaviors, including a watchdog callback exception that allowed a real child to
produce a late effect during stalled renewal. Current tests exercise exact
exception identity across seven cleanup/reporting stages, setup failure before
and after actual thread start, watchdog callback failures during blocked renewal,
group-signal failure with direct-child fallback, and no surviving child/monitor.
Supervisor tests verify both no receipt/ACK after failed cleanup of a successful
command and actual rebootstrap after a session failure combined with an input
cleanup error. The session backend in that test is a stand-in; it verifies the
supervisor's recovery decision, not a new production credential-rotation claim.

This is a failure-preservation change. It retains the existing five-second drain
and five-second reap attempt limits. Those limits do not bound arbitrary blocking
callbacks, stream close, logging or monitor join. Process groups still cannot
contain detached descendants; captured child output remains unbounded. Shorter
wake deadlines during in-flight I/O, stronger process containment, signal grace
and failure-budget counting remain separate work. Claude approval, deployment
and physical two-host acceptance are still outstanding.

Final verification: 346 tests passed on Python 3.14, with one explicit
PostgreSQL recovery skip because no database was configured. On Python 3.11,
216 tests passed without skips. Independent Codex review returned scoped source
and documentation LGTM and ran all 53 new cases on Python 3.12, passing. Ruff, import smoke and diff
checks passed. This is same-vendor local verification, not Claude approval.

```json
{
  "task_id": "0028",
  "parent_task_id": "0019",
  "baseline_commit": "0e980820ceca24f4e0f6744d0b7673616f583715",
  "claim_ref": "ce851c2800fadfb52ef3f20dabe786789edf69de",
  "source_commit": "fa6115187ef78646a1d5a922ea327a9d3e50d2c4",
  "verification": {
    "before": {
      "artifact": "watcher-errors-0028-before.xml",
      "result": {
        "tests": 26,
        "failures": 24,
        "errors": 0,
        "skipped": 0
      },
      "junit_sha256": "a88acfdbfeb1ac01377ba10e5c34d7bb0001964e31134cbfaaa5cf80ca392f2b"
    },
    "python_3_14": {
      "artifact": "watcher-errors-0028-final-py314.xml",
      "result": {
        "tests": 347,
        "failures": 0,
        "errors": 0,
        "skipped": 1
      },
      "junit_sha256": "95a384b25ae8739cb5109cd008f2c9f6a64e421f3396aa5117fe6cd52557cca9"
    },
    "python_3_11": {
      "artifact": "watcher-errors-0028-final-py311.xml",
      "result": {
        "tests": 216,
        "failures": 0,
        "errors": 0,
        "skipped": 0
      },
      "junit_sha256": "defdc6e7448a4a6f5ae265a5d7da5dd3ec95eb63642936a6302a6fb7e8acc4e4"
    }
  }
}
```

## Actionable assignment recovery (task 0029)

Completed decisions remain in the audit history, but no longer compete with
pending work in `assignment_next`. Previously, polling with `include_accepted`
returned the oldest completed review again; replaying its original acceptance
also returned the old credential. This prevented the same reviewer from moving
on to its integration assignment. Discovery and every acceptance path, including
cached token replay, now check the assignment's current remaining work.

The service derives an explicit `work.operation`: `evaluate` for an unfinished
decision, or `record_merge` for a sealed integration with a current, unused,
unexpired merge authorization. The second stage requires the current assignment,
review quorum and integration attestation to remain valid. Original expiry times
are unchanged. Credential recovery or session rebind preserves the sealed
attestation and immutable input bundle. The previous session must be inactive
before rebind; its old scoped credential is revoked. Lost token responses retain
the existing single-recovery limit.

Both discovery and acceptance require `resume_merge: true` to offer the merge
stage. Legacy callers cannot discover or accept this sealed work. The updated
worker requires an explicit acceptance stage and rejects missing, malformed or
mismatched stage data. For `record_merge` it calls the existing governed merge
operation without fetching source, constructing a candidate, running isolated
verification, signing a new result or evaluating the model. That operation still
checks the current policy, goal, service claim, watcher readiness and exact Git
subject. Merge execution also checks the sealed integration's expiry, even when
the authorization itself would remain live longer.

The worker uses an `assignment_accept_v2` request-ID namespace. Upgrading a worker
that has already accepted work under the legacy namespace requires a new
authenticated session after stopping the old session. Restarting only the worker
process may reuse its existing session and is insufficient. No automatic session
rotation or approval renewal is introduced here. The shared worker test fixture
now includes the explicit evaluation stage; the new regressions are in
`tests/test_assignment_resume.py`.

Recovery is limited to existing live authorizations. A sealed integration without
authorization remains blocked. This state can occur when external candidate
verification outlasts the review quorum: integration is sealed, but authorization
then fails. Expired assignments, attestations or authorizations, a changed target,
superseded work and terminal human escalation do not regain authority through
acceptance. Recovery of an external effect after its authority window has expired
still needs the separate durable effect-reconciliation work.

The regression tests use the real governance engine, authenticated fixture
identities, credential transitions and a JSON snapshot round trip. Git-host
effects are simulated, including a response lost after a simulated merge. The
resumed worker is tested with fetch, runner, signing and model callbacks that
raise if invoked. Tests also cover stale credentials, exact expiry boundaries,
legacy refusal, session upgrade, terminal monitor work and malformed responses.
This establishes local code behavior; Claude approval, PostgreSQL integration
verification for this change and physical two-host acceptance remain outstanding.

Verification: 426 tests passed on Python 3.14; 53 PostgreSQL cases were
skipped because `AGENTIC_TEST_POSTGRES_DSN` was not configured. Python 3.11
passed 255 cases without skips. Independent Codex review returned scoped LGTM
and passed all 38 new cases on Python 3.12. Ruff, import smoke and diff checks
passed. This is same-vendor verification, not Claude approval.

```json
{
  "task_id": "0029",
  "parent_task_id": "0019",
  "baseline_commit": "5c503b6c83ad536b861dc33dd9b9fdf9a799e3b5",
  "claim_ref": "ccde59eb5feccfe3b2d027e51d00e5110dbb7376",
  "source_commit": "86cdc4c63467a78cee9195f980eb4b3a3215d02e",
  "verification": {
    "python_3_14": {
      "artifact": "assignment-resume-0029-final-py314.xml",
      "result": {
        "tests": 479,
        "failures": 0,
        "errors": 0,
        "skipped": 53
      },
      "junit_sha256": "6653ea388d20db262baf1ad7bfd0b96fe24b3c7878dd8fa9808203dbedaa01c6"
    },
    "python_3_11": {
      "artifact": "assignment-resume-0029-final-py311.xml",
      "result": {
        "tests": 255,
        "failures": 0,
        "errors": 0,
        "skipped": 0
      },
      "junit_sha256": "c5f0a589037470d4042e5b4d085cef770512a0f5a7ffad9757c75671467e4a8c"
    },
    "independent_python_3_12": {
      "artifact": "reviewer-assignment-resume-0029-final-py312.xml",
      "result": {
        "tests": 38,
        "failures": 0,
        "errors": 0,
        "skipped": 0
      },
      "junit_sha256": "00e23efa6e9a55f1a959d51fca04b0069256f2d9d3e7fc1b9145262d0561d49d"
    }
  }
}
```

## Assignment delivery bridge (task 0030)

Task 0030 connects service-selected assignment stages to principal-addressed
runtime delivery. The service records an immutable obligation when an actionable
stage exists, in the same project transaction as the governance transition.
Its identity binds the submission, assignment, worker principal and runtime,
role, input bundle, goal, operation and original deadline. A merge stage also
binds the existing authorization. Transport retries never extend that deadline.
`approval_status.assignment_obligations` exposes pending responsibility and the
reason a stage ceased to be actionable, including when policy moved before any
receiver came online. Status reads validate the current policy independently and
report `policy_binding_current` and `blocked_reason` without granting old work. A sealed integration without a live
authorization records `blocked_authorization_unavailable`; it does not create
another approval or rerun the model.

An authenticated receiver opts in with `read_deliveries.assignment_delivery`.
The service creates at most the requested read limit of transport records, uses
the actual polling identity as the materialization requester, and records service
authorship in the immutable obligation. Only linked assignment references enter
this mode. Generic runtime notices remain in the generic mode, and generic polls
do not return service assignment notices. Existing signed deliveries retain their
original signature during permitted dead-session recovery. An expired transport
can be replaced while the same obligation remains live.

The worker selects work using the delivery ID and original signature. The service
resolves that exact stored association, effective receiver and current authority;
it never follows a payload URI or falls back to another assignment. Acceptance
alone cannot authorize delivery ACK. The service requires a durable successor,
terminal state or explicit blocked disposition first. Historical references can
resolve to `no_longer_actionable`, including a visible reason, without running the
old stage again. Moving the protected policy permanently blocks affected old
obligations and revokes their scoped credentials. A new submission is required;
restoring old policy bytes does not reactivate the old work. Malformed or missing
current policy evidence remains an error and cannot manufacture that disposition.

The production scoped-credential issuer can reconstruct the identical current
bearer from persisted issuance metadata. It checks the original expiry and the
persisted token hash and never changes the credential ID, lifetime or recovery
counter. A changed signer or catalog binding fails closed. This supersedes the
single replacement limitation described for task 0029 when this production issuer
is installed; legacy custom issuers without replay retain that limitation. No raw
bearer is added to snapshots or a new local credential cache.

The verified `agentic-pilot-worker` launcher accepts the existing private
`--environment-file ABSOLUTE_PATH` followed by the optional `--delivery-stdin`.
The one-shot worker reads bounded JSON from stdin, retains only the selector,
attaches to the watcher's existing session through a fresh complete identity
receipt, and runs under the existing process lock. It leaves that shared session
active on exit. Each process uses a distinct request namespace so refreshed policy
evidence does not collide with an earlier process; assignment, candidate and
merge-authorization identities remain unchanged. SIGTERM/SIGINT exit nonzero,
leaving delivery recovery to the watcher.

For integration, an evaluation delivery constructs and verifies the prospective
commit and obtains authorization. It leaves canonical merge execution to a new,
separately bound `record_merge` delivery. Candidate construction may return an
empty CI-result list because verification follows construction; this grants no
approval. Nonempty results still require complete successful exact-SHA evidence,
and the service refreshes host checks before authorization. The merge worker
never repeats source fetching, isolated verification or model evaluation. Busy
workers refresh actual authenticated receiver polls alongside heartbeats, without
handling or ACKing any other delivery.

Activation remains explicit: set `AGENTIC_WATCHER_ASSIGNMENT_DELIVERY=true` only
with a wake command invoking the verified worker launcher with `--delivery-stdin`.
Use matching provisioned session, clone, worktree, role and credential binding in
the worker and watcher configurations. The example configuration defaults to
`false`. This change does not activate a host or paid model.

Governance snapshots now use inner state version 2. Old governance writers reject
that version. Version 1 migration is persisted under the project transaction; preexisting unlinked references in the reserved assignment namespace
are quarantined or retained as terminal history, never adopted as service work.
Restore checks forward and reverse delivery associations and assignment bindings.

Verification covers real governance transitions, independent process namespaces,
strict session receipts, one-shot CLI and verified execve forwarding, and real
PostgreSQL rollback, concurrent polls and fresh backend instances with both storage
modes. Model execution and Git-host effects in the scenarios are explicit fixtures.
The real two-computer acceptance run, Claude's approval, and the separate durable
GitHub comment/review publisher and ambiguous-effect reconciliation remain part
of the active collaboration goal.

Verification: 554 passed on Python 3.14, with 27 existing PostgreSQL cases
skipped in the broad run without a DSN. Both new real PostgreSQL scenarios
passed separately without skips. Python 3.11 passed 349 cases; independent
Codex review passed all 52 new non-database cases on 3.12 and returned scoped
source/docs LGTM (two PostgreSQL cases skipped there). Two existing verified
worker-environment tests, Ruff, import smoke, diff checks and an actual PR69
reader rejecting the new snapshot version also passed.

```json
{
  "task_id": "0030",
  "parent_task_id": "0019",
  "baseline_commit": "0545d44aa04aed6117ce68a6149542d8f140c7b5",
  "claim_ref": "5bb57d7c4fcb0edb9c9eeaf3a71cc2cbc08c0d06",
  "source_commit": "7b3bbd1423cb697800b5cbca7db8dff2851f884f",
  "verification": {
    "python_3_14": {
      "artifact": "assignment-delivery-0030-final-py314.xml",
      "result": {
        "tests": 581,
        "failures": 0,
        "errors": 0,
        "skipped": 27
      },
      "junit_sha256": "93e87ba0fa856b8bdb906a6f98a266020041bbd9fc1318dfd742c86849aba825"
    },
    "python_3_11": {
      "artifact": "assignment-delivery-0030-final-py311.xml",
      "result": {
        "tests": 349,
        "failures": 0,
        "errors": 0,
        "skipped": 0
      },
      "junit_sha256": "d95efe9d5263995ee838e0477f49dd2d83e5a0453c647217ffaec147fd40db68"
    },
    "postgres": {
      "artifact": "assignment-delivery-0030-postgres.xml",
      "result": {
        "tests": 2,
        "failures": 0,
        "errors": 0,
        "skipped": 0
      },
      "junit_sha256": "effa60e2114455b0ded3c416f3f5773082faa261d7caa3d60fc73846112bb057"
    },
    "independent_python_3_12": {
      "artifact": "reviewer-assignment-delivery-0030-final-py312.xml",
      "result": {
        "tests": 54,
        "failures": 0,
        "errors": 0,
        "skipped": 2
      },
      "junit_sha256": "51dc4cc3dd7e55b0d4bf1e1f2a203eecaebdcb4922d59dd27cccc1a509290890"
    },
    "worker_environment": {
      "artifact": "assignment-delivery-0030-worker-environment.xml",
      "result": {
        "tests": 2,
        "failures": 0,
        "errors": 0,
        "skipped": 0
      },
      "junit_sha256": "459c5ef8e427cfa6991c4051b67243753faa35db85d5bbfab1c9856d24e40a7f"
    }
  }
}
```

### Durable GitHub comment component (task 0031)

This component prepares the external-effect boundary. It is **not yet wired**
into `GovernanceBackendFactory`: the committed governance-event producer,
production resolver and automatic dispatcher remain the next integration
step. Native review publication and merge-outcome observation also remain
unimplemented. Nothing in this patch activates hosts or autonomous merge.

`CommentIntent` binds project, repository numeric/node IDs, PR number/node ID,
reviewed SHA, goal, source-attestation ID/digest, publisher App and bot identity,
renderer version, exact text and original publication deadline. Its logical
ID is project + accepted attestation + comment kind. Changing the repository,
target, publisher, text or deadline conflicts with a previously reserved
intent; a new delivery ID cannot confer a new publishing opportunity. The
payload remains a service-artifact reference. The injected resolver must
select **already committed service-owned authority** and authenticate the
current caller and policy. Supplying an object built from an uncommitted
outer transaction or a client message does not satisfy this contract.

`PostgresEffectJournal` opens a separate connection/transaction and copies the
whole immutable intent into migration 0006's attempt table. It neither takes
the project's advisory lock nor references an uncommitted snapshot by FK.
Only a successful first INSERT **and confirmed commit** returns the local
permission for one comment POST. The `may_have_submitted` row survives outer
snapshot rollback, response loss, process replacement and new transport IDs.
There is no lease takeover, reset or timeout-based permission to POST again.
A crash between journalcommit and POST can therefore leave zero comments and
an uncertain record requiring explicit handling. Absence is never treated as
proof that a prior request cannot still finish. Deadline is checked before
preflight and again after target I/O and journalcommit, immediately before POST.

The journal stores returned artifact identity with a fence and immutable
binding; `observed` cannot move backward. Runtime grants exclude deletion,
truncation and edits to delivery associations; triggers also reject deletion
and truncation by the owner and changes to attempt identity. The exact runtime
startup privilege check includes the new grants. Downgrade locks both tables
before checking emptiness and refuses to discard any historical attempt.
Existing binaries with the old exact-grant startup check fail closed after
this migration; upgrade the service alongside the schema.

The dedicated `effect-comment` GitHub App profile has issues-write,
pull-requests-read and metadata-read permissions. It can create a PR issue
comment, read the exact PR/comment, and obtain a bounded comment-list page.
It cannot create PRs, publish native reviews, approve, merge, edit or delete
comments. The previous coordination-author profile is unchanged. The new
profile uses the existing bounded HTTP helper with explicit close support;
an uncertain POST is not retried by the transport.

A fresh GET verifies the exact comment body/marker, API resource URL, PR
binding, numeric/node bot identity and configured App identity. A known
comment ID is fetched directly. A lost response invokes at most 20 pages of
100 comments; missing, incomplete, mismatching or ambiguous results remain
unconfirmed. Moving a PR's head does not erase an existing historical notice,
though a new publication checks the originally bound head and an open PR
in preflight. This check is not atomic with the GitHub comment POST; a PR
can change in between. The notice remains bound to its historical attestation
and cannot grant current approval.
This follows GitHub's [issue-comment REST contract](https://docs.github.com/en/rest/issues/comments)
for PR discussion comments; this is not GitHub review approval.

`DeliveryGateway.supported_kinds` is now explicit and fail-closed. Only a
configured gateway declaring all three external kinds can satisfy the existing
full-gateway readiness gate. This comment-only component advertises solely
`github_comment`; it cannot open autonomous merge. Existing test doubles now
state the kinds they simulate. Migration regression assertions were updated
for version 6 in addition to task 0031's originally listed test scope; the
service privilege check is the necessary corresponding startup change.

Verification: the new tests exercise actual publisher/transport code with
simulated GitHub responses, plus a real loopback truncated POST. PostgreSQL
cases use real independent transactions, committed-source selection, outer
rollback, concurrent publishers, uncertain commits before/after the effect,
fresh connections and delivery IDs, runtime privileges, and a downgrade race.
They do not establish a production resolver, cross-vendor approval or physical
two-machine operation. The following results are bound to the reviewed source commit.

Task 0031 verification identity:

- Source `32c908756afc90526dab0603cf7b33ff2a67f8f0`; base `f974f293750b1b52e4eda2c5c9e23f2253b335b9`.
- Claim `917d3efa74831735e3cd6dc7b99d11b02ce4ce3f`; goal
  `sha256:d18835308d6ef544226cf627a44b8cc6c12291e11fa353a2a09344bdb86b7804`.
- Python 3.14: 326 passed, no skips: `/private/tmp/github-effects-0031-final-py314.xml`,
  SHA-256 `020dcb5d5bf7fa0641f121a5e51c096bde311403d2fc2e57b576ae825a22b28d`.
- Python 3.11: 326 passed, no skips: `/private/tmp/github-effects-0031-final-py311.xml`,
  SHA-256 `589b99544392fbf9f69d92874026362c1be8a43118490203f77ce522dba57998`.
- PostgreSQL: 53 passed (10 new journal cases and 43 existing regressions), no skips: `/private/tmp/github-effects-0031-postgres-final.xml`,
  SHA-256 `cd52d127f8c00598ab5e397c05c2f91505c4f55c4e1f1648e83210b781ada427`.
- Ruff, import/AST smoke and diff checks passed. The PostgreSQL test
  container used the pinned image below and was removed after testing.
  `postgres:17.10-bookworm@sha256:9b18b78397054fce88a9552e9d5a3ad5bb7fd258c5b3cc1c5028e46373d6ea8f`.
- Independent Codex review: scoped source/docs LGTM; Python 3.12,
  **122 passed**, including all 36 new cases and real loopback, no skips.
  `/private/tmp/reviewer-github-effects-0031-final-clean-py312.xml`,
  SHA-256 `171a1442a109fc25e3c22b38917688a4cbf860f53fa9fe17ff6bc8e72111c83e`. This reviewer did not run PostgreSQL;
  it is same-vendor review, not Claude approval or operational acceptance.

### Automatic accepted-review publication — task 0032

The production persistence layer now records publication responsibility in the
same PostgreSQL transaction as an accepted goal-bound review. Both `approve`
and `reject` produce historical notices. A producer failure rolls back the
review, its idempotency response and the publication job in snapshot and
indexed storage. The public status is exposed through authenticated
`approval_status.publications`, with durable errors and retry dates.

The source is the immutable accepted review plus its unique `review.recorded`
audit event and exact assignment input bundle. It includes the actual human,
principal, delegation, runtime, model, vendor, role and reviewed round. A
later round with the same HEAD cannot retarget that notice or make it current
again. Rendering excludes raw findings and escapes provenance text; the notice
does not create a native GitHub approval or change merge/quorum semantics.

`publication_projects` is migration-owner configuration; the runtime can only
read it. An explicit cutover governs backfill and the original acceptance time
sets the publication deadline. Existing jobs are never re-rendered or given a
new deadline when configuration changes. Legitimate legacy reviews lacking a
goal are recorded as immutable exclusions with a visible reason, so they do
not stall eligible work. Once configured, the database fences older snapshot
writers that cannot commit publication responsibility atomically.

A dedicated `dispatch-comments` service process obtains current service/App
authority independently of the reviewer's session. Startup verifies the exact
constitutional provisioning audit and catalog; historical reconstruction does
not require live worker credentials. Ordinary API startup retains its live
credential checks. No worker or human is impersonated for publication.

Queue scheduling, immutable first-attempt reservation and external observation
are separate. Only the independently committed effect journal permits one
POST. Permanent blocking and first reservation lock the same job row; a late
dispatcher cannot revive a blocked job. Stop, original deadline and current
policy are checked after relevant waits. Once an outcome is uncertain,
restart can only reconcile it through GET, including after the old policy or
worker session expires. Current registration, policy and matching publisher
authority are still required; emergency stop denies external calls.

GitHub I/O runs outside project transactions. The optional
`compose.comments.yaml` descriptor runs a foreground process with restart and
stop handling and no published TCP port. The inactive configuration example
and exact operator procedure are in [the deployment guide](../../deploy/README.md#optional-accepted-review-comment-publisher).
The release owner must incorporate the overlay in a reviewed immutable release;
existing release receipts do not cover it automatically.

Verification covers production factory/backend restoration, authenticated ASGI
review acceptance, real PostgreSQL transactions and concurrent dispatcher
instances/connections, with
simulated GitHub effects. Startup tests exercise `build_application` with the
real nonempty catalog and simulated expired/stopped credential rows; they do
not claim a live deployment. Supporting existing test fixtures were updated for
the new transactional callback and migration order; the task's claimed goal
and authority remain unchanged.

The full two-person goal remains active. This integration does not activate
the pilot, launch paid models, merge a PR, or prove operation on Tobias's and
Colleague B's physical machines. Comment-only delivery still does not satisfy the
full external-delivery readiness gate for autonomous merging.

Task 0032 verification identity:

- Source `d0e9ff407a20fa36729f702d670a9546c78d2410`; base
  `a58815804b922a889f1448faa0f2eaca86351c21` (PR #71).
- Claim `f1c78979f83041d7c763e4d698818d062a854bc2`; goal
  `sha256:2b1c50092ddb57658aa5af7acb28eef87b5d565ad948648f97bbb39a11030453`.
- Python 3.14: **472 passed**, no skips, `publication-0032-final-py314.xml`,
  SHA-256 `c4a58cff0c0ed45e52fb0d5b78ed60899f77892e9d5f0db3a3e9f8c1be4ceba8`.
- Python 3.11: **472 passed**, no skips, `publication-0032-py311-recheck.xml`,
  SHA-256 `3f62159b408e0c4f86d04ddc790f3d9be03e690325e9012da6bdc5f766f806a6`.
  An earlier concurrent run had one loopback timing failure before the local
  server received the request; the identical suite passed alone without a
  source change. The earlier 471-pass/1-failure artifact is
  `publication-0032-final-py311.xml`, SHA-256
  `12d3954b04a230e86931e4c39248c36db78cb234a9971f4421a9202e8cf2999b`.
- PostgreSQL: **87 cases verified across an 86-pass run and one corrected
  fixture rerun**, no skips. The full run's only failure expected migration
  `[6]` after downgrade, while migration 7 correctly also reapplied; its
  expectation was corrected to `[6, 7]`. `publication-0032-postgres-final.xml`,
  SHA-256 `c9c8e8c3d4a52a3171547dd171589f9185eca979ada431207467700a8207dc1f`,
  records the original 86 passes and one failure. The corrected case passed in
  `publication-0032-downgrade-final.xml`, SHA-256
  `e47bf8b52c6e0d7ebe2ea281825aab4d7363bd9dc72abf598fb002d98bbea04b`.
  These include all 32 new publication cases, across snapshot and indexed
  storage. The pinned PostgreSQL 17 image is the same as task 0031; the
  temporary test container was removed after verification.
- Independent Codex review: source/docs LGTM, **17 passed** on Python 3.12,
  no skips, `reviewer-publication-0032-final-py312.xml`, SHA-256
  `4602d6ec7329ff82c013bc9de6177dcaaeba0f1f4526f6bce1fb56558796bb97`.
  This reviewer did not independently run PostgreSQL. Its nine-file source
  manifest was checked against the source commit, SHA-256
  `1ee8f52c87827a82e5ffbc693e521e71274234de690ed2fb2da3b5c3a2f02553`.
  This remains same-vendor review, not Claude approval.
- Scoped Ruff, new-file formatting, import smoke and diff checks passed.
  Docker Compose resolved the optional overlay; assertions verified the
  publisher's process mode, absent published ports, nonroot/read-only settings,
  restart policy and stop grace period. This was configuration validation,
  not deployment. JUnit files and the source manifest are local artifacts
  under `/private/tmp/`; their recorded hashes do not imply remote availability.

### Durable governed merge recovery — task 0033

The service now records an immutable merge-effect subject in the same
PostgreSQL transaction as each authorization and commits a separate one-shot
attempt immediately before the existing protected-ref CAS. Only the first
committed attempt can reach that CAS. Lost responses, rollback of the outer
governance transaction, expiry and process restart cannot create another
write permission.

A separate `dispatch-merges` process has a read-only GitHub access profile. It
verifies the exact merged pull request and exact commit SHA, tree and ordered
parents without consulting current branch tip, CI or staging refs. It records
the observation before attempting local settlement. Current signed service
policy and repository registration are required throughout the read, while the
expired integration worker is neither required nor impersonated.

If the workflow still names the exact original authorization, settlement uses
GitHub's historical merge time, creates ordinary monitor responsibility and is
audited as the configured service identity with no human principal. If a new
round, target move or another merge has intervened, the observation remains
`historical`; it cannot retarget the newer workflow or revive old approval.
Authenticated `approval_status.merge_recovery` exposes uncertainty, terminal
disposition, retry error/time and a concrete next action.

Migration 0008 makes subjects and attempts append-only, refuses destructive
downgrade after activation/history, and fences older snapshot writers after an
explicit clean cutover. `compose.merge-recovery.yaml` and the deliberately
inactive configuration example define the optional process. No pilot, GitHub
App, model or host is activated by this change. The detailed contract is in
[`merge-effect-recovery.md`](merge-effect-recovery.md).

Local tests cover the production factory/backend, the read-only transport and
real PostgreSQL transactions with simulated GitHub. Final source-bound counts
and reviewer artifacts are recorded after the implementation commit. Physical
two-host verification on Tobias's and Colleague B's computers remains outstanding,
so the parent goal stays active.

### Reproducible physical acceptance bundle — task 0034

The physical acceptance requirements now have a machine-readable evidence
contract and a capture/assemble/verify module for the reviewed release. Each
host agent records safe fields from its initial and replacement service session
receipts and hashes the exact reviewed release, installation, watcher log,
worker log and handled journal without copying their paths or contents. A
coordinator agent exports the bounded authenticated service audit and final
approval status, then indexes the exact lifecycle events.

The verifier requires two distinct humans, devices and physical hosts; a
completed rebound assignment from each; separate `evaluate` and `record_merge`
delivery obligations; ordered observation, recovery re-observation, assignment
acceptance, work result and acknowledgement; invalidation plus an explicit
revision and replacement of a stale review; exactly one merge effect; and a
later healthy monitor with closed terminal state. Incoming host digests are
checked before assembly. Secret-bearing fields and common token/key values are
rejected.

Simulation has a separate `simulation_consistent` result and can never set
`physical_acceptance`. Offline physical verification also retains a false bit.
The contract is documented in
[`two-host-acceptance.md`](two-host-acceptance.md). No 0.7 release was published,
no service was activated and neither participant's computer was exercised by
this task; the actual two-host run remains required before task 0019 is complete.

### Authenticated host provenance — task 0035

The remaining task-0034 provenance gap is now represented by the
`record_host_evidence` service mutation. A host agent submits only the canonical
digest, run ID, host ID and capture time. The service derives the human, agent,
device, clone, worktree, runtime, model, roles, recovery session and base
credential ID from its live authenticated state. It records one immutable audit
event per run and host; exact retries are idempotent, while conflicting digests,
another principal, assignment-scoped authority and inactive sessions fail
closed. The event uses the existing durable governance audit and PostgreSQL
snapshot path, so the PostgreSQL architecture remains current and no parallel
database or signing-key system is added.

The offline verifier checks both exact provenance events but never grants
physical acceptance. `verify-online` separately authenticates to the service,
re-reads the complete project history and terminal submission status in one
`acceptance_snapshot` under the PostgreSQL project transaction and grants
`physical_acceptance` only when that digest and its live records exactly match
the consistent physical bundle. Both provenance capture and online verification
require the JSON service fields to match the reviewed release's exact project and
HTTPS origin plus the launcher-verified owner-only bearer path and credential
root before any request is sent. Environment variables and a writable external
origin-lock file cannot replace that release pin. The task-0035 source uses the
reserved, non-routable `https://governance.tailnet.example` value, so a separate
reviewed activation change and release build remain necessary. Provenance capture
also sends the observation's expected principal and recovery IDs as match-only
values, so a bearer from another live agent is rejected before the immutable
event is committed. Local tests establish this code behavior, including restore,
missing/duplicate/cross-agent events, changed digests and fabricated service
history. They do not establish installation, deployment or the Tobias/Colleague B
physical run.

Task 0035 was verified on Python 3.11 and 3.12 with the remote, service,
governance, acceptance and backend-protocol regressions: 247 passed and 2
PostgreSQL-dependent tests skipped in each interpreter. The JUnit SHA-256
digests are
`bb7f9605d3dda7b041c84056fd009e2de35bc74565a68e8625bbdf058e891a4f`
for Python 3.11 and
`0133b7f7995171e7d6ddf7b2af901f3d5f71df1b37475a22a8be679f9afde520`
for Python 3.12. The real PostgreSQL 16 ASGI test then passed both indexed and
non-indexed snapshot modes (2 passed); its JUnit digest is
`e0f3b61e75322143db7bc9924fc64a7edfb976e84cebb43a80f6b59a43797a9a`.
Ruff, isolated import and `git diff --check` passed. An independent security
review returned LGTM with no material findings after the full origin-lock
forgery test was added. These are code and integration results; physical
operation on Tobias's and Colleague B's computers remains unverified.
