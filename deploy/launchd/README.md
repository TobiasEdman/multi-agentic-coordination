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

Session renewal (`AGENTIC_WATCHER_HEARTBEAT_SECONDS`, default 120 s against a
300 s service TTL) makes ordinary expiry much rarer. It does not remove the need
for a supervisor: renewal can still fail, credentials still get revoked, and the
supervisor still exits non-zero by design so that something restarts it.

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
