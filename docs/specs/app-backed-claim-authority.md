# Spec — App-backed compare-and-swap for the task authority refs

Status: **draft for review, 2026-09-16; revised 2026-09-17 after round-2 and
round-3 review (§12).** Design only; nothing implemented.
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
- `GET  …/git/commits/<40-hex>` — existence check of the target; the
  transport returns the commit object and the CLI checks its author against
  the runtime identity (§11), the transport does not.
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

The launcher gains four optional arguments, accepted only together and only
for the four commands `claim`, `complete`, `list` and `doctor`. `authority`
never accepts them: it prints the discriminator computed from the configured
remote URL and nothing else. `doctor` accepts them but never mints and never
contacts the network: it applies the file checks below *and* runs
`claim-authority verify` in the operator prefix, which authenticates that
installation offline. File checks alone accept an empty directory, so the
`verified-offline` marker is set only when that verification exits cleanly. Supplying the
binding with a service command, with `init`, or with `authority` is a
`VerificationError`, exactly as the governance bindings are refused for
non-service commands:

- `--claim-authority-app-id` — positive integer.
- `--claim-authority-installation-id` — positive integer.
- `--claim-authority-key-file` — under the operator credential root, mode
  0600 in a 0700 directory, disjoint from every trust root (the same checks
  `_configure_governance_service` applies to the governance token file).
- `--claim-authority-operator-prefix` — the installed prefix whose receipt
  carries the `operator` install profile; the mint runs there (below).
- `--claim-authority-repository-id` — the bound repository's numeric id,
  supplied by the operator. Minting narrows the token with `repository_ids`,
  so the id must be known *before* the first authenticated call; the mint
  then verifies it against `GET /repos/{owner}/{repo}` (`id`, `node_id`,
  case-insensitive `full_name`) and refuses on mismatch. `owner/repo` itself
  is read by the launcher from the child's `--remote` (an `https://github.com/`
  URL is required; SSH and other hosts are refused), so the child and the
  parent name the same repository by construction.

**Who signs the JWT, and in which verified runtime.** The stdlib bootstrap
launcher cannot import ambient `jwt` or `cryptography`, and must not. The
`coordination` profile — the only profile that dispatches `agentic-task`
(`_LAUNCHER_TOOL_PROFILES`, `_require_tool_install_profile`) — carries neither
distribution by design, and the release lock binds every console script to
exactly one profile (`verify`, "toolchain entrypoint profile matrix is
invalid"). Two consequences the earlier draft left implicit are now the
contract:

- **Dispatch is unchanged.** `agentic-task` stays a `coordination` entrypoint;
  the child is the coordination prefix's `agentic-task`, verified as today.
  The operator profile's entrypoint matrix does *not* gain `agentic-task`, and
  `_require_tool_install_profile` keeps rejecting `agentic-task` under
  `operator`. (Rejected alternative: assigning `agentic-task` to both
  profiles. It would need the one-profile-per-entrypoint invariant relaxed and
  would pull `cryptography`/`pyjwt` into the claiming child, which §5's key
  boundary exists to avoid.)
- **Minting is a separate verified operator invocation, run through that
  prefix's own launcher.** A new operator-profile console script,
  `agentic-claim-authority-mint` (`agentic_task.claim_authority_mint:main` —
  `agentic_task.claim_authority` already exists and holds the service-database
  claim-evidence contract, so the entrypoint module is named for what it
  does), is added to `_EXPECTED_CONSOLE_SCRIPTS` and to
  `_INSTALL_PROFILE_ENTRYPOINTS["operator"]`, so the matrix stays one-to-one
  and the 0.7.2 lock records it.

  **A process can only verify the prefix it was loaded from.** `verify()`
  derives `package_root` from its own `__file__` and `_verify_runtime`
  requires that root to equal the selected prefix's
  `site-packages/agentic_task`. The two prefixes are disjoint by construction,
  so the coordination launcher cannot verify the operator prefix in-process at
  all; the first review of the implementation reproduced exactly that. Every
  claim-authority step therefore runs through the **operator prefix's own
  copy of `verified_toolchain.py`**, invoked with a new top-level operation:

      verified_toolchain.py claim-authority {verify|mint|revoke} <launcher args>

  That copy must be byte-identical to the running one (same release, same
  bytes) before the parent will execute it; it then authenticates its own
  prefix with `install_profile="operator"` against the same detached receipt
  the parent authenticated its prefix against, and only afterwards signs
  anything. A coordination, service or worker receipt there fails closed
  before any JWT exists.

  So when the binding is supplied, the launcher (1) verifies the coordination
  prefix for the child exactly as today, (2) locates and byte-matches the
  operator prefix's launcher, (3) runs `claim-authority mint` there, which
  verifies that prefix and then spawns `agentic-claim-authority-mint mint`
  with the key path, app id, installation id and the canonical remote's
  `owner/repo`, returning one JSON object on a private stdout pipe — the token
  never touches disk — and (4) after the child exits runs
  `claim-authority revoke` the same way, with the token on an inherited pipe
  descriptor (`--token-fd`) that crosses both process boundaries (the
  `finally` below). Direct launcher *dispatch* of the console script stays
  refused by the grammar; it exists as an entrypoint so the matrix stays exact
  and the operator profile's smoke import covers it. Both mint and revoke go through the
  reviewed `agentic_task.github_app` code path. Order is fixed: profile and
  receipt checks, then mint, then child; an invalid or mismatched profile is
  therefore refused before a JWT is ever signed.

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
token itself through `agentic-claim-authority-mint revoke` in the verified
operator runtime) in a `finally` on success, failure and timeout; expiry
covers a parent crash. A revoked or expired token makes every later child request fail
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

