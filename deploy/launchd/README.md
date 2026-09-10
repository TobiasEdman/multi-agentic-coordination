# macOS watcher supervision — and what it does not give you

## Why this directory exists

The watcher binds its identity once, in `build_watcher`, before the poll loop
starts. There is no in-process path that re-authenticates. So when a session
ends — expiry, revocation, a service restart that drops it — the only recovery
is to restart the process.

On Linux `deploy/systemd/multi-agentic-runtime-watcher@.service` does that with
`Restart=on-failure` / `RestartSec=5s`. Until now nothing did it on macOS, and
`.plist`/`launchctl` appeared nowhere in the repository. A watcher started by
hand on macOS therefore stopped at its first session expiry and stayed stopped.
Because the governance backend refuses autonomous merge unless every required
runtime holds a live watcher lease, that failure is silent: autonomy simply
stops being available, with no error at the point of use.

Session renewal — added separately, under task 0019 — makes ordinary expiry much
rarer by heartbeating on the lease the service reports. It does not remove the
need for a supervisor: renewal can still fail, credentials still get revoked, a
service restart still drops sessions, and the supervisor still exits non-zero by
design so that something restarts it. Renewal and supervision solve different
halves of the same problem, and only one of them was ever present on macOS.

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

## Restarting is not free: the predecessor session is not de-authorized

Every restart starts a new session. `coordination.start_session` registers the new
one and touches nothing else — `status = "stopped"` is set only by an explicit
`stop_session` — so the session the restart replaced stays `active` until its lease
lapses.

Today that is bounded at one `session_ttl_seconds` (default 300 s), because nothing
renews a session that no process is driving. It is worth knowing anyway, because
this supervisor's whole purpose is to restart aggressively: after a laptop wake you
can briefly have two sessions for one receiver, and deliveries are indexed by
`session_id` while the autonomy gate matches only on principal and runtime.

**This becomes unbounded once session renewal lands.** A still-running predecessor
that renews itself survives as long as its bearer does, not as long as its lease —
see the H2 blocker on
[PR #57](https://github.com/TobiasEdman/multi-agentic/pull/57#issuecomment-5622313534).
Until `start_session` supersedes the session it replaces, do not pair renewal with
a short `ThrottleInterval` here, and treat credential revocation as part of
replacing a receiver rather than as an afterthought.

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

```sh
RUNTIME=claude                       # or codex; one plist per receiver runtime
STATE=~/Library/Application\ Support/multi-agentic/watcher-$RUNTIME
mkdir -p "$STATE"

install -m 0700 -d "$(dirname "$PREFIX/libexec")"
# wrapper: sources the same watcher.env the systemd unit uses, then execs
cat > "$PREFIX/libexec/agentic-watcher-launchd.sh" <<'SH'
#!/bin/sh
set -eu
runtime="$1"
env_file="${AGENTIC_WATCHER_ENV_DIR:-$HOME/.config/multi-agentic/watchers}/$runtime/watcher.env"
[ -r "$env_file" ] || { echo "missing $env_file" >&2; exit 2; }
set -a; . "$env_file"; set +a
exec agentic-pilot-watcher
SH
chmod 0500 "$PREFIX/libexec/agentic-watcher-launchd.sh"

sed -e "s#REPLACE-RUNTIME#$RUNTIME#g" \
    -e "s#REPLACE-PREFIX#$PREFIX#g" \
    -e "s#REPLACE-STATE-DIR#$STATE#g" \
    com.multi-agentic.runtime-watcher.plist.example \
    > ~/Library/LaunchAgents/com.multi-agentic.runtime-watcher.$RUNTIME.plist

launchctl bootstrap gui/"$(id -u)" \
    ~/Library/LaunchAgents/com.multi-agentic.runtime-watcher.$RUNTIME.plist
```

Verify it is actually supervising rather than merely loaded:

```sh
launchctl print gui/"$(id -u)"/com.multi-agentic.runtime-watcher.$RUNTIME \
  | grep -E 'state|last exit'
```

A restart loop shows up as a climbing exit count in that output and as repeated
`watcher.started` events in `watcher.out.log`. `watcher.giving_up` with
`reason=session_expired` or `reason=heartbeat_failed` is the supervisor
deliberately exiting for a clean restart, not a crash.

## Unload

```sh
launchctl bootout gui/"$(id -u)"/com.multi-agentic.runtime-watcher.$RUNTIME
```
