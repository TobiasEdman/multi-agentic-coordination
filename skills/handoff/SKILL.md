---
name: handoff
description: Write an immutable, task-scoped, committable handoff that another runtime or machine can resume. Use when ownership moves between Claude, Codex, another agent, or another computer.
---

# Handoff

Create one JSON object matching `.agents/handoff-schema.json` and pass it on
stdin to:

```bash
~/.agents/bin/agentic-continuity handoff --repo "$(git rev-parse --show-toplevel)"
```

Required fields are `task_id`, `source_runtime`, `source_session`,
`active_goal`, `current_state`, `changed_paths`, `off_limits`, `next_steps`,
`blockers`, `active_rules`, and `verification`. `commit` is either a full SHA
or null; `target` is either a named agent/runtime or null.

The command validates repository-relative changed paths, rejects transcript or
reasoning fields, and creates a new immutable file under
`.agents/handoffs/<task-id>/`. Commit the file with the task change when it is
intended for another machine. Never maintain a shared `LATEST.md`: concurrent
tasks and worktrees would race on one mutable pointer.

This is a compact execution handoff, not a conversation export. Do not include
secrets, credentials, raw environment dumps, transcripts, or private reasoning.
