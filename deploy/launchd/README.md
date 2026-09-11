# macOS watcher supervision — and what it does not give you

## Why this directory exists

The watcher binds its identity once, in `build_watcher`, before the poll loop
starts. There is no in-process path that re-authenticates. So when a session
ends — expiry, revocation, a service restart that drops it — the process must be
restarted.

On Linux `deploy/systemd/multi-agentic-runtime-watcher@.service` restarts it with
`Restart=on-failure` / `RestartSec=5s`. Nothing did so on macOS: `.plist` and
`launchctl` appeared nowhere in the repository, so a watcher started by hand
stopped at its first lost session and stayed stopped. Because the governance
backend refuses autonomous merge unless every required runtime holds a live
watcher lease, that failure is silent — autonomy stops being available with no
error at the point of use.

### Restarting is necessary but, on this base, not sufficient

**A restart does not currently obtain a working session, on either platform.**
This was reported against an earlier draft of this file, which claimed otherwise;
verified on the base of this branch:

- `service.py:609` injects `"session_id": claims.session_id`, so the session id is
  **derived from the bearer credential** and is identical on every restart with
  the same credential. `_session_bootstrap` varies only `request_id` and
  `idempotency_key`.
- `coordination.py:512-513` rejects a `session_id` already present in
  `self._sessions` with `session_id_conflict`.
- `self._sessions` is **never pruned** — assignment at `coordination.py:239`/`:528`
  and reads at `:512`, `:873`, `:1136`, `:1170`, `:1248`; no `del`, no `pop`, no
  expiry sweep. `stop_session` only sets `status = "stopped"` (`:558`).

So `start_session` succeeds exactly once per credential, and a restarted watcher
receives `session_id_conflict` and exits at startup — before expiry and after it
alike. Under this supervisor that is a throttled restart loop, not recovery. The
same is true of the systemd unit; this is not a macOS-specific gap.

Recovery therefore depends on work outside this PR, either:

- an authorized **replacement** session or credential provisioned for the restarted
  receiver, which is an operator action and must not widen credential scope; or
