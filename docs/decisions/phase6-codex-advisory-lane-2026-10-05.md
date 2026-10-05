# Decision needed — wire the Codex advisory review lane

Prepared 2026-10-05 by Claude for Tobias. **Status: open.**

## The question

Should the advisory `Agent PR Review` workflow run a **Codex** lane beside the
Claude lane?

## What exists

`.github/workflows/agent-review.yml` is a matrix over lens × model with
placeholders for `codex` and `mistral`. Today `MODELS` is hard-coded to
`["claude"]` in `classify-pr.sh`, the credential gate tests only
`CLAUDE_CODE_OAUTH_TOKEN`, and the `review` job reports "skipping" because no
credential is configured. A green check there means *not run*, and the
workflow says so in its own warning.

## What wiring it needs

1. A repository secret `OPENAI_API_KEY` (Tobias; the agents never see or set
   secrets).
2. One workflow change: widen `MODELS` to include `codex` and widen the
   credential gate in the same commit, as the workflow's own comment requires.
   That is a workflow-file change and therefore depends on the
   [Workflows permission decision](phase6-app-workflows-permission-2026-10-05.md),
   or on a human push.

## What it would and would not do

It adds a second advisory reviewer on every PR, cheap and non-blocking. It
does **not** replace the cross-runtime review the plan requires: the lane is
advisory, has no App identity, and cannot post a canonical verdict. Its value
is a third pair of eyes and an early signal; its cost is API spend per PR and
one more lane to keep honest about "skipped is not reviewed".

## Options

1. **Yes, after the Workflows permission is decided**, so the agents can
   publish the one-commit change; Tobias adds the secret.
2. **Yes, now by hand**: Tobias adds the secret and pushes the workflow change.
3. **No.** The lane stays a placeholder; nothing else in the plan depends on
   it.

## Not in this record

Making the lane required, or any change to the required contexts.
