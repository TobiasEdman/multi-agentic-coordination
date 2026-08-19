---
name: team-loop
description: Orchestrate a phased product cascade from discovery to stories, architecture and gap analysis, implementation, and optional UX review. Use only when discovery inputs and a real product phase exist; not for one-off fixes or pure exploration.
---

# Team loop

1. Confirm discovery sources, code root, phase boundary, and output location.
2. Product Owner writes traceable user stories. Pause for user approval.
3. Architect and Developer independently analyze the approved stories. Reconcile
   open decisions and pause for user approval.
4. An implementation agent builds one approved sprint and verifies it.
5. For UI work, run an independent UX review before handoff.

Use runtime-native named roles when available. The user approval gates are
mandatory: never dispatch the full cascade up front, fabricate an earlier
phase's output, or treat the orchestration skill as permission to delegate when
the runtime or user has not authorized delegation.

