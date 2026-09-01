#!/bin/sh
set -eu

if [ "$#" -ne 3 ]; then
  echo "usage: $0 SOURCE_ROOT STAGE_ROOT RUNTIME_ROOT" >&2
  exit 64
fi

source_root=$1
stage_root=$2
runtime_root=$3
base_python="$runtime_root/cpython-3.14.3-macos-aarch64-none/bin/python3.14"
runtime_library="$runtime_root/cpython-3.14.3-macos-aarch64-none/lib/libpython3.14.dylib"
wheel="$stage_root/multi_agentic-0.7.0-py3-none-any.whl"
template="$source_root/src/agentic_task/resources/toolchain-lock.json"

for required in \
  "$source_root/src/agentic_task/verified_toolchain.py" \
  "$source_root/uv.lock" \
  "$base_python" \
  "$runtime_library" \
  "$runtime_root/tools/git" \
  "$runtime_root/tools/docker" \
  "$runtime_root/tools/hash" \
  "$runtime_root/tools/uv" \
  "$wheel" \
  "$stage_root/requirements/coordination.txt" \
  "$stage_root/requirements/operator.txt" \
  "$stage_root/requirements/service.txt"
do
  if [ ! -f "$required" ]; then
    echo "required release input is missing: $required" >&2
    exit 66
  fi
done

mkdir -p "$stage_root/home" "$stage_root/templates" "$stage_root/uv-cache"

sequence=1
for profile in coordination operator service worker
do
  prefix="$stage_root/darwin-$profile"
  output="$stage_root/templates/0${sequence}-darwin-$profile.json"
  if [ -e "$prefix" ] || [ -e "$output" ]; then
    echo "refusing to replace existing release output: $prefix or $output" >&2
    exit 73
  fi

  requirements=$profile
  if [ "$profile" = worker ]; then
    requirements=service
  fi

  "$base_python" -m venv --copies --without-pip "$prefix"
  install -m 0755 "$runtime_library" "$prefix/lib/libpython3.14.dylib"
  rm -f \
    "$prefix/bin/Activate.ps1" \
    "$prefix/bin/activate" \
    "$prefix/bin/activate.csh" \
    "$prefix/bin/activate.fish" \
    "$prefix/bin/𝜋thon"

  HOME="$stage_root/home" UV_CACHE_DIR="$stage_root/uv-cache" \
    "$runtime_root/tools/uv" pip install \
      --python "$prefix/bin/python" \
      --require-hashes --no-deps \
      --requirement "$stage_root/requirements/$requirements.txt"
  HOME="$stage_root/home" UV_CACHE_DIR="$stage_root/uv-cache" \
    "$runtime_root/tools/uv" pip install \
      --python "$prefix/bin/python" \
      --no-deps "$wheel"

  "$base_python" -I -S -B \
    -X pycache_prefix=/dev/null/agentic-toolchain-pycache-disabled \
    "$source_root/src/agentic_task/verified_toolchain.py" generate-lock \
    --template "$template" \
    --wheel "$wheel" \
    --uv-lock "$source_root/uv.lock" \
    --source-root "$source_root" \
    --runtime-root "$runtime_root" \
    --install-profile "$profile" \
    --git "$runtime_root/tools/git" \
    --docker "$runtime_root/tools/docker" \
    --hash-tool "$runtime_root/tools/hash" \
    --provisioner "$runtime_root/tools/uv" \
    --site-root "$prefix/lib/python3.14/site-packages" \
    --output "$output" \
    --mode template

  template=$output
  sequence=$((sequence + 1))
done

printf '%s\n' "$template"
