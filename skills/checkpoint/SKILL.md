---
name: checkpoint
description: Persist a compact session snapshot to the shared multimodel continuity store. Use in long sessions, before a break, after a meaningful milestone, or when explicitly requested. Records only provenance-tagged rules.
---

# Checkpoint

Write a short Markdown snapshot through the canonical command:

```bash
~/.agents/bin/agentic-continuity checkpoint \
  --repo "$(git rev-parse --show-toplevel)" \
  --runtime "<actual-runtime>" \
  --session "<actual-session-id>" \
  --mode "<drift|milestone>" \
  --slug "<short-slug>"
```

Pass the Markdown body on stdin. The command writes under
`~/.agents/continuity/checkpoints/<repository-key>/`, adds runtime and
repository provenance, and refuses overwrite. Never write to a vendor-specific
checkpoint directory; those locations are read-only migration sources.

Include: active goal, completed outcomes, files changed, files declared
off-limits, next three steps, blockers, and active rules. Tag every carried rule
as `[user-stated <date>]`, `[mode/harness]`, or `[inferred]`; never present an
inference as a user rule. Do not include secrets.

Use `drift-<topic>` for a long-session anchor and `<milestone>-complete` after a
shipped unit. Confirm an ambiguous goal before persisting it.

Report the full returned path and the active goal. Do not run while another
tool call is in flight and never include secrets, credentials, transcripts, or
private reasoning.
