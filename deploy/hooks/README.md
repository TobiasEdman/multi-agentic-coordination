# Operator-installed online write guard

These files are examples for an operator-managed `PreToolUse` configuration.
They are not active from this repository and must never be copied into the
example-consumer worktree as the trusted instance.

Build and review one wheel, verify its SHA-256 out of band, and install only
that wheel into an immutable, administrator-owned prefix named
`/opt/multi-agentic-governance/sha256-<wheel-sha256>`. Copy
`agentic_prewrite_adapter.py` into that prefix's `bin` as
`agentic-prewrite-adapter`, mode `0555`, beside the wheel-installed
`agentic-task`. Write only the 64 lowercase hex digest plus a newline to
root-owned mode-`0444` `WHEEL.SHA256`. Replace the placeholder in exactly one
runtime template with that absolute prefix. The adapter verifies this layout,
drops ambient Python/Git/secret environment, and execs the absolute canonical
command without a shell. The prefix and all parents must be root-owned and
non-writable by every proposer/worker account. Do not point the command at a
checkout, editable install, mutable virtual environment, `PATH` lookup, shell
wrapper, or symlink.

For Codex, merge `codex-hooks.example.json` into the operator-controlled
`~/.codex/hooks.json` or the organization's managed requirements. For Claude,
merge `claude-settings.example.json` into the operator-controlled
`~/.claude/settings.json`. Prefer a managed configuration. If a user-scoped
file is used, the proposer account must not be able to replace the file or its
parent directory; enforce that with OS ownership/ACLs before an active session.

`active-binding.example.json` documents the schema only. Manual JSON, copying
that example, and editing an old latch are not activation procedures. From the
reviewed protected `main` commit, run `deploy/create_active_binding.py` once:

```text
python deploy/create_active_binding.py \
  --repository-root /absolute/path/to/example-consumer \
  --worker-catalog-file /managed/worker-catalog.json \
  --policy-bundle /managed/protected-policy-bundle.json \
  --policy-evidence-key-file /run/secrets/policy_evidence_key \
  --integration-app-id REPLACE_WITH_EXACT_APP_ID \
  --installed-prewrite-file /opt/multi-agentic-governance/sha256-REVIEWED/lib/python/site-packages/agentic_task/prewrite.py \
  --agentic-task-executable /opt/multi-agentic-governance/sha256-REVIEWED/bin/agentic-task \
  --git-executable /usr/bin/git \
  --allowed-read-tool Read \
  --allowed-read-tool Glob \
  --allowed-read-tool Grep \
  --allowed-read-tool view_image \
  --allowed-read-tool update_plan \
  --db-password-file /run/secrets/postgres_runtime_password \
  --output /managed/private-directory/example-consumer-active-binding.json
```

The generator uses the restricted runtime database role and PostgreSQL clock,
reconciles the exact active registration and provisioned worker catalog,
re-verifies fresh signed policy evidence, and checks the local clone's origin,
`main` commit, and policy through the absolute offline Git executable. It hashes
the installed `agentic_task/prewrite.py`, pins the absolute installed
`agentic-task`, emits no generic Bash executable allowlist, and creates a new
mode-`0600` non-symlink file atomically without overwrite. Its existing parent
directory must be current-user-owned mode `0700`, outside the clone. The Git
path is used only by this offline generator and is not admitted into the active
session.

Set `AGENTIC_GOVERNANCE_ACTIVE_BINDING_FILE` to that generated file in the
managed launch profile. The containing directory and launch profile must be
managed so the proposer cannot replace either. Once this latch matches a valid
active-capable policy, origin, protected `main`, policy, adapter, or config loss
is a denial rather than a return to inactive/no-op behavior.

The parent process must provide these live values, never model-authored tool
input:

- `AGENTIC_GOVERNANCE_URL`
- `AGENTIC_GOVERNANCE_TOKEN_FILE`
- `AGENTIC_GOVERNANCE_ACTIVE_BINDING_FILE`
- `AGENTIC_GOVERNANCE_TARGET_BRANCH=main`
- `AGENTIC_GOVERNANCE_SESSION_ID`
- `AGENTIC_GOVERNANCE_TASK_ID`
- `AGENTIC_GOVERNANCE_FENCING_TOKEN`

The managed matcher is `*`, so unknown local, MCP, or specialized tools reach
the default-deny adapter instead of bypassing it. The command is synchronous.
It no-ops for unrelated or non-opted-in repositories. Once the protected policy
and local origin opt in, generic shell commands, missing context, service loss,
registration drift, stale fencing, and authorization denial all fail closed.
Only repo-scoped intrinsic read tools and the exact pinned `agentic-task`
governance workspace brokers are admitted; no generic Bash executable is a
trusted read path.

Before every active proposer session, the operator must verify the wheel hash,
absolute entrypoint, config hash/ownership, matcher, timeout, parent variables,
and a deliberate denied-write smoke test. The active proposer launch profile
must expose only the allowlisted read tools, governed edit tools, and reviewed
workspace brokers; all other mutation-capable tools/MCP servers are disabled.
Hook disabling, bypass-hook trust, an approval that ignores
`permissionDecision: deny`, or a mutation tool not intercepted by the wildcard
matcher invalidates the session. Repo-local hooks may be additional defense,
but are never the trusted guard.
