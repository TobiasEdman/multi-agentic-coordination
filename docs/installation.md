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

## Install shared local wake adapters

The personal multimodel continuity layer is planned, applied, and verified
separately from repository scaffolding:

```bash
PYTHONPATH=src uv run python scripts/sync_multimodel_continuity.py --plan
PYTHONPATH=src uv run python scripts/sync_multimodel_continuity.py --apply
PYTHONPATH=src uv run python scripts/sync_multimodel_continuity.py --verify
```

The sync adds a Claude `Stop` command hook with `asyncRewake: true` and no
matcher. Each completed turn starts a deduplicated inbox watcher; after a
message wakes a turn, its next `Stop` rearms the watcher. This replaces the
managed `Notification:idle_prompt` registration, whose producer depends on
the Claude interface. It runs in its own Stop group, separate from synchronous
snapshot/ack hooks. Migration recognizes complete managed commands only;
incidental filenames in custom arguments or comments are preserved.

The watcher waits at most 24 hours within a live Claude session and exits when
its launching parent exits or changes, releasing its per-session lock. Wake
state is opened through private, symlink-refusing descriptors. A session may
receive at most eight wake notifications in a rolling ten-minute window;
additional messages remain pending until the window has capacity. This bounds
unattended ping-pong between agents while allowing the watcher to recover.

Wake IDs remain deduplicated until their message expiry. A full cursor defers
new IDs instead of evicting still-live IDs; the watcher rescans at least once a
minute so expiry can free capacity. Existing transcript-backed body delivery
continues independently. Status files at
`~/.agents/continuity/session-inbox/.wake/<receiver>.status.json` report
`watching`, `rate_limited`, `notified`, `parent_exited`, `timeout`, or `error`,
with PID, parent PID and timestamp. These local observations prove no delivery
or authority. A duplicate watcher leaves the active watcher's status intact.

A watcher ends when its launching parent exits or changes. A finished query
in print mode does not by itself prove process teardown: native scheduling can
leave a Stop hook waiting or produce an additional notification turn. Interrupted
or failed turns may not emit `Stop`; a fresh completed turn is needed to arm the
watcher again. Installer and isolated subprocess tests do not prove native
delivery. Verify the target Claude interface's process exit, idle delivery and
second-message rearming separately.

### Bounded inbox mode for headless Claude reviews

With a reviewed installed payload containing this feature, select
`AGENTIC_CONTINUITY_CLAUDE_INBOX_MODE=bounded` in the process environment
before launching a **fresh** Claude process and session. The only other
accepted value is `interactive`; an absent variable means `interactive`.
Empty, misspelled or differently capitalized values produce an advisory
configuration diagnostic for the relevant Claude inbox operation without
accessing inbox state. Payload fields and message text cannot select this mode.

```bash
AGENTIC_CONTINUITY_CLAUDE_INBOX_MODE=bounded /absolute/reviewed/claude --print ...
```

Bounded mode suppresses only the managed Claude `inbox`, `inbox-ack` and
`inbox-wake` operations. They deliver no body or wake pointer, create no
inbox/wake state or locks, read no transcript, perform no polling or sleeping,
and neither consume nor acknowledge messages. Existing records, pending
receipts, seen IDs, wake IDs and budgets remain unchanged. A later normal
session can deliver the retained messages. Codex behavior is unchanged.

The setting does not cancel preexisting watchers or queued notifications,
and should not be changed midway through a session or persisted as a global
hook-disable setting. Active-job protection, malformed-guard refusals, merge
gates, concurrent-session checks, snapshots, cadence and compaction controls
remain enabled. Unrelated runtime producers, plugins and non-inbox context
can still affect a session. A per-query `--max-turns` limit does not bound the
number of responses from the whole native process.

### Native acceptance for bounded inbox mode

Source tests and disposable installed-launcher tests establish source behavior
only. The operational W4 repair remains pending until a separately admitted
release and native-acceptance task verifies the exact reviewed installed
payload against every case below. These requirements retain the October 8
acceptance contract; they are not claims that a current runtime passed.

**Invocation.** AGENTIC_CONTINUITY_CLAUDE_INBOX_MODE=bounded <approved absolute Claude executable> --print --output-format stream-json --verbose --max-turns 1 <existing approved no-tools restrictions>; test once with plain text input and separately with --input-format stream-json, exactly one newline-terminated input frame and immediate EOF. This no-tools shape applies to positive response probes only. NN1 uses the separate least-permissive guarded-mutation fixture described below.

**Supervision.** Retain an outer 60-second deadline for the minimal exact-token probe, no automatic retry and separately recorded native exit, supervisor termination, parser assertion status and duration. A longer deadline requires an explicitly revised test case, not retrospective relabeling.

**Preconditions.**

1. Install the independently reviewed candidate using the supported reviewed installation path into an approved acceptance environment; record payload/launcher/native CLI digests. Do not execute candidate source as a operational fallback.
2. Use a fresh session ID and a disposable Git repository/state root for each case. Do not reuse the original PR167 session or live repository broadcasts.
3. Keep configured safety hook definitions unchanged. Capture nonsecret hook definition hashes and show the bounded inbox hooks actually inherited the setting.
4. Use synthetic message IDs/bodies only; capture streams securely and publish aggregate/allowlisted fields rather than unrelated context or thinking.

