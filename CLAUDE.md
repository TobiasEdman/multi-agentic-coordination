# CLAUDE.md — multi-agentic (Claude Code addendum)

> **Read [`AGENTS.md`](AGENTS.md) first.** It is the primary, vendor-neutral agent-facing document. This file only adds Claude Code-specific quirks on top.

## What lives here vs. in AGENTS.md

`AGENTS.md` carries: repo identity, build/test, paths, conventions, multi-agent spec pointers, tracks. Don't duplicate it here.

This file holds **only** the things that are Claude-Code-specific and would be wrong (or weird) in a vendor-neutral document.

## Claude Code-specific quirks

- **Continuity layer (`~/.claude/`).** Sessions in this repo assume `~/.claude/CLAUDE.md` §1–§7 are active and the deterministic hooks (`active-jobs-guard.sh`, `co-authored-by.sh`) are installed. If you're in a clean Claude Code install without these, the conventions in `AGENTS.md` are still policy — they're just not enforced by hooks.
- **Skills.** `/brief`, `/checkpoint`, `/recall`, `/review` are expected to work. Mid-session checkpoints land in `~/.claude/checkpoints/multi-agentic/`.
- **Co-Authored-By trailer.** The `~/.claude/hooks/co-authored-by.sh` hook handles this for Claude. The vendor-neutral `hooks/co-authored-by-dual.sh` in this repo (stub) is the extension that future Codex/Mistral sessions will use.
- **Path-scoped rules.** `.claude/rules/` is the path-scoped rules directory (per `bootstrap-template` W2.4). Empty for now — add files here as the repo grows past ~200 lines of CLAUDE.md / AGENTS.md guidance.

## Verification convention

Per `AGENTS.md` § Build & test:

- **Code change:** `pytest tests/` passes (existing + new tests for the change).
- **Public interface change:** bump version in `pyproject.toml` + CHANGELOG line (CHANGELOG TBD).
- **Smoke:** `PYTHONPATH=src python -c "import agentic_task"` succeeds.

Without a verification artefact: no commit. If verification is impossible in this environment, say so explicitly and ask the user to verify before closing the task.

## Files that must match other files

- [`AGENTS.md`](AGENTS.md) ↔ [`templates/AGENTS.md.tmpl`](templates/AGENTS.md.tmpl) — the template is a vendor-neutral parametrisation of this file (rendered with `repo_kind=multi-agent` for this repo). If they drift, fix the template (this repo dogfoods its own toolkit).
- [`docs/conventions-base.md`](docs/conventions-base.md) and [`docs/conventions-multi-agent.md`](docs/conventions-multi-agent.md) are **canonical content, not templates** — copied verbatim into target repos by the installer (single-agent repos take base only; multi-agent repos take both). If either changes here, every installer-touched repo needs an update — tracked via `agentic-task` install vehicle, not by symlink. The split was introduced 2026-04-27 per `docs/track1-replication-findings.md` Friction #2.
- [`hooks/co-authored-by-dual.sh`](hooks/co-authored-by-dual.sh) ↔ `~/.claude/hooks/co-authored-by.sh` — the dual-vendor hook here will eventually replace the Claude-only hook. Until it does, the global hook is canonical.
- [`.github/workflows/agent-review.yml`](.github/workflows/agent-review.yml) ↔ [`.agents/prompts/{pragmatic,security,docs}-reviewer.md`](.agents/prompts/) — the workflow loads the three reviewer prompts from `.agents/prompts/` at runtime (see the `prompt:` block, `Read .agents/prompts/...-reviewer.md` line). If the workflow is replicated to another repo, `.agents/prompts/` must travel with it or the review job fails on a missing path. Discovered 2026-04-27 per `docs/track1-replication-findings.md` Friction #3.
- `~/.claude/hooks/worktree-{create,remove}.sh` is **global-canonical** (one file per user; lives in `~/.claude/hooks/` because `settings.json` registers them as `WorktreeCreate`/`WorktreeRemove` for *every* repo, not per project). [`hooks/worktree-create.sh`](hooks/worktree-create.sh) and [`hooks/worktree-remove.sh`](hooks/worktree-remove.sh) in this repo are **symlinks → `~/.claude/hooks/`** for diff visibility (so `git log` here surfaces hook changes), not the source of truth. [`tests/test_worktree_hooks.py`](tests/test_worktree_hooks.py) exercises the file via the symlink. Per-repo behaviour overrides live in `~/.claude/worktree-config/<repo>.env` — e.g. `BRANCH_PREFIX="agent/te/claude/multi-agentic-"` + `INSTALL_CMD="uv sync"` for this repo. Other repos that want to dogfood the hook drop their own `<repo>.env`; they don't need their own `hooks/worktree-*.sh`. (Direction was flipped 2026-04-27 per `docs/track1-replication-findings.md` Friction #1 — original "repo-canonical + symlink back" pattern didn't scale beyond one repo.)
