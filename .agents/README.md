# `.agents/` — vendor-neutral task-claim convention

This directory is the **coordination substrate** for multi-agent work in the repo. Any runtime — Claude Code, OpenAI Codex CLI, Mistral via OpenCode, a human with a text editor — can read and write the same JSON files. Coordination happens through git push collisions, not through any vendor-specific orchestration layer.

That sentence describes what the substrate *supports*, not who is actually on the other end of this repository. For that, read [`channels.json`](channels.json) — it declares each participant, whether its sessions are local or hosted, and which channels reach it. `agentic-task doctor <repo>` prints it and fails if it drifts from the task ledger. Do not infer the participants from this file, from runtime names in `AGENTS.md`, or from a local session store; two sessions in a row got that wrong and one published the mistake.

Spec source: [`docs/specs/tier2_multi_agent.md`](../docs/specs/tier2_multi_agent.md) §A.

## Layout

```
.agents/
├── README.md     # this file
├── schema.json   # JSON Schema for tasks/*.json (draft 2020-12)
├── handoff-schema.json # schema for immutable cross-runtime handoffs
├── handoffs/<task-id>/*.json # committable records; no LATEST pointer
├── personas/     # canonical cross-runtime agent personas (see personas/INDEX.md);
│                 # synced to ~/.claude/agents/ + ~/.codex/agent-personas.md by
│                 # scripts/sync_agent_personas.py
├── prompts/      # repo-scoped PR-review prompts used by the governed review flow
├── people.json   # the people who review and approve; read from the protected base
├── people.schema.json # its schema (see docs/people.md)
├── review-dispatch.json # headless review and the available vendors (V)
└── tasks/
    ├── 0001.json   # one task = one file (zero-padded 4-digit id)
    ├── 0002.json
    └── archive/
        └── YYYY-MM/   # tasks completed > 30 days ago, moved here
```

`schema.json` is generated from [`agentic_task.schema.TASK_SCHEMA`](../src/agentic_task/schema.py); a pytest test asserts they stay in lock-step.

## Lock protocol (from plan §A.1)

1. **Claim.** Agent picks a `pending` task, writes `status=claimed`, `claimed_by`, `runtime` (`claude|codex|mistral`), `claimed_at`. Commits, pushes.
2. **Push wins → lock acquired.** If push does not confirm success, the CLI exits non-zero and retains the local metadata commit plus its SHA and Git diagnostic. Reconcile explicitly from the agent's dedicated clean worktree; never reset or rebase a caller's working tree automatically.
3. **Complete.** When the work lands (PR merged), set `status=completed`, `completed_at`, `updated_at`. Commit, push.

The reference implementation is the `agentic-task` CLI in this repo (`agentic-task claim|list|complete <repo-path>`). Mutation commands require an exclusively owned clean worktree, serialize cooperating local CLI processes through the repository's shared Git directory, reject task content that changes before commit, and commit only the selected task path. The lock cannot protect against an unrelated editor or process that ignores the protocol in the same worktree; one writing session per worktree is therefore mandatory. Other runtimes are expected to call the CLI via their shell-tool equivalent rather than reimplement the protocol.

## Durable multimodel handoffs

When work moves between runtimes or machines, write one immutable record with
`agentic-continuity handoff --repo <path>`. The record lives under
`.agents/handoffs/<task-id>/`, validates against `handoff-schema.json`, and can
be committed with the task branch. Personal checkpoints, session snapshots,
and live messages stay outside Git in `~/.agents/continuity/`.

**When a handoff is required.** A handoff record is mandatory exactly when
task ownership moves before completion — to another runtime, another machine,
or another session that will continue the work. A task carried by one runtime
from claim to completion needs no handoff; the task file, branch, and PR are
its complete record. Historical tasks without handoffs (0002–0006) fall under
this rule and are not backfilled retroactively: a handoff written after the
fact by someone who was not the executing session would be fabricated
provenance, not evidence.

Do not create `.agents/checkpoints/LATEST.md`: one mutable pointer races across
concurrent tasks and worktrees and encourages raw session narrative to leak
into the repository.

## Structured shared goals

