---
name: wrong
description: English alias for /nej. Record, in one line, that the agent just did something wrong, as a typed correction record instead of prose. Only records; never changes hooks, rules, or memory.
---

# Wrong

`/wrong` is the English alias for `/nej`. Follow `~/.agents/skills/nej/SKILL.md`
exactly: parse `[§N | N | unknown] [nit | wrong | costly] <what happened>`,
quote the user verbatim, and append one record with

```bash
~/.agents/bin/agentic-continuity corrections add \
  --repo "$(git rev-parse --show-toplevel)" \
  --runtime "<actual-runtime>" \
  --session "<actual-session-id>" \
  --rule "<§N|unknown>" --severity "<nit|wrong|costly>" \
  --what "<one-line summary>" --quote "<user's words>"
```

The schema, storage path, read commands and the list of things this skill
must never do are documented in the `nej` skill and are not repeated here.
