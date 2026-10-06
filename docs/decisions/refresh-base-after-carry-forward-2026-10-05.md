# Decision note — `refresh-base` after the carry-forward (Phase 3)

Written 2026-10-05 by Claude under the adopted plan
([`docs/plans/completion-turns.md`](../plans/completion-turns.md), Phase 3 row:
"delete refresh-base once Phase 2 lands"). Proposal for Codex review; it
decides nothing by itself and changes no code.

## What `refresh-base` was

A planned `agentic-task refresh-base` command (checkpoints of 2026-10-02 and
2026-10-03): bring `main` into a pending branch through GitHub's
`PUT /pulls/{n}/update-branch`, bound by compare-and-swap to the head it was
observed on, so several branches could be refreshed in one pass after a
landing. It was never written. Its purpose was to pay the per-landing refresh
tax mechanically; the carry-forward (Phase 2) exists to stop paying it.

## What Phase 2 does and does not remove

Phase 2c is on `main` (#123) and is **dormant** until the 2a reporters create
merge-ref check runs and the controlled live acceptance case is recorded. When
it is live, a PASS survives a base move only when the base gained no path the
pull request touches and the merge ref carries the required checks. Two cases
remain where a refresh is still the right move:

1. **Overlapping paths.** `main` gained a path the pull request touches. The
   carry-forward refuses by design; the branch must be refreshed and reviewed
   again.
2. **`strict = true` on `main`.** Live branch protection requires branches to
   be up to date before merging (read 2026-10-05: `strict: true`, four required
   contexts bound to App 15368). GitHub itself then refuses to merge a branch
   that is behind, whatever the gate concludes. **Until `strict` is relaxed,
   no carry-forward can land anything**, and every landing still needs a
   refresh of every other open branch. That relaxation is a Phase 6 decision
   for Tobias and is recorded as a dependency of Phase 2's value.

## Recommendation

- **Do not write `refresh-base` now.** While `strict` is on, the refresh is a
  one-line `git merge` of `main` by the branch's author and costs a CI run; a
  CAS-bound App command saves little and adds a mutation path to review.
- **Delete the Phase 3 item when both hold:** 2a/2b have landed with the
  controlled acceptance case recorded, **and** `strict` has been relaxed. At
  that point refreshes are confined to overlapping-path cases, which are rare
  under the plan's disjoint file slots and are the author's ordinary move.
- **Revisit instead of delete if `strict` stays on.** Then the carry-forward
  cannot land and a batch refresh command regains its purpose. The decision
  record for `strict` carries this consequence.

## Not in this note

No change to the gate, the integrator, the queue, the workflows or branch
protection. No claim about when `strict` will be decided.
