# multi-agentic

Vendor-neutral toolkit for multi-agent collaborative coding (writer/reviewer pattern, branch-per-agent, file-locks)

## Status

Bootstrapped 2026-04-27 from [`bootstrap-template`](https://github.com/TobiasEdman/bootstrap-template). Edit this README to describe the actual project.

## Setup

```bash
python -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
```

## Usage

TBD.

## Verification

This repo follows the verification convention in [`CLAUDE.md`](CLAUDE.md). Before declaring a non-trivial change done, run:

```bash
pytest tests/
```

## License

MIT. See [LICENSE](LICENSE).

## Notes for Claude Code users

This repo follows the rules in `~/.claude/CLAUDE.md` (continuity-layer §1–§7) and has a repo-specific verification convention in [`CLAUDE.md`](CLAUDE.md). If you don't have the continuity layer installed, see [`bootstrap-template/docs/continuity-layer.md`](https://github.com/TobiasEdman/bootstrap-template/blob/main/docs/continuity-layer.md).
