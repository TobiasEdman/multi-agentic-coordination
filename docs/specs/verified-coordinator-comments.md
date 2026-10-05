# Verified Coordinator PR comments

This describes an unreleased operator capability. Releases through 0.7.2 do not
provide it. The candidate source, tests and template declaration do not constitute
an approved installable release.

## Authority and scope

`agentic-coordinator-comment` runs only through the verified **operator** profile.
The coordination profile does not receive the App key or signer dependencies.
The operator authorizes the exact intent and body bytes. Coordinator `VERDICT`
comments carry authority in the existing comms protocol; this command does not
evaluate the verdict, authenticate its asserted reviewer runtime, or establish
independence. Those require the invoking reviewer's separate evidence.

The command cannot create PRs, publish ordinary issue comments, approve reviews,
write checks or Git refs, or merge. Fork PRs are excluded in this first version.
The expected base name is operator-approved; the publisher does not certify
branch protection. The merge gate remains responsible for current merge policy.

## Invocation contract

After the normal verified-launcher bindings, use the dedicated entry point:

```text
agentic-coordinator-comment -- publish
  --repo /absolute/repository
  --intent-file /absolute/operator-data/intent.json
  --intent-sha256 <SHA-256 of the exact intent file bytes>
  --body-file /absolute/operator-data/comment.md
  --key-file /absolute/separate-credentials/coordinator.pem
```

The actual shell invocation puts these arguments on one command line or uses
shell continuations. The grammar rejects duplicate/unknown options, abbreviations,
extra positionals, mixed help/operation arguments and a different repository.
Help alone performs no authentication or publication.

Intent JSON has exactly these fields, with no duplicate keys:

| Fields | Contract |
| --- | --- |
| `schema_version` | String `1` |
| `remote` | Operator-selected HTTPS GitHub remote name, pinned by the approved intent digest |
| `owner`, `repository` | Expected remote owner/name |
| `repository_id`, `repository_node_id` | Immutable repository identity |
| `pr_number`, `pr_node_id` | Immutable PR identity |
| `head_ref`, `head_sha` | Expected branch and full lowercase 40-character SHA |
| `base_ref`, `base_sha` | Expected base branch and full current base SHA |
| `app_id`, `app_node_id`, `app_slug` | Expected Coordinator App identity |
| `installation_id` | Installation of that authenticated App |
| `bot_id`, `bot_node_id` | Expected immutable identity of `<app_slug>[bot]` |
| `body_sha256` | SHA-256 of the exact UTF-8 body bytes |

Inputs are expectations, not proof. The authenticated GitHub responses establish
their remote identities. The selected remote may be `origin` or another configured
remote; this command does not infer an independently canonical destination from
the checkout. The operator approves the remote name and complete target identity
in the exact intent digest. Adding a remote or editing the intent cannot substitute
a new target under an already approved digest.

Intent and body files may be inside the repository. Their location is not an
authorization boundary: the independently supplied intent digest binds all target
fields and the body digest, and the publisher uses the verified byte snapshot.
Same-user agents must not be treated as isolated merely by file ownership. Removing
or replacing digest verification would invalidate this contract; valid-JSON target
substitution tests must detect that change.

Body size is limited to 48,000 bytes; intent to 16 KiB;
key to 64 KiB. Empty/NUL body content is refused. Inputs must be regular, single-link,
operator-owned files reached without symlinks, writable ACLs or unsafe directory
components. The key requires mode 0600 in a mode-0700 directory, disjoint from
repository/Git storage, runtime, operator prefix, release root and input directories.
File metadata and descriptor identities are checked during reading. Snapshotted
body bytes are used for both POST and exact readback comparison.

## Authenticated boundary

