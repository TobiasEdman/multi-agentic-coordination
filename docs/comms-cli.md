# Inspect and record the next coordination step

`agentic-task comms` consumes the existing US-COMMS-07/08 ledger under
`~/.agents/continuity/comms-protocol/`. All worktrees of one clone share its
ledger. Once a release enables the forge key scheme, every clone and machine
of one repository uses the same ledger name (see
[Repository key](#repository-key)). Run `agentic-task doctor .` before
coordinating so the participant/channel inventory is visible.

```sh
agentic-task comms status /absolute/path/to/repo
```

For an installed coordination profile, use the profile-bound base Python and
external verifier. With the authenticated paths from the installed README:

```sh
"$OPERATOR_PYTHON" -I -S -B \
  -X pycache_prefix=/dev/null/agentic-toolchain-pycache-disabled \
  "$OPERATOR_VERIFIER" \
  --repo "$REPOSITORY" --operator-prefix "$OPERATOR_PREFIX" \
  --install-profile coordination \
  --runtime-root "$OPERATOR_RUNTIME_ROOT" --git "$OPERATOR_GIT" \
  --trust-root "$OPERATOR_RELEASE_ROOT" \
  --wheel "$OPERATOR_WHEEL" --release-lock "$RELEASE_LOCK" \
  --author-name "${AGENT_AUTHOR_NAME:?this runtime's agent author}" \
  --author-email "${AGENT_AUTHOR_EMAIL:?this runtime's vendor noreply address}" \
  agentic-task -- comms status "$REPOSITORY"
```

The forwarded command must contain exactly `comms`, `status`, and the verified
absolute repository path. Extra arguments or options, relative paths, other
repositories, `comms record`, all consumer commands, `author`, and `integrate`
remain outside this admission. Status uses no governance or publisher
credentials. It reads `Path.home()/.agents/continuity/comms-protocol/`;
the existing comms reader does not honor `AGENT_CONTINUITY_HOME`. It neither
creates missing state nor changes authority. GitHub remains the source for
durable reviews, checks and integration outcomes.

This command requires a released operator containing the admission change.
Source tests alone do not update an installed runtime. Mutation dispatch,
release and native installation acceptance remain separate requirements.

The JSON includes the source path, observation time, content watermark,
record count, addressed expectations, next responsible runtime and protocol
step, pending actionability flips, and missed rearm deadlines. This is a
read-only observation of local coordination state. A missing, empty or corrupt
ledger exits 2; absent and zero-record files are `missing` and `empty`, with a null watermark, rather
than an assertion that there are no obligations. A valid nonempty ledger exits 0,
even when it contains outstanding work or deadline violations.

The watermark hashes a versioned envelope of the resolved ledger path and
ordered, validated JSON records. A token from another repository cannot be reused. Whitespace, JSON
key order and trailing line separators do not change it. It binds the observed
protocol state; it is not a byte-integrity checksum or authentication proof.

## Repository key

Every clone, worktree and machine of one repository computes the same
*forge key*: `<repository name>--<12 hex>`, where the hex is a SHA-256 prefix
of the normalised URL of the remote named `origin` (or of the only remote when
there is exactly one). Normalisation is forge-neutral: the scheme,
credentials, any port, a trailing `.git` or `/` and the case of the host and
of the path are ignored. The https, `ssh://` and scp-like
(`git@host:owner/repo`) forms of one repository therefore give one key on
GitHub, GitLab (including nested groups), Gitea, Bitbucket Cloud and
self-hosted forges. Azure DevOps ssh URLs (`ssh.dev.azure.com:v3/org/project/repo`,
`vs-ssh.visualstudio.com`) and legacy `<org>.visualstudio.com` https URLs
normalise to the `dev.azure.com/org/project/_git/repo` form. The URL is read
from the repository's own `config` file. A repository without a usable remote
(none, several without `origin`, a local path, `file://` or loopback) keeps
the *path key*, a hash of the local Git common directory, and its identity
reports `basis: path`.

### The key-scheme switch

Handoffs carry the forge key now. Local store files (this ledger, the session
inbox, the consumer journal, corrections and checkpoints) keep the path key
until the continuity root contains the scheme marker
`~/.agents/continuity/key-scheme.json` with `{"schema_version": 1, "scheme":
"forge"}`. Without the marker nothing is migrated, not even by new code from a
source checkout, and every store stays where the installed hooks of the
previous release read it. An unreadable or different marker counts as absent.

The release that ships this code must, after it has installed the new hooks
and `~/.agents/lib`, run once:

```sh
agentic-continuity key-scheme enable --repo /absolute/path/to/repo
```

The command writes the marker atomically, then migrates the given
repository's stores; other repositories migrate on their next use. It is
idempotent: a second run leaves the marker and every store unchanged. The
installed copy and the hooks must be upgraded together, in that one release.
A machine running old hooks with an enabled scheme would write under the path
key while the new code reads the forge key, splitting every store in two. New
code folds a legacy store that reappears into the forge key on its next use,
but old code never reads the forge-keyed store.

### Migration

With the scheme enabled, the first comms write, consumer command or
continuity hook for a repository moves a lone path-keyed ledger to the forge
name. If both exist, it combines them record by record in timestamp order and
replays the result. If the combined history is not valid, nothing moves, and
the write fails closed until the ledgers are reconciled by hand. A marker
under `key-migrations/` records the completed migration.

`comms status` stays read-only. Until the path-keyed ledger has been moved,
status reads it and adds `"key_migration": "pending"` and `legacy_key` to its
output. When ledgers exist under both keys, status exits 2: history is unknown
until a write or hook combines them. A watermark is bound to the ledger path,
so a watermark read before the move can never match afterwards. `comms record`
refuses it and says that it predates the key change; re-read `comms status`
and retry with the new watermark.

### Known limits

These are not handled yet and are left for a follow-up task:

- **Changing the remote orphans the stores.** Renaming or transferring the
  repository, or `git remote set-url` to another owner or name, changes the
  forge key. Migration only moves path-keyed stores, so stores under the
  previous forge key are no longer read. Comms writes then fail closed with
  "ledger missing or empty". The marker under `key-migrations/` records the
  key and remote that each migration used.
- **`insteadOf` aliases.** The configured URL is hashed as written. An alias
  such as `gh:owner/repo` with `url.git@github.com:.insteadOf=gh:` gives a
  different key from the URL it expands to.
- **Bitbucket Server / Data Center.** https URLs carry an extra `/scm/`
  segment that ssh URLs lack (`host/scm/proj/repo` vs `host:7999/proj/repo`),
  so the two forms give different keys.
- **Case-sensitive self-hosted forges.** Because path case is ignored, two
  repositories that differ only in case on such a forge would share one key.
- **Ports.** Every port is ignored, so two services on one host with the same
  owner/repo path (for example GitLab on 443 and Gitea on 3000) share a key.
- **Remotes outside the repository config.** A remote defined only through
  `include`, `includeIf` or `config.worktree` is not seen; the key then falls
  back to the path key, or to the only remote that is visible. `basis` reports
  which applies, but nothing warns.
- **Retries.** A migration step that fails is retried on every later use, for
  example on each hook call, until the store is repaired.

The next step is derived from the existing roles:

| Local state | Responsible party | Next protocol step |
|---|---|---|
| Registered or rearmed | Addressee | Address the expectation |
| Unanswered actionability flip | Registrant | Rearm for that flip |
| Addressed | Registrant | Verify the requested result |
| Resolved or expired | None in this local expectation | No further local transition |

An addressed expectation proves neither that execution started nor that it
finished. A locally resolved expectation is still reported with
`completion_verified: false`. Durable review, approval and merge evidence
must be read from their authoritative source before acting or declaring
the underlying assignment complete.

Append one existing protocol record from a JSON file:

```sh
agentic-task comms record /absolute/path/to/repo \
  --runtime codex --record /absolute/path/to/record.json \
  --if-watermark HASH_FROM_STATUS
```

The record must carry the same `from_runtime` as `--runtime`. This is a
consistency check, not authentication. Existing schema, reference,
timestamp and role rules apply. For a deliberately new ledger only, supply
`--initialize` and the `initial_watermark` returned by missing or empty status.
Do not initialize over missing history: recover it from its evidence first.
Recovery must preserve each verified record and end every JSON line with LF.
A truncated or whitespace-only file is unknown history, not an empty workload.

Read, compare, validate and append run under one advisory file lock shared
by cooperating writers on one host. Lock acquisition times out after five
seconds; inspect the active writer before retrying. Network or cloud-synced
homes do not provide cross-host exclusion. Never unlink an active lock file.
New ledger and lock files are mode 0600; existing files and parent-directory
permissions are not tightened. The record and containing directory are fsynced
before success. A changed watermark rejects the operation without adding
the record. An unchanged retry after a lost response therefore cannot append
twice: inspect the ledger for the exact submitted record before proceeding.
The receipt contains that record and `local_record_fingerprint`: SHA-256 of
compact, sorted singleton-list JSON encoded as UTF-8. It is neither the
ledger-bound CAS token nor the `intent_sha256` required by ACK verification.
The existing intent digest format is unchanged. This is a local append receipt.

A crash during a write can leave an incomplete line. Replay fails closed;
this command does not truncate or silently repair history. Readers do not
take a write lock or create directories, and may similarly fail closed while
a writer is appending. Re-read after the writer finishes before diagnosing
corruption. All processes share a same-UID trust model: locks and watermarks
do not prevent someone from replacing or deleting local files.

A complete final JSON record without LF remains readable, but appending is
refused unchanged until history and its terminator have been recovered and
verified. Malformed JSON or UTF-8 is also refused. Lone surrogates, including
in extension fields and keys, fail record validation before a file is opened.
A failed I/O operation may still leave an empty file; the empty-history guard
then requires deliberate initialization or recovery. The concatenation defect
fixed here could destroy local coordination readability, not open a merge gate.

This increment provides a CLI consumer for local expectations. It does not
yet schedule polling, send wake messages, persist newly detected violations,
authenticate authority references, execute assignments, recover uncertain
external effects, or update the installed runtime. Those are separate
acceptance steps for the work-order-to-verified-completion goal. The existing
`tell` channel and primary GitHub records remain the integration points.

Verification is in `tests/test_comms_cli.py` and
`tests/test_comms_writer_concurrency.py`: both runtime directions, role and
terminal enforcement, lost-response retry, stale watermark, missing/corrupt
history, late rearm, and actual competing processes. The race test also
fails against the unlocked base implementation with two accepted registrations.
