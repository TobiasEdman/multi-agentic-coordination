# Verified cross-runtime review workflow

Admitted source contract; this workflow is not yet a released installation.
Task 0060 supplies the bounded canonical gate reader. Task 0066 / PR 198
supplies verdict construction. Their owners retain their tasks and files.

## Outcome and boundaries

A Claude reviewer can publish its review of Codex-authored work and integrate
it using only a verified operator-profile command; the reverse also works.
The Coordinator App remains the PASS carrier and integration writer. The
runtime-specific reviewer App proves the executing reviewer. Possession of
keys in one operator account is the existing trust boundary, not proof of an
isolated agent process. This work does not create stronger OS isolation.

Do not admit `author` or `integrate` into the coordination profile or forward
ambient credentials. Add one operator-profile entry point,
`agentic-review-workflow`, with four closed operations: `prepare`, `publish`,
`integrate`, and `observe`. It delegates to existing canonical parsers, the
task 0060 reader and existing bounded Coordinator transports. It must not
implement a second positive gate evaluator or invoke `gh`.

## Explicit inputs

Every operation requires `--repo`, `--request-file`, `--request-sha256` and
`--receipt`. Requests are strict, versioned JSON: reject duplicate or unknown
fields, malformed identifiers, invalid runtime names, relative paths and
unsupported operation-specific fields. Bind the request digest before any
credential use. The request identifies one operation, remote and immutable
repository/PR tuple, the reviewer runtime, and the expected App identities.
The command's operation must equal the request operation.

Credential roles are explicit: reviewer identity, bounded reader, Coordinator
writer. Do not assume an App has a read permission because its name suggests
it should. The reader's exact six-read profile and fixed routes remain those
admitted by task 0060. The writer uses the existing comment or integration
profile as appropriate. No new App grants or installations are part of this
source change. An unavailable profile or field is a named refusal.

The request has exactly these common fields: `schema_version` (`"1"`),
`operation`, `remote`, `runtime` (`claude` or `codex`), `target`, `reviewer`,
`reader`, `coordinator`, and `payload`. `target` has `owner`, `repository`,
`repository_id`, `repository_node_id`, `pr_number`, `pr_id`, `pr_node_id`,
`head_ref`, `head_sha`, `base_ref`, and `base_sha`. App identity objects contain
`app_id`, `node_id`, and `slug`; `reader` also has `installation_id`;
`coordinator` also has `installation_id`, `bot_id`, and `bot_node_id`.
IDs are positive integers (never booleans), SHAs are full lowercase 40-hex,
and names/refs use the existing canonical transport validators. Key paths are
explicit command options, not fields in the request. No bearer is accepted.

Payload fields are exact per operation:

- `prepare`: `decision` (`PASS` or `BLOCK`), `author_runtime`, `body_file`,
  `intent_file`. Output files are exclusive; their paths must not alias any
  request, credential, receipt or trust root.
- `publish`: `body_file`, `body_sha256`, `intent_file`, `intent_sha256`.
- `integrate`: an empty object. The requested head/base tuple must equal the
  selected carrier tuple before applying existing permitted carry-forward.
- `observe`: `prior_receipt_file`, `prior_receipt_sha256`. The prior receipt
  must name `publish` or `integrate` and exactly match this request's target,
  runtime and identities. It supplies the prior operation's body digest and
  observed comment id or merge id where available. Arbitrary external URLs
  and caller-provided replacement tuples are refused.

Version-1 request JSON is at most 32 KiB; body is at most the existing 48 KiB
comment limit; credential bytes retain the existing bounded key limit. Role
identities are expectations, authenticated before their use.

The exact launcher grammar is the operation followed by one occurrence of
each common option, plus `--reviewer-key-file` and `--reader-key-file` for
`prepare`, those two plus `--coordinator-key-file` for `publish`/`integrate`,
and only `--reader-key-file` for `observe`. Order is immaterial; abbreviations,
positional extras, duplicate/missing options and mixed help are refused.
Each path is absolute and normalized. Standalone `--help` is credential-free.