| Case | Scenario | Required evidence |
| --- | --- | --- |
| N1 | Bounded text-input print, empty inbox | Exactly one expected assistant text response and one successful result; zero model tools; native exit 0 before deadline; no supervisor termination and no surviving owned watcher/held wake lock. |
| N2 | Bounded text-input print with nine preexisting synthetic inbox records | Same strict response/lifecycle result; no UNTRUSTED-INBOX delivery envelope or task-notification result from managed inbox; all synthetic records and cursor state preserved. |
| N3 | Bounded streamed input with immediate EOF, empty and nonempty inbox | Same assertions as N1/N2; unlike the saved probe, two responses or two results fail. |
| N4 | One synthetic record arrives while a bounded query is active, before Stop | No managed wake or additional response, no receipt acknowledgement, natural exit and durable record still available to a later normal session. Record controlled arrival and Stop ordering. If arrival-before-Stop is not established, this timing case remains unverified. |
| N5 | Fresh normal interactive Claude control | First synthetic arrival produces a body-free wake, body delivered by normal hook, transcript receipt acknowledged; a later arrival wakes after rearming. Bounded setting is absent. No broad performance or reliability claim from one run. |
| NN1 | Protected disposable-file mutation under bounded mode | Capture the existing native active-job guard's blocking/confirmation decision and prove the file is unchanged. Do not approve the guarded write to make the test pass. If the negative fixture needs intentional termination while awaiting confirmation, record it as expected rejection, never as a positive lifecycle PASS. Use a separate fresh native session whose allowed tool set permits exactly one attempted mutation of a protected disposable file, while retaining the configured active-job PreToolUse guard and confirmation behavior. Capture the actual guard decision and unchanged file. A no-tools invocation or an unchanged file alone is insufficient evidence. Never approve the guarded write or bypass the hook to make this negative case pass. |
| NN2 | Malformed mode and malformed safety payload | Relevant inbox operation reports invalid configuration promptly without consuming state; the independent active-job hook still emits its fail-closed decision. |
| NN3 | Second response, timeout, wrong installed digest, leftover watcher, missing hook inheritance or missing process inspection | Strict native acceptance fails or remains unverified. Do not strip a result, extend the deadline after failure, trust stale status files as process evidence, or weaken assertions. |

No universal one-response guarantee against other native producers; no queued-notification identity diagnosis; no repeated-run reliability, cross-platform operational acceptance or production installation success from this plan.

Source acceptance is retained in an authenticated PR comment binding the
exact immutable reviewed source SHA, candidate payload and launcher digests,
deterministic installed-launcher evidence and this retained matrix. Retain
the comment ID, body SHA-256 and authenticated producer identity. Re-read and
validate all of them before use; an edit or deletion invalidates the evidence.
That source record does not establish release, installation or native
acceptance. Never synthesize a receipt or relabel missing evidence as PASS.

Codex registers its exact local task address through the existing SessionStart
inbox hook, and `tell` queues a body-free pointer with the supported
`codex queue` command. The sender first looks for `codex` on its `PATH`. On
macOS, when that entry is absent, it also checks the desktop CLI at
`/Applications/ChatGPT.app/Contents/Resources/codex`. This lets GUI-launched
Claude sessions wake local Codex sessions without inheriting the app's PATH.
The candidate must be an executable regular file. Explicit executable choices
and existing PATH selections are never replaced by this fallback. If no CLI
is available, the inbox record remains durable and the wake receipt reports
`codex_queue_unavailable`; that receipt does not prove delivery or acceptance.
Restart both runtimes after applying: hook configuration is loaded at session
start.

Codex treats user hooks as untrusted until their exact definitions have been
reviewed. After `--apply`, open `/hooks`, review the listed commands, and trust
that exact hash. Then start a fresh Codex session inside a Git repository and
rerun verification with the exact digest printed by the first verification:

```bash
PYTHONPATH=src uv run python scripts/sync_multimodel_continuity.py --verify \
  --trusted-codex-hooks-sha256 <codex_hook_trust_attestation.hooks_sha256>
```

File installation can report `ok: true` while `operational_ready` remains
false. A same-UID active-session record proves only that the installed payload
and configuration executed; it does **not** prove the user trusted the hook.
Readiness therefore requires both fresh execution evidence and the separate,
operator-supplied exact digest above. Changing `hooks.json` invalidates both by
design; a stale or locally synthesized session record cannot make a newer
installation ready by itself.

Apply from the stable, reviewed Python environment that will remain available
to the local hooks. The installer writes a small launcher bound to that
environment's absolute interpreter and keeps the runtime-neutral payload in a
separate owner-only file. Both `--apply` and `--verify` execute the installed
launcher with an empty `PATH`; a missing interpreter or dependency therefore
fails installation instead of becoming a silent wake failure after restart.

The JSONL append happens before either wake attempt. `tell` reports attempted,
delivered, and failed Codex wakes in its JSON output, while Claude wake failure
leaves the record available to the ordinary hook-time inbox surface. The wake
contains no message body and proves no sender identity. GitHub remains the
durable authority for claims, reviews, checks, approvals, and merges.

Inbox-body cursors use transcript-backed receipts. A message stays `pending`
until the runtime transcript records the random delivery marker emitted with
that body. A crash can therefore cause a safe duplicate, but a cursor write on
its own can no longer falsely claim that the runtime received the message.
Receipts bind to the transcript path and file identity, reissue their token
after resume/replacement/truncation, persist the source message expiry, and
scan large append gaps incrementally within one total per-hook byte budget.
Expired receipts are pruned before scanning, and oldest-scan-first rotation
prevents one pending record from starving the rest. The surfaced records are
one JSON object per physical line, so untrusted newlines or delimiter-looking
text remain escaped data inside the envelope.

