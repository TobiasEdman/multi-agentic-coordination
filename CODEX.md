# CODEX.md — multi-agentic (Codex addendum)

> Read [`AGENTS.md`](AGENTS.md) first. Codex uses it as the primary repository
> instruction file. This addendum maps the shared policy to Codex mechanics and
> must not redefine or weaken it.

## Codex-specific mechanics

- The vendor-neutral policy is
  [`docs/governance/session-governance.md`](docs/governance/session-governance.md).
  It wins on conflict.
- Skills are discovered from `~/.agents/skills/` and `~/.codex/skills/` in the
  desktop runtime. Install the default set listed in
  [`docs/governance/skills.md`](docs/governance/skills.md).
- Codex session logs live under `~/.codex/sessions/YYYY/MM/DD/`; the analysis
  adapter in `lessons-repo/scripts/session_sources.py` normalizes them with
  Claude sessions before governance rules are measured.
- Checkpoints and session coordination use the configured Codex governance
  roots. Runtime paths are implementation details and must not be copied into
  vendor-neutral prompts or policies.
- The configured root is the shared `~/.agents/continuity/` store. The
  corresponding `~/.codex/` directories are read-only migration sources after
  rollout.
- Use Codex collaboration tools only when the user or applicable instructions
  authorize delegation. The shared policy does not itself grant that authority.

## Verification

Use the same repository commands documented in `AGENTS.md`. Runtime-specific
tool names do not alter the required verification artifact.
