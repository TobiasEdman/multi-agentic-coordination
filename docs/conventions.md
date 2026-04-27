# Conventions — vendor-neutral spec for multi-agent collaboration

This is the canonical spec for `multi-agentic`. [`AGENTS.md`](../AGENTS.md) is the entry point; this document is the depth.

Source plan (rationale, sequencing, open questions): [`lessons-repo/docs/plans/tier2_multi_agent.md`](https://github.com/TobiasEdman/multi-agentic/blob/main/docs/specs/tier2_multi_agent.md) (v2, multi-vendor; commit `ed8d780`).

## Contents

1. [Vendor neutrality](#vendor-neutrality)
2. [Per-task commits](#per-task-commits)
3. [Verify-artefakt rule](#verify-artefakt-rule)
4. [Attribution — multi-vendor trailers](#attribution)
5. [File locks — `.agents/tasks/`](#file-locks)
6. [Branch-per-agent](#branch-per-agent)
7. [Worktree lifecycle](#worktree-lifecycle)
8. [Writer/reviewer pattern](#writer-reviewer)
9. [Agent-as-CI-bot — risk-tier × lens × model](#agent-as-ci-bot)
10. [Shared context](#shared-context)
11. [Non-goals](#non-goals)

---

## <a id="vendor-neutrality"></a>1. Vendor neutrality

The toolkit assumes **three runtimes** running in parallel against the same repo: Claude Code, OpenAI Codex CLI, Mistral via OpenCode. The spec is shared; runtimes are interchangeable.

Two invariants follow:

- **Conventions are vendor-neutral by default.** File paths, schemas, branch names, trailer formats — none of these embed Claude-specific assumptions. Vendor-specific implementations live in clearly-named addenda (`CLAUDE.md`, `CODEX.md`, `MISTRAL.md`) or under per-runtime directories (`~/.claude/hooks/` is fine; `.agents/prompts/` is fine; `.claude/agents/` for shared content is *not*).
- **Coordination via git, not runtime.** Two agents on different runtimes can't talk to each other directly. They can both read `.agents/tasks/*.json` and `git log`. Everything coordinated between agents goes through one of those two.

When in doubt: would this convention still make sense if the only runtime were Codex? If the answer is "no, the convention bakes in Claude Code", refactor before merging.

## <a id="per-task-commits"></a>2. Per-task commits

Each scaffolding step, each feature, each fix is **its own commit**. No `WIP`, no `init everything`, no bundled refactors-plus-features.

Why: a fresh-context reviewer (human or agent) can review one commit at a time. Bundled commits force the reviewer to hold the entire change in working memory.

Practical limits:

- Commit message: a single conventional-commit subject (`feat(cli): ...`, `fix(hooks): ...`, `test: ...`, `docs: ...`, `chore: ...`) plus a body that explains *why* and lists the verify command.
- One subsystem per commit. If a feature touches the CLI **and** the docs, that's two commits.
- Tests for a feature land in the same commit as the feature (so the commit is verifiable on its own — see §3).

## <a id="verify-artefakt-rule"></a>3. Verify-artefakt rule

Per `~/.claude/CLAUDE.md` §6: **every non-trivial commit ships with a verify artefact**. One of:

- A passing test (named in the commit message).
- A shell command whose output confirms correctness.
- An expected-output diff or screenshot comparison.
- An explicit "I cannot verify in this environment, please verify before closing" note.

Trivial changes (typo fix, log line added, single-file rename) are exempt but should still describe how a human would verify if they wanted.

## <a id="attribution"></a>4. Attribution — multi-vendor trailers

Every agent-authored commit ends with an attribution trailer. The human stays as `author` (so `git blame` and `git log --author=` resolve to the human who asked for the change). The agent identity goes in the trailer.

Per [plan §G](https://github.com/TobiasEdman/multi-agentic/blob/main/docs/specs/tier2_multi_agent.md#g-trailer):

| Runtime | Trailer |
|---|---|
| Claude  | `Co-Authored-By: Claude Opus 4.6 <noreply@anthropic.com>` (or `Assisted-by:` per anthropics/claude-code#36105) |
| Codex   | `Co-Authored-By: Codex <noreply@openai.com>`, `Assisted-by: Codex …`, or `Codex-Generated: <model-id>` |
| Mistral | `Co-Authored-By: Mistral <noreply@mistral.ai>` (TBD — Mistral has no first-party convention yet) |

Validation: [`hooks/co-authored-by-dual.sh`](../hooks/co-authored-by-dual.sh) accepts any of the patterns above. Use it as a `git commit-msg` hook (per agent session) or as a CI check (per PR commit). Single-vendor repos can keep using `~/.claude/hooks/co-authored-by.sh`; this hook is what survives the move to multi-vendor.

## <a id="file-locks"></a>5. File locks — `.agents/tasks/`

Repo-committed JSON, one file per task, with git push as the atomic-lock mechanism (Anthropic C-compiler pattern, scaled to multi-vendor).

Spec: [`.agents/README.md`](../.agents/README.md). Schema: [`.agents/schema.json`](../.agents/schema.json), generated from [`agentic_task.schema.TASK_SCHEMA`](../src/agentic_task/schema.py).

Reference implementation: the `agentic-task` CLI in this repo (`agentic-task claim|list|complete <repo-path>`). Other runtimes are expected to call it via their shell-tool equivalent rather than reimplement the protocol.

The earlier v1 phrasing of "file-lock convention via `.agents/<agent-id>.json`" (per-agent file) was rejected in plan v2 in favour of the per-task model — it scales to multi-vendor and matches the C-compiler pattern.

## <a id="branch-per-agent"></a>6. Branch-per-agent

Branch-naming convention (vendor-neutral):

```
agent/<initials>/<runtime>/<repo-area>-<short-slug>
```

Examples:

- `agent/te/claude/rag-bm25-bench`
- `agent/te/codex/agentic-cli-rewrite`
- `agent/te/mistral/private-repo-dk-extract`

`<runtime>` is mandatory — `git branch --list 'agent/te/codex/*'` then filters per model. Initials belong to the human, not the agent (per [Attribution](#attribution)).

Reserved prefixes for **fully autonomous PRs** (cloud sessions, scheduled tasks): `claude/<slug>`, `copilot/<slug>`, `codex/<slug>`. They distinguish "I drove" from "the model ran unattended."

## <a id="worktree-lifecycle"></a>7. Worktree lifecycle

Same lifecycle for every runtime; per-runtime hooks implement it:

1. **Create** — runtime opens a fresh checkout in an isolated path.
2. **In-flight signal** — open a *draft* PR before the first push.
3. **Ready signal** — mark the PR ready; reviewer = human.
4. **Merge** — squash; commit message gets the runtime's attribution trailer.
5. **Cleanup** — runtime removes the worktree.
6. **Stale** — branch with no commits 7 days + no PR → human deletes or hands off.

Worktree paths:

- Claude: `.claude/worktrees/<slug>` (Claude Code default).
- Codex / Mistral: TBD per runtime. Open question — see plan §B.5. Convention proposal: runtime-specific paths under a shared `.worktrees/<runtime>/<slug>/`.

Implementation files in this repo: [`hooks/worktree-create.sh`](../hooks/worktree-create.sh) and [`hooks/worktree-remove.sh`](../hooks/worktree-remove.sh) (stubs today; Track 1 #3, separate session).

## <a id="writer-reviewer"></a>8. Writer/reviewer pattern

Two roles, never the same context:

- **Writer** — implements the change. Holds the design context built up across the planning conversation.
- **Reviewer** — opens with no design context. Reads the diff fresh. Catches what the writer was too close to see.

Reviewer prompts live in [`.agents/prompts/`](../.agents/prompts/) — three lenses, vendor-neutral:

- [`pragmatic-reviewer.md`](../.agents/prompts/pragmatic-reviewer.md) — code quality, design judgment.
- [`security-reviewer.md`](../.agents/prompts/security-reviewer.md) — concrete security risk introduced by the diff (≥ 80% confidence threshold).
- [`docs-reviewer.md`](../.agents/prompts/docs-reviewer.md) — README / CHANGELOG / docstring drift caused by the diff.

Comment format: `[<runtime>/<lens>] <verdict>` so 3 runtimes × 3 lenses = 9 distinguishable summary comments on a PR.

## <a id="agent-as-ci-bot"></a>9. Agent-as-CI-bot — risk-tier × lens × model

PR review runs as a GitHub Action with a matrix over **lens × model**, gated by a **risk-tier classifier** (Cloudflare-style 3-line bash heuristic on LOC + file count + security-glob match):

- **trivial** (≤ 10 LOC, ≤ 5 files) → docs lens only.
- **lite** (≤ 100 LOC, ≤ 20 files) → quality + docs lenses.
- **full** (anything bigger, or anything touching `auth/`, `crypto/`, `secrets/`, `security/`) → all three lenses.

The model dimension is additive: MVP runs Claude only; Codex and Mistral steps are added when their runtimes are available. Token-budget routing per tier (trivial → 1 model; full → all 3) is a v3 concern.

Workflow file: [`.github/workflows/agent-review.yml`](../.github/workflows/agent-review.yml) (Track 1 #6, separate session). When that lands, the review step needs to load reviewer prompts from `.agents/prompts/` (vendor-neutral path), not `.claude/agents/` as the plan §C.2 draft YAML suggests.

## <a id="shared-context"></a>10. Shared context

Three runtimes need to read the same supporting context (knowledge graph, RAG corpus, repo state, conventions). Two channels:

- **Filesystem** — `.agents/`, `AGENTS.md`, `docs/conventions.md`, `git log`. Every runtime can read these.
- **MCP (Model Context Protocol)** — open standard for tool/context servers. Claude Code, Codex CLI (since 2026-Q1), and OpenCode all support it. The rag-repo MCP server (lives in `lessons-repo/`) is the canonical knowledge layer; all three runtimes consume the same server.

What does **not** travel cross-vendor:

- Claude-specific MCP tools (e.g. `mcp__github_inline_comment__create_inline_comment`). Reviewer prompts must not hardcode tool names.
- Claude Code's `Skill` system, `~/.claude/` filesystem, and the harness echo-back conventions. Those belong in `CLAUDE.md`, not here.

## <a id="non-goals"></a>11. Non-goals

- **No DOCX/PDF in `.agents/`.** Tasks are JSON; specs are Markdown. Binary formats break diffing and hide drift.
- **No secrets in commits.** Trailers are public. API keys, model IDs that include account context, customer identifiers — none of these go in attribution.
- **No vendor-specific tool names in shared prompts.** If a tool is Claude-only, name the *capability* in the prompt and let the per-runtime adapter map to the actual tool (see [`.agents/prompts/`](../.agents/prompts/) and the `agent-review.yml` workflow when it lands).
- **No "smart" auto-resolving of merge conflicts on `.agents/tasks/*.json`.** If two agents claim the same task and both push, one push fails — the loser rebases and picks again. Don't try to merge conflicting `claimed_by` fields.
