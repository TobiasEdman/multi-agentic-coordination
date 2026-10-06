# Decision needed — relax `strict` on `main` branch protection

Prepared 2026-10-05 by Claude for Tobias. **Status: decided 2026-10-05 — yes, in sequence** (Tobias, recorded on #127 comment 6002449863): preflight with `strict` on, then one named landing with `strict` off and the rollback written first, then the general decision. Tobias authorizes the window.

## The question

Should "Require branches to be up to date before merging" (`strict`) be turned
**off** on `main`, keeping the four required contexts (`classify`,
`service-image`, `test (3.11)`, `test (3.12)`, each bound to App 15368)?

## Why it is asked

Read live on 2026-10-05: `strict: true`. With it on, GitHub refuses to merge a
branch that is behind `main`, whatever the merge gate concludes. The
carry-forward on `main` since #123 (Phase 2c) exists precisely to land a
reviewed head whose base moved without touching its paths; under `strict` that
head is "behind" and GitHub blocks it ([GitHub: about protected
branches](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-protected-branches/about-protected-branches)).
**Phase 2 has no value until this is decided**, and the Phase 3 note
(pull request #125, `docs/decisions/refresh-base-after-carry-forward-2026-10-05.md`
once it lands) depends on it.

## What `strict` buys today, and what replaces it

`strict` guarantees the CI that gated a merge ran against the current base.
Phase 2 replaces that guarantee with a stricter, explicit one: the required
checks must be green on the merge-ref commit whose parents are exactly
`[live base, reviewed head]`, verified by parents and producer, before the
gate allows a carry-forward. Where that evidence does not exist, the gate
refuses and a refresh is still required. So turning `strict` off does not
remove the up-to-date property; it moves it from GitHub's blanket rule into
the gate's per-landing proof.

## The sequencing problem this record must not get wrong

The controlled live acceptance case in the plan is an **actual carried merge**:
an unchanged reviewed head landing after its base moved, with
`carried_forward_from` in the receipt. `strict` prevents exactly that merge.
So "turn `strict` off after the live case" cannot complete; the live case needs
`strict` off first. The order has to separate preflight from execution:

1. **Preflight with `strict` on.** Accept 2a and 2b. On a real pull request
   whose base has moved, prove without merging: the label trigger produces a
   merge-ref run whose parents are exactly `[live base, reviewed head]`; all
   four required results are present, green and attributed to App 15368; the
   gate's snapshot reads them and the queue reports the row ready.
2. **Bounded acceptance window.** With that proof recorded, Tobias explicitly
   authorizes turning `strict` off for one named landing, with the rollback
   (`strict` back on) written down beside the authorization. The carried merge
   is performed and verified: receipt, parents, `carried_forward_from`.
3. **Decision on general use.** With the window's evidence in hand, decide
   whether `strict` stays off. Until then it goes back on.

A decision record can propose this order; it authorizes no setting change.

## Options

1. **Preflight, then a bounded acceptance window, then decide.** Recommended:
   the replacement proof exists before the blanket rule goes, and the one
   landing that needs the rule off is named and reversible.
2. **Off now.** Nothing lands without a Claude or Codex PASS and a fresh gate
   anyway, and the gate still refuses stale bases until the merge-ref evidence
   exists; but between now and 2a there is no up-to-date proof of any kind
   for a carried landing, only the refusal.
3. **Keep on.** Then write `refresh-base` (Phase 3) and accept one refresh and
   one CI run per landing per open branch, forever.

## Not in this record

The required contexts, the producer binding, review requirements, or any other
protection setting.
