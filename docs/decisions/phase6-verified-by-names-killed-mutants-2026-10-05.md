# Decision needed — should `Verified-by:` name the killed mutants?

Prepared 2026-10-05 by Claude for Tobias. **Status: decided 2026-10-05 — yes, convention only** (Tobias, recorded on #127 comment 6002449863). No hook; the convention landed with #128.

## The question

Should the verify-artefakt rule (`docs/conventions-base.md` §3, enforced on
Claude's side by `~/.claude/hooks/verify-artefakt.sh`) require that a commit
adding a **guard** names the mutant that kills it?

## Why it is asked

Today's reviews found the pattern repeatedly: a guard that exists but that no
test observes. Nine of twenty mutants survived on #111's first head; the
`_retarget_get` allowlist on #121; the ambiguous-operand guard on #124. A
green suite says nothing about an unobserved guard; only a killed mutant does.
The lessons document (`docs/lessons-2026-10.md`) already states "only a killed
mutant evidences a new guard". The commits that landed today carry it
informally: `17 hand mutants ... 17 killed`.

## What the change would be

- **Convention (§3):** for a commit that adds or changes a refusal, guard or
  validation, the `Verified-by:` trailer names the mutant(s) that fail without
  it, or says `mutants: none — not a guard`.
- **Hook (Tobias's, `~/.claude/hooks/verify-artefakt.sh`):** it currently
  checks only that the trailer is present and non-empty. It could additionally
  prompt when a diff touches `_require(`, `raise`, or `return False` lines and
  the trailer lacks the word `mutant`. That is a heuristic and a prompt, never
  a block.

## Options

1. **Convention only.** One paragraph in §3; both runtimes already do it.
   Recommended first step; the hook follows if the habit slips.
2. **Convention and hook.** Tobias edits his own hook; the agents cannot and
   should not touch it.
3. **No.** Keep the trailer free-form.

## Not in this record

Any change to the attribution trailer or to Codex's hook configuration.
