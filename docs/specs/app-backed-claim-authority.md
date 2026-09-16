# Spec — App-backed compare-and-swap for the task authority refs

Status: **draft for review, 2026-09-16.** Design only; nothing implemented.
Decided by Tobias on 2026-09-16 [user-stated] after the private-account
decision ([decision record](../decisions/repository-hosting-private-account-2026-09-15.md))
parked the governance service. Step one — forwarding the local claim commands
through the verified launcher — is PR #92. This document is step two.

## 1. The problem, precisely

The verified launcher's child environment (`verified_toolchain.py`,
`_trusted_environment`) is deliberately credential-free: `credential.helper`
is injected as empty, only the `https` protocol is allowed, global and system
Git configuration are disabled, terminal prompts are forbidden, and `PATH`
holds only the trusted Git and `/usr/bin:/bin`. Every command the launcher
forwarded before #92 was local-only. A local `claim` is the first forwarded
command that must reach a **remote**: `_query_remote_claims` runs
`ls-remote`, `_task_at_claim` fetches the claim ref, and `_publish_claim`
pushes the claim commit to `refs/heads/agentic-task/claims/<task-id>` under
`--force-with-lease=<ref>:<expected>` and then re-reads the ref to confirm.
Against a private HTTPS remote — every field repository — each of those fails
closed. Without a remote, a claim is local-only and arbitrates nothing across
machines, which is the one property two-person collaboration cannot lose.

## 2. The decision and its boundaries

**Chosen:** the verified claim's remote operations go through the Coordinator
App transport (`github_app.py`) via the GitHub API, under a new access profile
confined to the claim-ref prefix.

**Rejected, with reasons that must survive review:**

