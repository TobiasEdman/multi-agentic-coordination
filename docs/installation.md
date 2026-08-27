# Installation

`agentic-task init` installs reversible cross-runtime coordination primitives
into an existing Git repository. It never commits, pushes, rebases, resets, or
changes remotes.

## Install the CLI

For development:

```bash
uv sync --extra dev --extra service
uv run agentic-task --help
```

For an operator-reviewed installation, build one wheel, verify its SHA-256,
and install that exact wheel into the intended environment. Do not use an
editable checkout as the trusted online governance adapter.

## Preview coordination protection

The default is always a dry-run:

```bash
agentic-task init /absolute/path/to/repo
agentic-task init /absolute/path/to/repo --json
```

The target must be the root of a clean Git worktree. The preview prints every
planned path and textual diff without changing the filesystem or Git state.

## Apply

```bash
agentic-task init /absolute/path/to/repo --apply
```

The default `coordination` profile manages:

- a delimited cross-runtime block in `AGENTS.md`;
- a delimited Claude mechanics block in `CLAUDE.md`;
- `.agents/README.md` and `.agents/schema.json`;
- `.agents/tasks/.gitkeep`;
- `.agents/handoff-schema.json` and `.agents/handoffs/.gitkeep`;
- `.agents/install-manifest.json`.

Existing instruction files are preserved outside the managed block. Existing
byte-identical artifacts are adopted but not owned, so rollback will not delete
them. Byte-exact known legacy `.agents/README.md` variants are migrated to the
current safe protocol and restored by rollback. Any other differing unmanaged
artifact is a conflict and aborts the whole apply.

A repeated `init` also performs a drift-checked v1 or v2→v3 upgrade when it
finds a trusted manifest and matching machine-local receipt. Published v1 and
v2 resources are retained as byte-exact package snapshots. The upgrade replaces
only managed content, atomically advances the manifest and receipt, and
preserves the original pre-v1 rollback boundary. A second `init` is unchanged.

The optional review profile is explicit because CI configuration can affect
repository policy:

```bash
agentic-task init /absolute/path/to/repo --profile review --apply
```

It adds the three reviewer prompts and a review-resource validation workflow.
Connecting an approved review runner remains a separate repository-specific
action; the workflow must not be made required before that runner exists.

## Roll back

Preview first, then apply:

```bash
agentic-task uninit /absolute/path/to/repo
agentic-task uninit /absolute/path/to/repo --apply
```

Rollback removes only installer-owned files and exact managed blocks. Adopted
files remain. If any managed artifact has drifted from its manifest hash,
rollback aborts without modifying it.

## Safety contract

- One writing session per worktree is mandatory.
- Initial installation rejects tracked, staged, untracked, or conflicted user
  changes.
- A repeated init or rollback may see only exact manifest-known installer
  changes; any unrelated dirtiness aborts.
- Apply is prepared before the first write and restores prior bytes if a later
  write fails.
- Manifest paths and shapes are profile-allowlisted and cannot address `.git`,
  parent directories, or absolute paths. A machine-local receipt under the
  repository's Git common directory authenticates the manifest before repeated
  init or rollback; a copied manifest alone is never trusted.
- Every target is checked before the first write and rechecked immediately
  before mutation. Symlinked parents or leaves and hard-linked files are
  rejected. Existing modes, ownership, timestamps, and extended attributes are
  preserved; recognized macOS/POSIX ACLs and filesystem flags are rejected
  fail-closed.
- Installer-created repository directories are journaled and removed only when
  rollback proves they contain no unmanaged entries.
- The installer makes no Git commit. Review and commit the resulting diff as a
  distinct logical change.

The receipt is intentionally local and is not part of a clone. Run rollback on
the machine/worktree that performed installation. If that receipt is missing,
the installer refuses destructive rollback and requires a manual audit.

Profiles are immutable for one installation. To move from `coordination` to
`review`, run a verified `uninit --apply` and then a new `init --profile review
--apply`.

These local protections are the baseline layer. The fail-closed online write
guard, signed policy, GitHub App, and worker identities are activated
separately for governed autonomous sessions; see `deploy/README.md`.
