---
name: tell
description: Send a short, non-secret collision or coordination message to every live runtime session in the same repository. Use for ephemeral cross-session coordination; use handoff for durable task-scoped transfer.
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
Git repository identity. Claude and Codex hook adapters read this same inbox;
the sender does not echo its own message. Messages expire after one hour by
default; use `--ttl-seconds` only when a shorter or longer live-session window
is operationally necessary (maximum 24 hours).

Keep messages short and operational, such as files being edited or a branch
collision. Do not send secrets, durable design decisions, or broad standing
rules through the inbox. Durable state belongs in `.agents/handoffs/<task-id>/`.
