#!/usr/bin/env python3
"""Development-only shim; production runs the wheel-owned entrypoint."""

from agentic_task.pilot_provisioning import main


if __name__ == "__main__":
    raise SystemExit(main())
