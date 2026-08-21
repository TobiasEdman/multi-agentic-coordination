# Session governance

> Generated from `lessons-repo/docs/governance/control-catalog.json`.
> Catalog `2026-08-21`, SHA-256 `29eca6643ed72ab2`. Do not hand-edit.

These controls apply equally to Claude and Codex. Runtime addenda explain
mechanics only; `AGENTS.md` and this document carry the policy.

## 1. Intent before action

Treat questions, diagnoses, preferences and curiosity as requests for explanation or clarification, not authorization to mutate state. Act when the active request contains an explicit directive.

Mechanism: **policy**. Supporting skills: none.
Evidence: misunderstandings, post-rework-evidence.

## 2. Context echo

Echo user-stated rules, multi-step plans and source or scope changes before acting. Persist only provenance-tagged rules; never promote an agent inference to a user rule.

Mechanism: **policy**. Supporting skills: none.
Evidence: misunderstandings, self-propagating-rule.

## 3. Running code read only

Treat code used by a running job, server or fetch as read-only until the user explicitly directs a change. Questions about running code receive answers, not edits.

Mechanism: **policy+hook**. Supporting skills: none.
Evidence: pitfalls.

## 4. Goal anchor

Maintain one explicit top-level session goal and re-anchor it before an unplanned topic shift. A task list tracks steps; it does not replace the goal.

Mechanism: **skill**. Supporting skills: `goal`.
Evidence: sessions-2026-07-03.

## 5. Checkpoint resume

Checkpoint long sessions and milestones, recall existing history without asking permission, and fold context before destructive compaction. Include active goal, next steps and provenance-tagged rules.

Mechanism: **skill+hook**. Supporting skills: `checkpoint`, `recall`, `fold`.
Evidence: post-rework-evidence, sessions-2026-07-03.

## 6. Front load context

Before non-trivial work, establish repository path, environment, key files, prior attempts, non-goals and the concrete ask. Use a specification handoff when requirements remain ambiguous.

Mechanism: **skill**. Supporting skills: `brief`, `spec`.
Evidence: what-worked.

## 7. Verify before done

Do not declare non-trivial work complete without an observable verification artifact. Validate intermediate computational output as well as final changes, and use a fresh-context review when risk warrants it.

Mechanism: **policy+hook**. Supporting skills: `review`.
Evidence: post-rework-evidence, continuous-analysis.

## 8. Agent attribution

Keep the human as commit author and identify the actual assisting runtime or model in a trailer. Never use a stale pinned identity.

Mechanism: **policy+hook**. Supporting skills: none.
Evidence: post-rework-evidence.

## 9. Save expensive artifacts

Persist expensive research, simulations, fetched data and other hard-to-reproduce artifacts when they are produced; checkpoints preserve narrative, not artifacts.

Mechanism: **policy**. Supporting skills: none.
Evidence: sessions-2026-07-03.

## 10. Invariants as checks

Translate physical, geometric, schema and numeric invariants into executable assertions or validation commands before presenting results. Prose restatement alone is insufficient.

Mechanism: **policy**. Supporting skills: none.
Evidence: sessions-2026-07-03.

## 11. Concurrent session isolation

Register writing sessions in the shared runtime-neutral registry, isolate live branch or worktree collisions, and acquire exclusive repository-relative write claims before mutation. Use expiring leases, audited stale takeover, durable handoffs and the shared local inbox through the canonical CLI.

Mechanism: **policy+skill+hook+cli**. Supporting skills: `worktree`, `tell`, `coordination`.
Evidence: concurrent-sessions, cross-runtime-contract-2026-08-20.

## 12. Phased product orchestration

Use the named-role product cascade only when discovery inputs and a real product phase exist. Preserve user approval gates between stories, architecture and implementation.

Mechanism: **skill**. Supporting skills: `team-loop`.
Evidence: sessions-2026-07-03.

## 13. Evidence based implementation level

Use the highest-level implementation that meets measured requirements. Keep Python for orchestration, ingestion and analysis when it remains adequate; profile before optimizing, and move only verified hotspots behind a small stable interface when lower-level implementation is justified. Broad language migrations require an explicit user directive and before-and-after verification.

Mechanism: **policy**. Supporting skills: none.
Evidence: language-level-selection.
