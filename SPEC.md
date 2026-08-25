# SPEC — Safe `agentic-task init` and rollback

**Created:** 2026-08-25
**Target repo:** `/Users/example/Developer/multi-agentic-wt-cli-safe-claim`
**Status:** implemented and independently reviewed; pilot execution active

## Context

At the start of this work, the cross-runtime coordination artifacts existed as
templates but the documented `agentic-task init` command was not implemented.
The resulting installer is the gate for the `example-consumer` pilot and the
baseline Codex–Claude collision-protection rollout across repositories under
`/Users/example/Developer`.

## In scope

- Add an idempotent `agentic-task init <repo>` command.
- Make dry-run the default; mutation requires an explicit `--apply` flag.
- Add an atomic `agentic-task uninit <repo>` rollback command with the same
  dry-run/apply contract.
- Provide a minimal `coordination` profile and an explicit additive `review`
  profile.
- Preserve existing repo-specific instructions. For `AGENTS.md` and
  `CLAUDE.md`, manage only a clearly delimited coordination block; never replace
  the surrounding file.
- Materialize `.agents/README.md`, `.agents/schema.json`, and
  `.agents/tasks/.gitkeep` from canonical package resources.
- Write `.agents/install-manifest.json` recording installer version, profile,
  path, ownership/adoption state, and SHA-256 of every managed artifact.
- Write a machine-local trusted receipt under the repository's Git common
  directory. The receipt authenticates the repository-owned manifest before
  idempotent init or destructive rollback.
- Produce human-readable output by default and stable JSON with `--json`.
- Reject dirty target worktrees and any unresolved file conflict before
  mutation.
- Prepare and validate the complete operation before the first target write;
  roll back already-written paths if a later write fails.

## Out of scope

- Activating the online governance service or protected policy.
- Installing administrator-owned global Claude/Codex hooks.
- Changing GitHub branch protection, Apps, secrets, or remotes.
- Automatically resolving semantic conflicts in existing instruction files.
- Enrolling all repos; this feature only supplies the verified installer used
  by the later rollout steps.

## Interface

```text
agentic-task init REPO [--profile coordination|review] [--apply] [--json]
agentic-task uninit REPO [--apply] [--json]
```

- Without `--apply`, both commands print the exact planned actions/diffs and
  make no filesystem or Git changes.
- `coordination` is the default profile.
- `review` contains everything in `coordination` plus the three reviewer
  prompts and `agent-review.yml`.
- Exit `0`: plan/apply succeeded or the requested state already exists.
- Exit `1`: target conflict, dirty worktree, drift from manifest, or atomic
  apply/rollback failure.
- Exit `2`: invalid CLI usage.

## Data & state

- Reads canonical templates from package resources, not the caller's cwd.
- Reads target Git status and existing managed files.
- Writes only the following coordination paths:
  - `AGENTS.md` managed block or a new templated file
  - `CLAUDE.md` managed block or a new thin addendum
  - `.agents/README.md`
  - `.agents/schema.json`
  - `.agents/tasks/.gitkeep`
  - `.agents/install-manifest.json`
- Writes one machine-local receipt under
  `<git-common-dir>/agentic-task/receipts/<worktree-id>.json`; dry-run output
  labels this as `scope: trusted` and shows its exact path.
- The `review` profile additionally writes:
  - `.agents/prompts/{pragmatic,security,docs}-reviewer.md`
  - `.github/workflows/agent-review.yml`
- Existing byte-identical artifacts are adopted but marked `owned: false`, so
  `uninit` does not delete them.
- Known byte-exact `.agents/README.md` variants are migrated as versioned package
  resources; their original bytes are restored by `uninit`. Unknown variants
  still fail closed as semantic conflicts.
- Files created by the installer are marked `owned: true`.
- Managed blocks record their exact pre/post hashes and are removed only when
  their current content still matches the manifest.

## Dependencies

- New dependencies: none; use the Python standard library and Typer already in
  the project.
- Must not break: `claim`, `list`, `complete`, `dryrun`, governance subcommands,
  existing target instructions, or existing `.agents/tasks/*.json` files.
- Off-limits: user credentials, global runtime configuration, Git remotes,
  branches, commits, and pushes.

## Failure modes & verification

| Scenario | Expected behavior | Verification method |
|----------|-------------------|---------------------|
| Default invocation | Exact plan only; no bytes or Git state change | CLI test snapshots hashes/status before and after |
| Dirty target worktree | Abort before planning mutation | Test tracked, staged, untracked, and conflicted states |
| Existing instruction file | Preserve content; add one managed block | Golden diff + idempotency test |
| Managed block already present | No duplicate; report unchanged | Run init twice |
| Existing conflicting managed artifact | Abort atomically with path diagnostic | Conflict fixture, unchanged tree assertion |
| Known byte-exact legacy README | Migrate atomically and restore legacy bytes on uninit | Parameterized package-resource round-trip test |
| Apply fails after an earlier write | Restore all original bytes and remove new files | Fault-injection test |
| Uninit of unchanged installation | Remove only owned artifacts/block | Round-trip hash/status test |
| Managed artifact drifted after install | Abort uninit; preserve user changes | Drift fixture |
| `review` profile | Add reviewer prompts/workflow only when explicit | Profile-specific file-set test |
| JSON output | Stable schema and no prose on stdout | Parse/field assertion |

## Constraints

- One writing session per worktree remains mandatory.
- No destructive Git commands, implicit commit, push, stash, reset, or rebase.
- Never overwrite an unmanaged file silently.
- Every mutation must be reversible from the manifest or the apply-time
  in-memory transaction journal.
- Template/resource lookup must work from an installed wheel.

## Tradeoffs accepted

- Atomic all-or-nothing behavior is preferred over partial installation.
- Rollback ships with init rather than being deferred.
- The default profile installs only coordination primitives; CI review remains
  explicit because it can affect required checks and repository policy.
- Managed blocks permit safe rollout into repos with valuable existing agent
  instructions while keeping ownership narrow and reversible.

## Execution hints

- Files likely to change: `src/agentic_task/cli.py`, a new installer module,
  package-data configuration, canonical templates/resources, `README.md`,
  `docs/installation.md`, and new installer tests.
- Tests to add: CLI dry-run/apply/uninit round trip, idempotency, conflicts,
  dirty states, fault injection, profiles, wheel-resource lookup, and JSON.
- Rollback strategy: `agentic-task uninit <repo> --apply`; on apply-time failure,
  restore the transaction journal immediately and leave no manifest.

## Open questions

- The user did not answer the interview questions directly. The atomic,
  rollback-included, coordination-default choices above are conservative
  assumptions made to preserve forward progress toward the stated full-rollout
  goal. Revisit only if rollout evidence contradicts them.