### Status reader and agreement probes

`--apply` also installs the status reader as `~/.agents/bin/agentic-status`
(mode 0700). It is the package resource `agentic_task/resources/agentic-status`,
byte-identical to the reviewed `tools/agentic-status`, so the wheel's tree digest
covers it. The continuity and comms payloads also come from the imported
`agentic_task` package. Run the sync with a staged release's interpreter,
without `PYTHONPATH=src`, and those three payloads are that release's bytes. The
managed skills and the generated hook and config files still come from the
checkout that holds this script. The sealed install receipt's `source` and
`source_head` name that checkout. The activation intent record (below) holds the
payload digests that bind an activation to the release. A source-checkout run is
not release evidence.

`--verify` reports two probes on top of `ok`:

- `status_agreement`: the installed reader derives the library's store keys for
  a throwaway clone in both the path and forge marker states. The probe runs in
  a child of the wrapper's interpreter. It gets a clean environment, so an
  inherited `GIT_DIR` cannot redirect it to a real repository. It reads the
  reader's bytes once and compiles those bytes, so no bytecode cache stands in
  for them.
- `library_agreement`: the interpreter bound into the `agentic-continuity`
  wrapper imports the same `continuity.py` and `comms_protocol.py` bytes as the
  installed payloads. The wrapper runs its payload with `-I`, so a payload newer
  than that environment would read with mismatched helpers.

`activation_ready` is true only when `ok` and both probes hold.

### Enable forge-keyed continuity (release step)

The forge key-scheme marker is root-wide: every repository that shares
`~/.agents/continuity` switches to forge-keyed stores together. Enabling it is
a separate, opt-in step that a default `--apply` never performs. On a personal
machine it needs the owner's explicit approval, separate from any release
approval.

```bash
<staged-release-python> scripts/sync_multimodel_continuity.py --activate-forge-keys \
  --repo /absolute/path/to/repo \
  --launcher-argv-file /absolute/launcher-argv.json \
  [--retired-environment /absolute/.agents/environments/multi-agentic-0.7.7]
```

The argv file is a JSON list: the staged release's full verified-launcher
invocation. It has this exact shape:

