"""Create one offline authorization for the exact example-consumer pilot.

This command never contacts PostgreSQL, GitHub, or the governance service.  It
binds a short-lived authorization to the canonical provisioning manifest and
writes the signed artifact atomically to a new owner-only file.
"""

from __future__ import annotations

import argparse
import base64
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import stat
from typing import Any

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from agentic_task.deployment_profile import DeploymentProfile
from agentic_task.pilot_provisioning import (
    OPERATOR_AUTHORIZATION_TTL_SECONDS,
    _manifest_context,
    _require_active_context,
    ProvisioningError,
    _canonical_bytes,
    _canonical_hash,
    _require_materialized_manifest,
    load_manifest,
)


DOMAIN = b"multi-agentic-operator-authorization-v1\0"
OPERATIONS = (
    "pilot.identity.provision",
    "pilot.policy.activate",
    "pilot.credentials.rotate",
    "pilot.repository.rebind",
)
MAX_PRIVATE_KEY_BYTES = 16 * 1024


def _read_private_ed25519_key(path: Path) -> Ed25519PrivateKey:
    """Read an exact owner-only, non-symlink Ed25519 PEM without path races."""

    try:
        before = path.lstat()
    except OSError as exc:
        raise ProvisioningError("operator private key is unavailable") from exc
    if (
        not stat.S_ISREG(before.st_mode)
        or stat.S_IMODE(before.st_mode) != 0o600
        or before.st_uid != os.geteuid()
    ):
        raise ProvisioningError("operator private key must be an owner-only 0600 regular file")
    flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        descriptor = os.open(path, flags)
        try:
            observed = os.fstat(descriptor)
            if (
                not stat.S_ISREG(observed.st_mode)
                or stat.S_IMODE(observed.st_mode) != 0o600
                or observed.st_uid != os.geteuid()
                or (observed.st_dev, observed.st_ino) != (before.st_dev, before.st_ino)
                or observed.st_size <= 0
                or observed.st_size > MAX_PRIVATE_KEY_BYTES
            ):
                raise ProvisioningError(
                    "operator private key must remain an owner-only 0600 regular file"
                )
            chunks: list[bytes] = []
            remaining = MAX_PRIVATE_KEY_BYTES + 1
            while remaining:
                chunk = os.read(descriptor, remaining)
                if not chunk:
                    break
                chunks.append(chunk)
                remaining -= len(chunk)
            key_bytes = b"".join(chunks)
        finally:
            os.close(descriptor)
    except ProvisioningError:
        raise
    except OSError as exc:
        raise ProvisioningError("operator private key is unavailable") from exc
    if len(key_bytes) > MAX_PRIVATE_KEY_BYTES:
        raise ProvisioningError("operator private key is invalid")
    try:
        key = serialization.load_pem_private_key(key_bytes, password=None)
    except (TypeError, ValueError) as exc:
        raise ProvisioningError("operator private key is not an unencrypted Ed25519 PEM") from exc
    if not isinstance(key, Ed25519PrivateKey):
        raise ProvisioningError("operator private key is not an Ed25519 key")
    return key


def _require_private_output_directory(path: Path) -> None:
    try:
        details = path.lstat()
    except FileNotFoundError:
        try:
            path.mkdir(mode=0o700)
            details = path.lstat()
        except OSError as exc:
            raise ProvisioningError("authorization output directory is unavailable") from exc
    except OSError as exc:
        raise ProvisioningError("authorization output directory is unavailable") from exc
    if (
        not stat.S_ISDIR(details.st_mode)
        or details.st_uid != os.geteuid()
        or stat.S_IMODE(details.st_mode) & 0o077
    ):
        raise ProvisioningError("authorization output directory must be owner-only")


def _write_new_private_json(path: Path, value: Mapping[str, Any]) -> None:
    """Publish JSON atomically without ever replacing an existing artifact."""

    _require_private_output_directory(path.parent)
    try:
        path.lstat()
    except FileNotFoundError:
        pass
    except OSError as exc:
        raise ProvisioningError("authorization output path is unavailable") from exc
    else:
        raise ProvisioningError("authorization output already exists")

    data = json.dumps(value, indent=2, sort_keys=True).encode("utf-8") + b"\n"
    temporary = path.parent / f".{path.name}.{secrets.token_hex(16)}.tmp"
    descriptor: int | None = None
    try:
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        written = 0
        while written < len(data):
            count = os.write(descriptor, data[written:])
            if count <= 0:
                raise OSError("short authorization write")
            written += count
        os.fsync(descriptor)
        os.close(descriptor)
        descriptor = None
        os.link(temporary, path, follow_symlinks=False)
        directory_descriptor = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory_descriptor)
        finally:
            os.close(directory_descriptor)
    except FileExistsError as exc:
        raise ProvisioningError("authorization output already exists") from exc
    except OSError as exc:
        raise ProvisioningError("authorization output could not be written atomically") from exc
    finally:
        if descriptor is not None:
            os.close(descriptor)
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            # The authorization itself is already durable. A same-directory
            # owner-only temporary hard link contains identical non-secret data.
            pass


