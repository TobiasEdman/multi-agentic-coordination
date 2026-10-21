# Expectation consumer

The source CLI connects existing expectations to session routing, explicit
acceptance and durable attempt tracking. It does not execute commands or
verify remote effects. Phase 4b still requires the reviewed release,
installation decision and actual native acceptance in both author directions.
Green local tests do not establish an installed or autonomous workflow.

## Enroll before new work

Use `agentic-task comms consumer initialize /path/to/repo --if-watermark TOKEN`
once, taking the token from `agentic-task comms status /path/to/repo` (use its
`initial_watermark` when the ledger is absent). The existing ledger schema and
record command stay unchanged. Register new expectations after enrollment.

Initialization is explicit. It is not a way to repair lost progress: every
expectation present before enrollment is marked recovery-only. Registrations
whose timestamps predate enrollment also remain recovery-only, including old
ledger history restored afterward. Restore and reconcile original history
before resuming old work. Clock disagreement fails closed; do not backdate or
rename an expectation merely to evade recovery.

The owner-only journal lives in
`~/.agents/continuity/expectation-consumers/<repository-key>.json`. It stores
progress for ledger identities, not a second queue of work. A missing,
malformed or unsafe journal never means that the action has not run. Preserve
the journal, its retired bindings and the existing ledger together.

## Repository key and migration

