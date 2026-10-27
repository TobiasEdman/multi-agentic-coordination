## Cross-runtime coordination mechanics

@AGENTS.md

Shared policy lives in `AGENTS.md`. Claude-specific hooks may enforce it but
must not weaken or duplicate that policy. Use a Claude worktree for every
writing session. Invoke task commands and the repository-bound continuity
commands (`checkpoint`, `recall`, `tell`, `handoff`, `validate-handoff`) only
through the external, non-editable operator wheel runtime described in
`.agents/README.md`; never execute a verifier from the repository or caller
`PATH`. Running-code locks are outside verified dispatch: they bind no
repository and write only the personal `~/.agents/continuity/` store, so
register them with `~/.agents/bin/agentic-continuity active-job`. Commit only
validated task-scoped `.agents/handoffs/` records for another machine.
