#!/bin/sh
set -eu

if [ "$#" -ne 2 ]; then
  echo "usage: $0 SOURCE_ROOT STAGE_ROOT" >&2
  exit 64
fi

source_root=$1
stage_root=$2
wheel="$stage_root/multi_agentic-0.7.0-py3-none-any.whl"
template="$stage_root/templates/04-mac-worker.json"

for required in \
  "$source_root/src/agentic_task/verified_toolchain.py" \
  "$source_root/uv.lock" \
  "$wheel" \
  "$template" \
  "$stage_root/requirements/coordination.txt" \
  "$stage_root/requirements/operator.txt" \
  "$stage_root/requirements/service.txt"
do
  if [ ! -f "$required" ]; then
    echo "required release input is missing: $required" >&2
    exit 66
  fi
done

mkdir -p "$stage_root/home" "$stage_root/uv-cache"

sequence=5
for profile in coordination operator service worker
do
  prefix="$stage_root/linux-$profile"
  output="$stage_root/templates/0${sequence}-linux-$profile.json"
  if [ -e "$prefix" ] || [ -e "$output" ]; then
    echo "refusing to replace existing release output: $prefix or $output" >&2
    exit 73
  fi

  requirements=$profile
  if [ "$profile" = worker ]; then
    requirements=service
  fi

  /usr/local/bin/python3.12 -m venv --copies --without-pip "$prefix"
  install -m 0755 \
    /usr/local/lib/libpython3.12.so.1.0 \
    "$prefix/lib/libpython3.12.so.1.0"
  rm -f \
    "$prefix/bin/Activate.ps1" \
    "$prefix/bin/activate" \
    "$prefix/bin/activate.csh" \
    "$prefix/bin/activate.fish"

  HOME="$stage_root/home" UV_CACHE_DIR="$stage_root/uv-cache" \
    /usr/local/bin/uv pip install \
      --python "$prefix/bin/python3.12" \
      --require-hashes --no-deps \
      --requirement "$stage_root/requirements/$requirements.txt"
  HOME="$stage_root/home" UV_CACHE_DIR="$stage_root/uv-cache" \
    /usr/local/bin/uv pip install \
      --python "$prefix/bin/python3.12" \
      --no-deps "$wheel"

  /usr/local/bin/python3.12 -I -S -B \
    -X pycache_prefix=/dev/null/agentic-toolchain-pycache-disabled \
    "$source_root/src/agentic_task/verified_toolchain.py" generate-lock \
    --template "$template" \
    --wheel "$wheel" \
    --uv-lock "$source_root/uv.lock" \
    --source-root "$source_root" \
    --runtime-root /usr \
    --install-profile "$profile" \
    --git /usr/bin/git \
    --docker /usr/bin/docker \
    --hash-tool /usr/bin/sha256sum \
    --provisioner /usr/local/bin/uv \
    --site-root "$prefix/lib/python3.12/site-packages" \
    --output "$output" \
    --mode template

  template=$output
  sequence=$((sequence + 1))
done

printf '%s\n' "$template"
