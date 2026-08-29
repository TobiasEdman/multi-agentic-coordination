#!/usr/bin/env python3
"""Refuse repository-hosted policy evidence generation.

Use the reviewed base Python with ``-I -S -B`` to run the authenticated
standalone ``verified_toolchain.py`` with ``--install-profile operator`` and
the packaged ``agentic-policy-verify`` dispatch. Policy evidence carries
signing and GitHub App authority, so repository code is never an acceptable
execution root. The exact argument vector is in ``deploy/README.md``.
"""

from __future__ import annotations

import sys


def main() -> int:
    print(
        "refused: use the exact verified operator-profile policy command from deploy/README.md",
        file=sys.stderr,
    )
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