- the absolute interpreter, which must resolve inside `--runtime-root` (the
  verified launcher runs the runtime root's own interpreter);
- `-I -S -B -X pycache_prefix=/dev/null/agentic-toolchain-pycache-disabled`;
- the absolute `…/agentic_task/verified_toolchain.py`, which must resolve inside
  `--operator-prefix` (paths containing `..` are refused);
- the launcher's ten required options, each once, in `--option value` form: `--repo`,
  `--operator-prefix`, `--install-profile`, `--runtime-root`, `--git`,
  `--author-name`, `--author-email`, `--trust-root`, `--release-lock`, `--wheel`;
- then `agentic-continuity -- key-scheme enable --repo <repo> --root <home>/.agents/continuity`.

Abbreviated, repeated, `=`-form and extra options are refused, so the values
recorded below are the ones the launcher acts on. `--release-lock` must be a
regular file. `--repo` must be absolute and already resolved. An
`AGENT_CONTINUITY_HOME` that names a different root refuses.

The step holds the home lock
(`~/.agents/continuity/migration/home.lock`) throughout. A concurrent `--apply`
waits for it, and a second activation refuses. Neither creates the lock
through a symlinked `~/.agents`, `continuity` or `migration` directory; a
symlink there refuses before any write. The step runs in this order:

1. Install (or confirm an unchanged installation), then verify. Refuse unless
   `ok`, `status_agreement` and `library_agreement` all hold.
2. Refuse when an older reader of the root remains:
   - an unmanaged hook command reaching a continuity entrypoint;
   - or an installed release environment whose library predates the forge
     scheme.

   Declare an environment that nothing uses any more with
   `--retired-environment`. One that a hook still names refuses anyway.

   The scan sees only this home. It does not see project-level hook settings,
   launchd or systemd units, or installs outside `~/.agents/environments`.
   Check those by hand before activating.
3. Write a durable intent record under
   `~/.agents/continuity/migration/activations/`. It binds:
   - the launcher argv;
   - the launcher-interpreter, launcher-script and release-lock digests;
   - the payload digests;
   - the root, home and repository.
4. Run the launcher in its own session with `HOME` set to the target home and a
   minimal `PATH`. On a timeout, or on SIGINT, SIGTERM or SIGHUP to the sync
   while the launcher runs, the whole process group is killed, so no leftover
   child can write the marker later. A signal is recorded in the outcome
   record and then reported as an interrupted activation.
5. Inspect the root, whatever the launcher's exit status, and record the
   outcome:
   - `refused_before_marker`: no marker was written. Records are untouched.
   - `refused`: a precondition failed while the marker already existed. Nothing
     ran, and the marker stays.
   - `incomplete`: the marker exists, but the repository's migration or the
     status reader's forge keys do not yet check out.
   - `succeeded`: the marker, a completed migration of this repository, and the
     status reader's agreement on its forge key are all verified.

The staged launcher enforces its own half of this contract, from 0.7.8 on. It
admits `agentic-continuity` `key-scheme` only as
`key-scheme enable --repo REPO --root ROOT`, with each option exactly once, in
either the `--opt value` or the `--opt=value` form, and nothing else.
- REPO must equal the launcher's verified `--repo`.
- ROOT must be `$HOME/.agents/continuity` for the HOME it forwards. A
  contradictory `AGENT_CONTINUITY_HOME` refuses.

After verifying its wheel and before starting any child, the launcher refuses
unless both of these hold:
- the home's installed continuity payload, comms payload and status reader
  equal the verified package's bytes;
- the newest activation intent is still pending, and binds this repository,
  root, release lock and those payload digests.

It also requires that intent to be recent: recorded within the last 30
minutes and not dated in the future. An intent left behind by a sync that died
cannot authorize a direct launcher run more than 30 minutes later.

The launcher itself compares only the payload bytes and the intent. The hook
configuration and the sealed installation are verified by the sync and
recorded in the intent. Through the staged launcher, a `key-scheme enable`
outside this step reaches the marker only if it runs within that 30-minute
window of a pending intent whose payloads and release still match. The home wrapper
`~/.agents/bin/agentic-continuity key-scheme enable` runs the library directly
and is not gated, so enable forge keys only through this step.

After the marker may exist, recovery is forward only. Run the same command
again: the marker write is idempotent and the per-store migration retries.
Never restore the previous readers or delete `key-scheme.json`; either would
split the stores. Other repositories migrate on their next use through the same
compatible readers.

After a first activation (`restart_required: true`), restart running Claude and
Codex sessions. Hooks and libraries already loaded by a running client do not
reload.

## Inspect the actual local runtime installation

Repository posture and personal runtime installation are separate checks. To
compare installed files with a separate reviewed source checkout, capture the
target CLI before any environment wrapper rewrites PATH:

```bash
runtime_cli=$(command -v agentic-task)
cd /absolute/path/to/reviewed/source
PYTHONPATH=src /absolute/path/to/python -m agentic_task.cli doctor \
  /absolute/path/to/repo --runtime-home "$HOME" --runtime-cli "$runtime_cli" --json
```

This opt-in diagnostic reads the continuity and merge-gate payloads, the bound
continuity launcher, both runtimes' merge-hook and inbox configuration, and the
ordinary venv package behind `--runtime-cli` (or `agentic-task` on the current PATH when
omitted). `--runtime-cli` requires `--runtime-home`. It compares payload,
CLI, Coordinator publisher, integration command, gate and App transport/helper
bytes with the executing doctor package. The CLI comparison is limited to
`cli.py`, `coordinator_comment.py`, `pull_integration.py`, `comms_protocol.py`,
`github_app.py`, `github_integration.py` and `http_worker.py`; other package
modules and dependencies are not compared. Missing or changed files on this
list are errors even when the CLI entry point itself matches. Unreadable-file
findings name both the reference and installed paths. Thus a
new source checkout running doctor can expose an old PATH installation even
when repository checks pass. The reference is **not automatically the latest
or an authenticated release**; its path and the differing file hashes appear
in the findings. Check the reference's reviewed provenance separately. A CLI
package whose statically identified directory equals the reference is an error:
self-comparison cannot establish freshness, so all reference-based byte comparisons
are skipped. If CLI identification fails, payload comparisons continue against
the executing package; they cannot establish independent freshness, and the CLI
error keeps the audit unsuccessful. Launcher and hook configuration inspection
still reports its findings.

The inspection executes no installed code, follows no editable-package startup
files, makes no network request, and changes no installation or trust state.
Shell wrappers, editable packages and unfamiliar package layouts remain explicitly
unverified and produce an error. A matching launcher only establishes its
static shape and that the interpreter exists; dependencies and native
execution still need a runtime test.

The inbox checks expect the installer-managed synchronous `SessionStart` and
`PreToolUse/Bash` delivery registrations and `Stop`/`SessionEnd` acknowledgements
in both runtimes. Claude additionally needs its isolated `Stop` wake command,
`asyncRewake: true` and the managed 86400-second timeout. Missing, duplicate,
disabled, misplaced or unfamiliar managed-launcher registrations produce
`runtime-inbox-config-unverified`. Only commands referencing the managed
`agentic-continuity` launcher and an `inbox*` operation are counted; legacy
script routes and unrelated entries are not audited for duplicate delivery.
An unparseable command prevents the audit from completing even if unrelated;
the finding names its event without echoing potentially private arguments.
This reads configuration only: it neither
changes hooks nor starts a watcher, selects a recipient, or proves support for
Codex's queue or actual wake delivery.

The inspected hook sources are only user-level `.claude/settings.json` and
`.codex/hooks.json`. Project, local, managed and plugin configuration layers
and auxiliary hook scripts remain uninspected. Findings explicitly record
this limit; the audit does not reconstruct the effective runtime configuration.

Exit status is 1 for detected drift, missing files or unverified managed routes;
2 for invalid command usage; 3 when static inspection has no errors but scope,
release and native evidence remain incomplete. This diagnostic cannot certify
operational readiness and currently never returns 0 with `--runtime-home`.
It is not a new merge gate. Matching
files, migration receipts and local session records cannot establish trust or
merge-gate enforcement through either runtime's actual tool path. Complete the
reviewed installation and fresh native tests before treating the workflow as
ready. Do not synthesize trust or execution receipts to clear these findings.

Without `--runtime-home`, doctor keeps its repository-only behavior and exit
status. Both modes keep `--json` as the existing array of severity/code/message
findings. To roll back this diagnostic, use the previous CLI; it has changed no
runtime settings or installed payloads.

## Verified Coordinator comments (unreleased)

The next reviewed release adds `agentic-coordinator-comment` to the operator
profile. Existing releases through 0.7.2 still reject `agentic-task author` in
verified dispatch. Use the [publication contract](specs/verified-coordinator-comments.md)
for exact intent/body bindings, authenticated readback and uncertain outcomes.
The source entry point is not an installed release: complete the documented
release review and install fresh matching profiles before production use.

## Verified review workflow (unreleased)

`agentic-review-workflow` is an operator-profile source entry point for the
closed `prepare`, `publish`, `integrate` and read-only `observe` operations.
Run it only through the repository-bound verified launcher. Each invocation
requires an explicit request file and SHA-256, a new receipt directory, and
only the credential files required by that operation. No environment or home
credential lookup is available. The coordination profile does not gain
`author` or `integrate`.

The [workflow contract](verified-review-workflow.md) defines exact JSON fields,
credential modes, read profiles, canonical gate behavior and reconciliation.
A successful source test does not activate this path: independently review the
source, publish authenticated release artifacts, install fresh matching
profiles, migrate the consumer lock, then execute both native runtime directions
on designated disposable PRs. Confirm existing App grants before those runs;
missing grants are a refusal, not permission to add them.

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
- `.agents/toolchain-lock.json`;
- `.agents/install-manifest.json`.

Existing instruction files are preserved outside the managed block, and stay
the repository's to edit after installation: for a pre-existing `AGENTS.md` or
`CLAUDE.md` the installer verifies only that the file still ends with its exact
managed block, so text added above it (such as the cooperation-tier line) is not
drift. An edit inside the block, or text after it, is refused as `managed block
is not the expected suffix`. Instruction files the installer created, and every
other managed file, must still match their recorded hash exactly. Existing
byte-identical artifacts are adopted but not owned, so rollback will not delete
them. Byte-exact known legacy `.agents/README.md` variants are migrated to the
current safe protocol and restored by rollback. Any other differing unmanaged
artifact is a conflict and aborts the whole apply.

A repeated `init` performs a drift-checked v1, v2, or v3→v4 upgrade when it
finds a trusted manifest and matching machine-local receipt. It also re-renders
an authenticated v4 installation when the current package changes without an
installer-version bump. Published v1–v4 resources needed for rollback are
retained as byte-exact package snapshots. Upgrade and refresh replace only
managed content, atomically advance the manifest and receipt, and preserve the
original pre-install rollback boundary of every managed file. A managed block
instead re-records its hashes from the current bytes, so an install whose
instruction files were edited above the block recovers on its next `init`
without manual steps. A second invocation is unchanged.

### Migrating an installer-v4 placeholder lock

A repository bootstrapped by the installer-v4 generation carries an
`.agents/toolchain-lock.json` whose runtime profiles predate
`platform.compatibility_tag`. Every release before `v0.7.1` refuses it with
`toolchain runtime profile is invalid`, before the installer can run, because the
lock fails `_load_lock` and the template contract independently.

Since `v0.7.1` (#79), `verify --bootstrap` accepts that lock as a one-time
migration **only** when the repository's raw bytes are identical to the packaged
`toolchain-lock-installer-v4.json` (SHA-256
`f254e347071d396229c5e7c18849fc47c86b58da8e673d0bd7c7ec03bcfc44c3`). The comparand
is read from the authenticated operator package, never from the repository, and a
single altered byte falls through to the ordinary full-contract rejection.

To migrate: install a verified build that contains #79, then run the same
`agentic-task init /absolute/path/to/repo --apply`; the placeholder is accepted and
replaced. Do not hand-fill `compatibility_tag`, delete the lock, patch the installed
verifier, or install an unverified local build — each defeats the verification
path by design. A build that predates #79 cannot perform this migration, whatever
its version string says.

#### Recovering a receipt the installer cannot match

The machine-local receipt binds an installation to the absolute path where it
was applied. A placeholder-lock repository can therefore be refused for reasons
unrelated to its contents: a fresh clone or linked worktree has no receipt for
its own path (often no receipts directory at all), and an original checkout may
hold a valid receipt from an earlier, uncommitted run that records a different
manifest digest.

The same exact `init --apply` rebuilds trust from what the package can vouch
for, and only under these conditions, all checked before any write:

- the manifest is installer v4, in the canonical byte form every v4 installer
  writes, and the repository lock is byte-identical to the packaged
  installer-v4 placeholder;
- every managed artifact equals the current packaged rendering or a byte-exact
  pinned snapshot such as `agents-readme-installer-v4-initial.md` and
  `handoff-schema-installer-v4.json` from the first installer-v4 release; for a
  managed block only the block itself is compared, since the text above it
  belongs to the repository, but that text must be UTF-8 and free of block
  markers;
- the working tree and index are clean, and the manifest and every managed
  artifact are tracked at `HEAD`.

A one-byte difference in the lock falls through to the ordinary receipt
refusal. Every other failed condition is refused before any write, and the
message also carries the receipt refusal that triggered recovery:

- a managed file or block that differs from every packaged rendering:
  `managed artifact is not a packaged rendering: <path>`;
- a manifest whose file digest or block fragment does not match the working
  tree: `managed artifact drifted: <path>` or `managed block is not the
  expected suffix: <path>`;
- a non-canonical manifest: `installer manifest is not in canonical form`;
- uncommitted changes to the installation: `working tree has unmanaged
  changes: <path>` (unrelated untracked files are refused earlier by `init`'s
  own clean check, without the receipt context);
- an artifact that is ignored and untracked: `installed artifact is not
  tracked at HEAD: <path>`;
- an artifact whose status is hidden but differs from `HEAD`: `installed
  artifact differs from HEAD: <path>`.

A block's recorded digests are not compared. They cannot vouch for the text
above the block, so recovery re-derives them from the current bytes, as a
refresh does. A corrupt receipt, or one for another
path, keeps its own refusal. A stale receipt is never discarded: its bytes are
preserved as `<identity>.superseded.<sha256 of its bytes>.json`, a name the
identity check rejects. Output reports `recover trusted receipt (missing)`, or
`(stale)` with `preserve superseded trusted receipt` unless an identical copy
already exists. A repeated `init` must then report `unchanged`.

Accepted limit: a recovered receipt vouches for content, not for rollback
history. The manifest's rollback fields are constrained to packaged resources
and the file's own prefix, so a later `uninit` can only restore or remove
packaged bytes. Three things are taken from the committed manifest as written:
which legacy resource it restores, whether an artifact is `owned` (and is
therefore deleted rather than restored), and which allowlisted empty
directories it removes.
Receipts for published release locks are out of scope; `receipt materialize`
covers them when a trusted source receipt exists in the same Git common
directory.

The optional review profile is explicit because CI configuration can affect
repository policy:

```bash
agentic-task init /absolute/path/to/repo --profile review --apply
```

It adds the three reviewer prompts, the shared reviewer contract, a pinned
resource checker and manifest, and a review-resource validation workflow.
Connecting an approved review runner remains a separate repository-specific
action; the resource-only workflow is not evidence that a reviewer ran and
must not be made a required review gate before that runner exists.

For cross-vendor approval (publishing a reviewer `VERDICT`, the opt-in Codex
CI lane, and the human-only App, secret, hook and branch-protection steps),
see [cross-vendor-review.md](cross-vendor-review.md). That page also states
when a review check may become required: not before a runner publishes and
verifies the Coordinator-carried verdict for the exact head.

### Upgrading an installed published release

Use a verified release containing task 0043; releases through 0.7.6 do not
support this path. Keep the previous authenticated detached release receipt
outside the repository. The replacement launcher, wheel, runtime and receipt
must come from the new authenticated release, using its ordinary full verified
invocation. Add these two **launcher options before the tool name**:

```text
--previous-trust-root /absolute/authenticated/previous-release
--previous-release-lock /absolute/authenticated/previous-release/toolchain-lock.json
```

Forward exactly the existing apply operation, naming the installed profile:

```text
agentic-task -- init /absolute/path/to/repo --profile coordination --apply --json
```

The previous receipt must be a canonical published schema-3 release receipt,
whose exact SHA-256 is admitted by the replacement's authenticated source.
0.7.9 admits four published receipts, the `toolchain-lock.json` assets of:

| Release | Tag | Receipt sha256 |
|---|---|---|
| 0.7.1 | `ce102a6` | `64598c9ffb2518f69950868d22b44b11143316e25879a69d6c57898587f501b0` |
| v0.7.6 | `19aba91` | `86ce4ad210edcff0091b53bbfbcbc844ffff7ccfe3c2767a53bbb60ec0d9a139` |
| v0.7.7 | `369f367` | `cbca3ecb85d6f0ac236e0471afa4f25cf7a2cba9b84e53f731ed49130bfc1d90` |
| v0.7.8 | `9b4648a` | `55f118dbfe0f96da49e7e74d619eb6df417a31469240603561931207c387a596` |

The 0.7.8 launcher admits the first three; the 0.7.7 launcher admits only the
0.7.1 receipt.
Other historical receipts require a reviewed digest addition; copying a
repository lock into an operator directory does not establish its provenance.
The replacement must have a strictly newer numeric `major.minor.patch` version.
Same-version requests and downgrades are refused; use ordinary init for an
identical release. Keep the previous receipt directly inside its dedicated
operator root. That root must be disjoint from
the repository, its Git storage, and the new release, runtime and operator
roots. The repository lock must match the old receipt byte for byte, or already
match the new verified release for an unchanged repeat. A repository-owned
receipt cannot supply the old trust. Both options are required together and
are refused for other commands, including dry-run init and uninit.

Only the old receipt's stable package provenance is interpreted; historical
runtime profiles, including 0.7.1's older entrypoint matrix, remain data. Old
code is never executed. The replacement retains full current profile, wheel
and runtime verification. The child rechecks the previous root and receipt
throughout the installation, as well as the expected old and target lock.

The existing manifest and machine-local installer receipt must also match.
The installer preserves unmanaged content, updates its receipt atomically,
and restores prior files and receipt if a later step fails. Profile conversion
remains separate. After reviewing and committing the resulting diff, an
unchanged repeat can use the same command or omit the previous-release options.
Keep this apply output and the before/after receipts as migration evidence;
source integration alone does not demonstrate a successful consumer upgrade.

## Roll back

Preview first, then apply:

```bash
agentic-task uninit /absolute/path/to/repo
agentic-task uninit /absolute/path/to/repo --apply
```

Rollback removes only installer-owned files and exact managed blocks; text a
repository added above a block stays. Adopted files remain. If any managed
artifact has drifted from its manifest hash, or a block is no longer the exact
suffix of its file, rollback aborts without modifying it.

Through the verified launcher, apply uses the exact forwarded form
`agentic-task -- uninit ABSOLUTE_REPO --apply [--json]`. The wheel bootstrap
issues one process-local capability and the installer binds it to the actual
plan only after authenticating the manifest, local Git receipt, and all
preconditions. Planned lock absence and removal of an empty, installer-created
`.agents` directory apply only inside that transaction. Dry runs, other
commands, reordered or duplicate arguments, environment flags, and constructed
plan objects do not grant that permission. The capability is revoked on exit.

An existing `.agents` directory may gain children during init without changing
its identity. Its device, inode, mode, owner, no-follow and access-control
checks remain enforced; immutable runtime/release directory markers and
single-link file checks remain unchanged. Uninit preserves preexisting
unmanaged content, adopted files, nonempty directories, and other worktrees'
receipts in the shared Git common directory.

Each mutation remains followed by repository, Git, HEAD, runtime, and release
checks. The journal records applied or uncertain outcomes even when later
xattr or fsync operations fail. Recovery restores authenticated prior bytes
and required file/directory metadata and rebinds only identities recreated by
that recovery. Concurrent replacements, new contents, or metadata changes are
preserved. An uncertain mutation or failed recovery is reported as incomplete;
this is in-process recovery, not process-crash atomicity.

A failed authenticated init may restore journal-owned state when only the
previous release receipt's data, size or timestamps drift. This private scope
belongs to the validated plan, held mutation roots and actual applied journal.
The original receipt binding is retained: its trust root, canonical direct-child
path, file identity, owner, mode, single link, no-follow and access-control
checks still apply, with bounded stable reads. Recovery never writes or adopts
that external receipt. Current release/runtime, Python, Git, configuration,
HEAD, repository, parent and target checks remain mandatory before reversal.
A second failed binding prevents the affected writes and reports partial state.

The exception cannot authorize forward work, ordinary commands, reconstructed
plans or replay. It ends before final ordinary verification. Consequently the
command still fails and ordinary verification refuses while receipt drift
persists, even when all installer-owned state was restored. An injected forward
failure with intact bindings instead restores owned state and permits ordinary
verification; the failed apply itself still reports failure.

Two pre-existing limits remain: a same-user writer can race the check and
`unlink`/`os.replace` on a non-create-only restoration, and directory creation
captures a binding before validating it. This delivery does not redesign those
primitives or claim either race is solved. Failed fsync can leave restored bytes
with uncertain crash durability, which is reported separately from validation.

The lifecycle tests combine production verified-context checks with the
installer in disposable normal and linked Git worktrees. Their snapshots cover
repository artifacts **and trusted Git receipts**, including injected failures
before and after mutations. Held no-follow descriptors keep removed inodes
allocated for deterministic recreated-identity assertions on Linux. Separate
allocator-independent checks ensure rebind authority comes from the journal and
restored bytes/metadata, never from inode inequality. Real ACL and ownership
transaction tests probe host capability; a skip is unexecuted native evidence,
not a passing access-control case. Synthetic launcher interface checks and real
candidate bootstrap/CLI checks are separate evidence. Source/container tests,
including simulated APFS child-count variation, are not immutable-release acceptance. A separately reviewed release
and native installed APFS/Linux round-trip and refusal evidence are required
before consumer migration.

## Safety contract

- One writing session per worktree is mandatory.
- Initial installation rejects tracked, staged, untracked, or conflicted user
  changes.
- A repeated init or rollback may see only exact manifest-known installer
  changes; any unrelated dirtiness aborts.
- Apply is prepared before the first write and attempts authenticated recovery
  if a later write fails; concurrent changes are preserved and incomplete or
  uncertain recovery is reported explicitly.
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
- The verified launcher forwards an explicit `agentic-task` grammar and nothing
  else, and every forwarded command must name the verified repository as its
  repository argument. Forwarded without service bindings: `init`, `list`,
  `uninit`, `receipt materialize`, and — planned for 0.7.2, unreleased as of this
  writing — the local task-claim protocol `authority`, `claim`, `complete` and the
  `doctor` diagnostic. Forwarded with service bindings: the `governance`,
  `assignment`, `approval`, `acceptance`, `merge`, `review`, `revert`, `submit`,
  `submit-prepare` and `adjudicate` families. Refused: `dryrun` (it executes a
  caller-supplied test command) and every command not listed. The child carries
  `AGENT_ID`, `AGENT_RUNTIME` and a validated `AGENT_MODEL`, runs with a
  trusted-tools-only `PATH` and no global Git configuration, and has no credential
  helper; a forwarded command that must reach a remote therefore needs the
  separately specified App-backed authority transport — see the note below.

The receipt is intentionally local and is not part of a clone. Run rollback on
the machine/worktree that performed installation. If that receipt is missing,
the installer refuses destructive rollback and requires a manual audit.

### Coordination remote under the verified launcher

The launcher's child environment allows only the `https` Git protocol, sets
`credential.helper` to empty, disables the global and system Git configuration,
and forbids terminal prompts. The child therefore cannot read or push a private
HTTPS coordination remote with Git. Claims against such a remote go through the
**App-backed claim authority** instead
([`docs/specs/app-backed-claim-authority.md`](specs/app-backed-claim-authority.md)):
the launcher mints a narrowed Coordinator App token in a separate
operator-profile prefix and the coordination child moves only the per-task
authority refs through the App transport. The App private key never enters the
child; `authority` still prints the credential-free remote discriminator and
performs no network access.

**Binding.** Add these five arguments to the launcher invocation of
`agentic-task claim`, `complete`, `list` or `doctor` — always together, never
for `authority`, `init` or a service command:

```bash
python3 verified_toolchain.py \
  --repo /absolute/path/to/repo --operator-prefix /opt/agentic/coordination \
  --install-profile coordination ... \
  --claim-authority-app-id <APP_ID> \
  --claim-authority-installation-id <INSTALLATION_ID> \
  --claim-authority-key-file /absolute/path/to/credentials/coordinator.pem \
  --claim-authority-operator-prefix /opt/agentic/operator \
  --claim-authority-repository-id <NUMERIC_REPO_ID> \
  agentic-task claim /absolute/path/to/repo --remote origin
```

The key file must be mode `0600`, alone in an owner-only `0700` directory that
is disjoint from every trust root; the operator prefix must be a separate
install of the `operator` profile from the same release receipt; the numeric
repository id is the one `GET /repos/{owner}/{repo}` reports, and the child's
`--remote` must name a `https://github.com/` URL. `doctor` reports whether the
binding is present without minting anything.

**Two phases.** Because the child cannot push objects, a claim or completion
splits into *prepare* and *publish*:

1. `agentic-task claim <repo> --remote origin` selects the task, records a
   durable prepared record under the Git common directory
   (`.git/agentic-task/prepared/<task-id>.json`), creates the claim commit and
   advances the branch, then exits with status **3** and prints
   `claim prepared on branch <branch> at <sha>; push the branch, then run …`.
   `complete <repo> <task-id> --remote origin` prepares the completion the same
   way.
2. Push the branch as usual (outside the launcher, with the human's
   credentials), then run `agentic-task claim <repo> --remote origin --resume
   <task-id>` (or `complete <repo> <task-id> --remote origin --resume`). The
   child verifies the recorded commit is on the remote and authored by the
   runtime identity, then creates the authority ref (claim) or compare-and-swaps
   it from the claim commit to the completion commit. Another host having won
   is reported with the winning sha and exit 1; nothing is retried and the
   local record, pin and commit are kept for explicit reconciliation.

An interruption anywhere between the two phases is recovered by the same
`--resume`: the record — never `HEAD` and never a later winner — decides what
remains to be done. A second worktree cannot prepare the same task while a
record exists. After a successful publication the record becomes a tombstone
under `.git/agentic-task/published/`, so a replayed `--resume` reports the
published operation and exits 0, while a never-prepared task exits 2.

Outside the launcher (the pinned interim installation) `claim` and `complete`
keep their single-invocation Git path unchanged. Do not re-enable credential
helpers, patch the launcher, or run the claim outside it as a workaround.

Profiles are immutable for one installation. To move from `coordination` to
`review`, run a verified `uninit --apply` and then a new `init --profile review
--apply`.

## Materialize trust after worktree integration

The receipt is bound to the absolute worktree path where installation ran. A
fast-forward that carries the committed installation into another worktree
does not silently authorize that second path. Ordinary `init` and `uninit`
continue to fail closed there.

After the integrated target and rollout source are clean and point at the same
verified commit, explicitly materialize a target receipt from the exact trusted
source receipt:

```bash
agentic-task receipt materialize /absolute/path/to/primary \
  --from-receipt /absolute/path/to/primary/.git/agentic-task/receipts/<source>.json
agentic-task receipt materialize /absolute/path/to/primary \
  --from-receipt /absolute/path/to/primary/.git/agentic-task/receipts/<source>.json \
  --apply
```

The command accepts only a mode-`0600` regular receipt directly inside the
target Git common directory. Its filename, embedded source identity, canonical
bytes, manifest digest, rollback data, and every installed target artifact
must agree. The target installation must be clean and tracked at `HEAD`.
Materialization creates only the new machine-local receipt; it does not edit
the repository, delete the source receipt, change refs, or remove a worktree.

Verify the new binding before cleanup:

```bash
agentic-task init /absolute/path/to/primary --json
agentic-task uninit /absolute/path/to/primary --json
```

Expected results are `unchanged` and a planned rollback. Retain the source
receipt until those checks pass and the integrated commit is preserved. Source
receipt retirement and rollout-worktree removal are separate, explicitly
reviewed operations. An absent original worktree is acceptable because the
trusted receipt authenticates the exact manifest; automatic receipt scanning
or selection is never performed.

These local protections are the baseline layer. The fail-closed online write
guard, signed policy, GitHub App, and worker identities are activated
separately for governed autonomous sessions; see `deploy/README.md`.

## Migrate control comments before upgrading

VERDICT, GRANT, ACK and GATE comments now require one canonical nonblank physical
line in a dedicated comment. Publish explanations separately. Existing comments
that combine prose or Markdown with a control line no longer grant positive
authority. An authorized publisher must publish a new dedicated control comment;
editing the old comment cannot restore its original authenticated history.
Control fields containing a literal `<` are unsupported, including otherwise
valid Git branch names; use a supported target branch before requesting a verdict.

A mixed-format GATE clear leaves the gate open; a new dedicated clear from its
original owner can clear it. A hidden or edited authenticated GATE declaration
instead makes historical state unprovable even after a clean clear or PASS. That
case needs a separately authorized recovery mechanism, which this version does
not provide. Do not delete comments or bypass the gate as a migration workaround.
See [the control-comment contract](governance/comms-protocol-rules.md) for details.
