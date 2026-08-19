---
name: tell
description: Send a short, non-secret collision or coordination message to another live session in the same repository. Use for ephemeral cross-session coordination; use checkpoint for durable handoff.
---

# Tell

Use the runtime's session messaging capability when available. Otherwise append
a timestamped JSONL record to the configured session inbox keyed by canonical
repository path. Include sender/runtime identity and a unique message id so the
sender does not echo its own message.

Keep messages short and operational, such as files being edited or a branch
collision. Do not send secrets, durable design decisions, or broad standing
rules through the inbox.

