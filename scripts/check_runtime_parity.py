#!/usr/bin/env python3
"""Check that repository runtime docs share one governance snapshot."""
from __future__ import annotations

import argparse
import json
import re
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
POLICY_REF = "docs/governance/session-governance.md"
CATALOG_REF = Path("docs/governance/control-catalog.json")
ADDENDA = ("CLAUDE.md", "CODEX.md")


def _catalog(path: Path) -> object:
    return json.loads(path.read_text())


def check_repo(repo: Path, canonical_catalog: Path | None = None) -> list[str]:
    """Return parity violations for one governed repository."""
    errors: list[str] = []
    required = ("AGENTS.md", *ADDENDA, POLICY_REF, str(CATALOG_REF))
    for relative in required:
        if not (repo / relative).is_file():
            errors.append(f"{repo}: missing {relative}")
    if errors:
        return errors

    agents = (repo / "AGENTS.md").read_text()
    policy = (repo / POLICY_REF).read_text()
    headings = set(re.findall(r"^## \d+\. .+$", policy, flags=re.MULTILINE))

    if POLICY_REF not in agents:
        errors.append(f"{repo}: AGENTS.md does not route to {POLICY_REF}")

    for name in ADDENDA:
        text = (repo / name).read_text()
        if "AGENTS.md" not in text:
            errors.append(f"{repo}: {name} does not route to AGENTS.md")
        if POLICY_REF not in text:
            errors.append(f"{repo}: {name} does not route to {POLICY_REF}")
        if "wins on conflict" not in text:
            errors.append(f"{repo}: {name} does not declare policy precedence")
        copied = headings.intersection(text.splitlines())
        if copied:
            errors.append(f"{repo}: {name} copies policy controls: {sorted(copied)}")
        if len(text.splitlines()) > 80:
            errors.append(f"{repo}: {name} is not a thin addendum (>80 lines)")
        if name == "CLAUDE.md" and "@AGENTS.md" not in text.splitlines():
            errors.append(f"{repo}: CLAUDE.md does not explicitly import @AGENTS.md")

    source = canonical_catalog or ROOT / CATALOG_REF
    if _catalog(repo / CATALOG_REF) != _catalog(source):
        errors.append(f"{repo}: governance catalog differs from {source}")
    return errors


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repos", nargs="+", type=Path)
    parser.add_argument("--catalog", type=Path, default=ROOT / CATALOG_REF)
    args = parser.parse_args()

    errors = [
        error
        for repo in args.repos
        for error in check_repo(repo.resolve(), args.catalog.resolve())
    ]
    if errors:
        print("\n".join(errors))
        return 1
    print(f"runtime parity verified for {len(args.repos)} repos")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
