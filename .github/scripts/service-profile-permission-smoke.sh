#!/bin/sh
set -eu

: "${AGENTIC_SERVICE_IMAGE:?set AGENTIC_SERVICE_IMAGE to the exact local image reference}"

case "$AGENTIC_SERVICE_IMAGE" in
  *:latest|latest|"") exit 64 ;;
esac

permission_root="$(mktemp -d)"
trap '/usr/bin/sudo /bin/rm -rf -- "$permission_root"' EXIT HUP INT TERM

secrets_root="$permission_root/secrets"
postgres_secrets_root="$permission_root/postgres-secrets"
config_root="$permission_root/config"
policy_root="$permission_root/policy"
output_root="$permission_root/output"

for directory in "$secrets_root" "$config_root" "$policy_root" "$output_root"; do
  /usr/bin/sudo /usr/bin/install -d -o 10001 -g 10001 -m 0700 "$directory"
done

/usr/bin/sudo /usr/bin/install -d -o 999 -g 999 -m 0700 "$postgres_secrets_root"
/usr/bin/sudo /usr/bin/install -o 999 -g 999 -m 0600 /dev/null \
  "$postgres_secrets_root/postgres_bootstrap_password"
printf '%s\n' "permission-smoke-postgres-password-with-at-least-thirty-two-bytes" \
  | /usr/bin/sudo /usr/bin/tee \
    "$postgres_secrets_root/postgres_bootstrap_password" >/dev/null

for name in \
  postgres_migration_password postgres_runtime_password service_signing_key \
  selection_secret policy_evidence_key worker_attestation_key github_app_private_key; do
  /usr/bin/sudo /usr/bin/install -o 10001 -g 10001 -m 0600 /dev/null \
    "$secrets_root/$name"
  if test "$name" = postgres_migration_password; then
    /usr/bin/sudo /usr/bin/dd \
      if="$postgres_secrets_root/postgres_bootstrap_password" \
      of="$secrets_root/$name" status=none
  else
    printf '%s\n' "permission-smoke-$name-with-at-least-thirty-two-bytes" \
      | /usr/bin/sudo /usr/bin/tee "$secrets_root/$name" >/dev/null
  fi
done

for artifact in \
  "$config_root/provisioning.json" \
  "$config_root/worker-catalog.json" \
  "$policy_root/protected-policy-bundle.json"; do
  /usr/bin/sudo /usr/bin/install -o 10001 -g 10001 -m 0600 /dev/null "$artifact"
  printf '%s\n' '{"permission_smoke":true}' \
    | /usr/bin/sudo /usr/bin/tee "$artifact" >/dev/null
done

for role in migrate operator governance; do
  /usr/bin/docker run --rm --network none --read-only --platform linux/arm64 \
    --user 10001:10001 \
    --tmpfs /tmp:size=8m,mode=1777 \
    --mount "type=bind,src=$secrets_root,dst=/run/secrets,readonly" \
    --mount "type=bind,src=$config_root,dst=/run/config,readonly" \
    --mount "type=bind,src=$policy_root,dst=/run/policy,readonly" \
    --mount "type=bind,src=$output_root,dst=/run/output" \
    --entrypoint /app/.venv/bin/python \
    "$AGENTIC_SERVICE_IMAGE" -I -c '
import os
from pathlib import Path
import stat
import sys

role = sys.argv[1]
assert (os.getuid(), os.getgid()) == (10001, 10001)
for root in (Path("/run/secrets"), Path("/run/config"), Path("/run/policy")):
    metadata = root.stat()
    assert (metadata.st_uid, metadata.st_gid) == (10001, 10001)
    assert stat.S_IMODE(metadata.st_mode) == 0o700
    for path in root.iterdir():
        marker = path.stat()
        assert path.is_file() and not path.is_symlink()
        assert (marker.st_uid, marker.st_gid) == (10001, 10001)
        assert stat.S_IMODE(marker.st_mode) == 0o600
        assert path.read_bytes()

if role == "operator":
    output = Path("/run/output/catalog.next.json")
    descriptor = os.open(output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "wb") as stream:
        stream.write(b"{\"published\":true}\n")
        stream.flush()
        os.fsync(stream.fileno())
    try:
        os.open(output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        pass
    else:
        raise AssertionError("container output overwrote an existing publication")
' "$role"
done


: "${AGENTIC_POSTGRES_IMAGE:=postgres:17.10-bookworm@sha256:9b18b78397054fce88a9552e9d5a3ad5bb7fd258c5b3cc1c5028e46373d6ea8f}"
/usr/bin/docker run --rm --network none --read-only --user 999:999 \
  --mount "type=bind,src=$postgres_secrets_root,dst=/run/secrets,readonly" \
  --entrypoint /bin/sh "$AGENTIC_POSTGRES_IMAGE" -eu -c '
  test "$(id -u)" = 999
  test "$(id -g)" = 999
  test -s /run/secrets/postgres_bootstrap_password
  test "$(stat -c %u:%g /run/secrets/postgres_bootstrap_password)" = 999:999
  test "$(stat -c %a /run/secrets/postgres_bootstrap_password)" = 600
'

/usr/bin/sudo /usr/bin/cmp \
  "$postgres_secrets_root/postgres_bootstrap_password" \
  "$secrets_root/postgres_migration_password"

test "$(/usr/bin/stat -c %u:%g "$output_root/catalog.next.json")" = 10001:10001
test "$(/usr/bin/stat -c %a "$output_root/catalog.next.json")" = 600
