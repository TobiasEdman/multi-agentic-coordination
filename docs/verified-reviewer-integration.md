# Verified reviewer integration: reader prerequisite

This is the complete normative source contract for the bounded reader prerequisite.
It is admitted with the task registration before implementation. R01-R15, Q01-Q02,
and P01-P23 below are defined here, not in local working notes. No code or live
acceptance is supplied by admitting this specification.

Amended by task 0121 (2026-11-02). Under the exact six-read token GitHub returns
FORBIDDEN for `checkSuite.workflowRun`, so Q02 selects `checkSuite { id }` instead
and CheckRuns deduplicate by name and check suite. The 0.7.8 source copy of Q02 had
also dropped one closing brace; the source must now equal the Q02 text below.

```json
{
  "schema_version": "1",
  "contract_name": "verified-gate-reader-v1",
  "authority": "Normative source-only prerequisite specification. No caller, document, profile digest or evaluator result gains publication, merge, service activation or credential-use authority.",
  "baseline_toolkit_commit": "88945fefc1238d76b8e1b5a85db3877243976761",
  "runtime_app_slugs": {
    "claude": "multi-agentic-reviewer-claude",
    "codex": "multi-agentic-reviewer-codex"
  },
  "check_irrelevant_rule_types": [
    "branch_name_pattern",
    "commit_author_email_pattern",
    "commit_message_pattern",
    "committer_email_pattern",
    "creation",
    "deletion",
    "file_extension_restriction",
    "file_path_restriction",
    "max_file_path_length",
    "max_file_size",
    "non_fast_forward",
    "pull_request",
    "required_linear_history",
    "required_signatures",
    "tag_name_pattern",
    "update"
  ],
  "trust_roles": {
    "reviewer_identity": {
      "source_supported_runtimes": [
        "claude",
        "codex"
      ],
      "proof": "Explicit reviewer App key bytes -> bounded GET /app -> expected id/node_id/slug and current RUNTIME_APP_SLUGS mapping. Runtime equals carrier reviewer and differs from author.",
      "note": "Coordinator comment authorship authenticates the carrier, not the executing reviewer. Do not add a new runtime or give one runtime another runtime's key."
    },
    "read_identity": {
      "proof": "Explicit App id/node_id/slug, installation id and private-key bytes -> bounded identity reads -> single repository-scoped exact-read-profile token.",
      "note": "May not infer identity or grants from App name. No existing reviewer, Coordinator or policy-verifier grant is assumed."
    },
    "publisher": "Excluded. Reader accepts no Coordinator write token and cannot integrate or publish.",
    "caller_inputs": "Typed immutable expectations and explicit credential bytes only; no ambient file/env lookup, raw URL/query, caller-supplied history/snapshot, allowed flag or local-ledger replacement.",
    "source_identity_limits": "Canonical parser currently trusts fixed login identities for comments and gates. Preserve that logic; do not claim it already authenticates comment producer immutable App/node ids or cryptographic reviewer signatures."
  },
  "fixed_origin": "https://api.github.com",
  "default_rest_api_version": "2026-03-10",
  "exact_reader_token_permissions": {
    "administration": "read",
    "checks": "read",
    "contents": "read",
    "metadata": "read",
    "pull_requests": "read",
    "statuses": "read"
  },
  "route_validation": [
    "Use closed route builders, not a public request(method,path,body) escape hatch.",
    "Validate owner/repo and immutable ids before any route; exact bound PR number only. Percent-encode base refs as one path parameter after Git-valid branch validation; full 40-hex SHAs only.",
    "Carrier id must derive from selected canonical PASS reference and agree with its primary response; pagination counters/cursors come only from the bounded reader.",
    "No arbitrary URL, host, port, origin, redirect, next-link route, GraphQL text, operation name, field selection or variable name can be caller supplied.",
    "No global gh transport monkeypatch or fallback to old home/env credentials; legacy command behavior can remain separate."
  ],
  "allowed_get_routes": [
    {
      "id": "R01",
      "method": "GET",
      "path": "/app",
      "credential": "App JWT for exactly the reviewer or reader App role",
      "permissions": [],
      "trigger": "Authenticate each explicitly supplied App key once; no installation token needed for reviewer identity alone.",
      "fields": [
        "id",
        "node_id",
        "slug"
      ],
      "binding": "Expected integer App id, node id and slug; reviewer slug must equal the existing claude/codex RUNTIME_APP_SLUGS mapping.",
      "pagination": "none"
    },
    {
      "id": "R02",
      "method": "GET",
      "path": "/app/installations/{reader_installation_id}",
      "credential": "reader App JWT",
      "permissions": [],
      "trigger": "Before minting the one read token.",
      "fields": [
        "id",
        "app_id",
        "app_slug",
        "suspended_at"
      ],
      "binding": "Expected installation id and App; suspended_at must exist and be null.",
      "pagination": "none"
    },
    {
      "id": "R03",
      "method": "GET",
      "path": "/repos/{owner}/{repo}",
      "credential": "reader installation token",
      "permissions": [
        "metadata:read"
      ],
      "trigger": "Initial target authentication; resolve authenticated default branch.",
      "fields": [
        "id",
        "node_id",
        "full_name",
        "default_branch"
      ],
      "binding": "Exact expected immutable repository ids and owner/name. The intended base must equal the authenticated default_branch; this is an explicitly admitted new-reader refusal, not a claim about legacy gate policy.",
      "pagination": "none"
    },
    {
      "id": "R04",
      "method": "GET",
      "path": "/repos/{owner}/{repo}/branches/{encoded_base_ref}",
      "credential": "reader installation token",
      "permissions": [
        "contents:read"
      ],
      "trigger": "Integration protected-base guard and required-context discovery.",
      "fields": [
        "name",
        "commit.sha",
        "protected",
        "protection.enabled"
      ],
      "binding": "Base name is validated before interpolation. protected must be a real boolean; this reader explicitly refuses false. For true, boolean protection.enabled classifies classic policy. Requiring a protected base is an admitted additional refusal; the legacy gate remains unchanged.",
      "pagination": "none"
    },
    {
      "id": "R05",
      "method": "GET",
      "path": "/repos/{owner}/{repo}/branches/{encoded_base_ref}/protection",
      "credential": "reader installation token",
      "permissions": [
        "administration:read"
      ],
      "trigger": "Only when authenticated branch.protected and protection.enabled establish classic protection.",
      "fields": [
        "required_status_checks.checks[].context",
        "required_status_checks.checks[].app_id"
      ],
      "binding": "Whole protection object; absent required_status_checks is a verified empty classic check contract, but missing checks inside a present object is unreadable. Never use deprecated contexts-only data.",
      "pagination": "none"
    },
    {
      "id": "R06",
      "method": "GET",
      "path": "/repos/{owner}/{repo}/rules/branches/{encoded_base_ref}?per_page=100&page={page}",
      "credential": "reader installation token",
      "permissions": [
        "metadata:read"
      ],
      "trigger": "For every candidate reaching policy collection, including classic-protected and rulesets-only branches. A verified unprotected branch is refused by the explicit new-reader target guard; this does not reinterpret legacy empty-contract policy as unreadable.",
      "fields": [
        "[].type",
        "[].parameters.required_status_checks[].context",
        "[].parameters.required_status_checks[].integration_id"
      ],
      "binding": "Only rules applying to the exact base branch. Merge requirements with classic policy; do not narrow one using the other.",
      "pagination": "rest_array_all_pages"
    },
    {
      "id": "R07",
      "method": "GET",
      "path": "/repos/{owner}/{repo}/issues/{pr_number}/comments?per_page=100&page={page}",
      "credential": "reader installation token",
      "permissions": [
        "pull_requests:read"
      ],
      "trigger": "Separate fresh complete collections for canonical PASS discovery, authenticated GATE replay and later-BLOCK scanning, in the order specified by evidence_read_timing. No cross-phase cache reuse.",
      "fields": [
        "[].id",
        "[].html_url",
        "[].issue_url",
        "[].user.login",
        "[].user.type",
        "[].created_at",
        "[].updated_at",
        "[].body",
        "[].performed_via_github_app"
      ],
      "binding": "Only the bound PR; no since timestamp filter; selected carriers and BLOCKs retain exact URL/tuple checks in canonical parsers.",
      "pagination": "rest_array_all_pages"
    },
    {
      "id": "R08",
      "method": "GET",
      "path": "/repos/{owner}/{repo}/issues/comments/{selected_carrier_id}",
      "credential": "reader installation token",
      "permissions": [
        "pull_requests:read"
      ],
      "trigger": "Reauthenticate the selected canonical PASS carrier independently of discovery.",
      "fields": [
        "id",
        "html_url",
        "issue_url",
        "user.login",
        "created_at",
        "updated_at",
        "body"
      ],
      "binding": "Positive integer id derived from selected canonical reference; exact PR html_url/issue_url, tuple, roles, server timestamps and unchanged body.",
      "pagination": "none"
    },
    {
      "id": "R09",
      "method": "GET",
      "path": "/repos/{owner}/{repo}/git/ref/heads/{encoded_base_ref}",
      "credential": "reader installation token",
      "permissions": [
        "contents:read"
      ],
      "trigger": "Read actual live base tip; never substitute PR baseRefOid or base.sha.",
      "fields": [
        "ref",
        "object.type",
        "object.sha"
      ],
      "binding": "Exact refs/heads/{base_ref}; object.type commit and full 40-hex SHA.",
      "pagination": "none"
    },
    {
      "id": "R10",
      "method": "GET",
      "path": "/repos/{owner}/{repo}/commits/{allowed_sha}/check-runs?per_page=100&page={page}",
      "credential": "reader installation token",
      "permissions": [
        "checks:read"
      ],
      "trigger": "Head producer map always; merge-ref checks only during eligible carry-forward.",
      "fields": [
        "total_count",
        "check_runs[].id",
        "check_runs[].name",
        "check_runs[].status",
        "check_runs[].conclusion",
        "check_runs[].app.id"
      ],
      "binding": "Exactly reviewed head or authenticated merge SHA; omit filter to preserve the documented latest default. Producer map and carry-forward checks use every returned entry across complete pages of this selected set, not arbitrary historical runs. R15 must establish fewer than 1000 suites before this evidence is usable.",
      "pagination": "rest_object_check_runs_all_pages",
      "documented_default_filter": "latest, selected by completed_at; all is a separate unsupported query value in this contract"
    },
    {
      "id": "R11",
      "method": "GET",
      "path": "/repos/{owner}/{repo}/compare/{reviewed_base_sha}...{live_base_sha}?per_page=100&page=1",
      "credential": "reader installation token",
      "permissions": [
        "contents:read"
      ],
      "trigger": "Only when exact head/base branch still match and live base SHA differs from reviewed base.",
      "fields": [
        "status",
        "total_commits",
        "commits[].sha",
        "files[].filename",
        "files[].previous_filename"
      ],
      "binding": "Both SHAs authenticated; status ahead; integer total_commits from 1 through 100; complete returned commit span length equals total and ends at live base; fewer than 300 files. Retain the canonical <250 commit guard but do not claim a single documented page can prove 101..249 commits.",
      "pagination": "single_documented_page_max_100; larger spans explicitly refused, no follow"
    },
    {
      "id": "R12",
      "method": "GET",
      "path": "/repos/{owner}/{repo}/pulls/{pr_number}/files?per_page=100&page={page}",
      "credential": "reader installation token",
      "permissions": [
        "pull_requests:read"
      ],
      "trigger": "Carry-forward only.",
      "fields": [
        "[].filename",
        "[].previous_filename"
      ],
      "binding": "Bound PR; record both old and new rename paths.",
      "pagination": "rest_array_all_pages_with_strict_3000_file_cap"
    },
    {
      "id": "R13",
      "method": "GET",
      "path": "/repos/{owner}/{repo}/pulls/{pr_number}",
      "credential": "reader installation token",
      "permissions": [
        "pull_requests:read"
      ],
      "trigger": "Authenticate bound PR metadata; during carry-forward obtain candidate merge_commit_sha.",
      "fields": [
        "id",
        "node_id",
        "number",
        "state",
        "draft",
        "merged",
        "head.ref",
        "head.sha",
        "head.repo.id",
        "head.repo.node_id",
        "base.ref",
        "base.repo.id",
        "base.repo.node_id",
        "merge_commit_sha"
      ],
      "binding": "Bound PR number and immutable id/node_id; base.repo and head.repo must both be non-null objects with id/node_id equal to the expected base repository. Different-repository forks and null/missing head.repo (including a deleted fork) are explicit additional refusals. Head SHA and base ref must be exact. merge_commit_sha is only a candidate until parents and CI are authenticated.",
      "pagination": "none",
      "api_version": "2022-11-28 for the carry-forward merge_commit_sha read; do not change the global API version"
    },
    {
      "id": "R14",
      "method": "GET",
      "path": "/repos/{owner}/{repo}/git/commits/{authenticated_merge_sha}",
      "credential": "reader installation token",
      "permissions": [
        "contents:read"
      ],
      "trigger": "Carry-forward after R13 supplies a full merge SHA for the exact head.",
      "fields": [
        "sha",
        "parents[].sha"
      ],
      "binding": "Returned sha equals requested sha; ordered parents must equal [live_base_sha, reviewed_head_sha].",
      "pagination": "none"
    },
    {
      "id": "R15",
      "method": "GET",
      "path": "/repos/{owner}/{repo}/commits/{allowed_sha}/check-suites?per_page=1&page=1",
      "credential": "reader installation token",
      "permissions": [
        "checks:read"
      ],
      "trigger": "Immediately before each logical R10 head or merge-ref collection, and once after it to detect a changed suite count. No arbitrary SHA.",
      "fields": [
        "total_count",
        "check_suites[].id",
        "check_suites[].head_sha"
      ],
      "binding": "allowed_sha is R10 allowed_sha. Require an integer nonnegative total_count strictly below 1000; bool/missing/malformed count refuses. If the count differs before/after R10 or any head SHA contradicts the requested SHA, refuse. This is a count guard, not a full suite traversal.",
      "pagination": "intentionally_single_page_count_only; check_suites page is not used as complete run evidence",
      "scope_impact": "One additional fixed GET template, no new permission/file/entrypoint. The conservative >=1000 refusal is explicit and never permits partial evidence."
    }
  ],
  "allowed_readonly_graphql": {
    "status": "Fixed source-reviewed query shapes grounded in CLI source and public SDL; unexecuted. No introspection or feature-detection query is admitted.",
    "endpoint": "POST /graphql",
    "authorization": "reader installation token",
    "proposed_permissions": [
      "pull_requests:read",
      "contents:read",
      "checks:read",
      "statuses:read",
      "metadata:read"
    ],
    "request_envelope": "Exactly one literal query template, its fixed operationName and its exact variable-key set. No mutation, fragments supplied by caller, aliases added by caller, extra operation, introspection, arbitrary node traversal or query interpolation.",
    "operations": [
      {
        "id": "Q01",
        "operation_name": "VerifiedGatePull",
        "variables": {
          "owner": "exact bound owner",
          "name": "exact bound repo",
          "number": "exact bound positive PR number"
        },
        "query": "query VerifiedGatePull($owner: String!, $name: String!, $number: Int!) { repository(owner: $owner, name: $name) { id nameWithOwner pullRequest(number: $number) { id number state isDraft headRefName headRefOid baseRefName mergeable reviewDecision } } }",
        "consumed_outputs": [
          "Exact repository and PR identities",
          "state/mergeable/headRefOid/baseRefName/reviewDecision currently supplied by gh pr view"
        ],
        "pagination": "none",
        "null_normalization": "Require reviewDecision key. In successful complete response with no GraphQL errors, explicit null maps to empty string to match gh ReviewDecision string zero value. APPROVED passes the existing review gate; REVIEW_REQUIRED and CHANGES_REQUESTED refuse. Missing, unknown and errors refuse."
      },
      {
        "id": "Q02",
        "operation_name": "VerifiedGateChecks",
        "variables": {
          "id": "the exact authenticated PR node id",
          "after": "null initially, then previous authenticated advancing endCursor only"
        },
        "query": "query VerifiedGateChecks($id: ID!, $after: String) { node(id: $id) { __typename ... on PullRequest { id number repository { id nameWithOwner } headRefOid baseRefName commits(last: 1) { nodes { commit { oid statusCheckRollup { contexts(first: 100, after: $after) { totalCount pageInfo { hasNextPage endCursor } nodes { __typename ... on StatusContext { id context state createdAt } ... on CheckRun { id name status conclusion startedAt checkSuite { id } } } } } } } } } } }",
        "consumed_outputs": [
          "The bound PR last commit rollup, authenticated by commit.oid == reviewed_head_sha.",
          "CheckRun name/status/conclusion/startedAt/checkSuite.id and StatusContext context/state for the amended gh normalization (task 0121).",
          "Independent REST R10 producer map remains separate and must never be narrowed to the rollup winner."
        ],
        "pagination": "graphql_contexts_all_pages"
      }
    ],
    "response_rules": [
      "Reject any GraphQL errors even with partial data; require exact repository/PR/last-commit identities on every page and final target recheck.",
      "Require expected key presence and schema types. An explicit nullable value is distinguished from a missing key or access error. Every CheckRun must carry a nonempty checkSuite.id; a missing or null checkSuite or id refuses, with no fallback key.",
      "Collect every raw page before normalization. Preserve raw ids/count for pagination checks; then apply the pinned normalization once across all pages. Every resulting observation remains visible to the canonical evaluator.",
      "Unknown enums/union cases, conflicting max-time duplicate winners and unprovable check-suite identity refuse rather than guessing a passing winner.",
      "Null rollup/empty contexts cannot satisfy the existing mandatory nonempty-check condition. Null reviewDecision handling is exactly Q01 null_normalization.",
      "CheckRun.checkSuite.id is required; no runtime feature-detection fallback that silently omits it is admitted."
    ],
    "normalization_evidence": {
      "immutable_source": "https://github.com/cli/cli/blob/b62671151b7c98852b7023dd672f5092d1c9dab0/pkg/cmd/pr/checks/aggregate.go",
      "sha256": "8c4b5ebc7926585cd712fb34e82cc476c53163728052f00c94b34d45a0b64a26",
      "selection": "RequiredStatusCheckRollupGraphQL uses PR commits(last:1), all contexts pages. No --required flag is used by the toolkit gate, so IsRequired never filters these observations.",
      "deduplication": {
        "sort": "Descending StartedAt using Go sort.Slice (not stable on equal times).",
        "check_run_key": "Amended by task 0121: the tuple (CheckRun.name, checkSuite.id); keep the latest StartedAt. gh keys on name/workflow.name/workflowRun.event, which the six-read token cannot see. One check suite belongs to exactly one workflow run and rerun attempts stay in their run's suite, so every gh winner is also a per-suite winner: the kept set is a superset of gh's and the gate is at least as strict. A failing check is never hidden by a later check of the same name in another workflow.",
        "status_context_key": "context, in a separate namespace. Real StatusContext query supplies createdAt but not startedAt; CheckContext.CreatedAt is not used by eliminateDuplicates, so StartedAt is zero. Do not invent latest-createdAt selection.",
        "conservative_explicit_refusals": "If contenders at the maximum StartedAt for one dedup key have different resulting gate buckets, refuse ambiguity rather than depend on unstable Go ordering. Identical name/bucket contenders may collapse; strictly older runs in the same suite are removed as gh does. Separate runs of one workflow and event on the same head stay separate observations, so an older non-passing required run refuses where gh would keep only the newest (0 such groups in 1000 multi-agentic pull_request/push runs, 2026-11-02). These are documented additional refusals, not claimed exact gh behavior."
      },
      "state_choice": "Use StatusContext.state when nonempty. Otherwise a CheckRun with status COMPLETED uses conclusion; other CheckRun states use status. name is CheckRun.name, falling back to StatusContext.context.",
      "bucket_mapping": {
        "pass": [
          "SUCCESS"
        ],
        "skipping": [
          "SKIPPED",
          "NEUTRAL"
        ],
        "fail": [
          "ERROR",
          "FAILURE",
          "TIMED_OUT",
          "ACTION_REQUIRED"
        ],
        "cancel": [
          "CANCELLED"
        ],
        "pending": [
          "EXPECTED",
          "REQUESTED",
          "WAITING",
          "QUEUED",
          "PENDING",
          "IN_PROGRESS",
          "STALE",
          "STARTUP_FAILURE",
          "empty conclusion when COMPLETED"
        ]
      },
      "unknown_state": "gh defaults unknown states to pending; reader instead refuses schema-unknown enums. This is conservative and may reject advisory unknowns; it can never promote them to pass.",
      "no_wrong_helper": "Do not use queries_pr.go summary helpers that classify NEUTRAL/SKIPPED as success; pr checks aggregate.go supplies the gate buckets.",
      "review_null": "CLI PullRequest.ReviewDecision is a Go string; nullable GraphQL null leaves its empty zero value. The new path requires key presence and a complete error-free response before applying that normalization.",
      "producer_rule": "R10 still records all selected REST App producers for each name independently of rollup dedup. A foreign producer cannot disappear merely because its rollup entry was older."
    }
  },
  "credential_lifecycle_exceptions": [
    {
      "method": "POST",
      "path": "/app/installations/{reader_installation_id}/access_tokens",
      "authorization": "reader App JWT",
      "body": "Exactly repository_ids:[expected repository_id] plus the final fixed read permission mapping. No all-repository token, supplied bearer fallback or arbitrary additional permission.",
      "count": "At most once per reader instance; no automatic refresh or mint retry.",
      "response": "Retain any returned usable token before validating expiry, exact permissions, one repository and immutable repository identity, so a rejected envelope can still be revoked.",
      "uncertainty": "A mint send attempt always enters the private finally cleanup path, including a lost or rejected response. Retain any usable returned token before envelope validation. With no recoverable token value, revocation cannot be addressed: report cleanup uncertain and never fabricate a token, retry mint, or claim successful revocation."
    },
    {
      "method": "DELETE",
      "path": "/installation/token",
      "authorization": "exact token minted by this instance",
      "body": null,
      "count": "In a finally entered after any mint send attempt, issue exactly one automatic DELETE if a usable minted token was captured, whether evidence succeeds or fails, including validation, page/item/request/byte/wall-time limits. With no usable token after an attempted mint, report cleanup uncertainty instead of issuing an unauthenticated or guessed-token request. No revoke retry or repository mutation.",
      "result": "Record cleanup completed/failed/uncertain separately from evidence/gate outcome. A failed evidence read remains failed after successful cleanup; cleanup failure or uncertainty cannot become operational success. Tests exhaust request, page/item, byte and wall-time budgets after a captured mint and still observe the one bounded DELETE; also test malformed mint with captured token, lost mint response without a token, and revoke failure/timeout.",
      "budget": "Revocation is outside the 256-request, 32MiB aggregate-response and 120-second reader evidence budgets, so their exhaustion cannot suppress cleanup. The single revoke attempt retains its own 15-second total request deadline, 1MiB response bound, same restricted sender and fixed DELETE route. Keep the sender alive through finally and retire it afterward. A cleanup exception never erases the primary evidence failure."
    }
  ],
  "pagination_and_resource_bounds": {
    "proposed_finite_reader_limits": {
      "page_size": 100,
      "max_pages_per_collection": 100,
      "max_items_per_collection": 10000,
      "max_requests_total": 256,
      "max_response_bytes_per_request": 1048576,
      "max_response_bytes_total": 33554432,
      "max_request_seconds": 15,
      "max_reader_wall_seconds": 120
    },
    "limit_semantics": "New aggregate bounds may reject exceptionally large otherwise-readable histories; they must be explicit documented resource refusals and can never turn a truncated collection into a successful empty/partial history. These aggregate limits govern authentication/mint/evidence work, never the mandatory finally cleanup attempt; that attempt has its own fixed per-request limits as specified above.",
    "rest": [
      "Expose validated response headers from the bounded transport; current _send_json returns JSON only, so pagination must not pretend Link metadata is already available.",
      "Validate Link origin, route identity, fixed query and advancing page number. A /repositories/{expected immutable repository_id}/... alias is valid metadata only when suffix exactly matches the current bound resource. Reconstruct the next URL from the fixed canonical /repos/{owner}/{repo}/... builder; never send the Link URL directly. Reject foreign ids/routes, added filters, cycles or conflicting relations.",
      "Require expected shape and retain every raw page; apply only the explicitly documented gh rollup normalization after GraphQL collection. REST producer and merge-ref run entries are never deduplicated by name.",
      "A missing next link is terminal only under the verified endpoint contract. Where total_count exists, validate completeness and consistency; mismatch or changing/unprovable pagination refuses.",
      "Official pagination docs say Link may be absent when all results fit on one page. Absence of rel=next terminates only a valid fixed endpoint collection; reject count mismatches and the independent check-suite cap. Do not treat last-page absence as proof beyond a documented server cap.",
      "Preserve strict compare/file caps instead of treating further pagination as permission to relax carry-forward proof.",
      "Check-runs filter defaults to latest. R15 count must remain below 1000 and unchanged around the collection. At/above 1000, refuse instead of adding suite traversal endpoints or asserting all producers were seen.",
      "R11 explicitly requests per_page=100&page=1. Require total_commits <=100 and len(commits)==total_commits plus existing source caps; never rely on a requested 250 being honored."
    ],
    "graphql": [
      "Fixed first=100; hasNextPage must be boolean, endCursor must advance when true, and each cursor is used at most once.",
      "Require totalCount and connection identity to remain consistent across pages; reject missing/duplicate nodes or unexplained count mismatch.",
      "All pages bind exact PR and its last-commit oid == reviewed head. Require identity checks on each page and a final head/base check. Pagination cannot make multi-request reads atomic.",
      "GraphQL errors, null or partial data, page/item/deadline exhaustion and token expiry are unreadable evidence, not an empty check list."
    ]
  },
  "preservation_cases": [
    {
      "id": "P01",
      "case": "Canonical PASS discovery",
      "must_preserve": "Only current trusted Coordinator carriers with exactly one canonical PASS for work object and executing reviewer enter ranking; highest immutable comment id wins. Invalid/edited selected carrier never falls back to older PASS."
    },
    {
      "id": "P02",
      "case": "Carrier identity and exact tuple",
      "must_preserve": "Exact durable html_url and issue_url, server timestamp, unedited carrier, full head/base/ref, bound author/reviewer, independent roles, hidden/malformed/duplicate canonical text refusal."
    },
    {
      "id": "P03",
      "case": "Reviewer authentication",
      "must_preserve": "Bounded App proof for existing claude/codex reviewer runtime; executing runtime equals carrier reviewer and differs from author. Coordinator publisher alone proves neither independence nor runtime identity."
    },
    {
      "id": "P04",
      "case": "Declared gates",
      "must_preserve": "Primary GitHub history, numeric-id ordering, first declarer ownership, single-use generation ids, own-runtime clear only; malformed or edited authenticated relevant carriers fail; spoofed untrusted carriers cannot create a gate or cause authenticated-edit denial."
    },
    {
      "id": "P05",
      "case": "Presentation/refusal grammar",
      "must_preserve": "Canonical positive decisions remain strict while hidden/noisy/Unicode/rendered malformed vetoes cannot disappear. Preserve all existing parser fixtures and mutation proof; do not reimplement weaker parsing in reader. The sole positive path is merge_gate_reading with the explicit reader dependency followed by evaluate_gate_readings; pure evaluator output alone grants no authority."
    },
    {
      "id": "P06",
      "case": "Later BLOCKs",
      "must_preserve": "All pages, no timestamp since filter, same-second ids greater than PASS seen, carrier excluded; valid independent third reviewer can block; reviewer/principal objections are refusal-only and cannot mint PASS; edited trusted later prose also refuses unknown history."
    },
    {
      "id": "P07",
      "case": "Primary-history limitation",
      "must_preserve": "Comment deletion/text removal and read/effect TOCTOU remain unresolved. Empty authenticated history is primary-source zero, not proof that a gate was never declared. No local marker or new append-only authority invented."
    },
    {
      "id": "P08",
      "case": "Exact target and freshness",
      "must_preserve": "Preserve full exact head and base ref, authenticated live base tip rather than frozen PR base oid, reader-owned read_at freshness of 0..300 seconds and verdict timestamp not later than read_at. Capture read_at immediately after the final successful primary evidence read, including final PR/head/base rechecks, before token cleanup; never at reader creation or first request, and never refresh it with cleanup completion. Failed or incomplete evidence gets no successful snapshot timestamp. Immutable target identity, nondraft/same-repository head and default protected base are explicitly listed additional new-reader refusals, not assertions of legacy behavior."
    },
    {
      "id": "P09",
      "case": "Policy union",
      "must_preserve": "Read classic and applicable rulesets; rulesets-only protected branches remain supported. Protected/protection.enabled malformed is unknown; 404/403 is never no policy; bare context names cannot erase producer binding."
    },
    {
      "id": "P10",
      "case": "Unknown rule obligations",
      "must_preserve": "Only current explicit _CHECK_IRRELEVANT_RULE_TYPES can be skipped. Required workflows/code-scanning/deployments/merge-queue and unknown/missing discriminators refuse the complete contract."
    },
    {
      "id": "P11",
      "case": "Head checks",
      "must_preserve": "Nonempty normalized current rollup following pinned gh selection/dedup. Every normalized observation of each required name must pass; multiple workflows/events with the same required name all remain scored. Missing/cancelled/skipped/pending/failing required observations refuse. Advisory failures are ignored only with complete nonempty required contract. Verified empty contract requires every normalized current observation pass."
    },
    {
      "id": "P12",
      "case": "Producer binding",
      "must_preserve": "Every observed producer for bound required name must be the real integer App id; bool, unknown, missing, extra/wrong producer refuses. Unbound requirement keeps existing semantics. Status-only name absent from run-producer map cannot satisfy a bound requirement. Preserve the REST latest filter and all of its returned producer entries; never filter producer attribution down to dedup winners."
    },
    {
      "id": "P13",
      "case": "Carry-forward trigger",
      "must_preserve": "Read carry-forward only on base-SHA movement with exact original head/base branch. No proof needed when base unchanged; never use proof to excuse head or base-ref movement."
    },
    {
      "id": "P14",
      "case": "Carry-forward history/paths",
      "must_preserve": "Strictly ahead base, full nonempty ordered commit span ending at live base, below compare caps; complete nonempty PR path list below cap; include both sides of rename; no overlap; unreadable/capped data stays None/refusal."
    },
    {
      "id": "P15",
      "case": "Carry-forward tested merge",
      "must_preserve": "Full merge SHA from bound PR response with exact head; authenticated commit ordered parents exactly [live_base,reviewed_head]; complete nonempty merge-ref check runs. Required names all completed/success and bound App producers; empty verified requirements means every merge run completed/success."
    },
    {
      "id": "P16",
      "case": "Carry-forward veto span",
      "must_preserve": "Scan later BLOCKs against reviewed base, every intermediate base, and live base; missing middle denies carry-forward. Preserve normal unchanged-base BLOCK behavior."
    },
    {
      "id": "P17",
      "case": "Transport identity/limits",
      "must_preserve": "Reject foreign URLs, redirects, unexpected methods/query text, over-size/slow/malformed/partial responses, incomplete pagination, credential identity/scope/expiry mismatch; failures cannot default to empty history/policy/checks."
    },
    {
      "id": "P18",
      "case": "No hidden authority mode",
      "must_preserve": "Reader adds no human-approval mode, integration route, service merge, generic gh command, user bearer input or governance activation. Legacy behavior and full human-approval regressions remain unchanged outside the new path."
    },
    {
      "id": "P19",
      "case": "Pinned CLI normalization",
      "must_preserve": "PR last-commit rollup; all pages then name/check-suite dedup by startedAt; separate StatusContext namespace; exact pass/skipping/fail/cancel/pending mapping. Old cancelled/new success and inverse in one suite, the same name in different suites, neutral/skipped required/advisory, empty rollup, suite identity null/missing/empty, cross-page duplicates and ambiguous equal-time winners are explicit fixtures. Source Q01/Q02 equal the text here and parse as GraphQL."
    },
    {
      "id": "P20",
      "case": "Hidden REST cap",
      "must_preserve": "Suite count 999 is eligible, 1000/1001 refuses; missing/bool/negative/changed count refuses. No apparently complete capped R10 page can establish complete producer or carry-forward evidence."
    },
    {
      "id": "P21",
      "case": "Nullable reviewDecision and partial GraphQL",
      "must_preserve": "Explicit null with complete authenticated data maps to empty string; missing key, errors with data, denied fields and unknown enum refuse. APPROVED allowed; CHANGES_REQUESTED/REVIEW_REQUIRED refused. No null-to-empty blanket coercion."
    },
    {
      "id": "P22",
      "case": "Canonical pagination reconstruction",
      "must_preserve": "Accept only an expected repository-id alias in next-link metadata and reconstruct the canonical bound route. Foreign id/origin/suffix, extra filters, duplicate links, loops, count drift and truncated pages refuse."
    },
    {
      "id": "P23",
      "case": "Documented compare page maximum",
      "must_preserve": "Complete 1..100-commit ahead spans can be evaluated; total 101..249 now explicitly refuses as unavailable from the one supported page; >=250 still refuses. Any length mismatch or >=300 files refuses. No server-clamping assumption or extra compare pagination."
    }
  ],
  "operational_acceptance_U03": {
    "id": "U03",
    "stage": "Before operational/native acceptance; not an implementation-source completion condition. Parent must review and approve this fixed proposal before any registration or claim.",
    "fact": "An explicitly identified App installation can issue the exact six-read one-repository token and provide complete Q01/Q02 fields and REST target/policy/carry-forward data.",
    "why_not_static": "Official GitHub guidance expressly requires testing GraphQL queries with the App; SDL lacks per-field permission guarantees. This review did not access keys, grants or live target records.",
    "minimal_closure": "Using separately authorized credentials, authenticate App/installation/repository; record exact token scope without secrets; execute these literal Q01/Q02 queries under the six-read profile against representative checks/statuses and workflow metadata, plus fixed REST reads including classic/rulesets-only policy and narrow-version merge_commit_sha. Verify nulls/field visibility, complete pages and revoke. Any needed additional grant or query change requires explicit reviewed scope; no automatic permission expansion.",
    "not_a_new_claim": "No existing App grant, live success or native readiness is inferred from public source or public anonymous endpoint success.",
    "observed_2026_11_02": "Codex, under the six-read token on TobiasEdman/example-consumer#10: the released Q02 fails to parse, and once balanced, checkSuite.workflowRun is FORBIDDEN for every check (example-consumer#10 issuecomment-6586783762). Claude, same token and target with the amended Q02: 14 of 14 CheckRuns return checkSuite.id across 3 suites, no errors, complete pages, token revoked (task 0121 evidence suite-id-visibility.json). The remaining REST reads are not covered by these observations."
  },
  "permission_boundary": "Keep the exact profile. No silent Actions-read addition, no write grant, no human token/gh fallback. If the query needs another grant, obtain a reviewed registration correction before claim or a separately scoped successor after claim.",
  "limits": [
    "No actual grants or successful live reader invocation established.",
    "The pure evaluator's allowed result is not independent authority.",
    "Fixed App-authenticated reads do not make multiple GitHub reads atomic and do not solve mutable/deleted comment history.",
    "The future native PR merge endpoint remains head-pinned only, not atomic expected-base CAS. This reader does not add service authority or merge capability.",
    "Public GraphQL schema proves field existence/nullability, not App field visibility. The six-read profile is fixed and fail-closed, not statically certified sufficient. Check-suite identity gaps cannot be hidden with empty strings.",
    "gh equal-time dedup selection is unstable; this proposal intentionally refuses conflicting winner buckets. It does not falsely claim byte-for-byte parity on those ambiguous inputs."
  ],
  "evidence": {
    "cli_version": "v2.89.0",
    "cli_commit": "b62671151b7c98852b7023dd672f5092d1c9dab0",
    "rest_openapi_commit": "7dee0622aeecf9df3c5060ca28c7a57ee5007804",
    "graphql_schema_sha256": "2e1ddaaa59fcc4f427cfc63b8add318b5268e386b80984eb9fe939204857bc1a",
    "note": "These references explain the normative rules reproduced above. No local OUT path or public document re-download is required to reconstruct the source behavior. The public GraphQL SDL has no advertised immutable upstream revision and does not prove field visibility.",
    "primary_sources": [
      {
        "url": "https://docs.github.com/public/fpt/schema.docs.graphql",
        "sha256": "2e1ddaaa59fcc4f427cfc63b8add318b5268e386b80984eb9fe939204857bc1a"
      },
      {
        "url": "https://raw.githubusercontent.com/cli/cli/b62671151b7c98852b7023dd672f5092d1c9dab0/pkg/cmd/pr/checks/aggregate.go",
        "sha256": "8c4b5ebc7926585cd712fb34e82cc476c53163728052f00c94b34d45a0b64a26"
      },
      {
        "url": "https://raw.githubusercontent.com/cli/cli/b62671151b7c98852b7023dd672f5092d1c9dab0/api/query_builder.go",
        "sha256": "5ac5c46fa0c51fb6f739acaa8d04126f1234284b854b59a5487ebf50610683bd"
      },
      {
        "url": "https://raw.githubusercontent.com/cli/cli/b62671151b7c98852b7023dd672f5092d1c9dab0/pkg/cmd/pr/checks/checks.go",
        "sha256": "bd01d8caf55cdb8ec3a4475793a230739cbce0a00babb2687aa8e5bd8acf4602"
      },
      {
        "url": "https://raw.githubusercontent.com/cli/cli/b62671151b7c98852b7023dd672f5092d1c9dab0/api/queries_pr.go",
        "sha256": "b05e7df62cf7f4a639588f1864d1d33e19734b4115ffb5427a96a0380a68271c"
      },
      {
        "url": "https://raw.githubusercontent.com/github/rest-api-description/7dee0622aeecf9df3c5060ca28c7a57ee5007804/descriptions/api.github.com/api.github.com.json",
        "sha256": "ba5ddc1eeeede9f3858abd96325359891f38a2bd8e20fd111abf4230741db194"
      },
      {
        "url": "https://docs.github.com/en/apps/creating-github-apps/registering-a-github-app/choosing-permissions-for-a-github-app",
        "sha256": "6fd1302e2cfca8a6f50127f416aba0ff79c699f2da704ebc142268f2a615e1b9"
      }
    ]
  },
  "reader_transport_network_environment": {
    "normative_requirement": "The reader must use the existing bounded HTTPS transport with an explicit instance-scoped mode that inherits no caller proxy or CA environment. Add the strictly boolean immutable constructor option inherit_network_environment=True to BoundedGitHubSender and UrllibHTTPTransport. True preserves existing defaults. This reader always passes False for every production HTTP operation, including reviewer/read App identity, installation authentication, token mint, evidence reads, final rechecks and revoke. False launches the same bounded helper using the sole literal private startup flag --no-network-environment, excludes case-insensitive proxy variables and SSL_CERT_FILE/SSL_CERT_DIR from its child environment, and constructs its opener with ProxyHandler({}). Preserve redirect refusal, standard platform TLS certificate/hostname verification, total deadlines, bounded IPC/response bytes and helper retirement. Do not mutate global environment/openers, add an alternative HTTP client, accept an arbitrary child environment, add per-request network-policy selection, expand helper argument grammar beyond the existing form and the sole --no-network-environment form, introduce a route/grant/launcher, or relax TLS verification. Test interleaved default/restricted instances and demonstrate that ambient proxy and CA overrides cannot affect the reader while existing callers retain their defaults. Discriminating proxy tests explicitly clear or override the test suite\u2019s autouse NO_PROXY/no_proxy=* fixture so that the default mode actually uses the synthetic proxy and the restricted mode demonstrably does not.",
    "constructor_option": "inherit_network_environment",
    "type": "strict boolean, immutable per instance",
    "legacy_default": true,
    "required_reader_value": false,
    "private_helper_flag": "--no-network-environment",
    "child_environment_exclusions": "Every case-insensitive *_proxy variable, plus case-insensitive SSL_CERT_FILE and SSL_CERT_DIR; no arbitrary caller child-environment parameter.",
    "opener": "Explicit per-helper ProxyHandler({}) in restricted mode; retain _NoRedirects and standard platform TLS certificate/hostname verification.",
    "allowed_helper_argv": [
      "script fd owner_pid",
      "script fd owner_pid --no-network-environment"
    ],
    "all_other_helper_argv": "Reject duplicates, unknown flags and extra/missing arguments before serving requests.",
    "preserved_protocol": "No per-request IPC schema or network-policy selector changes; preserve total deadlines, bounded bytes, private helper ownership and retirement.",
    "coverage": "Every reader production HTTP operation, including App authentication, installation authentication, token mint, evidence, final rechecks and revoke.",
    "companion_paths": [
      "src/agentic_task/remote.py",
      "src/agentic_task/http_worker.py",
      "tests/test_http_deadlines.py"
    ],
    "nonvacuous_tests": "Clear both autouse NO_PROXY/no_proxy wildcards; prove default mode contacts a synthetic local proxy while restricted mode reaches the local target with zero proxy hits. Prove ambient private-CA overrides are honored only by default mode, preserve hostname verification, interleave instances and retain task0058 PID publication and deadline/cleanup regressions.",
    "trust_boundary": "The proven dependency is caller proxy and SSL_CERT_FILE/SSL_CERT_DIR inheritance. Retain ordinary platform trust roots and certificate/hostname verification; do not add a CA store policy, certificate pinning or OS-trust redesign."
  },
  "admitted_additional_target_refusals": {
    "applicability": "Only the new explicitly injected reader path; legacy integration and human-approval behavior remain unchanged.",
    "base": "Require the intended base to equal R03 default_branch and require R04 protected to be true. Legacy _required_contexts can accept verified protected=false and an empty policy contract; this new-reader restriction is intentional, not preservation of that behavior.",
    "pull": "Require an open, nondraft, unmerged PR with exact expected immutable PR/repository identities. Both head.repo and base.repo must be present and equal the expected repository ids. Reject forks, missing/null head.repo and mismatched identities before positive evaluation.",
    "policy": "A protected base may still have a verified empty required-check contract; preserve the canonical rule requiring every normalized observed check to pass in that case. Rulesets-only protected bases remain supported. Do not convert unreadable policy into an empty contract.",
    "tests": "Distinguish protected nondefault, default unprotected, different-repository fork, deleted-fork null head.repo and missing/malformed identities from a valid same-repository default protected base. Prove legacy paths retain their prior behavior."
  },
  "canonical_positive_path": "The only positive gate path is existing merge_gate_reading with an explicit instance-scoped reader dependency, then existing evaluate_gate_readings over the internally authenticated verdict and snapshot. Inject the same reader into canonical PASS discovery, durable-carrier verification, authenticated GATE replay and snapshot construction. Preserve those parsers and the evaluator; do not add a parallel evaluator, direct reader.allow method, global monkeypatch or caller-supplied positive snapshot. A direct call to the pure evaluator alone grants no authority.",
  "evidence_read_timing": {
    "read_at": "Reader-owned UTC timestamp immediately after the last successful evidence read and final tuple rechecks, before cleanup; preserve the existing evaluator 0..300-second bound. Cleanup consumes no evidence budget and cannot refresh this stamp.",
    "comment_collections": "Use three separate complete bounded R07 collections in canonical order: PASS discovery; authenticated GATE replay after selected R08 carrier verification; later-BLOCK scanning during the snapshot after check-rollup reads. Do not share one R07 collection across these phases. Within the later-BLOCK phase, one complete collection serves all authenticated spanned base SHAs. Every phase counts toward the same finite evidence budgets and incomplete collection refuses.",
    "carrier": "R08 independently verifies the selected immutable carrier and its exact body before positive evaluation. A later collection must not silently select a different PASS to rescue the originally selected invalid carrier.",
    "limitations": "Separate reads and final tuple rechecks do not make GitHub history atomic, preserve deleted comments, or close the read/effect race. Preserve P07; do not invent a durable ledger authority.",
    "tests": "Record a deterministic clock and distinct phase response envelopes; assert late/same-second BLOCK appears in the later collection, discovery cache is not reused for gates or BLOCKs, and read_at is taken after final evidence but before cleanup. A 120-second evidence span must not start with a pre-aged read_at."
  }
}
```

