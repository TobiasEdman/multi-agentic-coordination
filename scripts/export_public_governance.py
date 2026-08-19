#!/usr/bin/env python3
"""Export the public-safe governance surface to public-mirror."""
from __future__ import annotations

import argparse
import shutil
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
PUBLIC_PATHS = (
    Path("docs/governance"),
    Path("skills"),
    Path("templates/AGENTS.md.tmpl"),
    Path("scripts/install_repo_governance.py"),
    Path("scripts/check_runtime_parity.py"),
    Path("docs/tracks.md"),
)


def export(target: Path) -> None:
    for relative in PUBLIC_PATHS:
        source = ROOT / relative
        destination = target / relative
        if source.is_dir():
            if destination.exists():
                shutil.rmtree(destination)
            shutil.copytree(source, destination)
        else:
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, destination)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target", type=Path, required=True)
    args = parser.parse_args()
    target = args.target.resolve()
    export(target)
    print(f"public governance exported -> {target}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
