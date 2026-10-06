# macOS watcher supervision — and what it does not give you

## Why this directory exists

The watcher maintains one authenticated receiver session while it polls. It
renews that session before the service lease expires, before every wake and
while a long wake command runs. If the process restarts while the same session
is still live, it reuses that exact session only after a strict heartbeat checks
the bearer, person, agent principal, device, clone, worktree, role, runtime and
model binding.

On Linux `deploy/systemd/multi-agentic-runtime-watcher@.service` restarts it with
`Restart=on-failure` / `RestartSec=5s`. Nothing did so on macOS: `.plist` and
`launchctl` appeared nowhere in the repository, so a watcher started by hand
stopped at its first lost session and stayed stopped. Because the governance
backend refuses autonomous merge unless every required principal holds a live
watcher lease, a stopped watcher makes the missing participant visible in the
readiness result.

## Current restart and recovery contract

The integrated task 0019 stack handles two different cases:

1. A process restart with the same live bearer receives
   `session_id_conflict` from `start_session`, then adopts only that exact live
   session through a bound heartbeat. A changed role, runtime, model, clone or
   worktree is rejected.
2. An expired or stopped session stays unusable. The watcher cannot create a
   credential or reactivate it. An operator must provision a replacement
   credential and session for the same persistent principal. The credential
   provider rereads the owner-only token file on every request, and the running
   supervisor retries bootstrap with bounded backoff. A launchd restart covers
   the case where ten consecutive failures made the watcher exit.

When assignment delivery is enabled, recovery reads outstanding service-owned
obligations with `recover_previous_sessions=true`. The service can then rebind
actionable work from a dead session to the authorized replacement without
duplicating the assignment. Generic deliveries remain addressed to their
original receiver session. A durable handled receipt prevents another wake
after a lost acknowledgement response; every receiver effect must still be
reconciled by delivery ID.

Renewal and launchd supervision serve different failure modes. Renewal keeps a
healthy process alive across many session TTLs. launchd restarts a process that
exits. Neither can mint the operator-authorized replacement needed after expiry,
revocation or an explicit stop.

## The development example is not equivalent to the systemd unit

Use the example plist for development and local receiving. Do not read it as a
production-parity deployment. Three differences matter:

**No verified toolchain.** The systemd unit invokes `verified_toolchain.py` with
the reviewed lock, wheel, repository and credential bindings. The development
plist below invokes the installed console script directly. It is useful for
local supervision tests, but it cannot contribute the toolchain evidence needed
for physical acceptance.

Note also that the systemd unit's `--wheel` names
`multi_agentic-0.7.3-py3-none-any.whl`, and no 0.7.3 wheel has been published —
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

## Session replacement and authority

The same live session can be reused only by the same authenticated binding. A
replacement is a new operator-issued session, and current credential authority
fences the predecessor. The old expired, stopped or superseded bearer cannot
poll, acknowledge, renew or establish readiness after rotation. Two agents on
one computer therefore need distinct principals, credentials, environment files,
journals and plist labels even when both use Claude or both use Codex.

## Verified launcher boundary

The verified launcher accepts exactly
`agentic-pilot-watcher -- --environment-file ABSOLUTE_PATH`. It verifies that
the environment file is a direct, owner-only child of the credential root and
that its repository, author, origin and token path match the launcher bindings.
The systemd unit demonstrates the complete release-bound invocation.

The wrapper below deliberately bypasses that boundary for development. For a
physical acceptance run, use the same verified launcher grammar from the
reviewed release in the generated plist. That remains blocked until the 0.7
release is built and its reserved governance origin is replaced by a separately
reviewed activation change.

## Install (development only)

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

A terminal restart loop shows up as a climbing launch count and nonzero last exit
code, together with `watcher.startup_failed` or `watcher.giving_up` in the logs.
The watcher emits `watcher.started`, `watcher.acknowledged`,
`watcher.poll_failed`, `watcher.giving_up` and `watcher.stopped`. Remote response
bodies and credential-provider details are never logged. A mid-run session or
transport failure emits `watcher.poll_failed`, enters rebootstrap and leaves the
delivery unacknowledged. A startup failure exits with status 2; ten consecutive
supervision failures exit with status 1 so launchd can restart the process.

## Unload

```sh
launchctl bootout gui/"$(id -u)"/com.multi-agentic.runtime-watcher.$RUNTIME.$INSTANCE
```
