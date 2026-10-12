# Cross-vendor review in a consumer repository

A Claude-authored PR is approved and merged by Codex, and vice versa
([comms-protocol rules](governance/comms-protocol-rules.md)). This page is
what a consumer repository needs for that to work end to end. It has two
independent parts: the **merge-gate verdict** (authoritative) and the
**advisory CI review lane** (informational only).

## 1. Publishing the merge-gate verdict

The comms merge gate reads one comment on the PR:

- authored by `multi-agentic-coordinator[bot]` (not by a reviewer App; a
  reviewer-App comment binds nothing),
- whose **entire body** is one line:
  `VERDICT PASS|BLOCK owner/repo#N head=<sha> baseRefName=<branch> base=<sha> reviewer=<runtime> author=<runtime>`,
- never edited after creation.

Prose after the line makes the carrier invalid; post explanations as a
separate ordinary comment. (The consumer-c PR #13 draft had a summary
after the line and would have been refused even if it had been published.)

Steps, in order:

```bash
# 1. Reviewer runtime (no key, no GitHub write). Reads the live PR, refuses a
#    moved head, a fork, or a reviewer whose vendor authored any PR commit,
#    and checks the line with the gate's own parser.
agentic-task verdict prepare owner/repo 13 --decision PASS --reviewer codex \
  --head <reviewed sha> --installation-id <Coordinator installation id> \
  --out-dir /absolute/operator-data/pr-13-verdict

# 2. Operator profile, Coordinator App key. Posts the exact body bytes bound
#    by the printed intent digest.
#    Contract: docs/specs/verified-coordinator-comments.md
agentic-coordinator-comment publish --repo /absolute/checkout \
  --intent-file /absolute/operator-data/pr-13-verdict/intent.json \
  --intent-sha256 <printed digest> \
  --body-file /absolute/operator-data/pr-13-verdict/body.md \
  --key-file /absolute/credentials/coordinator.pem

# 3. Reviewer runtime. Runs the gate's verify_durable_verdict on the comment.
#    Exit 0 = valid carrier on the current head; 3 = valid but the head moved.
#    Output also reports base_current (false after a retarget). This checks the carrier only; it does
#    not predict the gate (later BLOCKs, required checks are scored there).
agentic-task verdict check https://github.com/owner/repo/pull/13#issuecomment-<id>
```

The author runtime is read from commit author e-mails and `Co-Authored-By`
domains (`anthropic.com` → claude, `openai.com` → codex, `mistral.ai` →
mistral). Commits without agent attribution do not count; a PR with no
attributed commit at all is refused (use the human approval path). If several
agent vendors authored the PR, pass `--author`; the reviewer must still differ
from all of them. This check catches mistakes, not adversaries: attribution
is text the commit author writes, so omitted or forged attribution is not
detected. PRs over 250 commits are refused (GitHub's commit-list limit).

The **reviewer** runtime then runs `agentic-task integrate --reviewer codex`.
The gate authenticates that runtime's own reviewer App key and requires it to
equal `reviewer=` on the carrier; the merge itself is executed under the
Coordinator App identity.

`agentic-task verdict` holds no key and only reads GitHub. It does not prove
that the named reviewer actually reviewed the head; the merge gate binds that
through the reviewer App key at merge time.

Availability: `agentic-coordinator-comment` is installed in all 0.7.7
profiles. `agentic-task verdict` ships in the first release after 0.7.7.

## 2. Advisory CI review lane (optional)

Copy `.github/workflows/agent-review.yml`, `.github/scripts/classify-pr.sh`
and `.agents/prompts/` from this repository. The classifier's protected-path
list is `src/agentic_task/protected_paths.py`, which a consumer does not have;
without it every PR is classified as the full tier (all three lenses) and the
job logs a warning, rather than under-classifying. The Claude lane runs wherever
`CLAUDE_CODE_OAUTH_TOKEN` is set. The Codex lane is **off by default**; it
runs only when the repository variable `CODEX_REVIEW_ENABLED` is exactly
`true` **and** the secret `OPENAI_API_KEY` is set. Each lens then reports
`codex/<lens> advisory VERDICT: PASS|NEEDS_CHANGES|absent` in the job
summary; the model is asked to prefix its summary `[codex/<lens>]`.

Bounds of the Codex step: pinned `openai/codex-action` (v1.13 by SHA),
read-only job token, `sandbox: read-only`, `safety-strategy: drop-sudo`, an
empty working directory so neither checkout's `AGENTS.md` is loaded, and the
diff passed only as JSON-encoded evidence. It cannot post comments; its
output is never a merge-gate verdict.

This lane is advisory. `--profile review` (installer) still installs only the
static resource validator; do not make either a required check. What makes
merges cross-vendor is part 1 plus the merge hook, not CI.

## 3. Human-only steps

None of these is performed by an agent:

1. Install the **Coordinator App** (`multi-agentic-coordinator`) on the
   repository, and record its installation id for `--installation-id`.
2. Install the **reviewer App** of each runtime that will merge
   (`multi-agentic-reviewer-codex`, `multi-agentic-reviewer-claude`).
3. Place the Coordinator key where only the operator profile reads it
   (mode 0600 in a 0700 directory outside every checkout).
4. Bind a toolchain release with the publisher (0.7.7+) in the repository's
   `.agents/toolchain-lock.json`, through the verified installer.
5. For the CI lane only: add secret `OPENAI_API_KEY` and repository variable
   `CODEX_REVIEW_ENABLED=true`.
6. Confirm the merge-gate hook in each runtime: Claude via
   `~/.claude/settings.json`, Codex via its `/hooks` confirmation for
   `~/.codex/hooks.json`.
7. Branch protection: merges through the GitHub web UI bypass the
   tool-level merge gate. If that must be prevented, restrict who can merge;
   do not add the advisory review jobs as required checks.

## When `--profile review` can become a required check

Not yet. It becomes eligible only when a runner produces the merge-gate
VERDICT carrier itself (part 1 automated in CI under the Coordinator
identity) and a required job verifies that carrier for the exact head with
`agentic-task verdict check`. Until then, a green review job means at most
"an advisory model ran", never "independently reviewed".
