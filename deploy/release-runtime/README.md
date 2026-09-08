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
`Darwin-arm64-cpython-314/templates/04-darwin-worker.json`; that handoff must be
byte-identical to the committed template. Both scripts clear the ambient
environment and snapshot the exact validated wheel, verifier, template, uv
lock, and committed hash-locked requirements below a private sibling root.
Every install and lock-generation step reads only that snapshot, so changing a
source path after validation cannot change an installed byte. Each platform
matrix is published with the platform's atomic no-replace rename primitive; a
concurrent winner is an error and can never become a nesting destination.

`build-constraints.txt` at the repository root pins and hashes the PEP 517
backend. `release-bundle` supplies it to uv with `--require-hashes`,
`--no-config`, and `--offline`; a populated cache is transport only and is not
authority for build code. The complete Git tree at the reviewed commit is
materialised below the owner-only build staging root, and both wheel builds use
that snapshot as source and working directory rather than executing worktree
content.
