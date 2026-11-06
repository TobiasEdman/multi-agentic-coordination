# CLAUDE.md — multi-agentic (Claude Code addendum)

> Read [`AGENTS.md`](AGENTS.md) first. It is the primary repository instruction
> file. This addendum contains Claude Code mechanics only and may not redefine,
> duplicate or weaken shared policy.

@AGENTS.md

## Claude-specific mechanics

- The vendor-neutral policy is
  [`docs/governance/session-governance.md`](docs/governance/session-governance.md)
  and wins on conflict.
- Install the default skills listed in
  [`docs/governance/skills.md`](docs/governance/skills.md) under
  `~/.claude/skills/`.
- Project-scoped hooks may enforce shared controls, but hook names and Claude
  state paths are runtime details rather than portable policy.
- Claude checkpoints, snapshots and live inbox messages use the shared
  `~/.agents/continuity/` store. The corresponding `~/.claude/` directories
  are read-only migration sources after rollout.
- Worktrees come from Claude Code's own `claude -w` or from `git worktree add`;
  the repository registers no worktree hook.

## Verification

Use the same repository commands documented in `AGENTS.md`. Runtime-specific
tool names do not alter the required verification artifact.
