# multi-agentic

Vendor-neutral toolkit for multi-agent collaborative coding — writer/reviewer pattern, branch-per-agent, file-locks, multi-vendor attribution. Implementation home for the Tier 2 plan; the spec lives at [`docs/specs/tier2_multi_agent.md`](docs/specs/tier2_multi_agent.md).

## Status

**Alpha. Private.** Scaffolded 2026-04-27 from [`bootstrap-template`](https://github.com/TobiasEdman/bootstrap-template). No public release. No external consumers. The directory shape is in place; bodies are stubs pointing at the plan.

## Source spec

The canonical spec for the toolkit lives here:

- [`docs/specs/tier2_multi_agent.md`](docs/specs/tier2_multi_agent.md) (v2, multi-vendor). Translated from `lessons-repo/docs/plans/tier2_multi_agent.md` commit `2563a7ec`; that path is now a redirect stub.

The vendor-neutral convention spec lives in two layers: [`docs/conventions-base.md`](docs/conventions-base.md) (universal — per-task commits, verify-artefakt, worktree lifecycle, writer/reviewer, CI-bot) and [`docs/conventions-multi-agent.md`](docs/conventions-multi-agent.md) (extension — file locks, branch-per-runtime, multi-vendor trailers, cross-runtime MCP). Single-agent repos only need base.

## For agents

If you are a Claude Code / Codex / Mistral session opened in this repo, read [`AGENTS.md`](AGENTS.md) first. Claude-specific quirks are in [`CLAUDE.md`](CLAUDE.md) as an addendum.

## Setup

```bash
uv sync && uv run pytest
```

Or with plain pip:

```bash
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
pytest
```

## Usage — `agentic-task` CLI

Vendor-neutral command for the `.agents/tasks/` lock protocol (plan §A.1). All three runtimes (Claude / Codex / Mistral) call the same binary; coordination is via git push collisions.

```bash
# Claim the lowest-id pending task. Sets status=claimed + claimed_by +
# runtime + claimed_at, commits, pushes. On non-fast-forward push:
# pull --rebase + retry against another pending task. Prints the
# claimed task id on success.
AGENT_ID=te-claude AGENT_RUNTIME=claude  agentic-task claim  <repo-path>

# List tasks as a plain table. --status filters by lifecycle state.
agentic-task list  <repo-path> [--status pending|claimed|in_progress|completed|blocked|abandoned]

# Mark a task completed. Sets status=completed + completed_at, commits,
# pushes. Preserves claimed_by/runtime/claimed_at.
agentic-task complete  <repo-path> <task-id>
```

`AGENT_RUNTIME` must be one of `claude | codex | mistral`. The schema for `.agents/tasks/*.json` is `agentic_task.schema.TASK_SCHEMA` — same shape as the on-disk `.agents/schema.json` per repo (Track 1 #1 ships that file).

## License

MIT. See [LICENSE](LICENSE).
