# Verified Coordinator PR creation

`agentic-coordinator-pr` is an unreleased source capability for the verified
operator profile. Candidate tests and template entries do not establish released,
installed or native acceptance. Run the operator only from an independently
verified published wheel; source execution is not an operational fallback.

## Invocation and intent

After the normal absolute verified-launcher arguments, append:

```text
agentic-coordinator-pr -- create
  --repo /absolute/repository
  --intent-file /absolute/operator-data/intent.json
  --intent-sha256 <SHA-256 of the exact intent bytes>
  --body-file /absolute/operator-data/body.md
  --key-file /absolute/separate-credentials/coordinator.pem
```

Use one shell command line or explicit line continuations. `observe` takes the
same options plus `--pr-number <positive decimal number>`. Every option must
appear once with a separate explicit value. Unknown, abbreviated, equals-form,
duplicate and positional arguments are rejected before verification or child
execution. `--help` or `-h` alone performs no authentication. Other install
profiles reject this entry point.

The strict, duplicate-free intent JSON contains exactly these fields:

| Fields | Meaning |
| --- | --- |
| `schema_version` | String `1` |
| `remote` | Explicit selected local GitHub remote name |
| `owner`, `repository` | Approved destination name |
| `repository_id`, `repository_node_id` | Immutable repository identity |
| `head_ref`, `head_sha` | Existing same-repository agent branch and full lowercase commit SHA |
| `base_ref`, `base_sha` | Authenticated default branch and its current full lowercase commit SHA |
| `app_id`, `app_node_id`, `app_slug` | Coordinator App identity |
| `installation_id` | Active installation of that App |
| `bot_id`, `bot_node_id` | Immutable identity of the App's bot |
| `title` | Exact requested PR title |
| `body_sha256` | SHA-256 of the exact UTF-8 body bytes |
| `draft` | Explicit JSON boolean |

The supplied digest binds expectations; it does not authenticate human approval.
GitHub responses establish remote identities. Local repository context, every
URL and push URL of the selected remote, local symbolic HEAD and its commit must
match before creation. The operator never pushes a branch or changes a Git ref.
Observation checks the authorized remote tuple without requiring local HEAD to
remain on the source branch.

The head grammar is `agent/<initials>/<runtime>/<area>-<slug>`: initials match
`[a-z][a-z0-9]{0,15}`, runtime is `claude`, `codex` or `mistral`, and the last
segment matches `[a-z0-9]+(?:-[a-z0-9]+)+`, at most 100 ASCII characters.
Both refs must also pass Git's full-ref validation. Fork heads and issue
conversion are excluded. `maintainer_can_modify` is always false.

## Credential and input boundary

The verified launcher constructs a six-root envelope binding repository,
operator prefix, runtime, release, Git directory and common Git directory.
Ambient tokens, key environment overrides, proxies, import paths and caller-PATH
executables cannot supply authority. HTTPS uses the existing bounded sender and
fixed GitHub origin.

The key is an operator-owned mode-0600 file in a mode-0700 credential directory,
disjoint from all six roots and both input directories. Intent, body and key
reads are bounded regular-file snapshots with no-follow, ownership, single-link,
ACL and metadata-race checks. Intent is limited to 16 KiB, body to 48,000 bytes
and key to 64 KiB. Empty and NUL body content is rejected. Inputs are reread and
the verified context and local HEAD rechecked immediately before publication.
Title and body are data, never executable shell text.

File ownership does not isolate other processes running under the same UID.
The independently supplied intent digest protects approved content; deployment
is responsible for isolating the operator and its credential from untrusted
same-user processes. Credentials are not included in receipts or diagnostics.

## Authenticated publication

Fixed endpoints authenticate the App and active installation, then mint at most
one installation token for exactly the intended repository with `contents:read`,
`metadata:read` and `pull_requests:write`. The returned envelope is checked.
Even a rejected issued token is retained for bounded revocation. Bot identity,
repository numeric/node identity and default branch are checked before creation.

The transport permits at most one creation POST to the bound repository's PR
collection. It exposes no generic API dispatch, credential refresh, comments,
edits, reviews, labels, checks, Git writes, workflows or merge operation. The
token's GitHub PR write permission is broader than the operations exposed by
this transport; possessing that token outside this boundary has wider authority.

Creation output and independent PR readback must match numeric/node PR identity,
canonical URLs, expected bot author, title, body, same-repository head/base refs,
head SHA and draft state. Live head/base refs are read independently before and
after publication. A PR response's historical base SHA does not establish the
current base. Creation output with a moved head is rejected even if the branch
has returned to its original SHA by readback.

GitHub creates PRs from branch names without an atomic expected-head condition.
A branch may move between checks, during creation, or after readback. Therefore
confirmation records an observed publication and tuple; downstream review and
integration must revalidate their own exact tuple and policy.

## Receipts and recovery

Receipts keep three independent results:

| Field | States |
| --- | --- |
| `publication` | `not_attempted`, `uncertain`, `confirmed`, `observed` |
| `tuple` | `unverified`, `current`, `stale` |
| `cleanup` | `not_needed`, `uncertain`, `pending`, `completed`, `failed` |

Exit zero requires a confirmed creation or successful observation, a current
tuple and completed token revocation. A failed cleanup does not erase confirmed
publication. Trustworthy PR identifiers remain in `observed_pr` if later content
or tuple checks fail. Diagnostics do not expose keys or bearer tokens.

A lost POST response is uncertain: do not replay creation automatically.
Inspect primary GitHub state, then use `observe` with the explicitly identified
PR and the same authorized intent. Observe makes no PR mutation and reports
`creator_attribution: not_established`; a matching PR cannot prove which earlier
invocation created it. No invocation automatically retries, refreshes credentials,
closes a created PR or resets a branch. Lost mint/revocation responses and process
death may leave cleanup uncertain; operator recovery must resolve that state.

The operator creates a review object. It grants no review approval, authenticated
reviewer independence, governance enrollment or merge authority. Those remain
separate workflow gates.
