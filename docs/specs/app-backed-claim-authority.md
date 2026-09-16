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
- `GET …/contents/.agents/tasks/<task-id>.json?ref=<40-hex>` — the task record
  at an exact sha (the App-path replacement for `fetch` + `show`); the response
  must be a JSON object with `type: "file"`, `sha`, `size` ≤ 64 KiB and base64
  `content`; the decoded record is schema-validated and its `id` must equal
  `<task-id>`. Reads by branch name are refused; only immutable shas.
- Response limits on every rule: object responses ≤ 256 KiB; the matching-refs
  array reader of §5 bounds entries and size. These limits live in the
  transport's authoritative allowlist, not only in the CLI's table.

Creation is `POST git/refs`; replacement is the fixed GraphQL `updateRefs`
mutation — a POST/GraphQL split, never a REST `PATCH`, so "create if absent"
and "replace exactly X" stay distinguishable in logs and in tests. Ambiguous
outcomes (timeout after the request was sent) are resolved by read-back only.

The profile can move **only** refs under `refs/heads/agentic-task/claims/`.
It cannot open pull requests, comment, publish statuses, touch `main`, or
create objects. This confinement is the reason for choosing the API over a
push, and it is enforced in the verified toolkit's transport, which the
launcher has already hash-verified.

## 5. The launcher binding and the parent/child transport contract

The launcher gains three optional arguments, accepted only together and only
for `claim`, `complete` and `list`. `authority` and `doctor` never mint and
never contact the network: `authority` prints the discriminator computed from
the configured remote URL, and `doctor` verifies the binding by file checks
only (existence, ownership, mode, disjointness) and reports whether it is
present. Supplying the binding with a service command or with `init` is a
`VerificationError`, exactly as the governance bindings are refused for
non-service commands:

- `--claim-authority-app-id` — positive integer.
- `--claim-authority-installation-id` — positive integer.
- `--claim-authority-key-file` — under the operator credential root, mode
  0600 in a 0700 directory, disjoint from every trust root (the same checks
  `_configure_governance_service` applies to the governance token file).

**Who signs the JWT.** The stdlib bootstrap launcher cannot import ambient
`jwt` or `cryptography`, and must not. Minting runs in the *verified operator
runtime* — the installed prefix whose `operator` install profile carries
hash-verified `pyjwt` and `cryptography` distributions — through the reviewed
`agentic_task.github_app` mint path, invoked by the launcher after runtime
verification and before the child starts. A launcher that verifies a
`coordination` profile without those distributions fails closed before mint:
"claim-authority binding requires the operator profile".

**The private key never enters the child.** The parent mints one installation
token for the single bound repository, narrowed at mint to
`{contents: write, metadata: read}` with the `repositories` restriction, and
performs three verifications before handing anything over, failing before any
child process on mismatch: the token's bound repository numeric id equals the
id the canonical remote names (`GET /repos/{o}/{r}` → `id`), the repository
node id is fetched and recorded (`GET /repos/{o}/{r}` → `node_id`), and the
token's `expires_at` is parsed. The child receives exactly:
`AGENTIC_CLAIM_AUTHORITY_TOKEN`, `AGENTIC_CLAIM_AUTHORITY_REPOSITORY_ID`,
`AGENTIC_CLAIM_AUTHORITY_REPOSITORY_NODE_ID`,
`AGENTIC_CLAIM_AUTHORITY_EXPIRES_AT` and `AGENTIC_CLAIM_AUTHORITY_APP_ID`.
Any caller-supplied `AGENTIC_CLAIM_AUTHORITY_*` or `AGENTIC_GITHUB_*` value in
the parent environment is stripped before these are set.

**The fixed-token transport.** The child uses a dedicated
`FixedTokenClaimTransport`, not `GitHubAppTransport`: it holds a bearer token,
the two verified repository ids and the expiry; it has no key, no
`_installation_credentials`, no mint and no refresh fallback; it refuses to
start after `expires_at`; it uses the recorded node id for the `updateRefs`
mutation and the numeric id for REST path binding; and it applies the §4
allowlist to every request. Its generic JSON reader accepts objects only,
as today; matching-ref enumeration uses a dedicated bounded array reader
(at most 256 entries, each an object with `ref` and `object.sha` matching the
claim prefix and 40-hex, response size capped) because the existing generic
reader rejects arrays by design.

**Lifetime and revocation.** GitHub installation tokens expire after one hour;
the lifetime is not caller-selectable. The parent revokes the token
(`DELETE /installation/token`, outside the child's allowlist, executed with the
token itself) in a `finally` on success, failure and timeout; expiry covers a
parent crash. A revoked or expired token makes every later child request fail
closed with `github_request_not_allowed`-class errors, never a silent retry.

