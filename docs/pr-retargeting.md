# Change a stacked pull request's base

`PullRetargetTransport` provides the missing base-only operation for a stacked
pull request whose parent has landed. It uses a separate GitHub App profile:
`contents:read`, `metadata:read`, and `pull_requests:write`. It does not change
the existing comment or integration transports, install credentials, or grant
review or merge authority.

The caller supplies a `PullRetargetTarget` with the existing authenticated
repository, PR, App, installation and bot identifiers; the expected head ref
and SHA; the old base ref and live SHA; and `new_base_ref` / `new_base_sha`.
Both branches must be in the same repository. The destination must be a
distinct, existing protected branch. Fork PRs are refused.

After `open_publisher()`, `retarget()` reads the bound PR, both live refs and
destination branch protection. It sends at most one request:

```text
PATCH /repos/{owner}/{repo}/pulls/{number}
{"base": "the-bound-destination"}
```

The response and an independent GET must identify the same open PR and head,
with the requested new base. The live destination SHA and protection are
checked again. The success result records observed state, not attribution of
a concurrent matching change. The caller must always call `close_publisher()`
and record its `cleanup_state` independently from the operation outcome.

GitHub's [update endpoint](https://docs.github.com/en/rest/pulls/pulls#update-a-pull-request)
supports installation tokens with pull-request write permission. It has no
head/base compare-and-swap parameter. These before/after checks therefore do
not provide atomic exclusion against another actor. Once `patch_attempted`
is true, an error means the effect may have happened. Preserve the receipt,
inspect the current PR and refs, and never repeat the mutation automatically.
`observed_base_ref` is only a reconciliation hint from the PATCH response.

Retargeting invalidates any review bound to the old base. It does not certify
the diff, preserve an approval, or guarantee that CI starts. In this repository
the caller first prepares the refreshed source, retargets, then publishes a
new head to trigger the workflow restricted to PRs targeting `main`, and asks
for independent review on the new exact tuple. That orchestration remains the
caller's responsibility; this library operation does not push or merge.
