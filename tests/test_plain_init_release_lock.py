"""A plain init must not downgrade a launcher-installed release lock.

The verified launcher serves the detached release receipt as the
``toolchain-lock.json`` resource, so ``init --apply`` writes a published lock
and records its digest in the manifest and receipt. The ordinary CLI serves the
packaged template, whose detached provenance is blank. Found in the review of
TobiasEdman/consumer-d PR #2 (0.7.7).
"""

from __future__ import annotations

from copy import deepcopy
from pathlib import Path

import pytest

from agentic_task import installer
from agentic_task import verified_toolchain as toolchain
from tests.test_installed_review_resources import RESOURCE_ROOT, _repository

LOCK = Path(".agents/toolchain-lock.json")
TEMPLATE = RESOURCE_ROOT.joinpath("toolchain-lock.json").read_bytes()


def _published(*, version: str | None = None) -> bytes:
    """Fill only the detached provenance fields of the packaged template."""
    lock = deepcopy(toolchain._load_lock(TEMPLATE))
    package = lock["package"]
    package["reviewed_source"]["commit"] = "b" * 40
    package["wheel"]["sha256"] = "c" * 64
    package["wheel"]["embedded_lock_sha256"] = "d" * 64
    for profile in lock["runtime_profiles"].values():
        profile["distributions"]["multi-agentic"]["artifact"]["sha256"] = "e" * 64
    if version is not None:
        wheel = f"multi_agentic-{version}-py3-none-any.whl"
        package["version"] = version
        package["wheel"]["filename"] = wheel
        for profile in lock["runtime_profiles"].values():
            distribution = profile["distributions"]["multi-agentic"]
            distribution["version"] = version
            distribution["artifact"]["filename"] = wheel
    toolchain._require_published_lock(lock)
    content = toolchain._canonical_lock_bytes(lock)
    toolchain._load_lock(content)
    return content


def _serve_lock(monkeypatch: pytest.MonkeyPatch, content: bytes) -> None:
    """Serve ``content`` as the lock resource, as the launcher's child does."""
    original = installer._resource_bytes
    monkeypatch.setattr(
        installer,
        "_resource_bytes",
        lambda name: content if name == "toolchain-lock.json" else original(name),
    )


def _launcher_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, release: bytes
) -> Path:
    repo = _repository(tmp_path / "repo")
    with monkeypatch.context() as patch:
        _serve_lock(patch, release)
        installer.apply_plan(installer.plan_init(repo))
    assert (repo / LOCK).read_bytes() == release
    return repo


def test_plain_init_keeps_the_release_lock_of_the_installed_version(tmp_path, monkeypatch):
    release = _published()
    repo = _launcher_install(tmp_path, monkeypatch, release)
    manifest = (repo / installer.MANIFEST_PATH).read_bytes()

    plan = installer.plan_init(repo)

    assert plan.status == "unchanged", [change.path for change in plan.changes]
    installer.apply_plan(plan)
    assert (repo / LOCK).read_bytes() == release
    assert (repo / installer.MANIFEST_PATH).read_bytes() == manifest


def test_plain_init_refuses_to_replace_another_release_lock_with_the_template(
    tmp_path, monkeypatch
):
    repo = _launcher_install(tmp_path, monkeypatch, _published(version="0.7.7"))

    with pytest.raises(installer.InstallerError, match="verified launcher"):
        installer.plan_init(repo)


def test_launcher_init_still_replaces_one_release_lock_with_another(tmp_path, monkeypatch):
    repo = _launcher_install(tmp_path, monkeypatch, _published(version="0.7.7"))
    release = _published()
    _serve_lock(monkeypatch, release)

    plan = installer.plan_init(repo)

    assert [change.after for change in plan.changes if change.path == LOCK] == [release]


def test_plain_init_still_writes_the_template_over_an_unpublished_lock(tmp_path, monkeypatch):
    unpublished = _published().replace(b'"' + b"b" * 40 + b'"', b'"' + b"0" * 40 + b'"')
    repo = _launcher_install(tmp_path, monkeypatch, unpublished)

    plan = installer.plan_init(repo)

    assert [change.after for change in plan.changes if change.path == LOCK] == [TEMPLATE]


@pytest.mark.parametrize(
    "malformed", [b"not json\n", b"[]\n", b'{"package": null}\n', b"[" * 10_000]
)
def test_plain_init_still_writes_the_template_over_a_malformed_lock(
    tmp_path, monkeypatch, malformed
):
    repo = _launcher_install(tmp_path, monkeypatch, malformed)

    plan = installer.plan_init(repo)

    assert [change.after for change in plan.changes if change.path == LOCK] == [TEMPLATE]


def test_installer_lock_contract_matches_the_launcher():
    release = _published()

    contract, provenance = installer._split_lock(release)

    assert contract == toolchain._lock_contract(toolchain._load_lock(release))
    assert installer._split_lock(TEMPLATE)[0] == contract
    assert installer._published_provenance(provenance)
    assert not installer._published_provenance(installer._split_lock(TEMPLATE)[1])