**The recovery record exists before anything it must recover.** The earlier
draft wrote the prepared record *after* `_commit_task` had advanced the
branch, so a crash in that gap left a `claimed` record on the branch, no
prepared record, and no copy of the authority sha the operation had observed —
the one value `--resume` cannot re-derive without reading a later winner. The
order is therefore inverted and made durable at every boundary. All of
*prepare* runs under the existing common-directory lock (`_coordination_lock`,
`<common-dir>/agentic-task.lock`), and `_commit_task` is split into two
primitives it already contains: *create the commit object* (`commit-tree`, no
ref moved) and *advance the branch* (`update-ref <branch> <new> <old>`, a
local compare-and-swap).

*Prepare* (verified mode), in this order:

1. **Observe.** For `claim`, select the lowest-id pending task not claimed on
   the remote, or only the pending task named by `--task-id`. An explicit id
   must contain exactly four ASCII digits; an absent, nonpending or already
   claimed id is refused without selecting another task. It cannot be
   combined with `--resume`, which recovers an existing preparation.
   `complete` selects the task this actor holds. Read the authority ref
   through the App transport. The value read — a sha, or absent — is
   `expected_authority_sha` and is never read again for this operation.
2. **Reserve, exclusively and atomically.** The record lives at
   `<common-dir>/agentic-task/prepared/<task-id>.json`, mode 0600 in a 0700
   directory opened and checked the way the lock directory is
   (`_open_coordination_lock_directory`; ownership, no ACLs, no symlink
   components). It carries `phase: "reserved"`, a random 128-bit
   `operation_id`, `repository_identity` (`st_dev:st_ino` of the verified repo
   plus the canonical remote discriminator), `task_id`, `operation` (`claim` |
   `complete`), `expected_authority_sha` (sha or `null`), `branch` (the
   symbolic HEAD), `base_head` (the branch tip at reservation), `actor`
   (`AGENT_ID`, `AGENT_RUNTIME`, `AGENT_MODEL`) and `prepared_at`. **The final
   name only ever appears complete.** Creating the final name with `O_EXCL`
   and then writing into it is not atomic publication: an interruption after
   the create leaves `EEXIST` for every later prepare and nothing parseable
   for `--resume`. Publication is therefore: write the complete record to a
   temporary name in the same directory
   (`.<task-id>.<operation_id>.tmp`, `O_CREAT|O_EXCL|O_NOFOLLOW`, 0600),
   `fsync` it, then **`link(2)` the temporary name to the final name** — a
   hard link is atomic and fails with `EEXIST` if the final name exists, so it
   is both no-replace and all-or-nothing, which a replacing `rename` is not —
   then `unlink` the temporary name and `fsync` the directory. Any stale
   `.*.tmp` left by an earlier interruption is removed by the next prepare
   under the lock before it publishes its own (a temporary name is by
   construction never the reservation). **`EEXIST` on the `link` refuses the
   whole operation before any other change**: "task `<id>` is already prepared
   (operation `<operation_id>`, actor, branch, `prepared_at`); run
   `--resume <id>` from that worktree or reconcile it". Because the common
   directory is shared by every linked worktree, this is also the
   cross-worktree exclusion: two worktrees selecting the same pending task
   while the remote has no ref race on one `link`, and exactly one proceeds.
   The per-invocation lock serialises the *attempt*; the record is what
   reserves the task *between* invocations.