Operations receive only the credential-file arguments needed for their roles.
`prepare` uses reviewer and reader credentials; `publish` and `integrate` also
use Coordinator credentials. `observe` uses only reader credentials and cannot
mutate a PR/comment. Each credential is an owner-only regular file
in an owner-only directory, checked with descriptor-based reads and stable
metadata. Reject symlinks, hard links, ACLs/flags where existing helpers reject
them, wrong owner/mode, and overlap with repository, release, runtime, operator,
Git and request/output roots. Do not copy keys, print their bytes, serialize
tokens, discover home/env credentials, or alter permissions to make a check
pass. Reuse the existing safe-file primitives.

The launcher binds the verified repository, profile and trust roots. The child
rechecks that context, all local remote URL values and credential/input
identities before the effect. Only the verified Git executable may inspect
local configuration; no network Git/CLI dependency is allowed in this path.

## Supplemental read transport

Task 0060 has no PR commit-list route or general observation interface. Do not
extend its gate-reader route set. Add a separate closed workflow-read profile
for preparation/publication preflight and uncertain-effect observation, with
exact permissions `contents:read`, `metadata:read`, `pull_requests:read` and a
single repository. Identity/token response validation, bounded transport,
no-proxy/CA-environment mode and cleanup rules reuse the task 0060 mechanisms.
No profile receives Actions-read or any new write permission. The new workflow
child has a separate bounded 600-second launcher deadline, reserving time for
the reader, its cleanup, subsequent writer calls and their cleanup plus local
context rechecks. Existing commands retain their deadlines; this does not
extend the supplemental reader's 120-second evidence budget.

The complete allowed routes at fixed origin `https://api.github.com` are:

| Operation | Route | Purpose |
| --- | --- | --- |
| GET | `/app` | Authenticate reader/reviewer App JWT against expected id/node/slug |
| GET | `/app/installations/{id}` | Authenticate the expected nonsuspended reader installation |
| POST | `/app/installations/{id}/access_tokens` | Mint exactly one scoped workflow-read token |
| GET | `/repos/{owner}/{repo}` | Check repository id/node/full-name and default branch |
| GET | `/repos/{owner}/{repo}/pulls/{number}` | Bind same-repository PR ids, head/base, state and eventual merge identity |
| GET | `/repos/{owner}/{repo}/git/ref/heads/{encoded_ref}` | Bind exact base ref and commit SHA |
| GET | `/repos/{owner}/{repo}/pulls/{number}/commits?per_page=100&page={page}` | Complete author attribution for at most 250 PR commits |
| GET | `/repos/{owner}/{repo}/issues/comments/{id}` | Observe one exact previously identified comment |
| GET | `/repos/{owner}/{repo}/git/commits/{sha}` | Verify one observed merge commit and exact parents |
| DELETE | `/installation/token` | Revoke the captured workflow-read token once |

No GraphQL is needed by this supplemental profile. Use the prerequisite's
current fixed REST API version, except integration-effect PR readback uses
the existing `GITHUB_EFFECT_READ_API_VERSION` (2022-11-28) because the default
version omits its result-SHA field. Integer pagination is internally generated;
reject duplicate, malformed or cross-origin Link metadata and incomplete
collections. Require the commit count to agree with the PR response; reject
more than 250 commits, duplicate commit SHAs, missing attribution structures,
or a third full page. Preparation/publication preflight refuses moved head or
base by final independent PR/ref reads. Historical observation does not impose
pre-effect tuple freshness: report any current tuple change separately from
confirmation of the bound historical effect.
Only a SHA obtained from the bound PR's merge result can select the merge
commit route; only the prior receipt's positive comment id can select the
comment route. Caller paths/URLs/query text never reach the sender.

Bound the full read session to 30 HTTP operations, 16 MiB aggregate response
bytes and 120 seconds, with per-response/per-request bounds no larger than the
existing reader's. Cleanup has its own bounded attempt outside an exhausted
evidence budget. Store a captured token before validating its envelope.
An uncertain mint without a captured token is cleanup-uncertain. This new
profile has no public generic request method. Refuse every nonlisted route,
role, method, permission set, repository or operation-specific use.

## Operations

### Prepare