Implementation documentation may be appended after this specification. The task
GoalContract binds the immutable registration blob; later candidate documentation
does not replace or expand those admitted semantics.

## Library use and source verification

`agentic_task.review_gate_reader.VerifiedGateReader` implements the source-only
reader. Construct a frozen `ReviewTarget` with the expected repository and pull
request IDs, node IDs, reviewed head, and intended base. Supply frozen
`AppIdentity` values containing explicit reviewer/read App identities and PEM
bytes, the reviewer runtime, and the read installation ID. The library neither
locates credentials nor accepts a pre-issued bearer or a generic API operation.

Use the existing canonical entrypoint:

```python
allowed, failures, snapshot = merge_gate_reading(None, None, reader=reader)
```

The entrypoint selects the canonical PASS from primary comments, authenticates
its selected carrier, replays a separate fresh gate collection, builds the
snapshot from fixed primary reads, and calls the existing evaluator. A reader
is single-use. It retires its bounded sender after one cleanup attempt and
exposes `cleanup_status` separately from the evidence result. A captured token
is revoked even when an evidence limit or mint-envelope validation fails.
A lost mint with no captured token remains cleanup-uncertain. Failed or
uncertain cleanup cannot return an allowed result.

Production constructs `BoundedGitHubSender(inherit_network_environment=False)`
for the entire reader lifetime. Existing transport callers retain the default
`True`; the private helper flag changes only that instance's proxy/CA inheritance.
The reader has no CLI, launcher, publication method, merge operation or
human-approval mode. Existing gate calls without a reader retain their prior
behavior.

