#!/usr/bin/env python3
"""Refuse repository execution of the authority-bearing binding generator."""

import sys


def main() -> int:
    print(
        "repository binding shim is non-authoritative; use the reviewed "
        "agentic-active-binding through the verified operator-profile launcher",
        file=sys.stderr,
    )
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