Authenticate the reviewer and reader Apps. Resolve the exact live PR through
bounded read-only API operations, preserving the canonical verdict rules and
the author-independence checks provided by task 0066. Request head/base and
live head/base must agree; no silent refresh to new code. Reuse task 0066's
pure verdict construction, with explicit API-derived data rather than its
legacy CLI transport. Any route not admitted by the prerequisite requires a
separate reviewed transport contract; the supplemental routes above provide
that contract without widening task 0060. Coordinator identifiers in the
prepared intent are expectations only; authenticate them in `publish`.

The input mapping is closed:

| Constructed input | Source and required agreement |
| --- | --- |
| work object / owner / name | validated request names equal repository `full_name` |
| repository id and node id | repository response and both PR repository objects equal request |
| PR number, id and node id | bound PR response equals request |
| head ref and SHA | PR `head.ref` / `head.sha` equal request; recheck after attribution |
| base ref and SHA | PR `base.ref`, independently read exact git ref equal request; final ref recheck |
| author runtime | complete commit-list `commit.author.email` and `commit.message` through task0066 `commit_runtimes` / `select_author`; requested author must have evidence and reviewer must be absent |
| reviewer runtime | request runtime matches reviewer App's authenticated id/node/slug and fixed runtime mapping |
| decision | explicit requested PASS/BLOCK, validated by canonical verdict parser |
| Coordinator App, installation and bot IDs | request expectations only; existing publisher authenticates App, installation and bot before write |
| body and intent digests | locally computed from exact canonical output bytes |

The caller's explicit `publish` invocation over the digest-bound body is the
publication instruction in the existing shared-account trust model. App-key
possession is not evidence of review reasoning or an isolated runtime. A
transported review still requires the report digest and process receipt under
`docs/conventions-multi-agent.md` section 10; neither this command nor a JSON
field can turn a fabricated process receipt into genuine independent review.

Write the single-line canonical verdict body and matching Coordinator intent
as exclusive files. Keep prose review reasoning separate. Return both digests
and the exact tuple. Preparation is not review approval: the actual reviewer
must have inspected that tuple before asking to publish. Preserve evidence of
an independently executed review when a verdict is transported between agents.

### Publish

Require explicit body/intent paths and digests in the operation's request.
Validate the canonical verdict, expected reviewer and author, authenticate the
reviewer App, and verify the live tuple before calling the existing comment
publisher. Coordinator identity must match its expected immutable identity and
the fixed trusted carrier slug. Post at most once, then observe the exact
comment and verify its carrier/body through the existing canonical parser.
Do not turn comment publication into a second review or an integration call.

### Integrate

The request selects one expected PR tuple and reviewer, not a caller-supplied
PASS/allow flag. Discover and reauthenticate the applicable durable PASS via
the task 0060 reader and invoke the existing `merge_gate_reading` and evaluator
with that same instance-scoped reader. Preserve fresh evidence phases, all
BLOCK/GATE checks, producer identity, required checks and carry-forward rules.
Merger must equal the carrier's reviewer and differ from its author.

The prerequisite's agreed draft call is
`merge_gate_reading(None, None, reader=reader)`. It discovers its own verdict,
returns the canonical gate result/snapshot and closes the reader session.
Use `reader.selected_verdict`, a defensive-copy evidence accessor available
only after complete evidence collection and successful cleanup. The accessor
can exist for a CI-refused result and is never itself permission to mutate.
Require `allowed is True`, no failures, the returned snapshot and selected
verdict from the same concrete reader instance. Refuse missing evidence or
cleanup uncertainty. Never reconstruct authority from caller JSON or repeat
discovery to choose a different PASS. The reader owner agreed to this interface
on 2026-10-12; confirm its reviewed, protected implementation before claim.

Bind the integration target to the gate's live base, including permitted
carry-forward, not to a separately read newer base. Require the same-repository
nondraft PR on the default protected branch. Only after the gate allows and
reader cleanup is confirmed may a Coordinator write token be minted. Recheck
the verified local context and the remote tuple (the remote recheck uses the
existing `PullIntegrationTransport` reads under that Coordinator token, not
the closed reader session or the supplemental profile), then call the existing
`PullIntegrationTransport` at most once. Keep its head pinning, commit-parent
verification and authenticated readback. GitHub does not provide an atomic
gate-plus-effect transaction; do not claim this closes that race.