The snapshot scores the final authenticated Q01 mergeability and review
decision. `finish(expected_base)` returns that normalized pull view together
with the evidence timestamp to the canonical snapshot builder; the existing
evaluator remains the only positive gate path. The restricted HTTP helper
refuses repeated `Link` fields before mapping normalization can erase them.
The default helper behavior and bounded IPC envelope are unchanged.
Each REST collection retains any advertised last page and refuses changing
or contradictory relations, including premature termination without a next
link. Pagination state is local to that collection, so fresh comment phases
remain independent.

After complete evidence collection and successful cleanup,
`reader.selected_verdict` returns a detached copy of the selected parsed
verdict, including its durable carrier reference. It raises `ProtocolError`
before completion or after incomplete evidence or failed cleanup. This
property is evidence only: a fully collected CI-refused snapshot can still
expose its selected verdict. Callers must require `allowed is True` from the
same reader's `merge_gate_reading` result; property access grants no authority.

`tests/test_review_gate_reader.py` uses real App signing, fixed synthetic HTTP
responses, and the canonical parser and evaluator. Transport tests use isolated
loopback proxy/TLS fixtures. This is source evidence: no App provisioning,
actual six-read issuance, live GraphQL visibility, installed release acceptance
or merge authority follows from it. U03 remains downstream operational work.
Separate reads do not make history atomic or detect deleted comments.
The normative meaning remains pinned to the admitted Git blob above; these
usage notes do not replace that immutable specification.
