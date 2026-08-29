from __future__ import annotations

import os
from pathlib import Path

import pytest

from agentic_task import verified_toolchain as toolchain


def _publication_root(path: Path) -> tuple[Path, int]:
    path.mkdir(mode=0o700)
    descriptor = toolchain._open_publication_directory_chain(
        path,
        "test publication root",
        allowed_uids=frozenset({0, os.getuid()}),
        final_uid=os.getuid(),
    )
    return path, descriptor


def test_service_publication_is_no_overwrite_and_byte_idempotent(tmp_path: Path) -> None:
    root, descriptor = _publication_root(tmp_path / "service-input")
    try:
        assert (
            toolchain._publish_service_bytes(
                descriptor,
                root,
                "policy-0123456789abcdef.json",
                b'{"policy":true}\n',
                target_uid=os.getuid(),
                target_gid=os.getgid(),
            )
            == "published"
        )
        assert (
            toolchain._publish_service_bytes(
                descriptor,
                root,
                "policy-0123456789abcdef.json",
                b'{"policy":true}\n',
                target_uid=os.getuid(),
                target_gid=os.getgid(),
            )
            == "byte-identical"
        )
        with pytest.raises(
            toolchain.VerificationError, match="already exists with different bytes"
        ):
            toolchain._publish_service_bytes(
                descriptor,
                root,
                "policy-0123456789abcdef.json",
                b'{"policy":false}\n',
                target_uid=os.getuid(),
                target_gid=os.getgid(),
            )
    finally:
        os.close(descriptor)

    published = root / "policy-0123456789abcdef.json"
    marker = published.stat()
    assert marker.st_nlink == 1
    assert marker.st_uid == os.getuid()
    assert marker.st_gid == os.getgid()
    assert marker.st_mode & 0o777 == 0o600
    assert not list(root.glob(".*.tmp-*"))


def test_service_publication_rejects_existing_aliases_and_unsafe_metadata(
    tmp_path: Path,
) -> None:
    root, descriptor = _publication_root(tmp_path / "service-input")
    outside = tmp_path / "outside.json"
    outside.write_text('{"outside":true}\n', encoding="utf-8")
    outside.chmod(0o600)
    try:
        (root / "symlink.json").symlink_to(outside)
        with pytest.raises(OSError):
            toolchain._publish_service_bytes(
                descriptor,
                root,
                "symlink.json",
                b'{"safe":true}\n',
                target_uid=os.getuid(),
                target_gid=os.getgid(),
            )

        os.link(outside, root / "hardlink.json")
        with pytest.raises(toolchain.VerificationError, match="unsafe publication file"):
            toolchain._publish_service_bytes(
                descriptor,
                root,
                "hardlink.json",
                b'{"safe":true}\n',
                target_uid=os.getuid(),
                target_gid=os.getgid(),
            )

        unsafe = root / "unsafe.json"
        unsafe.write_text('{"unsafe":true}\n', encoding="utf-8")
        unsafe.chmod(0o644)
        with pytest.raises(toolchain.VerificationError, match="unsafe publication file"):
            toolchain._publish_service_bytes(
                descriptor,
                root,
                "unsafe.json",
                b'{"safe":true}\n',
                target_uid=os.getuid(),
                target_gid=os.getgid(),
            )
    finally:
        os.close(descriptor)


def test_service_publication_reader_rejects_sparse_oversize_before_read(
    tmp_path: Path,
) -> None:
    root, descriptor = _publication_root(tmp_path / "service-input")
    oversized = root / "oversized.json"
    with oversized.open("wb") as stream:
        stream.truncate(toolchain._MAX_SERVICE_PUBLICATION_BYTES + 1)
    oversized.chmod(0o600)
    try:
        with pytest.raises(toolchain.VerificationError, match="unsafe publication file"):
            toolchain._read_publication_regular_at(
                descriptor,
                oversized.name,
                oversized,
                expected_uid=os.getuid(),
                expected_gid=os.getgid(),
            )
    finally:
        os.close(descriptor)


def test_service_publication_root_binding_rejects_writable_or_wrong_owner_shape(
    tmp_path: Path,
) -> None:
    root = tmp_path / "service-input"
    root.mkdir(mode=0o700)
    root.chmod(0o770)
    with pytest.raises(toolchain.VerificationError, match="unsafe test publication root"):
        toolchain._open_publication_directory_chain(
            root,
            "test publication root",
            allowed_uids=frozenset({0, os.getuid()}),
            final_uid=os.getuid(),
        )


def test_service_publication_cli_is_a_standalone_verified_subcommand() -> None:
    with pytest.raises(SystemExit) as raised:
        toolchain.main(["publish-service-input", "--help"])
    assert raised.value.code == 0


def test_service_publication_consumer_has_fixed_uid_and_kind_contract() -> None:
    assert toolchain._publication_target("secret", "service") == (10001, 10001)
    assert toolchain._publication_target("secret", "postgres") == (999, 999)
    with pytest.raises(
        toolchain.VerificationError,
        match="only a secret may be published to the PostgreSQL consumer",
    ):
        toolchain._publication_target("policy-bundle", "postgres")
