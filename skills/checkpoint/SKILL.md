---
name: checkpoint
description: Persist a compact session snapshot for drift recovery or milestone handoff. Use in long sessions, before a break, after a meaningful milestone, or when explicitly requested. Records only provenance-tagged rules.
---

# Checkpoint

Write a short Markdown snapshot under the runtime's checkpoint root
(`~/.claude/checkpoints/<repo>/` for Claude; the configured Codex state root for
Codex). Never overwrite an existing snapshot.

Include: active goal, completed outcomes, files changed, files declared
off-limits, next three steps, blockers, and active rules. Tag every carried rule
as `[user-stated <date>]`, `[mode/harness]`, or `[inferred]`; never present an
inference as a user rule. Do not include secrets.

Use `drift-<topic>` for a long-session anchor and `<milestone>-complete` after a
shipped unit. Confirm an ambiguous goal before persisting it.

