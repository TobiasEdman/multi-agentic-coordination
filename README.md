# multi-agentic

Vendor-neutral toolkit for multi-agent collaborative coding — writer/reviewer pattern, branch-per-agent, file-locks, multi-vendor attribution. Implementation home for the Tier 2 plan in [`lessons-repo`](https://github.com/TobiasEdman/lessons-repo).

## Status

**Alpha. Private.** Scaffolded 2026-04-27 from [`bootstrap-template`](https://github.com/TobiasEdman/bootstrap-template). No public release. No external consumers. The directory shape is in place; bodies are stubs pointing at the plan.

## Source spec

The canonical spec for the toolkit lives in `lessons-repo`:

- [`docs/plans/tier2_multi_agent.md`](https://github.com/TobiasEdman/multi-agentic/blob/main/docs/specs/tier2_multi_agent.md) (v2, multi-vendor; commit `ed8d780`)

The vendor-neutral convention spec — once authored — will live here in [`docs/conventions.md`](docs/conventions.md).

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

## License

MIT. See [LICENSE](LICENSE).
