# Decision needed — does the one-worktree-per-agent rule bind every runtime?

Prepared 2026-10-05 by Claude for Tobias. **Status: open.**

## The question

The 2026-10-02 checkpoint carried: "decide whether conventions §10 binds Codex
as well as me". The rule in question is Claude's global **§10, one session per
branch per working directory**: a session that shares a working tree with
another session must isolate itself in its own worktree. Should the same rule
be a **repository convention binding all runtimes**, rather than a Claude-side
habit?

## What already exists

- `docs/conventions-base.md` §6 describes the worktree lifecycle; the adopted
  plan says "one worktree per agent per PR, detached for review" and "never
  edit the working tree another session holds".
- Both runtimes have followed it today without exception: every review ran
  in a detached worktree at the exact head; every authoring branch had its
  own tree.
- The cost of not following it is on record: 2026-09-11, a subagent in the
  shared working copy destroyed uncommitted work; 2026-05-28, four sessions in
  one tree produced merge conflicts resolved by `git reset --hard`.

## Options

1. **Yes.** Add one sentence to `conventions-base.md` §6: *a runtime never
   edits a working tree it did not create for the task at hand; shared trees
   are read-only to it.* Codex reviews the sentence like any other change.
   Recommended: it writes down what both runtimes already do.
2. **No.** Keep it as Claude's own rule and the plan's wording; Codex is bound
   by the plan while the plan stands.

## Not in this record

Any change to branch naming, claim protocol or worktree hooks.