Preflight uses JWT-authenticated `GET /app` and
`GET /app/installations/<expected-id>` to bind the App, installation and active
status. Minting selects exactly one repository ID and exactly these permissions:
`contents:read`, `issues:write`, `metadata:read`, `pull_requests:write`.
The PR write permission was explicitly approved after the former read-only PR
permission returned HTTP 403 on the observed live installation. GitHub's
reference lists issue write permission as an alternative, but the same mismatch
is reported in [rest-api-description#6994](https://github.com/github/rest-api-description/issues/6994).
This token capability is broader than the transport's callable operations:
the transport still denies PR creation, editing, reviews and merging.
The token envelope is validated, then fixed GETs resolve the App slug's bot and
immutable repository identity. No caller token, key environment variable, proxy
or Python import override is admitted by the launcher environment.

Only the dedicated transport methods can publish. Generic profile requests are
denied. Before the single POST, fixed PR and encoded
`git/ref/heads/<base>` GETs check the open PR, expected same-repository head and
current base commit. The PR response's potentially historical base OID is not
used as the live base. POST targets only the bound PR's issue-comment endpoint.
Its response and GET readback must agree on exact body, comment numeric/node ID,
API/HTML/issue URLs, bot identity and `performed_via_github_app` identity.

GitHub has no head-conditional comment POST. A branch can move between preflight
and publication, or after readback. Confirmation proves the exact historical
publication; `tuple_current` reports the observation during readback. It does not
replace fresh downstream review-tuple and merge-gate checks.

## Outcome and cleanup

One invocation makes at most one comment POST and one token mint, with no automatic
refresh or retry. The JSON receipt tracks publication separately from cleanup:

| `publication` | Meaning |
| --- | --- |
| `not_attempted` | This invocation did not begin a comment POST |
| `uncertain` | A POST may have happened, or requested observation was not confirmed |
| `confirmed` | Exact authenticated comment readback succeeded |

`cleanup` is `not_needed`, `completed`, `failed` or `uncertain`. A received token is
retained for bounded revocation even if its envelope is rejected. A lost mint
or revocation response is `uncertain`; an explicit authentication, permission,
missing-token or invalid-request rejection is `failed`. Process death can also
prevent revocation; token expiry remains the fallback. Revocation uses the same
bounded HTTP helper, which admits bodyless DELETE; endpoint and credential
authority remain enforced by the caller's transport profile.
Cleanup failure never turns confirmed publication into an instruction to retry.
Errors redact arbitrary library exception text. A confirmed result with failed
cleanup exits nonzero while retaining the confirmed comment receipt.

For an observed comment ID, replace `publish` with `observe` and add
`--comment-id <id>`, keeping the same approved intent/body/key inputs. Observation
never posts, and can confirm historical content after the head changes while
reporting `tuple_current:false`. If no trustworthy ID was received, investigate
the authenticated PR history; matching text alone does not prove which invocation
created a comment. Repeating `publish` is a new authorized operation and can create
a duplicate. There is no durable idempotency ledger in this capability.

## Release and rollout

The template's entry-point declarations change with the source contract, as with
the previous claim-authority entry point. Package hashes and all runtime inventories
must subsequently be regenerated through the documented release procedure, reviewed
at an exact clean commit, and verified across every supported platform/profile pair.
Publish a new immutable owner-approved release; never replace 0.7.2 assets.

Install fresh matching operator/coordination prefixes. Preserve contaminated old
prefixes as evidence. Migrate any historical placeholder lock only with verified
`init --apply`, retaining the existing installer manifest and machine-local receipt.
No source/PYTHONPATH execution, manual receipt edits or bytecode-check exemptions
constitute installed acceptance. The target repository's owner retains its PR
review, fresh gate and merge responsibilities.

API references: [authenticated GitHub App](https://docs.github.com/en/rest/apps/apps#get-the-authenticated-app),
[installation](https://docs.github.com/en/rest/apps/apps#get-an-installation-for-the-authenticated-app),
[comment readback](https://docs.github.com/en/rest/issues/comments#get-an-issue-comment).