- the `session_id_conflict` → adopt-and-renew path in the task 0019 lineage
  ([#57](https://github.com/TobiasEdman/multi-agentic/pull/57)), which is not
  merged, and whose H2 blocker is that the same adoption fallback lets a
  *superseded* session re-adopt itself.

Until one of those lands, treat this directory as the supervisor half of a
two-part fix whose other half is missing, and expect a restart to fail loudly at
startup rather than resume. That is still better than the previous state, where
nothing restarted at all and the failure was silent — but it is not recovery, and
this file previously said it was.

Session renewal (task 0019, also unmerged) reduces how often a session is lost in
the first place. It does not remove the need for a supervisor: renewal can fail,
credentials get revoked, and the supervisor exits non-zero by design so something
restarts it. Renewal and supervision solve different halves; neither is present on
macOS today.

## This is not equivalent to the systemd unit

Use the example plist for development and local receiving. Do not read it as a
production-parity deployment. Three differences matter:

**No verified toolchain.** The systemd unit does not exec the watcher directly.
It execs `verified_toolchain.py` with `--release-lock` and `--wheel`, which pins
a reviewed source commit and a wheel digest before anything runs. The plist runs
the installed console script. That trades away the supply-chain guarantee which
is a substantial part of what the systemd unit is for.

Note also that the systemd unit's `--wheel` names
`multi_agentic-0.7.0-py3-none-any.whl`, and no 0.7.0 wheel has been published —
the repository has exactly one release, `v0.6.0`. So the Linux path is not
currently runnable as written either. Both platforms are blocked on that release
before either can claim a verified deployment.

**No confinement.** The unit sets `ProtectSystem=strict`, `ProtectHome`,
`PrivateDevices`, an empty `CapabilityBoundingSet`, `RestrictAddressFamilies`,
`ReadOnlyPaths`, `MemoryMax` and more. launchd has no equivalent for most of
these. `Umask`, `SoftResourceLimits` and a dedicated unprivileged account are
approximately all that carries over. A macOS watcher runs with the full ambient
authority of the account that loads it, so give it its own account and keep the
wake command on a path that account cannot write.

**Per-user agent, not a system daemon.** A `LaunchAgent` runs only while its
user is logged in, and stops when the Mac sleeps. A `LaunchDaemon` in
`/Library/LaunchDaemons` survives logout but then runs as root unless
`UserName` is set, which conflicts with the point above. Neither answers "is a
receiver reachable while the laptop is closed" — that is a host-availability
question, not a supervision one, and both participants run laptops.

## Predecessor overlap: only for an authorized replacement session

A restart with the *same* credential does **not** start a new session, so it does
not create a predecessor at all. It hits `session_id_conflict` at
`coordination.py:512-513` and exits during bootstrap (see above). The ordinary
supervised restart therefore leaves exactly one registered session — the one that
already exists — not two.

Overlap arises only in the other recovery path: an operator provisions an
explicitly authorized **replacement** session or credential for the restarted
receiver. `coordination.start_session` then registers the new session and touches
nothing else — `status = "stopped"` is set only by an explicit `stop_session` — so
the session the replacement supersedes stays `active` until its lease lapses.

Today that overlap is bounded at one `session_ttl_seconds` (default 300 s), because
nothing renews a session that no process is driving. It is worth knowing anyway:
after a laptop wake with a replacement credential you can briefly have two sessions
for one receiver, and deliveries are indexed by `session_id` while the autonomy gate
matches only on principal and runtime.

**This becomes unbounded once session renewal lands.** A still-running predecessor
that renews itself would survive as long as its bearer does, not as long as its
lease — see the H2 blocker on
[PR #57](https://github.com/TobiasEdman/multi-agentic/pull/57#issuecomment-5622313534).
Safe adoption/supersession — where `start_session` supersedes the session it
replaces — is a dependency this PR does not provide. Until it lands, do not pair
renewal with a short `ThrottleInterval` here, and treat credential revocation as
part of replacing a receiver rather than as an afterthought.

## Open interface question

The wrapper below sources `watcher.env` and then execs the console script
directly. That works because it bypasses `verified_toolchain`, but it means the
two platforms configure the watcher by different mechanisms, which will drift.

`verified_toolchain` currently accepts **no** watcher arguments at all —
`_require_bound_repo` raises "pilot watcher does not accept child command
arguments" and states the watcher "is configured exclusively through its
verified environment file" (`src/agentic_task/verified_toolchain.py:5817`). A
proposal is open to add an explicit `--environment-file ABSOLUTE_PATH` under the
private credential root and then execve. If that lands, this wrapper should pass
the same flag instead of sourcing the file itself, so that macOS and Linux read
one configuration path through one grammar. Revisit this section when that
interface is settled rather than letting the two diverge silently.

## Install (development)

Every input below is an explicit absolute path. Nothing is inherited from an
interactive shell, because launchd does not provide one.

```sh
set -eu

# --- required inputs, no defaults -------------------------------------------
RUNTIME=claude                        # claude | codex
INSTANCE=reviewer-01                  # the watcher principal; see below
PREFIX=/usr/local/multi-agentic       # install root you control
WATCHER_BIN=/usr/local/multi-agentic/bin/agentic-pilot-watcher   # MUST be absolute
AGENTS=$HOME/Library/LaunchAgents

# --- validate the two interpolated inputs BEFORE deriving anything from them --
# RUNTIME and INSTANCE are interpolated into the plist Label and into four paths.
# Both are constrained here, above the derivations, so no unvalidated value ever
# reaches a path, a filesystem probe or the Label. RUNTIME is one of two known
# values. INSTANCE identifies the *principal*: one watcher per principal, not per
# runtime, because two principals may share a runtime and deploy/README.md gives
# each its own credential files. Keying only by runtime would give the second
# principal the first's Label, plist, env file and state directory, silently
# overwriting the install and pointing both at one governance bearer.
case $RUNTIME in claude|codex) ;; *) echo "RUNTIME must be claude or codex" >&2; exit 2;; esac
# Lowercase alphanumeric in hyphen-separated groups: no leading, trailing or
# repeated hyphen. That is the intersection of what is safe in a launchd Label,
# a filename and a reverse-DNS component, so one check covers every position
# INSTANCE appears in. Length is bounded separately; combining both into one
# regex is what previously let "a--b" through.
printf '%s' "$INSTANCE" | grep -Eq '^[a-z0-9]+(-[a-z0-9]+)*$' || {
  echo "INSTANCE must be lowercase alphanumeric groups separated by single hyphens" >&2
  exit 2; }
[ "${#INSTANCE}" -le 32 ] || { echo "INSTANCE must be at most 32 characters" >&2; exit 2; }

# --- derived paths, safe now that both components are validated --------------
ENV_FILE=$HOME/.config/multi-agentic/watchers/$RUNTIME/$INSTANCE/watcher.env
STATE=$HOME/Library/Application\ Support/multi-agentic/watcher-$RUNTIME-$INSTANCE

# Fail before writing anything if an input is wrong. launchd reports a missing
# executable only as exit 127 in a log, which is why this is checked here.
[ -x "$WATCHER_BIN" ] || { echo "not executable: $WATCHER_BIN" >&2; exit 2; }
[ -r "$ENV_FILE" ]    || { echo "not readable: $ENV_FILE" >&2; exit 2; }
case $WATCHER_BIN in /*) ;; *) echo "WATCHER_BIN must be absolute" >&2; exit 2;; esac
case $ENV_FILE    in /*) ;; *) echo "ENV_FILE must be absolute" >&2; exit 2;; esac

install -m 0700 -d "$PREFIX/libexec" "$STATE" "$AGENTS"

# --- wrapper: runtime-neutral; both runtimes share one immutable file --------
# Nothing is interpolated into the wrapper's shell source. The env file and the
# watcher binary arrive as two absolute-path arguments ($1, $2), are quoted at
# runtime, and are never re-evaluated as shell — so a legal path containing $,
# quotes or backticks is carried as data, not code. It execs an absolute path; a
# bare command name exits 127 under launchd's minimal PATH
# (/usr/bin:/bin:/usr/sbin:/sbin). The single-quoted heredoc guarantees no
# expansion happens at write time.
wrapper=$PREFIX/libexec/agentic-watcher-launchd.sh
tmp=$(mktemp "$PREFIX/libexec/.agentic-watcher-launchd.XXXXXX")
cat > "$tmp" <<'SH'
#!/bin/sh
set -eu
[ "$#" -eq 2 ] || { echo "usage: $0 ENV_FILE WATCHER_BIN (two absolute paths)" >&2; exit 2; }
env_file=$1
watcher_bin=$2
case $env_file    in /*) ;; *) echo "env file must be absolute: $env_file" >&2; exit 2;; esac
case $watcher_bin in /*) ;; *) echo "watcher binary must be absolute: $watcher_bin" >&2; exit 2;; esac
[ -r "$env_file" ] || { echo "missing $env_file" >&2; exit 2; }
set -a; . "$env_file"; set +a
exec "$watcher_bin"
SH
chmod 0500 "$tmp"

# Idempotent install: reuse an identical wrapper, fail closed on a differing one.
# The wrapper carries no per-runtime data, so repeat installs and a second
# runtime's install converge on one immutable mode-0500 file rather than racing
# to overwrite it.
if [ -e "$wrapper" ]; then
  cmp -s "$tmp" "$wrapper" || {
    rm -f "$tmp"
    echo "refusing to overwrite differing wrapper: $wrapper" >&2; exit 3
  }
  rm -f "$tmp"; chmod 0500 "$wrapper"        # identical content: reuse, keep 0500
else
  mv "$tmp" "$wrapper"; chmod 0500 "$wrapper"
fi

# --- plist: generated with plistlib, not sed --------------------------------
# A literal text substitution corrupts the XML for any legal path containing
# & < or >. plistlib escapes them; plutil then proves the result parses.
PLIST=$AGENTS/com.multi-agentic.runtime-watcher.$RUNTIME.$INSTANCE.plist
RUNTIME=$RUNTIME INSTANCE=$INSTANCE PREFIX=$PREFIX STATE=$STATE PLIST=$PLIST \
ENV_FILE=$ENV_FILE WATCHER_BIN=$WATCHER_BIN python3 - <<'PY'
import os, plistlib
runtime, instance, prefix, state, out, env_file, watcher_bin = (
    os.environ[k]
    for k in ("RUNTIME","INSTANCE","PREFIX","STATE","PLIST","ENV_FILE","WATCHER_BIN"))
plistlib.dump({
    # Runtime and principal are separate components: the runtime binding stays
    # visible, and the principal is what makes the Label unique.
    "Label": f"com.multi-agentic.runtime-watcher.{runtime}.{instance}",
    # The generic wrapper is immutable and shared; per-principal configuration
    # (env file) and the target binary ride here in ProgramArguments, XML-escaped
    # by plistlib, so two principals' plists differ only in these values.
    "ProgramArguments": [
        "/bin/sh", f"{prefix}/libexec/agentic-watcher-launchd.sh",
        env_file, watcher_bin,
    ],
    "RunAtLoad": True,
    "KeepAlive": {"SuccessfulExit": False},
    "ThrottleInterval": 10,
    "ExitTimeOut": 30,
    "Umask": 0o077,
    "WorkingDirectory": state,
    "StandardOutPath": f"{state}/watcher.out.log",
    "StandardErrorPath": f"{state}/watcher.err.log",
    "ProcessType": "Background",
    "SoftResourceLimits": {"NumberOfProcesses": 64},
}, open(out, "wb"))
PY
plutil -lint "$PLIST"

launchctl bootstrap gui/"$(id -u)" "$PLIST"
```

The `.plist.example` in this directory is the reference shape and carries the
rationale in comments. The generator above is what you should actually run; keep
them in step if you change either.

Verify it is actually supervising rather than merely loaded:

```sh
launchctl print gui/"$(id -u)"/com.multi-agentic.runtime-watcher.$RUNTIME.$INSTANCE \
  | grep -E 'state|runs|last exit'
```

A restart loop shows up as a climbing launch count — the `runs`/`last exit code`
fields in that `launchctl print` output — together with repeated startup failures
in `watcher.err.log`. It does **not** show up as repeated `watcher.started` events:
with the same credential a restarted watcher is rejected with `session_id_conflict`
during bootstrap and exits *before* it emits `watcher.started`, so the JSON event
stream in `watcher.out.log` stays empty on each failed attempt.

**Diagnostics actually emitted on this base** — `pilot_watcher.py` emits
`watcher.started`, `watcher.acknowledged`, `watcher.poll_failed`,
`watcher.giving_up` (with a `failures` count only) and `watcher.stopped`. An
earlier draft of this file described `watcher.giving_up` carrying
`reason=session_expired` or `reason=heartbeat_failed`; **those do not exist
here.** They belonged to a renewal implementation drafted under task 0021 and
withdrawn in favour of task 0019, and documenting them was my error.

What that means in practice: the most likely failure — a lost session — is
currently **not** reported as a structured event at all. `session_expired` arrives
as `RemoteAPIError`, which is absent from the `except` tuples at
`pilot_watcher.py:242` and `:272`, so it surfaces as an unhandled traceback on
stderr and lands in `watcher.err.log` rather than the JSON event stream. Expect to
diagnose a lost session from `watcher.err.log`, not from `watcher.out.log`, until
the task 0019 renewal and error handling merge.

## Unload

```sh
launchctl bootout gui/"$(id -u)"/com.multi-agentic.runtime-watcher.$RUNTIME.$INSTANCE
```