3. **Commit, without moving the branch.** Write the task record in the
   worktree and create the commit object with `commit-tree` (parent
   `base_head`). Pin it against garbage collection with a create-only
   `update-ref refs/agentic-task/prepared/<task-id> <new_sha> ""` (shared in
   the common directory, never pushed, deleted at publication). Then rewrite
   the prepared record atomically (temporary file in the same directory,
   `fsync`, `rename` over the existing final name — replacement is intended
   here, the reservation already exists — `fsync` the directory) with
   `phase: "committed"` and `new_sha`. The `operation_id`,
   `expected_authority_sha` and `base_head` are copied, never recomputed. The
   gap between `commit-tree` and the pin is harmless: an unreferenced object
   is simply recreated on retry.
4. **Advance the branch.** `update-ref <branch> <new_sha> <base_head>`. If the
   branch is no longer at `base_head`, refuse; the record stays `committed`,
   the branch is untouched, and `--resume` can retry the advance once the
   worktree owner has reconciled.
5. **Mark prepared.** Rewrite the record with `phase: "prepared"`. Exit with a
   distinct status and the message "claim prepared on branch `<name>` at
   `<new_sha>`; push the branch, then run
   `agentic-task claim <repo> --resume <task-id>`".

Recovery is defined at each boundary and always starts from the record, never
from HEAD or the remote:

| Record state on `--resume` | Meaning | Action |
|---|---|---|
| `reserved`, no `new_sha`, **no pin ref** | crash after step 2, or in step 3 before the pin | restore the task path from `base_head` if the worktree copy differs, then re-run steps 3–5 with the recorded `expected_authority_sha`; `base_head` must still be the branch tip, else refuse |
| `reserved`, no `new_sha`, **pin ref present** | crash in step 3 after the create-only pin, before the record rewrite | the pin is the evidence and the retry must **adopt** it, not recreate it (a second create-only `update-ref` fails with "reference already exists" even for the same sha): read the pinned sha; require its parent to be `base_head`, its diff against `base_head` to touch exactly `.agents/tasks/<task-id>.json`, the decoded record to carry `id == task_id` and the status the operation writes, `claimed_by`/`runtime` equal to the reserved `actor`, and the commit author to be the runtime identity; on match, rewrite the record to `committed` with `new_sha = pinned sha` and continue with steps 4–5; on mismatch, refuse, keep pin and record as evidence, and report both — never replace the pin, never re-read `expected_authority_sha` |
| `committed`, branch at `base_head` | crash after step 3 | verify `new_sha` exists (the pin ref guarantees it), its parent is `base_head` and its tree carries the record the operation wrote; run steps 4–5 |
| `committed`, branch at or past `new_sha` | crash after step 4 | step 5, then publish |
| `committed`, branch elsewhere | worktree owner moved the branch | refuse with both shas; record and pin kept for explicit reconciliation |
| `prepared` | ready | publish, below |
| no record, tombstone present for the requested operation | replayed publication | see *replay* below |
| no record, no tombstone | never prepared | exit 2, "no prepared operation for task `<id>`"; a fresh `claim` that finds the task `claimed` on the branch but has no record reports exactly this |

