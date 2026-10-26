# Operator-installed online write guard

These files are inert examples for an operator-managed synchronous
`PreToolUse` configuration. They are never trusted from this checkout and must
not be copied into the example-consumer worktree or executed as authority code.
`agentic_prewrite_adapter.py` is deliberately a refusal shim so an obsolete
installation cannot silently regain authority.

The production hook is one fully expanded, immutable argument vector:

1. the authenticated profile's absolute base Python;
2. `-I -S -B` and the disabled bytecode-cache prefix;
3. the wheel-owned `verified_toolchain.py` from a noneditable
   `coordination` installation;
4. its exact repository, runtime, Git, detached receipt, wheel, HTTPS service
   origin, owner-only credential root, signed active-binding receipt, session,
   task, and fencing-token bindings; and
5. `agentic-task -- governance pre-write-hook`.

The checked-in JSON examples show that complete shape. Replace every
`REPLACE_...` and `/absolute/...` value, including the live session/task/fence,
then install the rendered JSON under an administrator-controlled parent. Never
point any argument at a checkout, editable install, mutable tag, PATH lookup,
shell wrapper, direct virtualenv console script, or symlink. The command string
contains no `$` expansion and invokes no repository file.

For Codex, merge the rendered `codex-hooks.example.json` into managed
requirements or an operator-controlled `~/.codex/hooks.json`. For Claude, do
the same with `claude-settings.example.json`. The proposer must be unable to
replace the file or any parent directory. The matcher remains `*`, the hook is
synchronous, and a runtime that ignores `permissionDecision: deny` is not a
supported active proposer.

## Create the signed host binding

`active-binding.example.json` documents the complete receipt shape only.
Manual JSON, editing an old receipt, and the repository refusal shim
`deploy/create_active_binding.py` are never activation procedures. Run the
wheel-owned operator command through the exact verified launcher:

```text
/absolute/reviewed-runtime/local/bin/python3.12 -I -S -B \
  -X pycache_prefix=/dev/null/agentic-toolchain-pycache-disabled \
  /absolute/operator/operator-venv/lib/python3.12/site-packages/agentic_task/verified_toolchain.py \
  --repo /absolute/path/to/example-consumer \
  --operator-prefix /absolute/operator/operator-venv \
  --install-profile operator \
  --runtime-root /absolute/reviewed-runtime \
  --git /absolute/reviewed-runtime/bin/git \
  --author-name "Operator Name" --author-email operator@example.invalid \
  --trust-root /absolute/operator/release \
  --release-lock /absolute/operator/release/toolchain-lock.json \
  --wheel /absolute/operator/release/multi_agentic-0.7.8-py3-none-any.whl \
  --governance-url https://governance.tailnet.example \
  --governance-credential-root /absolute/operator/governance-credentials \
  --governance-origin-file /absolute/operator/governance-credentials/origin.txt \
  --governance-token-file /absolute/operator/governance-credentials/governance.token \
  --operator-data-root /absolute/operator/operator-data \
  agentic-active-binding -- \
  --target-branch main \
  --request-id active-binding-REPLACE_WITH_UNIQUE_NONCE \
  --allowed-read-tool Read --allowed-read-tool Glob \
  --allowed-read-tool Grep --allowed-read-tool view_image \
  --allowed-read-tool update_plan \
  --output /absolute/operator/operator-data/active-bindings/example-consumer-REPLACE_WITH_UNIQUE_NONCE.json
```

The launcher binds and rechecks every repository/runtime/config/credential
root. The service transaction binds organization, repository, protected
policy, exact host path, profile Git path and digest, authenticated principal,
delegation root, session, credential, expiry, and revocation state. It returns
an opaque HMAC-signed receipt; the signing secret never reaches the host. The
host publishes the mode-`0600` receipt atomically from absence in the
launcher-bound mode-`0700` output root. Reuse, overwrite, symlink, hardlink,
parent swap, expired receipt, revoked receipt, stale policy, or service loss
fails closed.

Before rendering the hook, set these live bindings to the same authenticated
principal/session used to register the receipt:

- governance HTTPS origin and its exact owner-only token/origin files;
- `AGENTIC_GOVERNANCE_ACTIVE_BINDING_FILE` (the signed receipt above);
- target branch `main`;
- current session ID, task ID, and positive fencing token.

The verified launcher supplies the profile-bound absolute Git executable to
the packaged hook. Intrinsic `Read`, `Glob`, `Grep`, `view_image`, and
`update_plan` calls are admitted only within the exact repository. Governed
structured edit calls are sent to the service for path authorization. Every
`Bash` call, every direct console-script broker, every unknown tool, and every
unhooked mutation-capable MCP path is denied. Publishing from an autonomous
proposer session therefore remains unsupported until a separately reviewed
structured publisher exists; no shell exception is implied.

Before each active session, the operator verifies the release receipt, exact
launcher argv, managed-config ownership/hash, wildcard matcher, live receipt,
session/task/fence, and a deliberate denied-shell and denied-write smoke test.
Hook disabling, bypass-hook trust, or a mutation path outside this wildcard
guard invalidates the session. Repository-local hooks may add defense in depth
but are never the trusted guard.
