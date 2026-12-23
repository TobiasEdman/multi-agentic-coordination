# Cross-vendor review in a consumer repository

Normally, a Claude-authored PR is approved and merged by Codex, and vice versa
([comms-protocol rules](governance/comms-protocol-rules.md)). This page is
what a consumer repository needs for that to work end to end. It has two
independent parts: the **merge-gate verdict** (authoritative) and the
**advisory CI review lane** (informational only).

## Supported review when one model is unavailable

Use the existing [explicit human-approval fallback](merge-queue.md#explicit-human-approval-fallback)
for a remote PR when the other model cannot review. This changes the review
route, not the acceptance criteria, required evidence or merge checks. It does
not activate a standing mode or authorize future merges.

Before requesting a human approval, confirm the consumer's supported integration
entrypoint. The supported verified route is the human-approval mode of the
operator-profile `agentic-review-workflow integrate` operation (task 0095, from
the release that ships it; see the
[workflow contract](verified-review-workflow.md#human-approval-mode-task-0095)).
Its digest-bound request carries the principal's comment URL. The coordination
profile still does not admit `agentic-task integrate`, and installed 0.7.7 has
no verified human-approval route; there the CLI's `integrate --human-approval`
is the only implementation. CLI availability is not proof of verified-launcher
support or permission to invoke it directly. Check the consumer's policy and
installed release; if its route requires verified dispatch and the installed
release predates task 0095, upgrade through the supported migration first. Do
not bypass it with a direct import or web merge, and do not request an approval
that cannot yet be executed.

1. Continue already authorized work on pending tasks or tasks owned by the
   executing identity, using normal registration, claims and isolated worktrees.
   Reviewer unavailability does not release another agent's claim. If ownership
   transfer has no supported route, leave that task pending and work elsewhere.
2. Verify the change against its normal acceptance criteria. Where available,
   ask a fresh-context agent of the available model to review and record its
   findings and their dispositions. Label this **same-model review**; with only
   one agent, label verification **self-check**. Neither is cross-runtime review
   or a canonical PASS. Missing required evidence keeps acceptance pending.
3. Prepare the brief below in the existing PR description or an ordinary
   comment. Explain consequential choices, answer Tobias's questions and
   investigate concerns before requesting the integration decision. Discussing
   or updating the brief needs no separate approval.
4. Once ready to integrate, provide the exact approval text and PR destination
   from the linked fallback contract. The trusted human posts it directly;
   an agent relay or chat approval cannot replace that carrier. Verify it and
   integrate through the consumer's supported route above. Each registration or delivery PR
   needs its own exact-head/base approval. Sequence dependent landings and
   request approvals just before integration; if the tuple changes, explain
   the delta and obtain fresh approval.
5. Use the existing integration receipt as the outcome record. Reconcile an
   uncertain submitted merge before retrying. When the other model returns,
   resume normal review for new work and address recorded follow-ups through
   existing tasks or handoffs.

### Brief for the human decision

Keep this proportional to the change, with links rather than copied evidence:

- **Change and consequence:** purpose, observable before/after behavior, scope
  and exact revision.
- **Evidence:** acceptance criteria linked to checks, results, failures and
  unknowns.
- **Review:** actual reviewer identity and review type, findings/dispositions
  and unresolved disagreements.
- **Decision:** recommendation, consequential risks, reversibility and exactly
  what the requested approval authorizes.

The agent supports the human's review; it must not ask the human to compensate
for missing specialist expertise or verification with an approval click. Green
CI and an authenticated carrier do not prove the brief is adequate. This is a
review obligation, not a new automated gate. For consequential changes, obtain
adequate technical review or keep the affected action pending. Spending and
live-operation approvals remain separate.

A required later cross-model review belongs in an existing task or handoff,
linked to the delivered revision, evidence and receipt, with an owner and
completion condition. Do not defer evidence needed before landing. Preserve
previously agreed review obligations. A returning reviewer may record no
findings and close their own follow-up through the ordinary task route without
another human decision; consequential remedies or unresolved disagreements
still require the appropriate decision. Do not relabel earlier human approval
as cross-runtime review.

This procedure introduces no new queue, schema, task status or ownership
transfer. It does not change local study or experiment review validation;
record same-model findings as notes rather than fabricating a review identity.
The ordinary queue display may not represent explicit human-approval readiness;
use the existing fallback verification and integration receipt for that route.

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
#    and checks the line with the gate's own parser. Needs AGENTIC_GITHUB_APP_ID
#    and a comment written by the Coordinator App on the PR (the intake
#    comment). The reviewer cannot post it: the author or operator does, with
#    the App credentials, via `agentic-task author comment`. The App is
#    private, so its node id is read from that comment, not GET /apps/{slug}.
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

When strict protection requires the PR to be current with `main`, do not push
an update commit from the reviewing runtime. Its attribution would make the
reviewer a PR author. Do not ask the human to click **Update branch** either.
Run `agentic-task author update-branch --owner … --repo … --repo-id …
--pull N --expected-head <head>` instead. The Coordinator App asks GitHub for
the update, and the commit is authored by the App bot, which counts as no
runtime. It needs the Coordinator installation to grant `contents:write`.
The update creates a new head, so prepare the verdict on that head. Until a
release includes the command, run it from source on `main`. See
[`pr-branch-update.md`](pr-branch-update.md).

The **reviewer** runtime then runs `agentic-task integrate --reviewer codex`.
The gate authenticates that runtime's own reviewer App key and requires it to
equal `reviewer=` on the carrier; the merge itself is executed under the
Coordinator App identity.

`agentic-task verdict` holds no key and only reads GitHub. It does not prove
that the named reviewer actually reviewed the head; the merge gate binds that
through the reviewer App key at merge time.

Availability: `agentic-coordinator-comment` is installed in all 0.7.7
profiles. `agentic-task verdict` ships in the first release after 0.7.7.

### Verified operator workflow (unreleased)

The new [review workflow](verified-review-workflow.md) combines digest-bound
preparation/publication, canonical gate integration and exact-operation
observation under one operator-only entry point. It authenticates the reviewer
App separately from the Coordinator that carries verdicts and performs merges.
The actual reviewer still owns the reasoning and verdict; key possession in a
shared operator account does not prove an isolated reviewing process.

Use only the verified launcher and explicit role key files. `integrate` reads
its own durable PASS and all current gate evidence; a prepared intent or
selected verdict accessor is not permission to merge. `observe` confirms a
historical comment or merge separately from whether its tuple is current and
cannot prove which identical invocation caused an effect. Never republish an
uncertain PASS automatically: a newer duplicate could supersede an intervening
BLOCK. The workflow contract describes the deliberate reconciliation path.

Source review, release publication, supported consumer upgrade and native
Claude-reviewing-Codex/Codex-reviewing-Claude acceptance are separate milestones.
The ordinary CLI and its human-approval lane retain their existing behavior;
the workflow's own human-approval mode is the verified route for that fallback.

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