Keep legacy `agentic-task integrate` and its human-approval behavior separate
and unchanged.

#### Human-approval mode (task 0095)

This reverses the earlier statement that this workflow has no human-approval
fallback. Tobias approved the reversal on 2026-10-23 (task 0095), choosing an
operator-profile mode over admitting `agentic-task integrate` into the
coordination profile.

The digest-bound integrate request selects the mode; the launcher grammar has
no option for it and refuses any added option. Its payload is exactly
`{"human_approval_ref": "<comment URL>"}`, a comment URL on this PR. An empty
payload is the ordinary mode. Duplicate, unknown or malformed payload fields
refuse before any credential is read. The request's `runtime` is the
executing runtime, which must be the approval's author runtime. It
authenticates with its own reviewer App.

The named comment must be a separate, unedited canonical
`VERDICT PASS owner/repo#N head=<sha> baseRefName=<default> base=<sha>
reviewer=human author=<runtime>`. A trusted principal must post it directly
(`user.type` is `User` and `performed_via_github_app` is null). It is selected
by exact URL from the comment history read through the bounded canonical
gate reader, re-read by id, and checked by a restatement of
`verify_durable_verdict(human_approval=True)`. That function reads with `gh`
and refuses a reader. A parity test holds the two to the same decision.
`HumanApprovalGateReader` reuses the canonical reader's routes, budgets, mint
and cleanup and changes only selection. The canonical `merge_gate_reading`
refuses that type, so the ordinary mode cannot reach the human mode.

The canonical declared-gate, JIT-snapshot and evaluator code then runs with
the reader, with `human_approval=True`. Protection, required checks and
their producers, mergeability and freshness apply. The exact live head and
base must equal the approved tuple, and carry-forward is refused. The same
base is restated where the writer's first parent is bound. Every BLOCK on the
tuple in the whole history refuses, including one predating the approval, in
both comment reads. Edited trusted history refuses. Receipts reach
`effect=attempted` before the single Coordinator write, as in the ordinary
mode.

The receipt records `approval_mode=human`, `human_approval_ref`,
`human_approval_created_at`, `executing_runtime`, `reviewer_runtime=human` and
`cross_runtime_review_replaced=true`; `selected_carrier` is the approval URL.
The merge message is the legacy CLI's, byte for byte: it names the comment URL
and says that no cross-runtime review is claimed. `observe` accepts such a
receipt only with all six fields consistent.

### Observe

Reconcile a specific prior uncertain publication/integration by immutable
operation identifier, tuple, body digest where relevant, and observed remote
identifier. Use only bounded reads and token lifecycle operations; no retry of
the original write, no new verdict, and no merge. Report `confirmed`,
`not_confirmed` or `uncertain` from primary evidence. A lack of evidence is not
permission to repeat a mutation. Any new observation route/profile must have
an explicit reviewed allowlist and tests before use.

For publication, match the exact comment repository/issue URLs, id, bot and
App identity, unchanged creation/update timestamps and body digest. A missing
comment id cannot be recovered by guessing: return uncertain. This workflow
has no read-only way to resolve a publication left uncertain by a lost POST
response, because the supplemental profile cannot list comments. Running
`integrate` is not a probe: if the carrier exists and the gate allows, it
integrates. The operator inspects the PR comments outside this workflow first.
Any re-publication is a separate, deliberate operator action, never a retry.
A duplicate is not neutral: PASS discovery selects the newest trusted carrier,
and only BLOCKs newer than the selected carrier refuse. A duplicate PASS
published after an intervening BLOCK would therefore silently override that
BLOCK. Before re-publishing, confirm that no BLOCK exists after the original
carrier. For integration,
require the bound PR to be merged by the expected Coordinator bot, retrieve
its merge SHA, and verify the exact two parents (gate base, reviewed head),
alongside repository/PR identities. A PR merged differently is not confirmed
as this operation. Preserve the existing `_require_merge_effect` predicates:
closed/merged state, repository/PR identities, base ref, head ref/SHA/repository,
merge SHA and Coordinator actor. Do not bind post-merge `base.sha` or the
current base tip to the old gate base; a successful merge advances that tip.
Only the ordered merge parents bind `[receipt.gate_base, receipt.head_sha]`.
Publication observation can confirm the exact unchanged historical comment
even when later commits make its verdict inapplicable; report applicability
separately and never treat readback as fresh merge authority.
Observation cannot prove which invocation caused an
otherwise identical effect; state that limitation in the receipt.

