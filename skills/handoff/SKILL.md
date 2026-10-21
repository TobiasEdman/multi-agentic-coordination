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

The record's `repository_key` is derived from the repository's remote, not
from the local checkout path. It hashes the normalised URL of `origin` (or of
the only remote), ignoring scheme, credentials, port, a trailing `.git` and
the case of host and path. Every clone of the repository, on any machine and
any forge, therefore computes the same key, and `validate-handoff` accepts the
handoff there. A repository without a usable remote keeps the older key based
on the local Git directory, which only that clone accepts.

`validate-handoff` accepts a handoff carrying either the forge key or this
clone's own path key, and refuses any other key. Handoffs written by older
tools on another machine carry that machine's path key and are refused here;
ask for a new handoff written with an upgraded tool. Handoffs use the forge
key at once. Local stores switch only when a release enables the key scheme
(`agentic-continuity key-scheme enable`) after installing its hooks and
`~/.agents/lib` together, because old hooks with new stores would split them.
Changing the remote (rename, transfer, `set-url`, an `insteadOf` alias)
changes the key; see `docs/comms-cli.md` for the known limits.

This is a compact execution handoff, not a conversation export. Do not include
secrets, credentials, raw environment dumps, transcripts, or private reasoning.


For a Tier 0 study, add the optional `study` object described in
[`docs/study-handoffs.md`](../../docs/study-handoffs.md): question, sources,
cited claims, open questions, and the independent review's findings and
author dispositions. Each draft, review and response is a new immutable
handoff. Use a tool version that supports the extension; validate received
records with `agentic-continuity validate-handoff --repo <path>` before use.
Schema validity is not a review verdict or proof of source fidelity.