New autonomous work uses a complete `goal` object (`schema_version`,
`objective`, exact `scope`, `acceptance_criteria`, `non_goals`, `constraints`)
and matching `goal_sha256`. The pending task and GoalContract must already be
present on the exact protected base before claim; task creation and code
implementation are separate changes. A candidate-created task, feature-branch
goal rewrite, legacy no-goal task, or mismatched claim ref is human-routed and
cannot receive autonomous merge authority.

`coordination_authority` in a task file is a repository discriminator — a
credential-free sha256 receipt of the canonical remote transport that names
where claim arbitration happened. It authenticates nothing and grants no
authority; autonomous flows require the governance service's claim authority
(claim id, fencing token, lease, handoff binding) instead.

The online governance service, not local task JSON, is authoritative for
autonomous merge. The writer explicitly echoes a short-lived prepared challenge
that binds authenticated identity/vendor, exact goal/head/base/target, protected
policy, pull request, and App-bound CI set. A different-vendor reviewer must
return structured `PASS` for those same bytes and SHA. Any change invalidates
the acknowledgement and review; the GitHub App rechecks them at merge CAS.
`writer_goal_acknowledgement` written by local claim is cooperative continuity
metadata only and grants no authority.

Ambiguity, disagreement, security/legal work, public publication, destructive
or revert work, and protected control-plane changes terminally require a human.
Committed task/PR/service evidence is the cross-machine source of truth; live
messages are notification only. See the installed `.agents/README.md` resource
and `docs/specs/tier2_multi_agent.md` for the full challenge/review flow.

## Trivial lane

Doc/evidence-only changes within the bounds defined in
[`docs/conventions-multi-agent.md` → Trivial lane](../docs/conventions-multi-agent.md)
(≤ 2 files, ≤ 100 lines, no code/schema/workflow/governance paths, no policy
meaning change) go straight to branch + PR without a task file, claim, or
handoff. Everything else claims a task first. Legal, privacy, publication,
and security clearances always take the full lane.

## Cleanup

Tasks with `status=completed` and `completed_at` older than **30 days** are moved to `tasks/archive/YYYY-MM/` (matching their completion month). The repo doesn't archive automatically yet — for now this is a manual `git mv` when the directory grows.

## Examples

A pending task, freshly created by a human:

```json
{
  "id": "0001",
  "subject": "extract bm25 fixtures from rag-repo",
  "status": "pending",
  "created_at": "2026-04-27T13:00:00Z",
  "updated_at": "2026-04-27T13:00:00Z"
}
```

Same task after a Claude agent claims it:

```json
{
  "id": "0001",
  "subject": "extract bm25 fixtures from rag-repo",
  "status": "claimed",
  "claimed_by": "te-claude",
  "runtime": "claude",
  "claimed_at": "2026-04-27T13:01:00Z",
  "created_at": "2026-04-27T13:00:00Z",
  "updated_at": "2026-04-27T13:01:00Z"
}
```

After the PR merges and the agent runs `agentic-task complete`:

```json
{
  "id": "0001",
  "subject": "extract bm25 fixtures from rag-repo",
  "status": "completed",
  "claimed_by": "te-claude",
  "runtime": "claude",
  "claimed_at": "2026-04-27T13:01:00Z",
  "completed_at": "2026-04-27T15:42:00Z",
  "branch": "agent/te/claude/rag-bm25",
  "pr": "https://github.com/TobiasEdman/multi-agentic-coordination/pull/12",
  "created_at": "2026-04-27T13:00:00Z",
  "updated_at": "2026-04-27T15:42:00Z"
}
```

## What this is *not*

- **Not a queue** with priorities, dependencies, or ordering beyond lowest-id-first. `blocked_by`/`blocks` arrays exist in the schema but the CLI doesn't read them yet.
- **Not authoritative for in-flight work.** Once a task is `claimed`, the actual work happens on a branch (per branch-naming convention in `docs/conventions-multi-agent.md` §3) and the PR is the source of truth.
- **Not a replacement for an issue tracker.** Tasks here are short-lived coordination tickets between agents. Long-running roadmap items belong on whatever issue tracker the team uses.
