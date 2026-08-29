# Autonomous coordination protocol v1

Protocol version `1.0` is the first remote, multi-user coordination contract.
Git-backed `agentic-task claim|list|complete` remains a standalone coordination
profile with per-task Git authority refs. It is distinct from this governance
backend. Runtime adapters select a backend; they do not reinterpret an
operation.

## Canonical operations

```text
start_session          heartbeat              stop_session
claim                  authorize_write        renew
release                takeover               send_message
read_messages          create_handoff          submit_change
record_review          adjudicate              authorize_merge
record_merge           authorize_revert        audit_query
assignment_next        assignment_accept       approval_status
capabilities
```

Every mutation carries a unique `request_id`. Repeating the same operation and
payload returns the stored response; reusing an ID for a different payload is
`idempotency_conflict`. Responses are JSON objects with either `ok: true` or
`ok: false` and an error containing stable `code`, human-readable `message`
and optional `details`.

Remote clients send a short-lived bearer credential plus protocol and request
headers. A transport failure, expired credential, stale fencing token, unknown
policy/model family or ambiguous ownership decision denies a mutation. Remote
mode never falls back to local authority.

`assignment_next`, `assignment_accept`, and `approval_status` are the
versioned worker-control operations required by the canonical CLI. Assignment
creation and worker selection remain service-internal: these operations can
poll, accept, or inspect an already service-selected assignment, but can never
name or select a reviewer.

## Submission states

```text
submitted -> classified -> deterministic_checks -> review_pending -> reviewing
          -> adjudication_pending -> replacement_review_pending
          -> replacement_reviewing -> quorum_satisfied -> integration_pending
          -> integrating -> merge_authorized -> merged -> monitoring
          -> rollback_pending -> rollback_proposing -> new revert submission
```

Waiting or terminal states are:

```text
rejected_for_revision  blocked_quorum  blocked_capacity  superseded
reverted               closed
```

Only a disputed blocking verdict can enter `adjudication_pending`, and only
once for an immutable SHA and review round. A changed head SHA begins a new
round and invalidates every prior attestation and merge authorization.

## Identity and independence

Authority binds organization, human principal, device, persistent agent
principal, delegation root, runtime/model provenance, credential, session and
role. Different labels or restarted sessions do not create independence.
Every counted reviewer has a distinct agent principal, delegation root,
credential and session. Higher-risk quorum also requires distinct configured
model families.

## Claim and fencing semantics

Server time exclusively determines expiry. Overlap checks run inside a
repository-scoped transaction; uncertain path/glob overlap conflicts. Every
claim or takeover receives a monotonically increasing fencing token. Renew,
write authorization, release, handoff and submission present the current
token. Once takeover issues a new token, the old one is permanently stale.

## Repository activation

Discovery first reads `.agents/agent-governance.json` from the protected target
branch. It performs no registration lookup when the policy is absent or
invalid. A valid policy activates only when project, service identity,
canonical repository identity and target branch exactly match an enabled
service registration. Environment variables cannot enroll a repository.

An app-only protected target also requires Git-host support for actor-level
push restrictions. On GitHub, a private personal-account repository is not a
valid target because its owner retains full control and app-only push
restrictions are limited to qualifying organization-owned repositories. The
service fails inactive rather than silently weakening this invariant.

### Merge-authority modes

Exactly two merge-authority modes exist; every repository is always in one of
them, and there is no third configuration:

1. **Organization-owned app-only target.** Autonomous merge is permitted only
   when policy-evidence verification proves `repository_owner_type` is
   `Organization`, app-bound branch protection restricts pushes to the exact
   integration App, and the full deployed governance stack (backend, signed
   delivery, external observation, live runtime watchers) is active. This is
   the only mode in which the service may execute a merge without a
   per-merge human action.
2. **Human merge gate.** Every repository that fails any condition above —
   including every private personal-account repository — keeps the human as
   the merge actor. Agents may prepare branches, pull requests and reviews,
   but the merge itself is performed by a human through the normal Git-host
   flow, and the governance service remains inactive for merge authority.

Creating separate GitHub Apps for each runtime on a personal account changes
*audit attribution* only: it makes actors distinguishable in the log. It does
not create app-only push protection, because the personal owner retains
unrestricted control, and it must never be described or configured as
app-only security. A personal-account deployment therefore always operates in
the human merge gate mode regardless of how many Apps are installed.

## Version negotiation

`capabilities` returns the service protocol version, backend kind and supported
operations. Major-version mismatch is fatal. A client may use only operations
advertised by the server; it must not emulate a missing authority mutation.
