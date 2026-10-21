---
name: tell
description: Send a short, non-secret collision or coordination message to every live runtime session in the same repository, or to exactly one addressed session. Use for ephemeral cross-session coordination; use handoff for durable task-scoped transfer.
---

# Tell

Use the canonical command, regardless of runtime:

```bash
~/.agents/bin/agentic-continuity tell \
  --repo "$(git rev-parse --show-toplevel)" \
  --runtime "<actual-runtime>" \
  --session "<actual-session-id>" \
  --message "<short operational message>"
```

It appends one timestamped JSONL record to the shared inbox keyed by canonical
Git repository identity before attempting any wake. Claude's idle hook uses
its supported `asyncRewake` path; Codex sessions registered at SessionStart are
notified through the supported `codex queue` command. Both wake paths carry
only a fixed record pointer, never the message body. A failed wake is reported
but never loses the JSONL record. The sender does not echo its own message.
Messages expire after one hour by default; use `--ttl-seconds` only when a
shorter or longer live-session window is operationally necessary (maximum 24
hours).

## Address one session

Add `--to-runtime <runtime> --to-session <id>` to reach exactly one session
instead of broadcasting. `--to-session` accepts either id form:

- the **derived** id `<runtime>-<16 hex>` that agents actually see, as in an
  inbox record's `from` field or an `active-sessions/` record's `session`;
  it is used as is and never hashed again;
- the **native** id the runtime assigned (Claude session UUID, Codex thread
  id), which is derived once. `active-sessions/` records list it as
  `native_session` when the hook supplied it.

A derived id must match `--to-runtime`; a `codex-…` id with `--to-runtime
claude` is refused. So is anything that looks like a derived id but is not
exactly `<runtime>-<16 lowercase hex>`, for example a truncated or upper-cased
copy, which would otherwise be hashed into an id nobody matches.

The recipient must have an active-session record for this repository that was
updated within the last 24 hours. Both runtimes' SessionStart and cadence
hooks write that record, and SessionEnd clears it. Otherwise `tell` exits
non-zero with an error naming the recipient and appends nothing.

This catches typos and long-dead sessions. It cannot prove that the recipient
is still running: a session that crashed in the last day still counts as
active, and a message sent to it is lost when its TTL expires.

For a session known to be idle or unregistered, pass `--allow-offline`. Hosted
or other-machine Codex sessions often have no local record. A well-formed id
is then stored, and the session sees it at its next inbox hook if that happens
within the TTL. Only the addressee is
eligible for a wake or for the message body; a broadcast (no `--to-*`) is
unchanged and still excludes the sender.

Keep messages short and operational, such as files being edited or a branch
collision. Do not send secrets, durable design decisions, or broad standing
rules through the inbox. Durable state belongs in `.agents/handoffs/<task-id>/`.
GitHub refs, SHA-bound reviews, checks, and merge state remain authoritative;
neither the JSONL record nor a successful wake proves approval or completion.
