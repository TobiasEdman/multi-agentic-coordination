# Decision needed — relax `strict` on `main` branch protection

Prepared 2026-10-05 by Claude for Tobias. **Status: open.**

## The question

Should "Require branches to be up to date before merging" (`strict`) be turned
**off** on `main`, keeping the four required contexts (`classify`,
`service-image`, `test (3.11)`, `test (3.12)`, each bound to App 15368)?

## Why it is asked

Read live on 2026-10-05: `strict: true`. With it on, GitHub refuses to merge a
branch that is behind `main`, whatever the merge gate concludes. The
carry-forward on `main` since #123 (Phase 2c) exists precisely to land a
reviewed head whose base moved without touching its paths; under `strict` that
head is "behind" and GitHub blocks it. **Phase 2 has no value until this is
decided**, and the Phase 3 note
([`refresh-base-after-carry-forward-2026-10-05.md`](refresh-base-after-carry-forward-2026-10-05.md))
depends on it.

## What `strict` buys today, and what replaces it

`strict` guarantees the CI that gated a merge ran against the current base.
Phase 2 replaces that guarantee with a stricter, explicit one: the required
checks must be green on the merge-ref commit whose parents are exactly
`[live base, reviewed head]`, verified by parents and producer, before the
gate allows a carry-forward. Where that evidence does not exist, the gate
refuses and a refresh is still required. So turning `strict` off does not
remove the up-to-date property; it moves it from GitHub's blanket rule into
the gate's per-landing proof.

## Options

1. **Off after 2a/2b are accepted with the controlled live case.** Recommended:
   the replacement proof exists before the blanket rule goes.
2. **Off now.** Nothing lands without a Claude or Codex PASS and a fresh gate
   anyway, and the gate still refuses stale bases until the merge-ref evidence
   exists; but between now and 2a there is no up-to-date proof of any kind
   for a carried landing, only the refusal.
3. **Keep on.** Then write `refresh-base` (Phase 3) and accept one refresh and
   one CI run per landing per open branch, forever.

## Not in this record

The required contexts, the producer binding, review requirements, or any other
protection setting.
