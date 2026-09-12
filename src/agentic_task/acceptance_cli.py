"""Repository-bound entry points for authenticated two-host acceptance."""

from __future__ import annotations

import json
import os
from pathlib import Path

import typer

from agentic_task import verified_context


acceptance_app = typer.Typer(
    help="Capture and verify two-host evidence through the verified coordination launcher.",
    no_args_is_help=True,
    add_completion=False,
)


def _invoke(repo: Path, operation: str, *paths: Path) -> None:
    try:
        # require_verified_repo also serves offline commands, where no binding
        # is allowed. Authenticated acceptance always requires the launcher.
        if not all(
            os.environ.get(key)
            for key in ("AGENTIC_VERIFIED_REPO", "AGENTIC_VERIFIED_REPO_IDENTITY")
        ):
            raise verified_context.VerifiedContextError(
                "verified repository binding is required; use the verified coordination launcher"
            )
        verified_context.require_verified_repo(repo)
    except (verified_context.VerifiedContextError, OSError) as exc:
        typer.echo(json.dumps({"ok": False, "error": str(exc)}, sort_keys=True), err=True)
        raise typer.Exit(2) from exc

    # Retain the existing service binding checks, bounded reads, exclusive
    # outputs and physical/non-physical exit status in one implementation.
    from agentic_task.two_host_acceptance import main

    raise typer.Exit(main([operation, *(os.fspath(path) for path in paths)]))


@acceptance_app.command("capture-session")
def capture_session(repo: Path, config: Path, output: Path) -> None:
    """Capture the authenticated session binding receipt."""
    _invoke(repo, "capture-session", config, output)


@acceptance_app.command("record-provenance")
def record_provenance(repo: Path, config: Path, output: Path) -> None:
    """Record this host's observation digest using its bound session."""
    _invoke(repo, "record-provenance", config, output)


@acceptance_app.command("capture-service")
def capture_service(repo: Path, config: Path, audit_output: Path, status_output: Path) -> None:
    """Capture one authenticated service audit and submission snapshot."""
    _invoke(repo, "capture-service", config, audit_output, status_output)


@acceptance_app.command("verify-online")
def verify_online(repo: Path, bundle: Path, service_config: Path) -> None:
    """Verify physical acceptance against a fresh authenticated snapshot."""
    _invoke(repo, "verify-online", bundle, service_config)