The existing `coordination_authority` discriminator — a sha256 of the
credential-free canonical remote URL — is unchanged, because the *remote* is
unchanged; only the transport that writes to it moves from Git to the API.
The child also carries `AGENT_ID`, `AGENT_RUNTIME` and a validated
`AGENT_MODEL` (#92), which the claim commit's identity and the prepared record
of §6 both use.

## 6. CLI behaviour

| Mode | Remote reads and CAS | Fetching the task at the claim sha |
|---|---|---|
| Verified (`AGENTIC_VERIFIED_MODE=1`) with claim-authority binding | App transport, §3 | `GET /repos/{o}/{r}/contents/.agents/tasks/<id>.json?ref=<sha>` under the same profile (add the rule; `contents: write` covers read) — so no Git fetch is needed inside the launcher at all |
| Verified without the binding | **fail closed:** "verified claim requires the claim-authority binding" | — |
| Not verified (the 2026-08-31 interim rule; pinned uv-tool from an owned worktree) | unchanged Git path (`ls-remote`, lease push) | unchanged `fetch` + `show` |

**A recoverable two-phase operation, with durable prepared state.** Today one
`claim` both commits locally and pushes objects plus ref in a single lease
push. Inside the launcher the toolkit cannot push objects, so the operation
splits into *prepare* and *publish*, and the split must survive a crash,
because the current CLI cannot simply be re-run: `claim` takes no task id and
selects only *pending* tasks, so after local preparation the record reads
`claimed` and a bare re-run would select a different task; `complete` rejects a
record that is already locally `completed`; and a successful completion's
replay fails its authoritative-status check.

*Prepare* (verified mode): select the task exactly as today, create the local
claim (or completion) commit with `_commit_task`, and write a **prepared
record** under the repository's Git common directory
(`.git/agentic-task/prepared/<task-id>.json`, mode 0600, machine-local like the
installer receipt, never committed): `repository_identity`
(`st_dev:st_ino` of the verified repo plus the canonical remote
discriminator), `task_id`, `operation` (`claim` | `complete`),
`expected_authority_sha` (the authority ref value observed at prepare, or
`null` for create-if-absent), `new_sha` (the exact local commit created),
`branch`, `actor` (`AGENT_ID`, `AGENT_RUNTIME`, `AGENT_MODEL`), and
`prepared_at`. Exit with a distinct status and the message "claim prepared on
branch `<name>` at `<new_sha>`; push the branch, then run
`agentic-task claim <repo> --resume <task-id>`".

*Publish* (`--resume <task-id>`, explicit grammar; also the only path a
prepared record can take): before any task selection or status check, load
the prepared record, require its `repository_identity` to equal the verified
repository's and its `actor` to equal the child's identity, require the local
commit `new_sha` to still exist and its tree to carry the task record the
operation wrote, then require `new_sha` to exist on the remote
(`GET git/commits`). Perform create-if-absent when `expected_authority_sha`
is `null`, else the exact CAS with `beforeOid = expected_authority_sha`.
Read back. On success, acknowledge **only the recorded `new_sha`**, update
the local authority ref, delete the prepared record. The expectation is
never rebased onto a new winner: if the authority ref now holds a different
sha, report that sha as the winner, keep the prepared record and the local
commit for explicit reconciliation, and exit non-zero. The prepared sha is
never re-derived from HEAD: if HEAD has moved past `new_sha`, publication
still targets `new_sha` (it is on the branch's history) and says so; if
`new_sha` is no longer reachable from the branch, publication refuses.

Cases the tests must drive, each asserting the remote and the prepared record
afterwards: crash after the local commit but before the record is written
(the commit is orphan-safe on the branch; a fresh `claim` sees `claimed` and
reports the missing record with the recovery command); crash after the
record, before publication (resume publishes); CAS accepted but the process
dies before read-back (resume reads back, finds the ref already at `new_sha`,
completes without a second mutation); contention (another host won; resume
reports the winner, no retry); replay of a successful publication (no-op,
record already gone); HEAD moved after prepare (publication targets the
recorded sha). "No partial state" was the earlier draft's claim; the real
state between the phases is *prepared but unconfirmed*, and it is recorded
so that it can be finished or reconciled, never guessed.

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
  The narrowing at mint (single repository, two permissions), the fixed
  one-hour lifetime and the parent's revocation in `finally` bound that blast
  radius; the launcher's verification of the child's bytes is what prevents it.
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

## 11. Questions resolved in review (2026-09-16)

- **Create vs replace:** `POST git/refs` for create-if-absent, the fixed
  GraphQL `updateRefs` with required `beforeOid` and `force: false` for exact
  replacement, read-back recovery for ambiguous results. Commit existence is a
  precondition for *remote ref mutation*; it does not replace validating the
  prepared task record, the actor, and — for `complete` — the completion
  commit's ancestry from the claim commit.
- **Lifetime and revocation:** one hour, fixed by GitHub; parent-side
  revocation in `finally` on success, failure and timeout, outside the child's
  allowlist; expiry covers a parent crash.
- **`doctor`:** offline by default, file checks only. **`authority`:**
  discriminator only, never mints or contacts the network.
- **Negative tests:** prove denial of every request outside this profile's
  rules; do not claim absolute disjointness from other profiles, since commit
  reads intentionally overlap the merge-observer rule.
- **Ownership split:** accepted once the fixed-token/profile interface above is
  explicit; no implementation has started.
- **Isolation limit, stated:** the key file is protected by ownership and mode,
  and the child never receives its path — but that is not OS-level isolation
  from a process running as the same user. Hiding a pathname is not a
  boundary; the verification of the child's bytes is.
