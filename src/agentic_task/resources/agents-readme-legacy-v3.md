# `.agents/` — vendor-neutral task-claim convention

Coordination substrate for multi-agent work in this repo. Any runtime — Claude Code, OpenAI Codex CLI, Mistral, a human with an editor — reads and writes the same JSON files. Coordination via git push collisions, not vendor-specific orchestration.

Canonical schema and CLI: [`public-mirror`](https://github.com/TobiasEdman/public-mirror).

## Layout

```
.agents/
├── README.md     # this file
├── schema.json   # JSON Schema for tasks/*.json (draft 2020-12)
└── tasks/
    ├── 0001.json   # one task = one file (zero-padded 4-digit id)
    ├── 0002.json
    └── archive/
        └── YYYY-MM/   # tasks completed > 30 days ago
```

## Lock protocol

1. **Claim.** Agent picks a `pending` task, writes `status=claimed`, `claimed_by`, `runtime` (`claude|codex|mistral`), `claimed_at`. Commits, pushes.
2. **Push wins → lock acquired.** Push fails with non-fast-forward → another agent got there first. Run `git pull --rebase` and pick a different task.
3. **Complete.** When the work lands (PR merged), set `status=completed`, `completed_at`, `updated_at`. Commit, push.

Reference CLI: install `agentic-task` from the public mirror, then:

```bash
AGENT_ID=te-claude AGENT_RUNTIME=claude agentic-task claim  .
agentic-task list  . [--status pending|claimed|in_progress|completed|blocked|abandoned]
agentic-task complete  . <task-id>
```

## Why this exists in this repo

Concurrent agent sessions in the same checkout can race on the git index. The
task-claim protocol prevents duplicate claims; separate worktrees prevent
working-tree collisions.

## What this is *not*

- **Not a queue** with priorities or ordering beyond lowest-id-first.
- **Not authoritative for in-flight work.** Once `claimed`, work happens on a branch and the PR is source of truth.
- **Not a replacement for an issue tracker.** Tasks here are short-lived coordination tickets.

Bootstrapped 2026-06-10 per `docs/lessons/concurrent_sessions_diagnosis.md`.