- *A launcher-bound credential helper with a transient App installation token
  used by `git push`.* Also "App-backed", and smaller — but a Git push cannot be
  confined to a ref prefix, while the transport allowlist can. The
  coordination-author profile exists for exactly this reason ("can say things,
  never change git state"). A child holding a push-capable token could move any
  ref the installation can write. Declined.
- *A per-host stored token with a trusted helper.* A standing secret on every
  host, against the posture that agents hold no standing credentials. Declined.
- *Keeping the interim rule indefinitely.* Leaves the claim step permanently
  unverified. Declined; it remains in force only until this ships.

## 3. What actually has to travel

Reading `_commit_task` and `_publish_claim` settles the scope. The claim
metadata commit is created **locally** with the trusted Git exactly as today
(`cli.py:1673`): `commit-tree` over the branch HEAD's tree with the task blob
swapped in, parent `-p <branch HEAD>`, identity bound to the runtime, and then
the **branch itself is advanced to it** with `update-ref`. The claim commit is
therefore the agent's branch tip, and its history reaches the remote the way
it always has — the agent pushes its feature branch outside the launcher, with
the human's credentials. The remote operation is a compare-and-swap of the
claim ref onto that sha plus a confirming read. Therefore the App path needs
**no blob, tree or commit creation over the API**. It needs three operations:

| Today (Git, credentialed) | App-backed (API, `claim-authority` profile) |
|---|---|
| `ls-remote --heads <remote> refs/heads/agentic-task/claims/*` | `GET /repos/{o}/{r}/git/matching-refs/heads/agentic-task%2Fclaims%2F` |
| `ls-remote` of one ref before/after CAS | `GET /repos/{o}/{r}/git/ref/heads/agentic-task%2Fclaims%2F<id>` |
| `push --force-with-lease=<ref>:<expected> <sha>:<ref>` with `expected` empty | `POST /repos/{o}/{r}/git/refs` body `{ref, sha}` — creation fails if the ref exists |
| same, with `expected` = current sha | GraphQL `updateRefs` `{name, beforeOid: expected, afterOid: sha, force: false}` |
| `fetch <ref>` then `show <sha>:.agents/tasks/<id>.json` | unchanged: a Git fetch of a public-visible ref still needs credentials — see §6 |

Precondition, enforced before any write: the target sha must already exist on
the remote (`GET /repos/{o}/{r}/git/commits/<sha>`, a rule the merge-observer
profile already carries). If it does not, `claim` fails closed with "push your
branch before claiming; the claim commit <sha> is not on the coordination
remote". This makes the ordering explicit instead of implicit in a push that
carried objects and ref together.

The compare-and-swap semantics are unchanged: one winner per task, a loser
keeps its local metadata commit and reconciles from its own clean worktree,
ambiguous outcomes are resolved by re-reading the authority ref, never by
retrying blindly (`docs/conventions-multi-agent.md` §8). The read-back after
the mutation mirrors `compare_and_swap_protected_ref` (`github_app.py:274`):
GraphQL returns no ref object, so success is only reported after the REST
read shows the expected sha.

## 4. The `claim-authority` access profile

Permissions requested at token mint: `contents: write`, `metadata: read`.
Nothing else — no `issues`, `pull_requests`, `checks`, `statuses`.

Transport rules (`_validate_repository_request`), all bound to the App's own
`repo_prefix`; anything not listed is `github_request_not_allowed`:

- `GET  …/git/ref/heads/agentic-task%2Fclaims%2F<task-id>` — `<task-id>` must
  match `[0-9]{4}` after decoding; nothing else under `heads/`.
- `GET  …/git/matching-refs/heads/agentic-task%2Fclaims%2F` — exact path.
- `GET  …/git/commits/<40-hex>` — existence and author check of the target.
- `POST …/git/refs` — body exactly `{"ref", "sha"}`; `ref` must be
  `refs/heads/agentic-task/claims/<task-id>`; `sha` 40-hex. (Mirror of the
  integration profile's staging-ref pin at `github_app.py:747`.)
- `POST /graphql` — only the fixed `updateRefs` mutation emitted by a dedicated
  method `compare_and_swap_claim_ref(task_id, before_sha, after_sha)`: `name`
  pinned to the claim prefix plus the validated task id, `beforeOid` required
  and 40-hex, `afterOid` 40-hex and different, `force: false`, one ref update
  per mutation, `clientMutationId` derived from the shas and checked on return.
  Creation goes through `POST git/refs`, never through `updateRefs` with a zero
  `beforeOid`, so "create if absent" and "replace exactly X" stay distinct.
- Read-back after every mutation through the `GET …/git/ref/…` rule above.

The profile can move **only** refs under `refs/heads/agentic-task/claims/`.
It cannot open pull requests, comment, publish statuses, touch `main`, or
create objects. This confinement is the reason for choosing the API over a
push, and it is enforced in the verified toolkit's transport, which the
launcher has already hash-verified.

## 5. The launcher binding

The launcher gains three optional arguments, accepted only together and only
for the four local coordination commands (`authority`, `claim`, `complete`,
`doctor`) plus `list`; supplying them with a service command or with `init`
is a `VerificationError`, exactly as the governance bindings are refused for
non-service commands:

- `--claim-authority-app-id` — positive integer.
- `--claim-authority-installation-id` — positive integer.
- `--claim-authority-key-file` — under the operator credential root, mode
  0600 in a 0700 directory, disjoint from every trust root (the same checks
  `_configure_governance_service` applies to the governance token file).

**The private key never enters the child.** The launcher mints one
installation token, narrowed at mint to `{contents: write, metadata: read}`
on the single bound repository, with the App's minimum lifetime, and passes
the child `AGENTIC_CLAIM_AUTHORITY_TOKEN`, `AGENTIC_CLAIM_AUTHORITY_REPOSITORY_ID`
and `AGENTIC_CLAIM_AUTHORITY_APP_ID`. The child cannot mint further tokens.

Repository identity: the launcher resolves the repository's canonical remote
URL, derives owner/name, and requires the installation token's bound
repository id to equal the repository the remote names (`GET /repos/{o}/{r}`
→ `id`, under `metadata: read`). Mismatch is fail-closed before any write.
The existing `coordination_authority` discriminator — a sha256 of the
credential-free canonical remote URL — is unchanged, because the *remote* is
unchanged; only the transport that writes to it moves from Git to the API.

## 6. CLI behaviour

| Mode | Remote reads and CAS | Fetching the task at the claim sha |
|---|---|---|
| Verified (`AGENTIC_VERIFIED_MODE=1`) with claim-authority binding | App transport, §3 | `GET /repos/{o}/{r}/contents/.agents/tasks/<id>.json?ref=<sha>` under the same profile (add the rule; `contents: write` covers read) — so no Git fetch is needed inside the launcher at all |
| Verified without the binding | **fail closed:** "verified claim requires the claim-authority binding" | — |
| Not verified (the 2026-08-31 interim rule; pinned uv-tool from an owned worktree) | unchanged Git path (`ls-remote`, lease push) | unchanged `fetch` + `show` |

**Two-invocation flow in verified mode, by construction.** Today one `claim`
both commits locally and pushes objects plus ref in a single lease push. Inside
the launcher the toolkit cannot push objects, so `claim` becomes idempotent
across two invocations: the first creates the local claim commit (advancing the
branch) and, finding the sha absent on the remote, exits with a distinct status
and the message "claim recorded locally on branch `<name>`; push the branch,
then re-run `agentic-task claim <repo> <id>` to arbitrate"; the second, after
the agent's ordinary branch push, finds the local commit already present,
verifies the sha exists remotely and performs the CAS. A re-run after success
is a no-op (`_publish_claim` already treats "ref equals our sha" as success).
No partial state is possible between the two: the remote is untouched until
the CAS, and the local commit is what a loser keeps for reconciliation anyway.

`authority` is unchanged (it prints the discriminator and performs no remote
write). `complete` uses the same CAS to move the ref from the claim sha to the
completion commit sha, with the same existence precondition and the same
two-invocation shape. `list` uses the matching-refs read. `doctor` reports
whether the binding is present.

Author identity: the claim commit is created locally with the launcher's
`GIT_AUTHOR_*`/`GIT_COMMITTER_*` (the agent), so the Coordinator App remains
what AGENTS.md requires — never a Git author — while being the transport that
moves the ref.

## 7. Failure modes, all fail-closed

- Binding missing or malformed in verified mode; key file outside the
  credential root or wrong mode; token mint failure; repository id mismatch.
- Target sha absent on the remote — before any write.
- `POST git/refs` 422 (ref exists) when `expected` is empty → report the
  current authoritative sha, no retry.
- `updateRefs` error (before-oid mismatch) → re-read the ref, report the
  winner, no retry.
- Read-back sha differs from `afterOid` → `git_host_returned_unexpected_*`,
  and the local metadata commit is left intact for reconciliation.
- Any request outside the profile's rules → `github_request_not_allowed`.

## 8. Security considerations, stated plainly

- **Trust boundary.** The allowlist is enforced client-side, in the verified
  toolkit's own transport. That is as trustworthy as the rest of the verified
  runtime — the launcher has hash-verified the bytes that enforce it — and no
  more. A modified toolkit could use the narrowed token for any
  `contents: write` operation on the bound repository for the token's lifetime.
  The narrowing at mint (single repository, two permissions, minimum lifetime)
  bounds that blast radius; the launcher's verification is what prevents it.
- **No standing secret on the host beyond the App key**, which the operator
  already holds for `agentic-task author`; it lives under the credential root
  and is read by the launcher only.
- **Audit.** Ref updates appear in GitHub's audit surfaces as the App, with
  the agent as commit author. This is the same attribution the merge path uses.
- **What this does not provide.** It does not authenticate *which runtime*
  claimed — both runtimes may hold the same App binding on one machine — any
  more than the coordination-author profile authenticates a comment's runtime.
  Runtime separation still rests on `AGENT_ID`/`AGENT_RUNTIME` in the claim
  metadata and on review, exactly as today.

## 9. Tests required before merge

- Transport: every rule in §4 positive and negative; body pins; the GraphQL
  mutation shape; read-back mismatch; profile refuses every other endpoint
  (parametrised over the existing profiles' allowlists to prove disjointness).
- Launcher: bindings accepted only together and only for the five commands;
  key-file placement and mode checks; the child environment contains the token
  and never the key path; token narrowing arguments as sent.
- CLI: verified-mode matrix from §6 including the three fail-closed rows;
  create-if-absent vs. replace-exactly; loser reconciliation unchanged; the
  interim (non-verified) path byte-for-byte unchanged.
- End to end, in a fresh prefix on this host against a throwaway private
  repository under the same App installation: claim, contended claim from a
  second prefix (one winner), complete, list — recorded like the 0.7.1
  candidate matrix.

## 10. Sequencing and ownership

1. Review this spec (Codex).
2. Codex: the `claim-authority` profile, transport rules, body pins,
   `compare_and_swap_claim_ref`, and their tests (`github_app.py` domain).
3. Claude: the launcher binding and token mint, the CLI verified-mode path in
   `claim`/`complete`/`list`/`doctor`, docs (`installation.md` §"Coordination
   remote under the verified launcher" replaced by the supported procedure),
   and their tests. Each half reviewed by the other; landed in that order so
   the CLI change can test against the real profile.
4. 0.7.2 release in the release owner's lane; then fleet rollout; then task
   0011 completion and the interim rule's expiry.

## 11. Open questions for the reviewer

- Should `updateRefs` be allowed to *create* (zero `beforeOid`) so that one
  primitive covers both cases, or is the POST/PATCH split above (which keeps
  "create" and "replace exactly" distinguishable in logs) preferable? This
  draft prefers the split.
- Token lifetime: GitHub's minimum for installation tokens is one hour. Is a
  launcher-side revocation on child exit (`DELETE /installation/token`) worth
  the extra rule, or is the narrowing sufficient?
- Should `doctor` verify the binding by minting (a live API call) or only by
  file checks? This draft says file checks only; minting is a write-capable
  credential and `doctor` is a read-only diagnostic.
