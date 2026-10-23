# Merge Queue — trigger fired, remedy unavailable

> **Status, 2026-10-03.** The trigger below **has fired**, the "zero observed
> contention" premise is **false**, and the remedy is **out of reach**: the
> repository stays on a private personal account (decision 2026-09-15, no org
> transfer), and GitHub's native merge queue needs Team or Enterprise.
>
> Meanwhile `main`'s protection already has **`strict = true`** — "require
> branches to be up to date" — which step 3 below lists as part of *enabling a
> queue*. It was enabled without one. That is the queue's serialisation cost
> without the queue's automation, and it is the single largest reason the
> pull-request queue does not drain. See **Where this leaves us** at the end.

## What this is

A short note on when to enable GitHub native Merge Queue on a target repo, surfaced by the ChatGPT "Collaborative Coding Agents" reference architecture which lists a Merge Queue as a distinct delivery gate (Layer 4: CI/Test → Human PR Review → **Merge Queue** → Deploy).

The toolkit does **not** ship a merge-queue workflow today. GitHub's native single-threaded merge is sufficient until proven otherwise.

## When to enable

Enable GitHub native Merge Queue (Settings → General → Pull requests → "Allow merge queue") on a target repo only when the following has actually happened:

> A merge-conflict-on-rebase between two agent-pair branches cost a session of cleanup. Not a "could happen" — an "it happened, here's the PR thread, here's the human-time it cost."

That is the trigger. Until that's observed, the queue would be a solution to a problem the repo doesn't have, and the cost (CI minutes, configuration drift, learning curve) outweighs the benefit.

## What enabling looks like

1. Settings → General → Pull requests → enable **"Allow merge queue"**
2. Settings → Branches → branch protection rule for `main`:
   - Require a pull request before merging ✅
   - Require status checks to pass ✅
   - Require **branches to be up to date before merging** ✅ (this is what the queue enforces)
   - **Require merge queue** ✅
3. (Optional) Tune `merge_method` (squash for our convention) and `max_entries_to_build`.

No workflow file changes — the queue is GitHub-native, not implemented in `.github/workflows/`.

## Why not now — superseded

The original reasoning, kept because the reversal is the point:

- ~~**Zero observed contention.** `.agents/tasks/.gitkeep` was the directory's only content as of 2026-04-29. No two agent pairs have ever pushed concurrent PRs in this repo.~~
- **Cost is real.** Merge queue serializes CI; PRs that would land in 30 seconds wait for the queue to drain. With current usage that cost is pure overhead.
- ~~**GitHub's default is fine for serial merges.** When one PR lands per day, the queue adds nothing.~~

What actually happened, with the thread and the cost:

- **The trigger fired.** Two sessions produced independent corrections for the
  same two findings on #110 — 55 lines and 391 lines, siblings of the same
  parent, conflicting in both shared files. Resolving it cost a full comparison
  round and #114 was closed in favour of #117. Recorded in
  [`docs/lessons-2026-10.md`](lessons-2026-10.md) §5. `[merge-queue-trigger]`
- **Contention is now the normal state**, not an event: seven open pull
  requests, two of them stacked on a third that is itself blocked.
- **The remedy is unavailable.** Native merge queue requires GitHub Team or
  Enterprise for a private repository. The repository stays on a private
  personal account, so this is a permanent constraint rather than a backlog
  item.

## Where this leaves us

`strict = true` and the protocol's own `tuple-unchanged` check both invalidate
on base movement, so **landing N pull requests costs N review cycles**: each
landing advances `main`, which makes every other pending verdict stale and every
other branch not-up-to-date. With no queue to automate the re-runs, each cycle
is paid by hand.

Measured on 2026-10-03: `main` gained exactly one path since the pending
verdicts were issued (`.agents/tasks/0042.json`), and **no pending pull request
touches it**. Overlap was zero for #113's 3 paths, #111's 6 and #110's 28. Every
stale verdict would have survived a path-scoped staleness rule.

Three options, none of them free:

1. **Relax `strict`.** Removes GitHub's up-to-date requirement. The verdict's
   own `tuple-unchanged` check still serialises, so this alone changes little.
2. **Path-scoped verdict carry-forward.** A verdict survives a base move when
   the base gained no path the pull request also touches **and** the required
   checks are green on a merge-ref commit whose parents are exactly the current
   base and the reviewed head — verified by parent tuple, not by a green badge.
   Path non-overlap alone is **fail-open** for semantic drift (`main` changes a
   module, the pull request changes one of its callers, no path overlap, broken
   anyway), so the second condition is not optional.
3. **Keep paying.** Honest, and correct while the queue is short. It is not
   short.

`agentic-task queue` reports `carry_forward_candidate` per pull request, so the
evidence for option 2 is reproducible on demand rather than quoted from this
document.

## Cross-references

- [`docs/specs/tier2_multi_agent.md`](specs/tier2_multi_agent.md) §C (agent-CI) — the per-PR review gate is in place; the merge gate is GitHub-native.
- [`docs/contract-tests.md`](contract-tests.md) — orthogonal mechanism. Contract tests prevent API drift between pairs; the merge queue prevents merge-order races. Both matter at different points in the lifecycle.

## Trigger logging

When the trigger event occurs, log it in the next checkpoint with the tag `[merge-queue-trigger]` and a one-line description (e.g. "PR #42 vs #43 collided on rebase, cost ~30min cleanup"). Two such events in a month flips this from "design only" to "enable now."

## Explicit human-approval fallback

The supported way to execute this fallback is the human-approval mode of the
operator-profile `agentic-review-workflow integrate` operation
([verified review workflow](verified-review-workflow.md#human-approval-mode-task-0095)),
from the release that ships task 0095. Installed 0.7.7 has only the CLI route
below.
Its digest-bound request names the comment URL in
`{"human_approval_ref": "<comment URL>"}`; there is no launcher option for it.
Consumers whose policy requires verified dispatch can run only this route. The
legacy `agentic-task integrate --human-approval <comment URL> --reviewer <author
runtime>` CLI keeps the same semantics, unchanged, for consumers without that
requirement.

Either route selects a separate approval mode. The trusted principal must
directly post an unedited, separate canonical comment on that PR:

```text
VERDICT PASS owner/repo#N head=<full SHA> baseRefName=main base=<full SHA> reviewer=human author=codex
```

Replace the placeholders with the exact target and use the actual author runtime.
The executing runtime authenticates with its own App and must match that author.
A conversation, App-posted relay, or general standing approval cannot supply this
carrier. Ordinary review discovery continues to accept only Coordinator verdicts.

This mode replaces cross-runtime review only. Protection, mergeability, required
checks and their producers, declared gates, freshness and the exact head/base
still apply. Human approval cannot carry forward across a base change or override
any BLOCK on that tuple, including one predating the approval. Edited trusted
history remains ambiguous and refuses. A new head/base needs a new approval.

The integration receipt and merge message explicitly record the principal's
comment URL and the substitution. The existing single-attempt transport still
performs the mutation and verifies its parents. This remains an optional fallback;
the ordinary flow continues to use an independent runtime's review and integration.
