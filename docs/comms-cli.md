# Inspect and record the next coordination step

`agentic-task comms` consumes the existing US-COMMS-07/08 ledger under
`~/.agents/continuity/comms-protocol/`. All worktrees of one repository use
the same common-directory identity. Run `agentic-task doctor .` before
coordinating so the participant/channel inventory is visible.

```sh
agentic-task comms status /absolute/path/to/repo
```

The JSON includes the source path, observation time, content watermark,
record count, addressed expectations, next responsible runtime and protocol
step, pending actionability flips, and missed rearm deadlines. This is a
read-only observation of local coordination state. A missing or corrupt
ledger exits 2; a missing ledger is `missing`, with a null watermark, rather
than an assertion that there are no obligations. A valid ledger exits 0,
even when it contains outstanding work or deadline violations.

The watermark hashes the ordered, validated JSON records. Whitespace, JSON
key order and trailing line separators do not change it. It binds the observed
protocol state; it is not a byte-integrity checksum or authentication proof.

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
`--initialize` and the `initial_watermark` returned by missing-state status.
Do not initialize over missing history: recover it from its evidence first.

Read, compare, validate and append run under one advisory file lock shared
by cooperating writers. The record and containing directory are fsynced
before success. A changed watermark rejects the operation without adding
the record. An unchanged retry after a lost response therefore cannot append
twice: inspect the ledger for the exact submitted record before proceeding.
The receipt contains that record and its digest; it is a receipt for a local
append, not an external effect.

A crash during a write can leave an incomplete line. Replay fails closed;
this command does not truncate or silently repair history. Readers do not
take a write lock or create directories, and may similarly fail closed while
a writer is appending. Re-read after the writer finishes before diagnosing
corruption. All processes share a same-UID trust model: locks and watermarks
do not prevent someone from replacing or deleting local files.

A complete final JSON record remains valid if only its line terminator is
missing. The next validated append, while holding the writer lock, preserves
every old byte and adds the missing separator before the new record. A stale
retry still refuses without modifying the file. Incomplete JSON or UTF-8 is
refused unchanged; adding a separator does not salvage partial records.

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
