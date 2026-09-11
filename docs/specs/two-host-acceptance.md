# Two-host acceptance evidence

Status: verifier implemented for task 0034; no physical run has passed.

This contract turns task 0019's physical Tobias/Colleague B acceptance requirement
into work that host and coordinator agents can execute. It does not deploy the
pilot, issue credentials, publish a release, run a model, merge a pull request,
or authenticate facts by itself. PostgreSQL-backed service records, existing
delivery signatures, repository protection and the reviewed release remain the
authority.

The verifier has two separate consistency outcomes:

- `simulation_consistent` says the schema and cross-record invariants hold. It
  is useful before installation and is never physical evidence.
- `physical_evidence_consistent` applies the same checks to two captures whose
  `evidence_mode` is `physical`, but keeps `physical_acceptance: false` and
  reports `physical_provenance_review_required`. The current service does not
  sign a public, non-secret host-capture receipt, so a user-edited mode string
  or resealed synthetic bundle can never issue its own physical acceptance.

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

The coordinator section embeds one authenticated `audit_query` result and one
authenticated `approval_status` result. These existing query operations create
no new approval or merge authority. Their source files must be retained in
the owner-controlled evidence directory. The bundle digests detect later byte
drift; they are not signatures and cannot replace the authoritative source.

The loader accepts only bounded regular files, follows no final symlink, rejects
duplicate JSON keys and refuses secret-bearing keys and common token/private-key
shapes. Output files use exclusive creation and mode `0600`; an earlier evidence
file is never overwritten.

## Prerequisites

Do not start the physical run until all of these are true:

1. The stacked task-0019 implementation, including macOS supervision, has been
   reviewed and included in a non-placeholder 0.7 release. The current repository
   template still contains zero source/wheel digests, so it cannot satisfy host
   capture.
2. Tobias's and Colleague B's devices, clones, principals and current sessions have
   been constitutionally provisioned. Neither worker holds the operator key.
3. Both host watchers run through the same verified release and use assignment
   delivery. Each has private watcher/worker logs and a handled journal.
4. The pilot uses a fresh bounded project history. `capture-service` refuses 999
   returned events because that result may have hit the API limit.
5. The run has one exact candidate head, the initial target, the distinct target
   reviewed after deliberate movement, and the recorded merge commit that is
   current after the effect.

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

Run the module with the absolute Python from the reviewed coordination profile.
It performs one strict heartbeat and publishes the returned safe binding receipt:

```bash
ACCEPTANCE_PYTHON=/absolute/reviewed/coordination-profile/bin/python
test -x "$ACCEPTANCE_PYTHON"
"$ACCEPTANCE_PYTHON" -I -m agentic_task.two_host_acceptance capture-session \
  initial-session-config.json initial-session.json
```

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
    "wheel_file": "/absolute/release/multi_agentic-0.7.0-py3-none-any.whl"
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

Transfer only the two redacted observation files to the coordinator evidence
directory. The original logs, receipts and credential files stay on their
respective hosts.

## Service export, assembly and verification

A coordinator agent with a live read-capable pilot identity captures the entire
fresh project history and the terminal submission status through existing
service query APIs:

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
"$ACCEPTANCE_PYTHON" -I -m agentic_task.two_host_acceptance capture-service service-config.json \
  service-audit.json approval-status.json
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
```

`assemble` resolves relative source paths against the manifest directory,
checks the incoming host digests, computes service/bundle digests and runs the
verifier before publishing. A consistent bundle deliberately exits nonzero in
ordinary mode. During rehearsal or evidence review only, use `verify
--schema-only` to make a consistent outcome exit zero. The JSON result always
retains `physical_acceptance: false` until a later trusted provenance mechanism
can bind the capture to the service without exposing credentials.

The physical bundle must show exactly two distinct human principals and device
IDs, every host's initial and replacement session, every host's rebound
assignment, the service's resolved per-stage assignment-to-delivery obligation,
no blocker retained on a resolved obligation, submission before the first review,
each session start before work observed in that session, ordered observation /
re-observation / acceptance / completion / ACK, invalidation and replacement of
stale review, an explicit revision before the current review, exactly one merge
event, and a later healthy monitor ending in `closed`.

No existing test or generated example is evidence that this run happened. The
first consistent physical bundle from Tobias's and Colleague B's machines must be
reviewed as its own immutable artifact. That review still cannot set the
machine-readable acceptance bit until trusted capture provenance is implemented;
task 0019 therefore remains operationally incomplete.
