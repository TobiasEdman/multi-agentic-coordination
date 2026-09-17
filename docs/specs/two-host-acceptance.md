# Two-host acceptance evidence — parked service contract

Status updated 2026-09-16: **this service-based contract is parked**, following
Tobias's decision of 2026-09-15 to keep the private-account target and narrow
task 0019. The decision and proposed ledger revision are recorded in
[PR #91](https://github.com/TobiasEdman/multi-agentic/pull/91), under review.
The retained GitHub/toolkit two-host run is described in
[`two-host-readiness-2026-09-15.md`](two-host-readiness-2026-09-15.md);
it does not require this contract's service snapshots or `verify-online`.

The rest of this document preserves the original service acceptance procedure
as reference for a separately authorized future reopening. **Do not execute it
as the current onboarding plan.** Authenticated provenance is included in the
reviewed [0.7.1 release](https://github.com/TobiasEdman/multi-agentic/releases/tag/v0.7.1),
but no physical service run has passed. That release still pins the non-routable
origin described below. Publication neither activates the service nor proves
successful non-service claims.

For the parked contract only, PostgreSQL-backed service records, existing
delivery signatures, repository protection and the reviewed release remain
the authority. The procedure itself does not deploy the pilot, issue
credentials, publish a release, run a model, merge a pull request, or
authenticate facts.

The verifier has three separate outcomes:

- `simulation_consistent` says the schema and cross-record invariants hold. It
  is useful before installation and is never physical evidence.
- `physical_evidence_consistent` applies the same checks to two captures whose
  `evidence_mode` is `physical`, including one service-owned provenance event
  per host, but offline verification keeps `physical_acceptance: false` and
  reports `physical_provenance_review_required`.
- `physical_acceptance_verified` is available only from `verify-online`. It
  authenticates to the service, re-reads the exact complete history and terminal
  status, and sets `physical_acceptance: true` only while those live records are
  identical to the consistent physical bundle.

Every Swedish issue, handoff or run report about a model or agent follows
[`conventions-base.md`](../conventions-base.md#pronouns-for-models-and-agents):
use **den** in the singular and **de** in the plural.

## Inputs and trust boundary

The final bundle contains no bearer, API key, password or private key. Each host
observation contains only:

- platform metadata captured by Python;
- the workload repository's exact remote and commit objects;
- nonzero reviewed source, wheel, lock and install-manifest digests;
- safe identity fields from the initial and replacement session-binding
  receipts;
- interruption kind and time; and
- labels, sizes and SHA-256 digests of the watcher log, worker log, handled
  journal and source receipts. Local paths and file contents are omitted.

After local capture, each host agent sends only its canonical observation digest,
run ID, host ID and capture time through `record_host_evidence`. The service
derives the human, persistent agent, device, clone, worktree, runtime, model,
roles, current recovery session and base credential ID from authenticated live
state. It stores one immutable `host_evidence.recorded` audit event per run,
host and persistent agent principal. The returned receipt contains IDs and
digests but no credential. An exact retry is idempotent; another digest or
session for the same principal conflicts and fails. Another principal has its
own record and cannot reserve the host label. Before capture, the host config
selects one `provenance_agent_principal_id` from its `agents` list. This selection
is included in the hashed observation, and the provenance-capture command must
use that exact agent. Verification requires exactly one record from this
selected principal; other agents, including siblings declared on the same host,
cannot replace it or prevent its verification. All selected records retain the
full identity, capture-time and observation-digest checks.
Assignment-scoped credentials and stopped, revoked or expired sessions fail.

Each principal can append at most 32 host-evidence records in one pilot project.
The service counts its durable journal within the mutation transaction, so
concurrent calls, service restarts and replacement sessions share the same
allowance. Idempotent retries consume no extra records and remain usable at the
limit. A different principal retains its own allowance. This is a bound on this
capture operation for the fresh pilot history below, not a general audit
retention or service rate-limit policy. Further runs after exhausting it require
a new bounded pilot project through the existing provisioning workflow.

The coordinator obtains audit history and terminal status through one
authenticated `acceptance_snapshot` operation. The service executes that
operation under one project lock and, in production, one PostgreSQL transaction.
The returned `snapshot_sha256` binds the exact event sequence and status before
the coordinator writes them as two source files. The read creates no new
approval or merge authority. Those files must be retained in the
owner-controlled evidence directory. Bundle digests detect later byte drift;
they are not signatures and cannot replace the authoritative PostgreSQL-backed
service state. No new database or host/device signing key is introduced.

The loader accepts only bounded regular files, follows no final symlink, rejects
duplicate JSON keys and refuses secret-bearing keys and common token/private-key
shapes. Output files use exclusive creation and mode `0600`; an earlier evidence
file is never overwritten.

## Prerequisites

Do not start the physical run until all of these are true:

1. The task-0019 implementation, including macOS supervision, must come from a
   reviewed release with a matching wheel, detached receipt and standalone
   verifier. Release 0.7.1 supplies those artifacts. Its embedded source template
   intentionally retains zero provenance fields; the detached receipt binds the
   actual source and wheel. Use that receipt, never the source template alone.
   Before authenticated physical capture, a separate reviewed activation release
   must also bind the provisioned HTTPS origin as described below.
2. Tobias's and Colleague B's devices, clones, principals and current sessions have
   been constitutionally provisioned. Neither worker holds the operator key.
3. Both host watchers run through the same verified release and use assignment
   delivery. Each has private watcher/worker logs and a handled journal.
4. The pilot uses a fresh bounded project history. `capture-service` refuses 999
   returned events because that result may have hit the API limit.
5. The run has one exact candidate head, the initial target, the distinct target
   reviewed after deliberate movement, and the recorded merge commit that is
   current after the effect.

The v1 host-capture contract requires an explicit provenance
agent selection. Earlier rehearsal observations without it must be recaptured;
the verifier does not infer the selection from array order or the first journal
writer. This does not migrate or certify earlier physical evidence.

## Agent-operated run

Create a private evidence directory on each host. Before the injected
interruption, a host agent writes a session-capture configuration containing the
same project/clone/worktree/runtime/model/roles as the watcher, the session ID
issued by the operator, and the path to the owner-only bearer file. The config
contains the path, not the bearer:

```json
{
  "schema": "multi-agentic.two-host-session-capture",
  "schema_version": 1,
  "governance_url": "https://REPLACE_WITH_PILOT_ORIGIN",
  "governance_token_file": "/absolute/private/path/governance.token",
  "project_id": "example-consumer-pilot",
  "clone_id": "REPLACE_WITH_CLONE_ID",
  "worktree_id": "REPLACE_WITH_WORKTREE_ID",
  "runtime": "claude",
  "model": "REPLACE_WITH_EXACT_MODEL",
  "roles": ["correctness"],
  "session_id": "REPLACE_WITH_INITIAL_SESSION_ID"
}
```

Use the reviewed coordination profile and its repository/release/runtime variables
from the [installed setup](../../src/agentic_task/resources/agents-readme.md).
Pass the existing private service origin and credential paths explicitly through
the verifier on each authenticated command. The JSON config must repeat those
same origin and token paths. Do not set `AGENTIC_VERIFIED_*` variables manually;
the launcher establishes them after checking the installed release and inputs.

```bash
ACCEPTANCE_PYTHON=/absolute/reviewed/coordination-profile/bin/python
test -x "$ACCEPTANCE_PYTHON"

acceptance_verified() {
  "$OPERATOR_PYTHON" -I -S -B \
    -X pycache_prefix=/dev/null/agentic-toolchain-pycache-disabled \
    "$OPERATOR_VERIFIER" \
    --repo "$REPOSITORY" --operator-prefix "$OPERATOR_PREFIX" \
    --install-profile coordination \
    --runtime-root "$OPERATOR_RUNTIME_ROOT" --git "$OPERATOR_GIT" \
    --trust-root "$OPERATOR_RELEASE_ROOT" \
    --release-lock "$RELEASE_LOCK" --wheel "$OPERATOR_WHEEL" \
    --author-name "${AGENT_AUTHOR_NAME:?this runtime's agent author}" \
    --author-email "${AGENT_AUTHOR_EMAIL:?this runtime's vendor noreply address}" \
    --governance-url "$GOVERNANCE_URL" \
    --governance-credential-root "$GOVERNANCE_CREDENTIAL_ROOT" \
    --governance-origin-file "$GOVERNANCE_ORIGIN_FILE" \
    --governance-token-file "$GOVERNANCE_TOKEN_FILE" \
    agentic-task -- acceptance "$@"
}

acceptance_verified capture-session "$REPOSITORY" \
  /absolute/evidence/initial-session-config.json /absolute/evidence/initial-session.json
```

The repository argument must equal the verifier's absolute `--repo`. The command
performs one strict heartbeat and publishes the returned safe binding receipt.
The same dispatch supports `record-provenance`, `capture-service` and
`verify-online`; all four require the verified repository and runtime context
before reading any acceptance input. Offline `capture-host`, `assemble` and
`verify` continue to use `ACCEPTANCE_PYTHON` without service credentials.

The coordinator agent then drives one bounded submission. At least one addressed
assignment delivery on each host must have been observed but remain unacknowledged
when its interruption is injected. Stop or disconnect the process/host as
planned; when required, the operator provisions the replacement
credential/session through the existing offline rotation path. After the watcher
recovers, repeat `capture-session` with the replacement session ID and a new
output path.

The run continues through these service transitions:

1. the old delivery is rebound and observed again in the replacement session;
2. the already accepted assignment is rebound, completed and then acknowledged;
3. an old primary review and an integration `evaluate` stage produce a merge
   authorization against the initial target;
4. the same integration assignment receives a distinct `record_merge`
   delivery, the target moves, and the old authorization appears in
   `invalidated_authorization_ids`;
5. a `submission.revised` audit event opens review round two before its current
   primary review, and the current integration assignment separately completes
   `evaluate` for fresh authority and `record_merge` for exactly one merge
   effect; and
6. a later monitor `evaluate` result closes the submission, whose terminal next
   action is `none_terminal_closed`.

Each host agent now creates its host config. The `agents` array supports several
agents on the same computer, but each pair must keep the same constitutional
identity while changing session ID. Both hosts must ultimately contribute a
completed, rebound assignment.

```json
{
  "schema": "multi-agentic.two-host-capture",
  "schema_version": 1,
  "evidence_mode": "physical",
  "run_id": "REPLACE_WITH_SHARED_RUN_ID",
  "host_id": "colleague_b-mac",
  "provenance_agent_principal_id": "REPLACE_WITH_CAPTURE_AGENT_PRINCIPAL_ID",
  "repository": {
    "path": "/absolute/path/to/example-consumer",
    "canonical_remote": "https://github.com/REPLACE_WITH_APPROVED_OWNER/example-consumer.git",
    "candidate_head_sha": "REPLACE_WITH_40_LOWERCASE_HEX",
    "initial_target_sha": "REPLACE_WITH_40_LOWERCASE_HEX",
    "reviewed_target_sha": "REPLACE_WITH_DIFFERENT_40_LOWERCASE_HEX",
    "current_target_sha": "REPLACE_WITH_RECORDED_MERGE_40_LOWERCASE_HEX",
    "target_branch": "main"
  },
  "toolchain": {
    "lock_file": "/absolute/release/toolchain-lock.json",
    "install_manifest_file": "/absolute/checkout/.agents/install-manifest.json",
    "wheel_file": "/absolute/release/REPLACE_WITH_ACTIVATION_RELEASE_WHEEL.whl"
  },
  "agents": [
    {
      "initial_session_receipt": "/absolute/evidence/initial-session.json",
      "recovery_session_receipt": "/absolute/evidence/recovery-session.json",
      "interruption": {"kind": "process_kill", "at": "REPLACE_WITH_UTC_TIMESTAMP"}
    }
  ],
  "artifacts": [
    {"label": "watcher-log", "path": "/absolute/private/watcher.jsonl"},
    {"label": "worker-log", "path": "/absolute/private/worker.jsonl"},
    {"label": "handled-journal", "path": "/absolute/private/handled.jsonl"}
  ]
}
```

```bash
"$ACCEPTANCE_PYTHON" -I -m agentic_task.two_host_acceptance capture-host \
  colleague_b-host-config.json colleague_b-host-observation.json
```

While the recovery session is still active, each host agent writes a provenance
configuration that names its own persistent principal and local owner-only base
credential file:

```json
{
  "schema": "multi-agentic.two-host-provenance-capture",
  "schema_version": 1,
  "governance_url": "https://REPLACE_WITH_PILOT_ORIGIN",
  "governance_token_file": "/absolute/private/path/governance.token",
  "host_observation_file": "/absolute/evidence/colleague_b-host-observation.json",
  "agent_principal_id": "REPLACE_WITH_AGENT_PRINCIPAL_ID"
}
```

```bash
acceptance_verified record-provenance "$REPOSITORY" \
  /absolute/evidence/colleague_b-provenance-config.json \
  /absolute/evidence/colleague_b-provenance-receipt.json
```

The command checks the observation digest locally and asks the authenticated
service to record it under the current base session. It writes only the safe
receipt. The two service fields in the JSON file are repetitions for transparent
review; they must exactly match the launcher-provided
`AGENTIC_VERIFIED_GOVERNANCE_ORIGIN` and
`AGENTIC_VERIFIED_GOVERNANCE_TOKEN_PATH` bindings. The exact project and HTTPS
origin are also pinned in the reviewed installed release. Environment variables,
the JSON configuration and an external origin-lock file can repeat that value,
but none of them establishes trust because a local agent can rewrite all three.
The command rejects a different release-bound origin before it opens the
owner-only token file or constructs a network client. It sends the observation's
expected human, principal, recovery session and credential IDs as match-only
hints, so a bearer for another live agent fails at the HTTP boundary before the
immutable record is written. A changed JSON origin, a complete paired environment
and lock-file override, or a wrong live principal therefore fails before
mutation. Run it once on each host before the coordinator exports service state.

The task-0035 source pins `example-consumer-pilot` to
`https://governance.tailnet.example`. The reserved `.example` origin is
deliberately non-routable. A separate reviewed activation change must replace
that exact pin with the provisioned service origin and build the installed
release before either physical command can use a bearer. Editing a config file
or environment variable does not activate the pilot.
Transfer only the two redacted observation files to the coordinator evidence
directory. The original logs, session receipts, provenance receipts and
credential files stay on their respective hosts.

## Service export, assembly and verification

A coordinator agent with a live read-capable pilot identity captures the entire
fresh project history and the terminal submission status through the
`acceptance_snapshot` service query:

```json
{
  "schema": "multi-agentic.two-host-service-capture",
  "schema_version": 1,
  "governance_url": "https://REPLACE_WITH_PILOT_ORIGIN",
  "governance_token_file": "/absolute/private/path/governance.token",
  "project_id": "example-consumer-pilot",
  "submission_id": "REPLACE_WITH_SUBMISSION_ID"
}
```

```bash
acceptance_verified capture-service "$REPOSITORY" \
  /absolute/evidence/service-config.json \
  /absolute/evidence/service-audit.json /absolute/evidence/approval-status.json
```

The lifecycle file is a small index. It names the audit IDs for submission,
revision, both host recoveries and seven assignment stages: old review, stale
authority, stale target-move attempt, current review, fresh authority, merge and
monitor. Each stage binds its `evaluate` or `record_merge` obligation to the
exact delivery, observation, result and acknowledgement. The service-owned
assignment transport does not emit a separate `delivery.requested` audit event,
so that field is null for those deliveries; the obligation record remains the
authoritative creation evidence. A rebound stage also names the second
observation from the replacement session. A resumed `record_merge` stage reuses
its earlier accepted assignment and therefore has a null acceptance event. The
file contains no copied claims. The JSON Schema describes the exact fields; the
example assembly manifest is
[`deploy/two-host-acceptance.example.json`](../../deploy/two-host-acceptance.example.json).

```bash
"$ACCEPTANCE_PYTHON" -I -m agentic_task.two_host_acceptance assemble \
  two-host-acceptance-manifest.json two-host-acceptance.json
"$ACCEPTANCE_PYTHON" -I -m agentic_task.two_host_acceptance verify \
  two-host-acceptance.json
acceptance_verified verify-online "$REPOSITORY" \
  /absolute/evidence/two-host-acceptance.json /absolute/evidence/service-config.json
```

`assemble` resolves relative source paths against the manifest directory,
checks the incoming host digests, computes service/bundle digests and runs the
verifier before publishing. `assemble` and offline `verify` deliberately exit
nonzero even for a consistent physical bundle. During rehearsal or evidence
review only, use `verify --schema-only` to make a consistent outcome exit zero.
Only `verify-online` can exit zero with `physical_acceptance: true`. It uses the
same launcher-verified origin and credential binding and obtains the live audit
and status through one `acceptance_snapshot`. Service unavailability, a changed
snapshot, a simulation bundle or any inconsistent provenance fails closed.

The physical bundle must show exactly two distinct human principals and device
IDs, exactly one matching service-owned provenance event per host, every host's
initial and replacement session, every host's rebound
assignment, the service's resolved per-stage assignment-to-delivery obligation,
no blocker retained on a resolved obligation, submission before the first review,
each session start before work observed in that session, ordered observation /
re-observation / acceptance / completion / ACK, invalidation and replacement of
stale review, an explicit revision before the current review, exactly one merge
event, and a later healthy monitor ending in `closed`.

No existing test or generated example is evidence that this run happened. The
first consistent physical bundle from Tobias's and Colleague B's machines, together
with its successful online verification report, must be retained and reviewed
as immutable run evidence if this service contract is reopened. Those criteria
complete the service contract only; they are not the narrowed task 0019's
current operational gate. Its retained two-host evidence requirements are in
the [readiness record](two-host-readiness-2026-09-15.md).