*Publish* (`--resume <task-id>`, explicit grammar; also the only path a
prepared record can take): before any task selection or status check, load
the prepared record, require its `repository_identity` to equal the verified
repository's and its `actor` to equal the child's identity, require the local
commit `new_sha` to still exist and its tree to carry the task record the
operation wrote, then require `new_sha` to exist on the remote
(`GET git/commits`). Perform create-if-absent when `expected_authority_sha`
is `null`, else the exact CAS with `beforeOid = expected_authority_sha`.
Read back. On success, acknowledge **only the recorded `new_sha`**, update
the local authority ref, delete the pin ref, and **rename the record to a
tombstone**
`<common-dir>/agentic-task/published/<task-id>.<operation>.<operation_id>.json`
with `phase: "published"`, `published_at` and the confirmed authority sha —
the operation's identity outlives its completion. A task that is claimed and
later completed therefore leaves two tombstones, one per operation. The expectation is never
rebased onto a new winner: if the authority ref now holds a different sha,
report that sha as the winner, keep the prepared record, the pin and the
local commit for explicit reconciliation, and exit non-zero. The prepared sha
is never re-derived from HEAD: if HEAD has moved past `new_sha`, publication
still targets `new_sha` (it is on the branch's history) and says so; if
`new_sha` is no longer reachable from the branch, publication refuses.

*Replay.* The operation is fixed by the command (`claim --resume` replays a
claim, `complete --resume` a completion). A `--resume` that finds no prepared
record selects the tombstone whose `operation` equals the command's, whose
`repository_identity` equals the verified repository's and whose `actor`
equals the child's; another actor's tombstone is reported, not adopted. With
the tombstone selected it re-reads the authority ref through the transport:
equal to the tombstone's confirmed sha → "operation `<operation_id>` already
published at `<sha>`", exit 0, no mutation; different, but equal to the
confirmed sha of this actor's *later* completion tombstone → "claim
`<operation_id>` published at `<sha>` and since superseded by completion
`<sha>`", exit 0, no mutation; different and unexplained → report both shas,
exit non-zero. No tombstone for the requested operation and no prepared
record is the never-prepared case, exit 2 — a stale `claim --resume` after a
completion is therefore never mistaken for one. Tombstones are tiny,
machine-local and retained; a pruning command is out of scope.

Cases the tests must drive, each asserting the remote, the branch, the pin
ref and the record afterwards, with **failure injection at every boundary
named here** (a hook between primitives that raises after the primitive has
taken effect): `EEXIST` on the reservation `link` from a second linked
worktree (nothing else changed; the first record intact byte-for-byte);
interruption after the temporary reservation file is written but before the
`link` (no reservation exists; the next prepare removes the stale temporary
and proceeds; `--resume` exits 2); interruption after `link`, before `unlink`
of the temporary (the reservation is complete and parseable; the temporary is
swept); crash after reservation (resume re-runs from the record, the recorded
`expected_authority_sha` is used even if the remote now differs); crash after
`commit-tree`, before the pin (object unreferenced; retry recreates it); crash
after the pin, before the `committed` rewrite (resume adopts the pinned sha
after validating it against the reserved record; a second create-only pin is
never attempted; a pinned commit whose parent, path set, record or author
mismatch is refused with pin and record kept); crash after commit, before the
branch advance (pin keeps the object; resume advances exactly once); crash
after the advance, before the mark (resume marks and publishes); branch moved
by the owner between commit and advance (refusal, nothing moved); crash after
the record, before publication (resume publishes); CAS accepted but the
process dies before read-back (resume reads back, finds the ref already at
`new_sha`, completes without a second mutation); contention (another host
won; resume reports the winner, no retry, the recorded expectation
unchanged); replay of a successful publication (tombstone path, exit 0, no
mutation); completion replay with both the claim and the completion tombstone
present (the completion tombstone is selected, exit 0); stale claim replay
after the completion has published (the claim tombstone is selected, the ref
equals the completion tombstone's sha, reported as superseded, exit 0);
`--resume` on a never-prepared task (exit 2); HEAD moved after prepare
(publication targets the recorded sha). "No partial state" was the first
draft's claim; the real state between the phases is *reserved*, *committed*,
*prepared* or *published*, and each is recorded so that it can be finished or
reconciled, never guessed.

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
  mutation shape; read-back mismatch; the profile denies every request outside
  its own rules (parametrised over the endpoints the other profiles allow, to
  prove *denial*, not disjointness — commit reads intentionally overlap the
  merge-observer rule, §11).
- Launcher: bindings accepted only together and only for the four commands
  `claim`, `complete`, `list`, `doctor`, refused for `authority`, `init` and
  service commands; key-file placement and mode checks; the child environment
  contains the token and never the key path; token narrowing arguments as
  sent. **Real installed-profile dispatch:** build a coordination prefix and an
  operator prefix with the fresh-prefix fixture used for the 0.7.1 candidate
  matrix and assert, in order, that (a) the binding with a coordination child
  and a verified operator prefix reaches the mint, (b) an
  `--claim-authority-operator-prefix` whose receipt names `coordination`,
  `service` or `worker` fails before any JWT is signed, (c) `agentic-task`
  dispatched under `operator` is still refused by
  `_require_tool_install_profile`, (d) `agentic-claim-authority-mint` is
  refused under `coordination`, and (e) the 0.7.2 lock's entrypoint matrix
  still assigns every console script to exactly one profile.
- CLI: verified-mode matrix from §6 including the three fail-closed rows; the
  reserve → commit → advance → mark ordering and every recovery row of the §6
  table; create-if-absent vs. replace-exactly; loser reconciliation unchanged;
  the interim (non-verified) path observably unchanged — it now runs through
  the split commit primitives in one invocation, and the existing claim,
  complete and lease-push tests must pass without modification.
- End to end, in a fresh prefix on this host against a throwaway private
  repository under the same App installation: claim, contended claim from a
  second prefix (one winner), complete, list — recorded like the 0.7.1
  candidate matrix.

## 10. Sequencing and ownership

1. Review this spec (Codex).
2. Codex: the `claim-authority` profile, transport rules, body pins,
   `compare_and_swap_claim_ref`, and their tests (`github_app.py` domain).
3. Claude: the `agentic-claim-authority-mint` operator entrypoint and the
   entrypoint-matrix/lock update, the launcher binding (two-prefix
   verification, mint, revoke), the split commit primitives and the
   reserve/commit/advance/mark path with `--resume`, the CLI verified-mode
   path in `claim`/`complete`/`list`/`doctor`, docs (the interim-rule section
   of `installation.md` replaced by the supported procedure), and their tests.
   Each half reviewed by the other; landed in that order so the CLI change can
   test against the real profile.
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

## 12. Questions resolved in review, rounds 2 and 3 (2026-09-17)

### Round 2

- **Which runtime mints (§5).** The round-1 text required "the verified
  operator runtime" while `agentic-task` dispatches only under `coordination`
  and the lock forbids a shared entrypoint. Resolved by a separate
  operator-profile entrypoint, `agentic-claim-authority-mint`, run by the
  launcher parent in a second verified prefix supplied as
  `--claim-authority-operator-prefix`; dispatch of `agentic-task` is
  unchanged; profile and receipt checks precede the mint; the dispatch test
  is specified in §9.
- **Recovery state before branch advancement (§6).** The record is created
  exclusively *before* the commit object exists, carries the originally
  observed authority sha and a random `operation_id`, is rewritten atomically
  at each phase, and the commit object is pinned by a ref until publication.
  Cross-worktree double preparation fails on `O_EXCL`. A published operation
  leaves a tombstone so a replayed `--resume` is distinguishable from a
  never-prepared one. The interim path keeps single-invocation behaviour on
  the same primitives.
- **Consistency.** The binding is accepted for four commands (`claim`,
  `complete`, `list`, `doctor`), never for `authority`; §5, §9 and §11 agree.
  `doctor` inspects a supplied binding offline. §9 asks for denial tests, not
  disjointness, matching §11.
- **Key distribution on a second host** (not raised in review, stated for
  completeness): a participant host can claim only if it holds an App private
  key. Provisioning that key to a second person is an owner step outside this
  design, like every other credential provisioning; the design does not make
  it necessary for reading, reviewing or human commits.

### Round 3 (2026-09-17)

- **Pin present while the record is still `reserved` (§6).** Reproduced by
  the reviewer: a retried create-only `update-ref` fails with "reference
  already exists" even for the identical sha. Resolved with a dedicated
  recovery row: the retry adopts the pinned commit after validating parent,
  path set, decoded record, actor and author against the reserved record;
  mismatch refuses and keeps the evidence; the pin is never replaced and the
  expected authority sha is never re-read.
- **Reservation created but incomplete (§6).** `O_EXCL` create followed by a
  write is not atomic publication. Resolved by writing the complete record to
  a temporary name, `fsync`, then `link(2)` to the final name — atomic and
  no-replace, unlike a replacing `rename` — then `unlink` the temporary and
  `fsync` the directory; stale temporaries are swept under the lock. The final
  name therefore never exists incomplete, so no recovery for that state is
  needed; the temporary-only state is tested.
- **Failure injection** at every named boundary is now a stated test
  requirement (§6), including the two above and the harmless
  `commit-tree`-before-pin gap.
- **Two tombstones per task (§6, non-blocking).** Tombstones are named by
  operation; `--resume` selects by the command's operation plus repository
  identity and actor; completion replay with both present and stale claim
  replay after completion are defined and tested.

### Round 4 (2026-09-20), launcher

- **A second prefix cannot be verified in this process (§5).** Reproduced by
  the reviewer from the runtime provenance invariant, and masked by a fake
  `verify` in the first implementation's tests. Resolved by the
  `claim-authority` operation above: the operator prefix is verified by its
  own byte-identical launcher, in its own runtime, before anything is signed.
- **Doctor claimed a verified binding without verifying the installation
  (§5).** An empty operator-prefix directory passed the file checks. Doctor
  now runs `claim-authority verify` offline and sets the marker only on a
  clean exit; a real subprocess test drives the empty-prefix refusal.

### Implementation notes, Claude phase (2026-09-18)

- **Module name.** `agentic_task.claim_authority` already exists (service
  claim evidence); the entrypoint is `agentic_task.claim_authority_mint:main`.
- **Fifth binding argument.** `--claim-authority-repository-id` is required:
  the token is narrowed with `repository_ids` at mint, which needs the id up
  front; the mint verifies it against the repository metadata and the child
  transport verifies it again before its first claim call (#95).
- **Author check.** The transport's commit read checks existence; the CLI
  checks the author (§4 wording corrected).
- **Doctor.** With the binding supplied, the launcher performs the offline
  checks and hands the child `AGENTIC_CLAIM_AUTHORITY_BINDING=verified-offline`
  and nothing else; the five token variables exist only for minting commands.
- **Revoke transport.** The token reaches the revoke step on an inherited pipe
  descriptor (`--token-fd`), not stdin, so the bounded runner's stdout/stderr
  capture is unchanged.
- **`complete` already refuses a non-descendant.** `agentic-task complete`
  has required the authoritative claim to be an ancestor of `HEAD` since
  2026-08-26, so the lease-guarded publication in `complete` is a
  fast-forward by construction [decision A, user-stated 2026-09-17].
- **CLI surface.** Prepare exits with status **3** and prints the task id on
  stdout and the resume command on stderr. `claim … --resume <id>` and
  `complete <id> … --resume` publish or recover; `--resume` outside the
  App-backed path exits 2. `list --remote <name>` adds an `authority` column
  from `list_claim_refs`. `doctor` prints one `claim-authority binding:` line.
  Prepared records and tombstones live in `<common-dir>/agentic-task/`
  (`prepared/`, `published/`, both `0700`; records `0600`); the pin ref is
  `refs/agentic-task/prepared/<task-id>`. Failure injection is the
  `cli._boundary(name)` seam, armed only by tests.
- **Resume recovers, then publishes.** A `--resume` that finds a `reserved` or
  `committed` record finishes the preparation and immediately attempts the
  publication, so a first resume before the branch was pushed ends with the
  "push the branch first" refusal at exit 1 with the record now `prepared`.
