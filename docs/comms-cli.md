# Inspect and record the next coordination step

`agentic-task comms` consumes the existing US-COMMS-07/08 ledger under
`~/.agents/continuity/comms-protocol/`. Every clone, worktree and machine of
one repository uses the same forge-based repository key (see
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

The ledger file is `comms-protocol/<repository-key>.jsonl`. The key is
`<repository name>--<12 hex>`, where the hex is a SHA-256 prefix of the
normalised URL of the remote named `origin` (or of the only remote when there
is exactly one). Normalisation is forge-neutral: the scheme, credentials, any
port, a trailing `.git` or `/` and the case of the host are ignored, so the
https, `ssh://` and scp-like (`git@host:owner/repo`) forms of one repository
give one key on GitHub, GitLab (including nested groups) and self-hosted
forges. The path keeps its case, because some forges treat path case as
significant; clones must use the same path casing. Every port is ignored
because self-hosted forges often serve ssh on a non-standard port. The URL is
read from the repository's own `config`; `include` directives are not
followed. A repository without a usable remote (none, several without
`origin`, a local path, `file://` or loopback) keeps the earlier key, a hash
of the local Git common directory, and the identity reports `basis: path`.

Before this key existed, the ledger was named after that path key. The first
comms write or continuity hook that runs under the new key moves a lone legacy
ledger to the new name, or combines both ledgers by record in timestamp order
and replays the result; if the combined history is not valid, nothing moves
and the write fails closed until the ledgers are reconciled by hand. A marker
under `key-migrations/` records the completed migration.

`comms status` stays read-only. While the legacy ledger has not yet been
moved it reads that ledger and adds `"key_migration": "pending"` and
`legacy_key` to its output. When ledgers exist under both keys it exits 2:
history is unknown until a write or hook combines them. A watermark is bound
to the ledger path, so a watermark read before the move can never match
afterwards. `comms record` refuses it and says that it predates the key
change; re-read `comms status` and retry with the new watermark.

The installed copy under `~/.agents/lib` and the runtime hooks must be
upgraded together, in one release. Old hooks and a new CLI on one machine
would write under two keys and split each store in two. New code folds a
legacy store that reappears into the forge key on its next use, but old code
never reads the forge-keyed store.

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
