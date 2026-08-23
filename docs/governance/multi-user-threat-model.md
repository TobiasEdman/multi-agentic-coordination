# Multi-user governance threat model

This document freezes the Phase 1 trust boundary for the autonomous governance
protocol. The normative product requirements remain in
`lessons-repo/SPEC_MULTI_USER_AGENT_GOVERNANCE.md`.

## Trust boundaries

- Git is authoritative for source, protected policy history, commits and merge
  history. A feature-branch policy never governs its own submission.
- The coordination service is authoritative for server time, authenticated
  identity, live ownership, fencing tokens, assignments, attestations, quorum
  and merge authorization.
- PostgreSQL is reachable only by the service. Agents and runtime adapters have
  no database credentials.
- Tailscale supplies private reachability, not application identity.
- Git-host integration and every agent role use separate, least-privileged,
  short-lived credentials.
- Submitted code and its tests are untrusted and execute without service or
  protected-repository credentials.

## Protected assets

Protected assets are role credentials, repository registrations, persistent
agent and delegation identities, active policy commits and hashes, claim and
lease records, fencing tokens, review attestations, quorum decisions, merge
authorizations, audit events and protected target branches.

## Principal attacker actions and controls

| Attack | Required control |
|---|---|
| Copy or relabel a session, credential, runtime or model | Server-bound persistent principal and delegation lineage |
| Proposer selects, spawns or repeatedly samples reviewers | Service-only random assignment with sticky cohorts |
| Reuse a stale lease after takeover or partition | Server time, monotonic fencing and online pre-write authorization |
| Copy policy into another repository | Canonical remote/host ID plus service registration binding |
| Weaken policy on a feature branch | Evaluate the policy from the protected target’s prior active commit |
| Change a reviewed SHA or moving target | Invalidate attestations and integration authorization |
| Execute malicious PR tests | Isolated runner without protected secrets or host writes |
| Use human or proposer credentials to merge | Protected branch accepts only the integration identity |
| Record prompts, secrets or transcripts | Schema allowlists and redaction tests |
| Lose service connectivity | Fail closed for every new write authorization |

## Emergency stop

Emergency human authority may revoke credentials, disable service authority or
stop integration. It cannot approve a submission, satisfy quorum, merge a
blocked change or bypass the normal revert workflow. Recovery restores the
last reviewed policy; it never silently falls back to ungoverned writes.

## Repository activation state machine

Discovery reads `.agents/agent-governance.json` from the protected target
branch. Absence or invalidity is inactive. A valid policy permits a service
registration lookup; missing or mismatched registration remains inactive.
Only an exact policy/registration binding activates governance. Global tooling
therefore performs no registration call and blocks nothing in an unrelated
repository.