## Receipts and failure behavior

`--receipt` names a new operation directory, not an existing file. Reserve
that directory exclusively with owner-only permissions before credential use;
reject an existing path, symlinked parents/leaves or unsafe output root. Its
fixed `receipt.json` is the only replaceable receipt path. Bind it to the
operation, request digest, exact tuple and runtime. Persist intent before the
single mutation. Do not unlink a receipt after any token mint or possible
remote effect. Distinguish refused, attempted, confirmed and uncertain effects
from credential cleanup. Keep captured tokens private and attempt bounded
revocation even after failed envelope validation or exhausted evidence budget.
Record unknown cleanup honestly; do not report overall success unless effect
and cleanup are confirmed. Receipt-write failures after a remote effect are
uncertain, not permission to retry. That uncertainty is sticky for the invocation,
even if a later cleanup receipt write succeeds. Diagnostics contain stable error codes,
never raw exceptions that may contain credentials or request bytes.

Receipt version 1 includes operation, random operation id, request digest,
runtime, target and App expectations, timestamps, phase, effect state, reader
cleanup, writer cleanup and stable error code. Include body/intent digests
for publication; include selected carrier reference/digest, reviewed base,
gate base and observed merge SHA for integration. `selected_verdict_sha256`
is the SHA-256 of the selected verdict serialized as sorted compact JSON plus
a newline (`selected_digest_kind: normalized-selected-verdict-v1`); it is
not a digest of the original carrier's body bytes. The carrier reference and
server timestamp remain in that selected evidence. Do not include private
paths beyond explicitly selected artifact paths or raw HTTP payloads. Persist
complete JSON by atomic replacement within the exclusively reserved operation
directory, with fsync before a mutation. Fsync the parent directory after the
exclusive operation-directory creation as well as the receipt file and its
containing directory after replacement. Different invocations using the same
receipt directory must fail exclusivity rather than overwrite one another.

## Verification and delivery

1. Test closed launcher grammar/profile and safe input/output binding with
   synthetic keys. Test wrong identities, swapped roles, altered files,
   stale tuples, duplicate options and malicious paths before remote effects.
2. Use synthetic HTTP responses with real canonical parsing/evaluation and
   reader/publisher lifecycle. Run both runtime directions. Refuse self-review,
   untrusted/edited carriers, BLOCKs, failed/unknown CI, moved head/base,
   unreadable history and ambiguous cleanup. Kill mutants that remove the
   reviewer check, gate invocation, tuple binding or single-write guard.
3. Exercise an actual packaged wheel through the verified launcher with
   disposable repositories and a synthetic transport seam; prove no `gh`,
   ambient credential or direct executable is reached, and that the ordinary
   mode never reaches the human-approval mode (task 0095).
   Retain existing integration, comment, reader and launcher regression tests.
4. Obtain independent cross-runtime source review and required CI. Source-only
   tests do not prove actual App grants or native runtime readiness.
5. Release separately after dependency integration: allocate the next version,
   generate authenticated artifacts/profile receipts using the existing
   release process, verify provenance and install in fresh external prefixes.
   Never hand-edit installed code or forge receipt hashes.
6. Validate existing App read grants before mutation. Missing grants require
   explicit permission work; do not add grants automatically. Use designated
   disposable PRs for actual Claude-reviewing-Codex and Codex-reviewing-Claude
   runs. The real reviewing runtime publishes its own evidence and integrates.
   Upgrade the consumer's lock through the supported migration in its own
   worktree and review that change. Keep prior release artifacts for rollback.

Source task completion, published release, installed consumer upgrade and the
two native acceptance runs are separate recorded milestones. The full user
goal is complete only when all four are evidenced.
