#!/usr/bin/env python3
"""Install a self-contained governance snapshot into a target repository."""
from __future__ import annotations

import argparse
import shutil
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "docs" / "governance"
FILES = ("control-catalog.json", "session-governance.md", "skills.md")


def install(target: Path) -> None:
    destination = target / "docs" / "governance"
    destination.mkdir(parents=True, exist_ok=True)
    for name in FILES:
        shutil.copy2(SOURCE / name, destination / name)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("target", type=Path)
    args = parser.parse_args()
    target = args.target.resolve()
    install(target)
    print(f"governance installed -> {target / 'docs' / 'governance'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

