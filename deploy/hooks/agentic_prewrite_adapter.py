"""Refuse the obsolete checkout-owned proposer-hook adapter.

The production hook is a fully expanded invocation of the authenticated base
Python, standalone verified launcher, coordination profile, and packaged
``agentic-task governance pre-write-hook`` command. Keeping this file as a
refusal shim makes stale copied installations fail closed.
"""

from __future__ import annotations

import json
import sys


def main() -> int:
    json.dump(
        {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": (
                    "governed write denied: obsolete repository hook adapter; "
                    "install the exact verified-launcher command from deploy/hooks/README.md"
                ),
            }
        },
        sys.stdout,
        sort_keys=True,
        separators=(",", ":"),
    )
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