`<repository-key>` is the store key. Every clone, worktree and machine of one
repository computes the same forge key, `<repository name>--<12 hex>`, from
the normalised URL of the `origin` remote (or of the only remote). Scheme,
credentials, port, a trailing `.git` and the case of host and path are
ignored. A repository without a usable remote keeps the path key, which
hashes the local Git common directory.
[`comms-cli.md`](comms-cli.md#repository-key) gives the full normalisation
rules and the known limits (remote renames, `insteadOf` aliases, Bitbucket
Server, case-sensitive forges, ports).

Stores keep the path key until the continuity root holds the marker
`~/.agents/continuity/key-scheme.json` (`{"schema_version": 1, "scheme":
"forge"}`). Until then nothing migrates, even from a source checkout, so the
hooks of the installed release keep finding every store. The release that
installs new hooks and `~/.agents/lib` together then runs
`agentic-continuity key-scheme enable --repo <path>` once. That command is
idempotent. Old hooks with an enabled scheme would split every store in two.

Once the scheme is enabled, path-keyed stores are migrated the first time new
code uses the repository: the session inbox and its archive, the comms
ledger, this journal, the corrections log and the checkpoint directory. A lone
legacy store is renamed. When both exist, records are combined by id in
timestamp order. For this journal, a binding present in only one journal is
kept. When both journals bound the same expectation differently, the current
binding stays, the other is kept in the retained history, and the expectation
becomes recovery-only, so a started attempt never becomes runnable again. The
later `initialized_at` is kept.

The inbox, ledger, journal and corrections steps hold the store's own locks.
The checkpoint step holds only the per-key migration lock, which every step
also holds; it links and then unlinks files and never overwrites one. Each
step is idempotent, and a completed migration leaves a marker under
`~/.agents/continuity/key-migrations/`. A step that cannot complete leaves the
legacy store untouched. A consumer command then fails rather than act on half
its history. Hooks never fail on it, not even for a malformed journal.

Liveness records under `active-sessions/` and Codex wake registrations are
not rewritten. Their readers accept both this clone's path key and the forge
key, and the next hook run writes the current store key. Inbox delivery
cursors are kept per session and stay valid, because migrated messages keep
their ids.

The ledger watermark binds the ledger path, and the journal revision covers
the journal's repository key. Tokens read before the migration therefore no
longer match. They are refused with a message naming the key change; re-read
`comms consumer status` and retry with the new watermark and revision.

## Route and accept an action

The registrant uses `consumer status` to read the journal revision and ledger
watermark, then binds the next protocol action:

```sh
agentic-task comms consumer bind /path/to/repo \
  --expectation EXPECTATION_ID --runtime codex \
  --to-runtime claude --to-session RECIPIENT_SESSION_ID \
  --if-watermark LEDGER_TOKEN --if-revision CONSUMER_REVISION
agentic-task comms consumer notify /path/to/repo \
  --expectation EXPECTATION_ID --runtime codex --session SENDER_NATIVE_SESSION_ID \
  --generation BINDING_GENERATION --if-watermark LEDGER_TOKEN
```

Only the registrant may bind or notify; the recipient must match the next
runtime derived from the existing protocol. `RECIPIENT_SESSION_ID` and the
`--session` of bind, status, accept, begin and observe accept the derived
`<runtime>-<16 hex>` id agents see (used as is, never hashed again) or the
native id (derived once). A derived id of another runtime is refused, and so
is a near-miss such as a truncated or upper-cased derived id. The `notify`
`--session` is the *sender's* id and must be the native one: the sender id is
derived from it, so a derived id is refused there. Bindings written before
derived ids were accepted may hold a double-hashed session. `notify` reaches
the real session, but that session cannot see or accept such a binding, so
rebind it. Notify delivers to the bound session even
when it has no active-session record: the binding is the explicit address,
so it is sent as `tell --allow-offline` would be. Runtime/session arguments are
local declarations, not authenticated identities or permission grants.
Both stores are locked during binding and attempt reservation. Rebinding an
unstarted action changes its generation and fences the prior recipient.
A started unresolved attempt prevents rebinding, even after ledger progress.

On receiving the pointer, the designated session reads
`consumer status /path/to/repo --runtime claude --session NATIVE_SESSION_ID`.
It verifies the current work object and applicable authorization, then calls
`consumer accept` with `--expectation`, `--runtime`, `--session`,
`--generation` and the current `--if-watermark`. No other session can accept
that binding. Role changes and actionability flips invalidate the old action;
the registrant binds the newly derived step explicitly.

## Begin once, reconcile after interruption

Immediately before the already authorized action, the recipient calls
`consumer begin` with the same identity arguments and a fresh ledger token.
It must also pass the workflow's primary-source gates. `first_attempt: true`
means only that this intact journal durably recorded its first attempt.
It grants no publication, integration or retry authority.

The attempt and parent directory are fsynced before returning. With a fresh
ledger token and the same current action, a duplicate begin, lost response or
resumed native session returns the same attempt ID with `first_attempt: false`
and `reconcile_only: true`. A stale token is refused; reload the current state.
If the action has advanced or closed, use `status` to recover its attempt ID
and `observe` to record the outcome, since `begin` is then refused. Do not
repeat the external action. Read its existing receipt and current primary
source first. No automatic timeout makes an uncertain attempt runnable again.

After primary readback, use `consumer observe` with the same identity arguments
and `--observation report.json`. The report contains:

```json
{
  "attempt_id": "ATTEMPT_ID_FROM_BEGIN",
  "work_object": "Owner/repository#123",
  "outcome": "effect-present",
  "source_url": "https://api.github.com/repos/Owner/repository/pulls/123",
  "response_sha256": "SHA256_OF_PRESERVED_PRIMARY_RESPONSE",
  "observed_at": "2026-10-05T21:00:00Z"
}
```

`outcome` is `effect-present`, `terminal-no-effect` or `uncertain`. An uncertain
report retains the unresolved attempt. A terminal report is immutable and
never unlocks another attempt for the same action. Reports are local claims:
the CLI validates their shape and original attempt/work identity; it does not
fetch the URL or authenticate the report. It always returns
`completion_verified: false`. Independent evidence and the existing
registrant's ledger resolution remain required. Definitive failure requiring
a new action must go through the existing workflow's recovery decision.

Unresolved attempts remain visible after their expectation advances or closes,
and `observe` can still record their outcome. New protocol steps retain old
attempts in journal history. Terminal expectations cannot be rebound or run.

Repeated notifications and lost inbox delivery acknowledgements are harmless
to attempt reservation. An inactive recipient can inspect its persistent
binding when it resumes even after an inbox message's TTL has expired. This
does not prove that a particular native runtime actually presented the message;
that must be observed in installed acceptance tests.

## Record a correction

When the user says the agent just did something wrong, the `nej` skill
(`/nej`, alias `/wrong`) appends one typed record instead of leaving the
correction as prose to be mined later:

```sh
agentic-continuity corrections add --repo /path/to/repo \
  --runtime claude --session NATIVE_SESSION_ID \
  --rule §1 --severity wrong \
  --what 'Edited the fetch code while the user only asked what it does' \
  --quote 'nej, det var en fråga'
```

`--rule` is `§1`..`§12` (also accepted as `1`, `s1`, `rule-1`) or `unknown`,
the default. `--severity` is `nit`, `wrong` or `costly`. `--what` is one line
of at most 500 characters; `--quote` carries the user's own words verbatim.
`--turn` is optional; without it the command takes the turn counter from the
session's liveness record under `active-sessions/` when one exists, and for a
Claude session derives the transcript path when that file exists. The
timestamp is always real UTC stamped by the command.

Records go to `~/.agents/continuity/corrections/<repository-key>.jsonl`, one
append-only file per canonical repository identity, written under a lock with
fsync and never rewritten except by the one-time repository key migration,
which combines a path-keyed log into it by record id. The command never
touches the session inbox, the comms-protocol ledger, hooks, rules or memory. Read them back with:

```sh
agentic-continuity corrections list --repo /path/to/repo [--since 2026-10-01] [--json]
agentic-continuity corrections list --all
```

The table form prints one record per line; `--json` returns the validated
records plus a count of malformed lines, which are skipped rather than raised.
The record schema (`agentic-correction-v1`) is documented in
`~/.agents/skills/nej/SKILL.md`.

## Address one session

The existing continuity inbox can carry an explicitly addressed message:

```sh
agentic-continuity tell --repo /path/to/repo \
  --runtime codex --session SENDER_NATIVE_SESSION_ID \
  --to-runtime claude --to-session RECIPIENT_SESSION_ID \
  --message 'Read the existing work reference and verify its current state'
```

Both recipient arguments are required together. Without them, `tell` retains
its ordinary repository-broadcast behavior and excludes the sender. An
explicitly addressed message may target the sending session, so its pending
work can be signalled after the current turn.

Only the designated runtime/session is eligible for a Codex queue wake, a
Claude inbox wake, or the message body offered by the inbox hook. Partial or
malformed stored addresses are ignored, never treated as broadcasts. The
stored recipient is the runtime-scoped derived id. `--to-session` accepts that
derived id as shown in inbox `from` and `active-sessions/` records (used as
is) or the native id (derived once); a derived id must match `--to-runtime`.
A matching raw session name in another runtime is a different recipient.

The recipient must have an active-session record for this repository, which
both runtimes write at SessionStart and on cadence and remove at SessionEnd.
Otherwise `tell` exits non-zero, names the recipient and appends nothing.
`--allow-offline` stores the message for a well-formed id of a session known
to be idle or unregistered.

Wake messages remain body-free pointers, and offered message bodies remain
untrusted coordination data. Addressing creates no task claim, approval,
publication or merge authority. Before acting, the consumer must verify the
current durable work object and applicable authorization.

The send receipt reports local persistence and supported wake attempts. It
does not prove presentation, acceptance, execution or completion. Inactive or
unregistered targets may not receive a push; the existing hook-time inbox path
retains the message until its TTL expires. Routing state does not replace
the existing transcript-backed delivery receipt or an external effect receipt.