def build_authorization(
    manifest: Mapping[str, Any],
    private_key: Ed25519PrivateKey,
    *,
    operation: str,
    human_principal_id: str,
    device_id: str,
    issued_at: int,
    ttl_seconds: int,
    nonce: str,
    context: DeploymentProfile | None = None,
) -> dict[str, Any]:
    """Build one exact, short-lived pilot operator authorization."""

    context = _manifest_context(manifest, context)
    if operation != "pilot.identity.provision":
        _require_active_context(context)
    if operation not in OPERATIONS:
        raise ProvisioningError("operator authorization operation is invalid")
    if (
        isinstance(issued_at, bool)
        or not isinstance(issued_at, int)
        or issued_at < 0
        or isinstance(ttl_seconds, bool)
        or not isinstance(ttl_seconds, int)
        or not 0 < ttl_seconds <= OPERATOR_AUTHORIZATION_TTL_SECONDS
    ):
        raise ProvisioningError("operator authorization lifetime is invalid")
    human = next(
        (
            item
            for item in manifest.get("humans", [])
            if item.get("human_principal_id") == human_principal_id
        ),
        None,
    )
    device = next(
        (item for item in manifest.get("devices", []) if item.get("device_id") == device_id),
        None,
    )
    if (
        human is None
        or human.get("constitutional_admin") is not True
        or device is None
        or device.get("human_principal_id") != human_principal_id
    ):
        raise ProvisioningError("operator is not a constitutional administrator device")
    public_key = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    expected_key = "ed25519:" + base64.b64encode(public_key).decode("ascii")
    expected_fingerprint = "sha256:" + hashlib.sha256(public_key).hexdigest()
    if (
        device.get("ed25519_public_key") != expected_key
        or device.get("public_key_fingerprint") != expected_fingerprint
    ):
        raise ProvisioningError("operator private key does not match the manifest device")
    if (
        not isinstance(nonce, str)
        or re.fullmatch(r"[A-Za-z0-9_-]{22,128}", nonce) is None
    ):
        raise ProvisioningError("operator authorization nonce is invalid")
    payload: dict[str, Any] = {
        "schema_version": "1.0",
        "project_id": context.project_id,
        "operation": operation,
        "manifest_sha256": _canonical_hash(manifest),
        "human_principal_id": human_principal_id,
        "device_id": device_id,
        "issued_at": issued_at,
        "expires_at": issued_at + ttl_seconds,
        "nonce": nonce,
    }
    signature = private_key.sign(DOMAIN + _canonical_bytes(payload))
    return {
        **payload,
        "signature": "ed25519:" + base64.b64encode(signature).decode("ascii"),
    }


def sign_authorization(
    *,
    manifest_path: Path,
    private_key_path: Path,
    output_path: Path,
    operation: str,
    human_principal_id: str,
    device_id: str,
    ttl_seconds: int = OPERATOR_AUTHORIZATION_TTL_SECONDS,
    now_epoch: int | None = None,
    nonce: str | None = None,
) -> dict[str, Any]:
    manifest = load_manifest(manifest_path)
    _require_materialized_manifest(manifest)
    private_key = _read_private_ed25519_key(private_key_path)
    issued_at = (
        int(datetime.now(timezone.utc).timestamp()) if now_epoch is None else now_epoch
    )
    authorization = build_authorization(
        manifest,
        private_key,
        operation=operation,
        human_principal_id=human_principal_id,
        device_id=device_id,
        issued_at=issued_at,
        ttl_seconds=ttl_seconds,
        nonce=secrets.token_urlsafe(32) if nonce is None else nonce,
    )
    _write_new_private_json(output_path, authorization)
    return authorization


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--private-key-file", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--operation", choices=OPERATIONS, required=True)
    parser.add_argument("--human-principal-id", required=True)
    parser.add_argument("--device-id", required=True)
    parser.add_argument(
        "--ttl-seconds",
        type=int,
        default=OPERATOR_AUTHORIZATION_TTL_SECONDS,
    )
    arguments = parser.parse_args(argv)
    try:
        sign_authorization(
            manifest_path=arguments.manifest,
            private_key_path=arguments.private_key_file,
            output_path=arguments.output,
            operation=arguments.operation,
            human_principal_id=arguments.human_principal_id,
            device_id=arguments.device_id,
            ttl_seconds=arguments.ttl_seconds,
        )
    except ProvisioningError as exc:
        print(f"authorization signing failed: {exc}", file=os.sys.stderr)
        return 2
    print(f"wrote one short-lived operator authorization to {arguments.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
