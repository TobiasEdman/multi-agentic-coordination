#!/bin/sh
set -eu

main() {
  if [ "$#" -ne 2 ]; then
    echo "usage: $0 SOURCE_ROOT STAGE_ROOT" >&2
    exit 64
  fi

  source_root=$1
  stage_root=$2
  source_wheel="$stage_root/multi_agentic-0.7.0-py3-none-any.whl"
  source_template="$stage_root/Darwin-arm64-cpython-314/templates/04-darwin-worker.json"
  source_requirements_root="$source_root/deploy/release-runtime/requirements"
  output_root="$stage_root/Linux-aarch64-cpython-312"

  for required in \
    "$source_root/src/agentic_task/verified_toolchain.py" \
    "$source_root/uv.lock" \
    "$source_wheel" \
    "$source_template" \
    "$source_requirements_root/coordination.txt" \
    "$source_requirements_root/operator.txt" \
    "$source_requirements_root/service.txt"
  do
    if [ ! -f "$required" ]; then
      echo "required release input is missing: $required" >&2
      exit 66
    fi
  done
  if [ -e "$output_root" ]; then
    echo "refusing to replace existing release output: $output_root" >&2
    exit 73
  fi

  umask 077
  temporary_root=$(/usr/bin/mktemp -d "$stage_root/.Linux-aarch64-cpython-312.staging.XXXXXXXX")
  input_parent=
  cleanup() {
    rm -rf "$temporary_root"
    if [ -n "$input_parent" ]; then
      rm -rf "$input_parent"
    fi
  }
  trap cleanup 0 1 2 15
  input_parent=$(/usr/bin/mktemp -d "$stage_root/.Linux-aarch64-cpython-312.inputs.XXXXXXXX")
  input_root="$input_parent/inputs"

  /usr/local/bin/python3.12 -I -S -B \
    -X pycache_prefix=/dev/null/agentic-toolchain-pycache-disabled \
    "$source_root/src/agentic_task/verified_toolchain.py" validate-release-inputs \
    --template "$source_template" \
    --wheel "$source_wheel" \
    --uv-lock "$source_root/uv.lock" \
    --source-root "$source_root" \
    --runtime-root /usr \
    --stage-root "$stage_root" \
    --snapshot-root "$input_root" \
    --python /usr/local/bin/python3.12 \
    --git /usr/bin/git \
    --docker /usr/bin/docker \
    --hash-tool /usr/bin/sha256sum \
    --provisioner /usr/local/bin/uv \
    --reviewed-input deploy/release-runtime/requirements/coordination.txt \
    --reviewed-input deploy/release-runtime/requirements/operator.txt \
    --reviewed-input deploy/release-runtime/requirements/service.txt

  wheel="$input_root/multi_agentic-0.7.0-py3-none-any.whl"
  template="$input_root/template.json"
  uv_lock="$input_root/uv.lock"
  verifier="$input_root/verified_toolchain.py"
  requirements_root="$input_root"
  mkdir -m 0700 \
    "$temporary_root/home" \
    "$temporary_root/templates" \
    "$temporary_root/tmp" \
    "$temporary_root/uv-cache"
  TMPDIR="$temporary_root/tmp"
  export TMPDIR

  sequence=5
  for profile in coordination operator service worker
  do
    prefix="$temporary_root/$profile"
    output="$temporary_root/templates/0${sequence}-linux-$profile.json"
    requirements=$profile
    if [ "$profile" = worker ]; then
      requirements=service
    fi

    /usr/local/bin/python3.12 -I -S -B -m venv --copies --without-pip "$prefix"
    install -m 0755 \
      /usr/local/lib/libpython3.12.so.1.0 \
      "$prefix/lib/libpython3.12.so.1.0"
    rm -f \
      "$prefix/bin/Activate.ps1" \
      "$prefix/bin/activate" \
      "$prefix/bin/activate.csh" \
      "$prefix/bin/activate.fish"

    HOME="$temporary_root/home" UV_CACHE_DIR="$temporary_root/uv-cache" \
      UV_LINK_MODE=copy \
      /usr/local/bin/uv --no-config pip install \
        --python "$prefix/bin/python" \
        --require-hashes --no-deps \
        --requirement "$requirements_root/$requirements.txt"
    HOME="$temporary_root/home" UV_CACHE_DIR="$temporary_root/uv-cache" \
      UV_LINK_MODE=copy \
      /usr/local/bin/uv --no-config pip install \
        --python "$prefix/bin/python" \
        --no-deps "$wheel"

    /usr/local/bin/python3.12 -I -S -B \
      -X pycache_prefix=/dev/null/agentic-toolchain-pycache-disabled \
      "$verifier" generate-lock \
      --template "$template" \
      --wheel "$wheel" \
      --uv-lock "$uv_lock" \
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

  /usr/local/bin/python3.12 -I -S -B \
    -X pycache_prefix=/dev/null/agentic-toolchain-pycache-disabled \
    "$verifier" publish-profile-output \
    --staging-root "$temporary_root" \
    --output-root "$output_root"

  rm -f \
    "$input_root/coordination.txt" \
    "$input_root/operator.txt" \
    "$input_root/service.txt" \
    "$input_root/template.json" \
    "$input_root/uv.lock" \
    "$input_root/verified_toolchain.py" \
    "$input_root/multi_agentic-0.7.0-py3-none-any.whl"
  rmdir "$input_root"
  rmdir "$input_parent"
  input_parent=
  trap - 0 1 2 15
  printf '%s\n' "$output_root/templates/08-linux-worker.json"
}

case ${AGENTIC_RELEASE_INTERNAL-} in
  1) : ;;
  *)
    exec /usr/bin/env -i PATH=/usr/bin:/bin LC_ALL=C LANG=C \
      /bin/sh -c 'AGENTIC_RELEASE_INTERNAL=1; . "$1"; shift; main "$@"' \
      agentic-release "$0" "$@"
    ;;
esac
