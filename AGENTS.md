# AGENTS.md — multi-agentic

> **Read this first.** This is the primary agent-facing document for the repo.
> `CLAUDE.md` and `CODEX.md` are runtime addenda; neither may redefine policy.

## Repo identity

- **Name:** `multi-agentic`
- **Purpose:** Vendor-neutral toolkit for multi-agent collaborative coding — implementation home for the Tier 2 plan.
- **Source spec:** [`docs/specs/tier2_multi_agent.md`](docs/specs/tier2_multi_agent.md) (v2, multi-vendor). Translated from `lessons-repo/docs/plans/tier2_multi_agent.md` commit `2563a7ec`; that path is now a redirect stub.
- **Status:** alpha, private. No public release. No external consumers.
- **Cooperation tier:** 3 — production. See [`docs/conventions-multi-agent.md` §11](docs/conventions-multi-agent.md#cooperation-tiers). Changing it is a reviewed change to this file.

## Who you are coordinating with

**Run `agentic-task doctor .` before you coordinate.** Its first output block
is the channel inventory: who participates, whether their sessions are local or
hosted, and which channels reach them. Start there rather than reconstructing
it from prose or from a local session store.

**Read it for what it is.** The declaration in
[`.agents/channels.json`](.agents/channels.json) is *declared* input, not a
source of truth. doctor validates its schema, cross-checks it against runtimes
that have actually claimed work in `.agents/tasks/` — failing on disagreement —
and confirms a channel's evidence path exists where one is derivable. Anything
it cannot derive offline is printed as **not verifiable offline**, and you
should treat it exactly that sceptically.

In particular, **participant identity is not declared here at all.** An earlier
revision published a `posts_as` field; it was false within a day and nothing
checked it. Identity is proven by the authenticated durable record on GitHub,
which is the only place that can prove it.

Two facts the declaration records have already cost real time. As observed on
2026-09-11, the specific `te-codex` participant behind the durable record did
not register locally; do not generalize that observation to the Codex runtime,
because local Codex sessions are also observed. Re-derive locality from the
current session and durable GitHub record. The `governance` service primitives
are still fail-closed sentinels rather than a usable channel. If this section
and `doctor` disagree, distrust both and check the durable record.

## Build & test

```bash
uv sync --extra dev --extra service && PYTHONPATH=.:src uv run python -m pytest
```

Falls back to plain pip if you don't have `uv`:

```bash
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev,service]"
PYTHONPATH=.:src python -m pytest
```

Smoke gate: `PYTHONPATH=src python -c "import agentic_task"` must succeed (catches import-time failures before they reach CI).

### Worktree bootstrap

When you start in a fresh `.claude/worktrees/<slug>/` (created by `claude -w "<slug>"`), the `WorktreeCreate` hook intentionally does **not** install dependencies — `uv` is not on the system `$PATH` of the non-interactive shell the hook runs in. Run the build & test commands above yourself as the first action in a new worktree session, then proceed with the task. The hook does set up `.env.local` with a deterministic `DEV_PORT` and copies any `.env*` files from the parent.

## Paths

| Path | Role |
|---|---|
| `src/agentic_task/` | CLI package (`agentic-task` entrypoint, when wired). Stub today. |
| `templates/` | Vendor-neutral templates the CLI materialises into target repos (AGENTS.md, `.agents/`, `.github/workflows/agent-review.yml`, `.claude/agents/*-reviewer.md`). |
| `hooks/` | Optional `~/.claude/hooks/` extensions (worktree-create, worktree-remove, co-authored-by-dual). |
| `docs/` | `installation.md`, `conventions-base.md` (universal spec) + `conventions-multi-agent.md` (cross-runtime extension; this repo uses both), `tracks.md` (per-vendor status). |
| `tests/` | pytest tests. Smoke today; real tests as pieces land. |

## Conventions

- **Per-task commits.** Each scaffolding step, each feature, each fix is its own commit. No "init everything" or "WIP" commits.
- **Verify-artefakt before declaring done.** Per global rule §6: every non-trivial change ships with a passing test, a confirming command output, or an explicit "I cannot verify in this environment" note.
- **Attribution names the true contributor** (global rule §7). The agent is `author` *and* committer of work it wrote — `claude-agent <noreply@anthropic.com>`, `codex-agent <noreply@openai.com>` — and the `Co-Authored-By` trailer names the exact model. The Coordinator App identity is scoped to PR/comment authorship (task 0010) and is never a git author, because a local commit does not authenticate as the App. See `hooks/co-authored-by-dual.sh` for the multi-vendor extension; it validates trailers only and cannot enforce the author line.
- **Dogfooding.** This repo's own `AGENTS.md` (this file) is the canonical example of what the toolkit produces. If the template in `templates/AGENTS.md.tmpl` drifts from this file, fix the template.

## Convention spec

Two layers: [`docs/conventions-base.md`](docs/conventions-base.md) is the universal agent-collab spec (per-task commits, verify-artefakt, worktree lifecycle, writer/reviewer, CI-bot). [`docs/conventions-multi-agent.md`](docs/conventions-multi-agent.md) extends it for repos coordinating across runtimes (file locks, branch-per-runtime, multi-vendor trailers). This repo uses both.

Quick pointers:

- **Task lock protocol** — `.agents/tasks/*.json`, one file per task, with a
  deterministic compare-and-swap authority ref per task (plan §A). Reference
  implementation: the `agentic-task` CLI in this repo. Claims are task-level;
  intended file scope is coordinated explicitly.
- **Durable handoffs** — `.agents/handoffs/<task-id>/*.json`, immutable and
  schema-valid. Personal checkpoint history remains in the shared local
  `~/.agents/continuity/` store and is never committed wholesale.
- **Branch-per-agent** — `agent/<initials>/<runtime>/<area>-<slug>` so `git branch --list 'agent/te/codex/*'` filters per runtime.
- **Writer/reviewer pattern** — three vendor-neutral reviewer prompts in [`.agents/prompts/`](.agents/prompts/) (pragmatic / security / docs lenses).
- **Multi-vendor attribution** — [`hooks/co-authored-by-dual.sh`](hooks/co-authored-by-dual.sh) accepts `Co-Authored-By: <Claude|Codex|Mistral>`, `Assisted-by:`, or `Codex-Generated:`.
- **Worktree lifecycle** — Claude-track hooks live in `~/.claude/hooks/` and [`hooks/worktree-{create,remove}.sh`](hooks/) (stubs today, Track 1 #3).
- **Agent-as-CI-bot** — risk-tier × lens × model matrix in `.github/workflows/agent-review.yml` (Track 1 #6, separate session).

## Tracks

The plan splits work into three vendor tracks. Status is tracked in [`docs/tracks.md`](docs/tracks.md).

## Session conduct

Read [`docs/governance/session-governance.md`](docs/governance/session-governance.md)
before non-trivial work. It is the generated, vendor-neutral policy snapshot
promoted from session evidence in `lessons-repo`.

Runtime addenda may map controls to runtime-specific paths, hooks and tools.
They may not weaken, duplicate or reinterpret the controls. When an addendum
appears to conflict with the generated policy, the generated policy wins.

Claude, Codex, and future runtimes use the same personal continuity store at
`~/.agents/continuity/`. Runtime-specific checkpoint, inbox, active-session,
and active-job directories are read-only migration sources. Use the shared
`checkpoint`, `recall`, `tell`, and `handoff` skills; use task-scoped immutable
handoffs for cross-machine transfer, never a mutable `LATEST.md`. `tell`
reaches locally registered sessions only — check the channel inventory above
before assuming it reaches a given participant.

Record a diagnosis as a diagnosis. A checkpoint that states an inference
without the evidence behind it reads as an observation to the next session,
which is how a wrong root cause survives a session boundary.
