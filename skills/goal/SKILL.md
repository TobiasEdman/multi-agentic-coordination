---
name: goal
description: Set, show, or re-anchor the single top-level session goal. Use at session start, before an unplanned topic shift, or when the purpose of the work has become unclear. Do not use as a replacement for a task list.
---

# Goal

Maintain one sentence describing what the session is fundamentally trying to
achieve. A plan contains the steps; the goal explains why those steps exist.

- With an argument, echo the goal and record it using the runtime's goal/state
  mechanism when available.
- Without an argument, read the active runtime state or latest checkpoint and
  surface its active goal. Reading session history requires no user approval.
- Before switching to an unplanned sub-topic, restate the goal and ask whether
  the shift is intended.
- Do not infer a new top-level goal from a local implementation detail.

