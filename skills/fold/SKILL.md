---
name: fold
description: Produce a compact inline summary for continuing after context clearing or before compaction. Use when a long session must continue immediately; unlike checkpoint, fold writes no file.
---

# Fold

Emit a paste-ready inline block with: active goal, shipped outcomes, current
state, resolved threads to stop revisiting, next one to three steps, and
provenance-tagged active rules. Keep recent active state precise and compress
older work to decisions and outcomes.

Do not write a file. Use `checkpoint` for durable cross-session persistence.
Never omit provenance tags from carried rules.

