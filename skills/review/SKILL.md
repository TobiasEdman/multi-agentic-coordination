---
name: review
description: Run a fresh-context review of a completed non-trivial change. Use before commit or handoff when independent scrutiny adds value; review is read-only unless the user separately requests fixes.
---

# Review

Give the reviewer the diff or explicit file/range, the acceptance criteria, and
the verification evidence—but not the writer's intended conclusion. Select the
smallest relevant lens: pragmatic correctness, security, documentation, domain,
or UX.

Report concrete findings by severity with file and line references. Distinguish
confirmed defects from questions and residual risk. No findings is a valid
result. Do not silently turn review findings into edits.

