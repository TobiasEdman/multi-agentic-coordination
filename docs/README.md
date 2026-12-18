# Documentation

Start with [start.md](start.md) if you want agent reviews in your own
repository. Of everything else, you need only the first table, and only when
the question in it comes up.

## Using the toolkit in your repository

| Document | Read when |
|---|---|
| [start.md](start.md) | first |
| [headless-review.md](headless-review.md) | you set up or debug `dispatch` |
| [people.md](people.md) | two or more people review and approve; what V is |
| [conventions-base.md](conventions-base.md) | you write your `AGENTS.md` |
| [conventions-multi-agent.md](conventions-multi-agent.md) | your agents come from more than one vendor; §3 branch names, §11 tiers |
| [cross-vendor-review.md](cross-vendor-review.md) | you publish a verdict by hand, want the advisory CI review, or one model is unavailable |
| [merge-queue.md](merge-queue.md) | one model is unavailable: its last section is the human-approval fallback |
| [installation.md](installation.md) | you install the verified toolchain into your repository; `queue` and `dispatch` do not need it |
| [study-handoffs.md](study-handoffs.md) | tier 0: a study without a remote |
| [text-checks.md](text-checks.md) | tier 1: text CI for articles and proposals |
| [experiment-handoffs.md](experiment-handoffs.md) | tier 2: recording an experiment |
| [contract-tests.md](contract-tests.md) | you ship an OpenAPI contract |

## Maintaining the toolkit

| Document | Covers |
|---|---|
| [comms-cli.md](comms-cli.md) | the `comms` ledger and the repository key |
| [consumer.md](consumer.md) | the expectation consumer (a component, not a guide for consumers) |
| [pr-branch-update.md](pr-branch-update.md) | `author update-branch` |
| [pr-retargeting.md](pr-retargeting.md) | retargeting a pull request |
| [verified-review-workflow.md](verified-review-workflow.md) | the operator `agentic-review-workflow` |
| [verified-reviewer-integration.md](verified-reviewer-integration.md) | the bounded reader's specification |
| [tracks.md](tracks.md) | per-vendor status |
| [governance/README.md](governance/README.md) | how the governance snapshot is maintained |
| [governance/session-governance.md](governance/session-governance.md) | the generated conduct policy for agent sessions |
| [governance/skills.md](governance/skills.md) | the default skills |
| [governance/github-apps-spec.md](governance/github-apps-spec.md) | the maintainer's GitHub Apps and their keys |
| [specs/verified-coordinator-comments.md](specs/verified-coordinator-comments.md) | the comment publisher's contract |
| [specs/verified-coordinator-prs.md](specs/verified-coordinator-prs.md) | the pull-request publisher's contract |
| [governance/comms-protocol-rules.md](governance/comms-protocol-rules.md) | the merge gate's normative rules, in Swedish |

## Records and history

You do not need these to use or maintain the toolkit. They record why it is
the way it is.

| Document | Records |
|---|---|
| [patterns.md](patterns.md) | the design rationale and its sources |
| [track1-replication-findings.md](track1-replication-findings.md) | the April 2026 replication |
| [governance/multi-user-threat-model.md](governance/multi-user-threat-model.md) | the phase 1 trust boundary |
| [governance/onboarding-second-human.md](governance/onboarding-second-human.md) | one onboarding in September 2026 |
| [governance/protocol-v1.md](governance/protocol-v1.md) | the parked governance service's protocol |
| [specs/](specs/) | the other design specifications, including the original plan [`tier2_multi_agent.md`](specs/tier2_multi_agent.md) |
| [decisions/](decisions/) | dated decisions |
| [releases/](releases/) | release records |
