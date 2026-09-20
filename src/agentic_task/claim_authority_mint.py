"""Operator-profile mint and revoke step for the App-backed claim authority.

The verified launcher runs this module in the *operator* prefix, whose
hash-verified ``pyjwt`` and ``cryptography`` distributions can sign the App
JWT; the coordination child that performs the claim never sees the key. Two
operations exist and nothing else:

``mint``
    Read the App private key, mint one installation token narrowed to the
    ``claim-authority`` profile for the single bound repository, verify the
    repository identity, and print the envelope as one JSON object on stdout.
    Stdout is a private pipe held by the launcher; the token never touches
    disk.

``revoke``
    Read the token from an inherited file descriptor and revoke it. Needs no
    key, so a parent that has already dropped the key can still clean up.

Both refuse to run outside the verified launcher (``AGENTIC_VERIFIED_MODE``)
and print nothing secret on failure. See
``docs/specs/app-backed-claim-authority.md`` §5.
"""

from __future__ import annotations

import argparse
from collections.abc import Sequence
import json
import os
from pathlib import Path
import re
import sys

from agentic_task.github_integration import GitHubError

_TOKEN_PATTERN = re.compile(r"[A-Za-z0-9_.~+/=-]{1,4096}")
_MAX_KEY_BYTES = 64 * 1024
_MAX_TOKEN_BYTES = 4096


class MintError(RuntimeError):
    """A refusal that must reach stderr without any secret material."""


def _positive_int(value: str) -> int:
    if not value.isdecimal() or int(value) <= 0:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return int(value)


def _require_verified_launcher() -> None:
    if os.environ.get("AGENTIC_VERIFIED_MODE") != "1" or not os.environ.get(
        "AGENTIC_VERIFIED_REPO"
    ):
        raise MintError("claim-authority mint runs only under the verified launcher")


def _read_private_key(path: Path) -> bytes:
    """Read the PEM without following symlinks; the launcher already checked mode."""
    flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    try:
        descriptor = os.open(path, flags)
    except OSError as exc:
        raise MintError(f"claim-authority key file is unreadable: {exc.strerror}") from None
    try:
        content = os.read(descriptor, _MAX_KEY_BYTES + 1)
    finally:
        os.close(descriptor)
    if not content or len(content) > _MAX_KEY_BYTES:
        raise MintError("claim-authority key file is empty or too large")
    return content


def _read_token_fd(descriptor: int) -> str:
    try:
        content = os.read(descriptor, _MAX_TOKEN_BYTES + 1)
    except OSError as exc:
        raise MintError(f"claim-authority token descriptor is unreadable: {exc.strerror}") from None
    finally:
        try:
            os.close(descriptor)
        except OSError:
            pass
    token = content.decode("ascii", "strict").strip() if content else ""
    if len(content) > _MAX_TOKEN_BYTES or _TOKEN_PATTERN.fullmatch(token) is None:
        raise MintError("claim-authority token descriptor content is invalid")
    return token


def _mint(arguments: argparse.Namespace) -> int:
    # Import here so the module itself stays importable in every profile's
    # smoke test; the App transport pulls in the operator-only signer lazily.
    from agentic_task.github_app import GitHubAppTransport

    key = _read_private_key(arguments.key_file)
    try:
        transport = GitHubAppTransport(
            owner=arguments.owner,
            repository=arguments.repo,
            repository_id=arguments.repository_id,
            protected_branch="main",
            app_id=arguments.app_id,
            installation_id=arguments.installation_id,
            private_key_pem=key,
            access_profile="claim-authority",
        )
    except ValueError as exc:
        raise MintError(f"claim-authority binding is invalid: {exc}") from None
    envelope = transport.mint_claim_authority_token()
    if set(envelope) != {
        "token",
        "repository_id",
        "repository_node_id",
        "app_id",
        "expires_at",
    }:
        raise MintError("claim-authority envelope has an unexpected shape")
    sys.stdout.write(json.dumps(envelope, sort_keys=True, separators=(",", ":")) + "\n")
    sys.stdout.flush()
    return 0


def _revoke(arguments: argparse.Namespace) -> int:
    from agentic_task.github_app import revoke_claim_authority_token

    token = _read_token_fd(arguments.token_fd)
    revoke_claim_authority_token(token)
    return 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="agentic-claim-authority-mint", description=__doc__)
    operations = parser.add_subparsers(dest="operation", required=True)
    mint = operations.add_parser("mint", help="mint one narrowed installation token")
    mint.add_argument("--app-id", type=_positive_int, required=True)
    mint.add_argument("--installation-id", type=_positive_int, required=True)
    mint.add_argument("--key-file", type=Path, required=True)
    mint.add_argument("--owner", required=True)
    mint.add_argument("--repo", required=True)
    mint.add_argument("--repository-id", type=_positive_int, required=True)
    revoke = operations.add_parser("revoke", help="revoke a token read from a descriptor")
    revoke.add_argument("--token-fd", type=int, required=True)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    arguments = _parser().parse_args(argv)
    try:
        _require_verified_launcher()
        if arguments.operation == "mint":
            return _mint(arguments)
        return _revoke(arguments)
    except MintError as exc:
        print(f"claim-authority {arguments.operation} refused: {exc}", file=sys.stderr)
        return 1
    except GitHubError as exc:
        # GitHubError details carry method/path/status only, never the token.
        print(f"claim-authority {arguments.operation} failed: {exc.code}", file=sys.stderr)
        return 1


if __name__ == "__main__":  # pragma: no cover - console entry point
    raise SystemExit(main())
