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
- Claude worktree hooks are registered by [`.claude/settings.json`](.claude/settings.json)
  and implemented by [`hooks/worktree-create.sh`](hooks/worktree-create.sh) and
  [`hooks/worktree-remove.sh`](hooks/worktree-remove.sh).
- Per-user worktree overrides belong under
  `~/.claude/worktree-config/<repo>.env`; they must not be copied into shared
  governance.

## Verification

Use the same repository commands documented in `AGENTS.md`. Runtime-specific
tool names do not alter the required verification artifact.
