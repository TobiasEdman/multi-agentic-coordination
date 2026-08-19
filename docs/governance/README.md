# Governance maintenance

This directory is the operational snapshot of controls promoted from session
evidence. Policy ownership is intentionally split:

- `lessons-repo` owns private observations, analysis and the promotion
  catalog.
- `multi-agentic` owns operational policy, skills, templates and validators.
- `public-mirror` receives only the public-safe operational surface.
- Product repositories such as `consumer-d` receive a self-contained
  snapshot; they do not depend on either agentic repository at runtime.

The flow is one-way:

```text
session evidence -> control catalog -> generated policy -> repo snapshot
```

## Update procedure

1. Validate and promote from `lessons-repo`:

   ```bash
   python3 scripts/promote_governance.py --check
   python3 scripts/promote_governance.py --target ../multi-agentic
   ```

2. Validate skills and run the `multi-agentic` test suite.
3. Install the snapshot in governed repositories:

   ```bash
   python3 scripts/install_repo_governance.py ../consumer-d
   ```

4. Verify that `AGENTS.md`, `CLAUDE.md` and `CODEX.md` still route to the same
   snapshot without copying controls:

   ```bash
   python3 scripts/check_runtime_parity.py . ../public-mirror ../consumer-d
   ```

5. Export public-safe files:

   ```bash
   python3 scripts/export_public_governance.py --target ../public-mirror
   ```

`AGENTS.md` is the primary repository instruction document. `CLAUDE.md` and
`CODEX.md` are thin runtime addenda. A runtime addendum may map a control to
hooks, paths or tools, but may not restate, weaken or reinterpret the control.

For Leo, this shared session policy creates no dependency on another product's
code, domain contracts, fixtures, credentials, models or release process.
