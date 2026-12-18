# multi-agentic

Vendor-neutral toolkit for multi-agent collaborative coding — writer/reviewer pattern, branch-per-agent, file-locks, multi-vendor attribution. Implementation home for the Tier 2 plan; the spec lives at [`docs/specs/tier2_multi_agent.md`](docs/specs/tier2_multi_agent.md).

**Start here.** To get agent reviews in your own repository, read
[`docs/start.md`](docs/start.md). [`docs/README.md`](docs/README.md) sorts
every other document by audience, so you can skip what is not for you.

## Status

**Alpha.** Scaffolded 2026-04-27 in a private repository and published here as
`multi-agentic-coordination` with a curated history; releases up to 0.7.9 were
cut from the private predecessor and are not published here. Vendor-neutral spec + reference implementation for Claude Code; Codex and Mistral track adapters are placeholders pending runtime availability.

## Background

The conventions distill a 2026 retrospective of long-running agent sessions and a
four-lens research synthesis that live in a private lessons repository and are not
published. [`docs/patterns.md`](docs/patterns.md) summarises the load-bearing
patterns and cites the primary sources.

## Source spec

The canonical spec for the toolkit lives here:

- [`docs/specs/tier2_multi_agent.md`](docs/specs/tier2_multi_agent.md) (v2, multi-vendor).

The vendor-neutral convention spec lives in two layers: [`docs/conventions-base.md`](docs/conventions-base.md) (universal — per-task commits, verify-artefakt, worktree lifecycle, writer/reviewer, CI-bot) and [`docs/conventions-multi-agent.md`](docs/conventions-multi-agent.md) (extension — file locks, branch-per-runtime, multi-vendor trailers, cross-runtime MCP). Single-agent repos only need base.

## For agents

If you are a Claude Code or Codex session opened in this repo, read
[`AGENTS.md`](AGENTS.md) first and then the generated
[`session-governance.md`](docs/governance/session-governance.md). Runtime
mechanics live in thin [`CLAUDE.md`](CLAUDE.md) and [`CODEX.md`](CODEX.md)
addenda; they do not carry separate policy.

The default skill set is listed in
[`docs/governance/skills.md`](docs/governance/skills.md) and implemented under
[`skills/`](skills/). Governance is promoted one-way from session evidence in
a private lessons repository; this repo never consumes private session data at runtime.

## Setup

```bash
uv sync --extra dev --extra service
PYTHONPATH=.:src uv run python -m pytest
```

Or with plain pip:

```bash
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev,service]"
PYTHONPATH=.:src python -m pytest
```

## Usage — `agentic-task` CLI

Vendor-neutral command for the `.agents/tasks/` lock protocol (plan §A.1). All
three runtimes (Claude / Codex / Mistral) call the same binary. One
compare-and-swap remote ref per task arbitrates claims across agent branches.

```bash
# Claim the lowest-id pending task. Sets status=claimed + claimed_by +
# runtime + claimed_at, commits with required trailers, and atomically
# publishes the task authority ref. Requires a clean worktree. On an
# unconfirmed outcome, exits non-zero and preserves the local commit.
AGENT_ID=te-claude AGENT_RUNTIME=claude \
  agentic-task claim <repo-path> --remote origin

# Select one pending task explicitly; never fall back to another task.
# Requires exactly four ASCII digits and cannot be combined with --resume.
AGENT_ID=te-claude AGENT_RUNTIME=claude \
  agentic-task claim <repo-path> --remote origin --task-id 0039

# List tasks as a plain table. --status filters by lifecycle state.
agentic-task list  <repo-path> [--status pending|claimed|in_progress|completed]

# Complete a task owned by the same identity/runtime. Requires a clean
# worktree and exact authoritative-ref ancestry.
AGENT_ID=te-claude AGENT_RUNTIME=claude \
  agentic-task complete <repo-path> <task-id> --remote origin
```

Omit `--remote` only for a genuinely local-only repository with no configured
remotes. `AGENT_RUNTIME` must be one of `claude | codex | mistral`. The schema
for `.agents/tasks/*.json` is `agentic_task.schema.TASK_SCHEMA` — the same shape
as the on-disk `.agents/schema.json` per repo.

Run mutating commands only from the agent's exclusively owned, dedicated clean
worktree. Cooperating local CLI processes are serialized across linked
worktrees, unexpected task-content changes are rejected before commit, and
commits are restricted to the selected task file. The local lock cannot protect
against an unrelated process that ignores the protocol in the same worktree.
Claims arbitrate tasks, not paths; contributors still coordinate each task's
intended file scope explicitly.
Before committing a remote task, run `agentic-task authority <repo-path>
--remote origin` and store its credential-free `sha256:…` output as
`coordination_authority`. Selecting a fork or mismatched remote fails before a
metadata commit is created. Relative URLs, embedded credentials, URL rewrite
rules, and differing fetch/push targets are rejected.
Cross-machine races are resolved by the remote push; an unconfirmed push
retains the local commit for explicit recovery.

### Initialize a target repository

Preview is the default and performs no writes:

```bash
agentic-task init /absolute/path/to/repo
agentic-task init /absolute/path/to/repo --json
```

Apply the minimal coordination profile explicitly, or opt into the additive
review-resource profile:

```bash
agentic-task init /absolute/path/to/repo --apply
agentic-task init /absolute/path/to/repo --profile review --apply
```

Rollback has the same preview/apply split:

```bash
agentic-task uninit /absolute/path/to/repo
agentic-task uninit /absolute/path/to/repo --apply
```

The installer is atomic, manifest-backed, drift-safe, and never commits or
pushes. See [`docs/installation.md`](docs/installation.md) for the full safety
contract.

## License

Apache-2.0. See [LICENSE](LICENSE) and [NOTICE](NOTICE).
