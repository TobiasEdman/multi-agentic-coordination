# Decision needed — consolidate the cross-runtime worktree isolation rule into the conventions?

Prepared 2026-10-05 by Claude for Tobias. **Status: decided 2026-10-05 — yes** (Tobias, recorded on #127 comment 6002449863). The sentence landed in conventions §6 with #128.

## The question

The 2026-10-02 checkpoint carried: "decide whether conventions §10 binds Codex
as well as me". On reading the record, the premise was wrong: the isolation
rule is **already cross-runtime**. `docs/governance/session-governance.md`
applies equally to Claude and Codex and requires concurrent *writing*
sessions to be isolated from one another. The question that remains is
narrower: should that rule also be stated in `docs/conventions-base.md` §6,
where the worktree lifecycle lives, so the two documents say the same thing in
the place an author looks first?

## What already exists

- `docs/governance/session-governance.md` §11 "Concurrent session isolation":
  the generated, vendor-neutral policy, which "applies equally to Claude and
  Codex" (its line 6), says "do not let concurrent writing sessions share one
  branch and working tree", and names the `worktree`, `tell` and `handoff`
  skills as the mechanism.
- `docs/conventions-base.md` §6: the worktree lifecycle; silent on
  concurrency.
- The adopted plan: "one worktree per agent per PR, detached for review";
  both runtimes followed it today without exception.
- The cost of not following it is on record: 2026-09-11, a subagent in the
  shared working copy destroyed uncommitted work; 2026-05-28, four sessions in
  one tree produced merge conflicts resolved by `git reset --hard`.

## What the consolidated sentence must preserve

An orderly **handoff or resume** of an existing tree by another session is
allowed and is how work moves between runtimes and machines; what is forbidden
is two sessions *writing* in one tree at the same time. A sentence of the
form "never edit a tree you did not create" would forbid the handoff and is
therefore **not** what is proposed; if a creator-only restriction is ever
wanted, it is a separate extension to decide on its own.

## Options

1. **Yes, consolidate.** Add to `conventions-base.md` §6: *concurrent writing
   sessions never share a working tree; a tree is handed off or resumed, never
   written by two sessions at once; this binds every runtime, as
   `session-governance.md` already states.* Codex reviews the sentence like
   any other change. Recommended: one rule, two documents, same words.
2. **No.** The governance document already binds both runtimes; the
   conventions stay silent and the plan's wording carries the practice.

## Not in this record

Any change to the governance document's scope, to branch naming, claim
protocol or worktree hooks, and no creator-only restriction.
