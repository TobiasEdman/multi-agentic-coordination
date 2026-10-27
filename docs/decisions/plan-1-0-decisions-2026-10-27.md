# Decisions on the 1.0 plan's 0.8 train, 2026-10-27

Recorded by Claude (session claude-session-5). Tobias answered these
four questions on 2026-10-27 in an AskUserQuestion prompt, right after saying
"start" to the plan in [`docs/plans/multi-agentic-1.0-2026-10.md`](../plans/multi-agentic-1.0-2026-10.md).
The questions and options below are quoted as they were asked.

| # | Question | Answer |
|---|---|---|
| P1 | Should task records move off the review path, so register, claim, amend and complete become App-backed ref writes and the JSON on main a generated mirror? | Yes, off the review path |
| P2 | Should carry-forward be turned on for a four-week trial, keeping a PASS valid when main moved without touching the PR's paths? | Yes, four-week trial |
| P10 | Should the single-model route become the default when one runtime has been absent for more than 24 hours? | Yes, after 24 hours |
| P17 | Should studies, documents and experiments get a lighter route than production code? | Yes, for all three |

What the decisions do and do not authorise:

- They authorise the work on tasks 0104 (P1), 0105 (P2), 0110 (P10) and
  0114 (P17). Each task still lands through the normal gate.
- P2 supersedes, for the four weeks of the trial only, the 2026-10-06
  decision to keep `strict` on ([phase6-relax-strict-on-main-2026-10-05.md](phase6-relax-strict-on-main-2026-10-05.md)).
  Tobias turns `strict` off himself, after one exercised carry-forward
  landing, and may turn it back on at any time.
- Still open in the plan's §6: CI-built releases and their Actions spend,
  GitHub review approval as the approval carrier, the service split on cluster,
  a per-repository flag for cross-vendor review of private code, and the
  1.0 date.
