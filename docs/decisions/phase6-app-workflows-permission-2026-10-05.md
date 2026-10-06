# Decision needed — Workflows permission for the Coordinator App (Phase 2a)

Prepared 2026-10-05 by Claude for Tobias. **Status: decided 2026-10-05 — yes, narrow the installation first** (Tobias, recorded on #127 comment 6002449863). Observed state, which is separate from the decision: Codex's authenticated App audit at 2026-10-06T06:27Z confirms the installation is narrowed to selected repositories and that `workflows: write` is set on the App, but the permission is not yet present on installation 157524445 (the installation has to accept the App's new permission). Phase 2a/2b publication stays pending until an installation-level readback shows the grant; a later readback supersedes this observation. The agents cannot
and will not change App permissions; this record exists so the decision can be
made in one reading.

## The question

Should the Coordinator App (`multi-agentic-coordinator`, app id 4761928,
installation 157524445) gain **`workflows: write`**?

## Why it is asked

Phase 2a of the adopted plan creates merge-ref check runs from a trusted
reporting job in `.github/workflows/ci.yml` and `agent-review.yml`. GitHub
requires the Workflows permission to push changes to workflow files. Codex's
reporter commit is written and locally verified (139 targeted tests, 31 guard
mutants, publisher tests 32, independent local LGTM; refreshed onto `a0f1883`
as `28c98ff`). Its App publisher **refused before minting any token** because
the permission is absent. Proposal and audit:
`~/.agents/continuity/evidence/multi-agentic/20261005-phase2a/app-permission-proposal.json`.

## What is at stake

- **Without it:** no agent can publish a workflow change under the App
  identity. Phase 2a, 2b and the Codex advisory-lane wiring all touch
  workflows. The carry-forward on `main` (#123) stays dormant, every landing
  keeps invalidating every other open verdict, and the only route for the
  CI-rerun situation seen on #124 is a human click or a refresh commit.
- **With it:** the App can push workflow files. The prepared publisher narrows
  its short-lived token to repository 1222489521 only.

## The scope warning that matters

The installation currently selects **all repositories**. Adding
`workflows: write` therefore widens the App's authority across every
repository it is installed on, not only `multi-agentic`. Narrowing the token
at mint time does not narrow the installation itself.

## Options

1. **Yes, and narrow the installation to `multi-agentic` first** (and
   `example-consumer` if the pilot needs it). Recommended: it gives Phase 2 its
   publication route with the smallest reachable authority.
2. **Yes, as proposed**, installation left on all repositories. Works, with
   the widening above.
3. **No.** Workflow changes then need a human push. Phase 2a/2b and the
   advisory lane become Tobias's steps, and Phase 3's `refresh-base` returns
   to the table.

Rollback for 1 and 2: remove `workflows: write` and reconcile installation
grants; published commits and PRs are unaffected.

## Not in this record

Any other permission, any repository selection change beyond the one named,
and the use of a human token to work around the restriction, which the plan
forbids.
