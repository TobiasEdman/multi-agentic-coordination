# Operator release runtimes

These images are release-engineering inputs, not deployable services. They pin
the platform, base images, operating-system snapshot, and external tools used
to generate and black-box verify the detached operator bundle.

Build the Linux ARM64 runtime from the repository root:

```bash
docker build \
  --platform linux/arm64 \
  --file deploy/release-runtime/linux-aarch64.Dockerfile \
  --tag multi-agentic-release:linux-aarch64-cpython-312 \
  .
```

The release record must capture the resulting image ID and the SHA-256 values
printed by `verified_toolchain.py`; the tag alone is not release evidence.
Run the four install profiles from distinct copied virtual environments and
retain the complete generator and `release-bundle` command logs.

On macOS, `prepare-and-generate-darwin.sh SOURCE_ROOT STAGE_ROOT RUNTIME_ROOT`
creates and chains the four Darwin profiles from the source template. The
runtime root must hold the reviewed uv-managed CPython 3.14.3 tree and explicit
`git`, `docker`, `hash`, and `uv` binaries under `tools/`.

Inside the Linux image, `prepare-and-generate.sh SOURCE_ROOT STAGE_ROOT`
creates and chains the four Linux profiles from the reviewed Darwin output at
`templates/04-darwin-worker.json`. Both scripts require the provisional wheel
and three hash-locked exported requirements files under `requirements/`.
Existing profile or template output is never replaced.
