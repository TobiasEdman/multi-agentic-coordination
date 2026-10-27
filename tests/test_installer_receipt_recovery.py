"""Contract tests for content-verified receipt recovery under the placeholder lock.

A receipt is the trust anchor outside the worktree. These tests use real Git
repositories, clones and linked worktrees because recovery must prove the
install is committed, packaged and path-bound, which mocks would hide.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
import subprocess
from dataclasses import dataclass
from importlib.resources import files
from pathlib import Path
from typing import Any, Callable

import pytest
from typer.testing import CliRunner

from agentic_task import installer
from agentic_task.cli import app
from agentic_task.installer import InstallerError, apply_plan, plan_init, plan_uninit


runner = CliRunner()
_RESOURCES = files("agentic_task.resources")
PLACEHOLDER_LOCK = _RESOURCES.joinpath("toolchain-lock-installer-v4.json").read_bytes()
CURRENT_LOCK = _RESOURCES.joinpath("toolchain-lock.json").read_bytes()
INITIAL_V4_README = _RESOURCES.joinpath("agents-readme-installer-v4-initial.md").read_bytes()
INITIAL_V4_HANDOFF_SCHEMA = _RESOURCES.joinpath("handoff-schema-installer-v4.json").read_bytes()
CURRENT_HANDOFF_SCHEMA = _RESOURCES.joinpath("handoff-schema.json").read_bytes()
LEGACY_V2_README = _RESOURCES.joinpath("agents-readme-legacy-v2.md").read_bytes()
README = Path(".agents/README.md")
HANDOFF_SCHEMA = Path(".agents/handoff-schema.json")
LOCK = Path(".agents/toolchain-lock.json")
AGENTS = Path("AGENTS.md")
MISSING = "trusted installer receipt is missing"
MISMATCH = "does not match repository manifest"
REFUSED = "receipt recovery refused"


@dataclass(frozen=True)
class PlaceholderInstall:
    repo: Path
    trusted_root: Path
    receipt: Path
    manifest: dict[str, Any]
    manifest_bytes: bytes
    pre_install_head: str


@pytest.fixture
def placeholder_install(tmp_path: Path) -> PlaceholderInstall:
    """First installer-v4 generation over a legacy-v2 README; instruction files owned."""
    return _make_install(tmp_path, instruction_files=False)


@pytest.fixture
def block_install(tmp_path: Path) -> PlaceholderInstall:
    """Same generation, but AGENTS.md and CLAUDE.md pre-existed, so they are managed blocks."""
    return _make_install(tmp_path, instruction_files=True)


def test_matching_receipt_never_uses_recovery(placeholder_install: PlaceholderInstall) -> None:
    plan = plan_init(placeholder_install.repo)

    assert plan.status == "planned"
    assert not [action for action in plan.actions if "recover" in action["action"]]


def test_missing_receipt_is_recovered_then_repeat_is_unchanged_and_uninit_restores(
    placeholder_install: PlaceholderInstall,
) -> None:
    install = placeholder_install
    install.receipt.unlink()

    plan = plan_init(install.repo)
    actions = {action["action"] for action in plan.actions}
    assert "recover trusted receipt (missing)" in actions
    assert "preserve superseded trusted receipt" not in actions

    result = runner.invoke(app, ["init", str(install.repo), "--apply", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["status"] == "applied"
    assert any(a["action"] == "recover trusted receipt (missing)" for a in payload["actions"])
    assert stat.S_IMODE(install.receipt.stat().st_mode) == 0o600
    assert plan_init(install.repo).status == "unchanged"

    _commit_all(install.repo, "refresh")
    apply_plan(plan_uninit(install.repo))
    assert _git(install.repo, "diff", "--stat", install.pre_install_head) == ""
    assert not install.receipt.exists()


def test_fresh_clone_without_receipts_directory_is_recovered(
    placeholder_install: PlaceholderInstall, tmp_path: Path
) -> None:
    clone = tmp_path / "clone"
    _git(placeholder_install.repo, "clone", "-q", str(placeholder_install.repo), str(clone))
    clone = clone.resolve()
    _configure_identity(clone)
    trusted_root = installer._git_common_dir(clone)
    assert not (trusted_root / "agentic-task").exists()

    plan = plan_init(clone)
    assert [
        a for a in plan.actions if a["action"] == "create directory" and a["scope"] == "trusted"
    ]
    assert "recover trusted receipt (missing)" in {a["action"] for a in plan.actions}
    apply_plan(plan)
    receipt = trusted_root / installer._receipt_path(clone)
    assert stat.S_IMODE(receipt.stat().st_mode) == 0o600
    assert plan_init(clone).status == "unchanged"

    _commit_all(clone, "refresh")
    apply_plan(plan_uninit(clone))
    assert _git(clone, "diff", "--stat", placeholder_install.pre_install_head) == ""
    assert not (trusted_root / "agentic-task").exists()


def test_block_artifacts_are_recovered(block_install: PlaceholderInstall) -> None:
    install = block_install
    assert install.manifest["artifacts"][0]["kind"] == "block"
    install.receipt.unlink()

    plan = plan_init(install.repo)
    assert "recover trusted receipt (missing)" in {a["action"] for a in plan.actions}
    apply_plan(plan)
    assert plan_init(install.repo).status == "unchanged"
    assert (install.repo / AGENTS).read_bytes().startswith(b"# Repository notes\n")


def test_block_with_repository_edits_above_it_is_recovered(
    block_install: PlaceholderInstall,
) -> None:
    """Text above a managed block belongs to the repository (task 0052): recovery
    compares only the block, and the refresh re-records the block's hashes."""
    install = block_install
    fragment = _artifact(install, AGENTS)["fragment"].encode()
    content = (install.repo / AGENTS).read_bytes()
    prefix = content[: -len(fragment)] + b"Consumer note added after install.\n"
    (install.repo / AGENTS).write_bytes(prefix + fragment)
    _commit_all(install.repo, "edit above the managed block")
    install.receipt.unlink()

    plan = plan_init(install.repo)
    assert "recover trusted receipt (missing)" in {a["action"] for a in plan.actions}
    apply_plan(plan)
    assert (install.repo / AGENTS).read_bytes() == prefix + fragment
    recorded = _artifact(install, AGENTS)
    assert recorded["before_sha256"] == hashlib.sha256(prefix).hexdigest()
    assert recorded["after_sha256"] == hashlib.sha256(prefix + fragment).hexdigest()
    assert plan_init(install.repo).status == "unchanged"


def test_stale_receipt_is_recovered_and_preserved_byte_exact(
    placeholder_install: PlaceholderInstall,
) -> None:
    install = placeholder_install
    stale = _write_stale_receipt(install)
    with pytest.raises(InstallerError, match=MISMATCH):
        installer._require_trusted_receipt(
            install.repo,
            install.trusted_root,
            installer._receipt_path(install.repo),
            install.manifest,
            install.manifest_bytes,
        )

    plan = plan_init(install.repo)
    actions = {action["action"] for action in plan.actions}
    assert {"recover trusted receipt (stale)", "preserve superseded trusted receipt"} <= actions

    result = runner.invoke(app, ["init", str(install.repo), "--apply", "--json"])
    assert result.exit_code == 0, result.output
    superseded = _superseded_path(install, stale)
    assert superseded.read_bytes() == stale
    assert stat.S_IMODE(superseded.stat().st_mode) == 0o600
    assert install.receipt.read_bytes() != stale
    assert stat.S_IMODE(install.receipt.stat().st_mode) == 0o600
    assert plan_init(install.repo).status == "unchanged"
    with pytest.raises(InstallerError, match="filename does not match its identity"):
        installer._read_trusted_receipt(
            install.trusted_root, superseded.relative_to(install.trusted_root)
        )


def test_identical_preserved_copy_is_pinned_not_rewritten(
    placeholder_install: PlaceholderInstall,
) -> None:
    install = placeholder_install
    stale = _write_stale_receipt(install)
    superseded = _superseded_path(install, stale)
    superseded.write_bytes(stale)
    superseded.chmod(0o600)

    plan = plan_init(install.repo)
    actions = {action["action"] for action in plan.actions}
    assert "recover trusted receipt (stale)" in actions
    assert "preserve superseded trusted receipt" not in actions

    superseded.unlink()
    with pytest.raises(InstallerError):
        apply_plan(plan)
    assert install.receipt.read_bytes() == stale

    superseded.write_bytes(stale)
    superseded.chmod(0o600)
    apply_plan(plan_init(install.repo))
    assert superseded.read_bytes() == stale
    assert plan_init(install.repo).status == "unchanged"


def test_linked_worktree_without_receipt_is_recovered_and_primary_receipt_untouched(
    placeholder_install: PlaceholderInstall, tmp_path: Path
) -> None:
    install = placeholder_install
    worktree = tmp_path / "linked"
    _git(install.repo, "worktree", "add", "-q", "-b", "linked", str(worktree))
    worktree = worktree.resolve()
    primary_bytes = install.receipt.read_bytes()

    plan = plan_init(worktree)
    assert "recover trusted receipt (missing)" in {a["action"] for a in plan.actions}
    apply_plan(plan)

    linked_receipt = install.trusted_root / installer._receipt_path(worktree)
    assert stat.S_IMODE(linked_receipt.stat().st_mode) == 0o600
    assert install.receipt.read_bytes() == primary_bytes
    assert plan_init(worktree).status == "unchanged"
    assert plan_init(install.repo).status == "planned"


def test_recovery_refuses_a_lock_that_is_not_the_placeholder(
    placeholder_install: PlaceholderInstall,
) -> None:
    install = placeholder_install
    _recommit_managed(install, LOCK, CURRENT_LOCK)
    _assert_refused_without_writes(install, MISMATCH, absent=REFUSED)

    install.receipt.unlink()
    _assert_refused_without_writes(install, MISSING, absent=REFUSED)


def test_recovery_is_not_offered_for_an_older_generation(tmp_path: Path) -> None:
    repo = tmp_path / "v3"
    _git_init(repo)
    (repo / "README.md").write_text("# v3 consumer\n")
    _commit_all(repo, "pre-install repository")
    repo = repo.resolve()
    _install_generation(repo, "3", {})
    _commit_all(repo, "install coordination protection (installer v3)")
    (installer._git_common_dir(repo) / installer._receipt_path(repo)).unlink()

    with pytest.raises(InstallerError, match=MISSING) as refusal:
        plan_init(repo)
    assert REFUSED not in str(refusal.value)


@pytest.mark.parametrize(
    ("relative", "mutate"),
    [
        (README, lambda content: INITIAL_V4_README + b"\n"),
        (AGENTS, lambda content: content + b"\n"),
        (HANDOFF_SCHEMA, lambda content: INITIAL_V4_HANDOFF_SCHEMA[:-1]),
    ],
)
def test_recovery_refuses_one_byte_drift_even_when_the_manifest_agrees(
    placeholder_install: PlaceholderInstall,
    relative: Path,
    mutate: Callable[[bytes], bytes],
) -> None:
    install = placeholder_install
    _recommit_managed(install, relative, mutate((install.repo / relative).read_bytes()))
    install.receipt.unlink()

    _assert_refused_without_writes(
        install, MISSING, REFUSED, f"managed artifact is not a packaged rendering: {relative}"
    )


def test_recovery_refuses_a_tampered_managed_block(block_install: PlaceholderInstall) -> None:
    """A same-length swap inside the block passes _verify_manifest; recovery must still refuse."""
    install = block_install
    artifact = _artifact(install, AGENTS)
    fragment = artifact["fragment"].encode()
    index = fragment.rfind(installer.BLOCK_END.encode()) - 2
    swapped = fragment[:index] + (b"X" if fragment[index : index + 1] != b"X" else b"Y")
    swapped += fragment[index + 1 :]
    content = (install.repo / AGENTS).read_bytes()
    _recommit_block(install, AGENTS, content[: -len(fragment)], swapped)
    installer._verify_manifest(install.repo, json.loads(_manifest_bytes(install)))
    install.receipt.unlink()

    _assert_refused_without_writes(
        install, MISSING, REFUSED, "managed artifact is not a packaged rendering: AGENTS.md"
    )


def test_recovery_refuses_fake_markers_in_the_original_text(
    block_install: PlaceholderInstall,
) -> None:
    install = block_install
    prefix = f"# notes\n{installer.BLOCK_START}\nfake\n{installer.BLOCK_END}\n".encode()
    fragment = installer._managed_fragment(
        prefix.decode(), installer._instruction_blocks()[AGENTS]
    ).encode()
    _recommit_block(install, AGENTS, prefix, fragment)
    install.receipt.unlink()

    _assert_refused_without_writes(
        install, MISSING, REFUSED, "managed artifact is not a packaged rendering: AGENTS.md"
    )


def test_recovery_refuses_a_non_utf8_original_text(block_install: PlaceholderInstall) -> None:
    install = block_install
    prefix = b"\xff\xfe notes\n"
    fragment = installer._managed_fragment("x\n", installer._instruction_blocks()[AGENTS]).encode()
    _recommit_block(install, AGENTS, prefix, fragment)
    install.receipt.unlink()

    _assert_refused_without_writes(
        install, MISSING, REFUSED, "managed artifact is not a packaged rendering: AGENTS.md"
    )


def test_recovery_refuses_an_installation_that_differs_from_head(
    placeholder_install: PlaceholderInstall,
) -> None:
    """Hide a packaged-but-uncommitted change from git status; the HEAD check still catches it."""
    install = placeholder_install
    install.receipt.unlink()
    _rewrite_managed(install, HANDOFF_SCHEMA, CURRENT_HANDOFF_SCHEMA)
    _git(
        install.repo,
        "update-index",
        "--skip-worktree",
        HANDOFF_SCHEMA.as_posix(),
        installer.MANIFEST_PATH.as_posix(),
    )
    assert _status(install.repo) == ""

    _assert_refused_without_writes(install, MISSING, REFUSED, "differs from HEAD")


def test_recovery_refuses_an_untracked_file(placeholder_install: PlaceholderInstall) -> None:
    install = placeholder_install
    install.receipt.unlink()
    (install.repo / "notes.txt").write_text("work\n")

    _assert_refused_without_writes(install, "working tree has unmanaged changes", absent=REFUSED)


def test_recovery_refuses_an_ignored_artifact_not_tracked_at_head(
    placeholder_install: PlaceholderInstall,
) -> None:
    """An empty managed file whose `git show` output would match: only the
    tracked-at-HEAD check can refuse it, because the status is clean."""
    install = placeholder_install
    gitkeep = Path(".agents/tasks/.gitkeep")
    assert (install.repo / gitkeep).read_bytes() == b""
    _git(install.repo, "rm", "-q", "--cached", gitkeep.as_posix())
    (install.repo / ".gitignore").write_text(f"{gitkeep.as_posix()}\n")
    _commit_all(install.repo, "ignore a managed artifact")
    install.receipt.unlink()
    assert _status(install.repo) == ""

    _assert_refused_without_writes(install, MISSING, REFUSED, "not tracked at HEAD")


def test_recovery_refuses_a_non_canonical_manifest(
    placeholder_install: PlaceholderInstall,
) -> None:
    install = placeholder_install
    (install.repo / installer.MANIFEST_PATH).write_bytes(_manifest_bytes(install) + b"\n")
    _commit_all(install.repo, "reformat manifest")
    install.receipt.unlink()

    _assert_refused_without_writes(
        install, MISSING, REFUSED, "installer manifest is not in canonical form"
    )


def test_recovery_refuses_a_one_byte_change_in_a_file_digest(
    placeholder_install: PlaceholderInstall,
) -> None:
    install = placeholder_install
    _recommit_manifest(
        install, HANDOFF_SCHEMA, lambda a: a.update(after_sha256=_flip(a["after_sha256"]))
    )
    install.receipt.unlink()

    _assert_refused_without_writes(
        install, MISSING, REFUSED, f"managed artifact drifted: {HANDOFF_SCHEMA}"
    )


def test_recovery_refuses_a_one_byte_change_in_a_block_fragment(
    block_install: PlaceholderInstall,
) -> None:
    install = block_install

    def flip_body(artifact: dict[str, Any]) -> None:
        fragment = artifact["fragment"]
        artifact["fragment"] = _flip(fragment, fragment.rfind(installer.BLOCK_END) - 2)

    _recommit_manifest(install, AGENTS, flip_body)
    install.receipt.unlink()

    _assert_refused_without_writes(
        install, MISSING, REFUSED, f"managed block is not the expected suffix: {AGENTS}"
    )


def test_recovery_rederives_block_digests(block_install: PlaceholderInstall) -> None:
    """Block digests cannot vouch for anything once the text above the block is
    the repository's own (task 0052), so recovery re-derives them from the bytes."""
    install = block_install
    _recommit_manifest(
        install,
        AGENTS,
        lambda a: a.update(
            before_sha256=_flip(a["before_sha256"]), after_sha256=_flip(a["after_sha256"])
        ),
    )
    install.receipt.unlink()

    plan = plan_init(install.repo)
    assert "recover trusted receipt (missing)" in {a["action"] for a in plan.actions}
    apply_plan(plan)
    content = (install.repo / AGENTS).read_bytes()
    recorded = _artifact(install, AGENTS)
    prefix = content[: -len(recorded["fragment"].encode())]
    assert recorded["before_sha256"] == hashlib.sha256(prefix).hexdigest()
    assert recorded["after_sha256"] == hashlib.sha256(content).hexdigest()
    assert plan_init(install.repo).status == "unchanged"


def test_recovery_refuses_changes_staged_on_managed_paths(
    placeholder_install: PlaceholderInstall,
) -> None:
    install = placeholder_install
    install.receipt.unlink()
    _rewrite_managed(install, HANDOFF_SCHEMA, CURRENT_HANDOFF_SCHEMA)
    _git(install.repo, "add", "-A")

    _assert_refused_without_writes(install, MISSING, REFUSED, "working tree has unmanaged changes")


def test_recovery_refuses_a_stale_receipt_without_mode_0600(
    placeholder_install: PlaceholderInstall,
) -> None:
    install = placeholder_install
    _write_stale_receipt(install)
    install.receipt.chmod(0o644)

    _assert_refused_without_writes(install, "must have mode 0600")


def test_recovery_keeps_the_refusal_for_a_corrupt_receipt(
    placeholder_install: PlaceholderInstall,
) -> None:
    install = placeholder_install
    install.receipt.write_bytes(b"not a receipt")

    _assert_refused_without_writes(install, "trusted installer receipt is invalid", REFUSED)


def test_recovery_keeps_the_refusal_for_a_receipt_bound_to_another_path(
    placeholder_install: PlaceholderInstall,
) -> None:
    install = placeholder_install
    foreign = installer._receipt_document(
        Path("/elsewhere/repo"), install.manifest, install.manifest_bytes, ()
    )
    install.receipt.write_bytes(installer._canonical_json(foreign))

    _assert_refused_without_writes(install, "filename does not match its identity", REFUSED)


def test_recovery_refuses_to_overwrite_a_different_preserved_copy(
    placeholder_install: PlaceholderInstall,
) -> None:
    install = placeholder_install
    stale = _write_stale_receipt(install)
    superseded = _superseded_path(install, stale)
    superseded.write_bytes(b"{}")
    superseded.chmod(0o600)

    _assert_refused_without_writes(
        install,
        MISMATCH,
        REFUSED,
        "superseded trusted receipt already exists with different content",
    )
    assert superseded.read_bytes() == b"{}"


def _make_install(tmp_path: Path, *, instruction_files: bool) -> PlaceholderInstall:
    repo = tmp_path / "repo"
    _git_init(repo)
    (repo / "README.md").write_text("# placeholder consumer\n")
    (repo / ".agents").mkdir()
    (repo / ".agents/README.md").write_bytes(LEGACY_V2_README)
    if instruction_files:
        (repo / "AGENTS.md").write_text("# Repository notes\n\nKeep this.\n")
        (repo / "CLAUDE.md").write_text("# Claude notes\n")
    _commit_all(repo, "pre-install repository")
    repo = repo.resolve()
    pre_install_head = _git(repo, "rev-parse", "HEAD").strip()
    manifest, manifest_bytes = _install_generation(
        repo,
        "4",
        {
            README: INITIAL_V4_README,
            HANDOFF_SCHEMA: INITIAL_V4_HANDOFF_SCHEMA,
            LOCK: PLACEHOLDER_LOCK,
        },
    )
    _commit_all(repo, "install coordination protection (installer v4)")
    trusted_root = installer._git_common_dir(repo)
    receipt = trusted_root / installer._receipt_path(repo)
    assert stat.S_IMODE(receipt.stat().st_mode) == 0o600
    assert _status(repo) == ""
    return PlaceholderInstall(
        repo, trusted_root, receipt, manifest, manifest_bytes, pre_install_head
    )


def _install_generation(
    repo: Path, version: str, overrides: dict[Path, bytes]
) -> tuple[dict[str, Any], bytes]:
    """Lay down one installer generation's bytes, with overrides, plus a matching receipt."""
    contents = dict(installer._profile_resources("coordination", version))
    contents.update(overrides)
    artifacts: list[dict[str, Any]] = []
    changes: list[installer.Change] = []
    for relative, block in installer._instruction_blocks(version).items():
        change, artifact = installer._plan_managed_block(repo, relative, block)
        changes.append(change)
        artifacts.append(artifact)
    for relative, content in contents.items():
        file_changes, artifact = installer._plan_file(repo, relative, content)
        changes.extend(file_changes)
        artifacts.append(artifact)
    prospective = [change.path for change in changes] + [installer.MANIFEST_PATH]
    created = installer._missing_parent_directories(repo, prospective)
    for relative in created:
        (repo / relative).mkdir()
    for change in changes:
        assert change.after is not None
        (repo / change.path).write_bytes(change.after)
    manifest = {
        "schema_version": "1",
        "installer_version": version,
        "profile": "coordination",
        "created_directories": [path.as_posix() for path in created],
        "artifacts": artifacts,
    }
    installer._validate_manifest(
        manifest, Path(f"<v{version} fixture>"), permit_current_resource_drift=True
    )
    manifest_bytes = installer._canonical_json(manifest)
    (repo / installer.MANIFEST_PATH).write_bytes(manifest_bytes)
    _write_receipt(repo, manifest, manifest_bytes)
    return manifest, manifest_bytes


def _write_receipt(repo: Path, manifest: dict[str, Any], manifest_bytes: bytes) -> None:
    trusted_root = installer._git_common_dir(repo)
    receipt_relative = installer._receipt_path(repo)
    trusted_created = installer._missing_parent_directories(
        trusted_root, [receipt_relative], enforce_repo_metadata=False
    )
    for relative in trusted_created:
        (trusted_root / relative).mkdir()
    receipt = installer._receipt_document(repo, manifest, manifest_bytes, trusted_created)
    path = trusted_root / receipt_relative
    path.write_bytes(installer._canonical_json(receipt))
    path.chmod(0o600)


def _write_stale_receipt(install: PlaceholderInstall) -> bytes:
    """Replace the receipt with a valid one for this path that records another manifest."""
    variant = json.loads(install.manifest_bytes)
    variant["created_directories"] = []
    variant_bytes = installer._canonical_json(variant)
    receipt = installer._receipt_document(install.repo, variant, variant_bytes, ())
    stale = installer._canonical_json(receipt)
    install.receipt.write_bytes(stale)
    install.receipt.chmod(0o600)
    return stale


def _superseded_path(install: PlaceholderInstall, stale: bytes) -> Path:
    return install.receipt.with_name(
        f"{install.receipt.stem}.superseded.{hashlib.sha256(stale).hexdigest()}.json"
    )


def _manifest_bytes(install: PlaceholderInstall) -> bytes:
    return (install.repo / installer.MANIFEST_PATH).read_bytes()


def _recommit_manifest(
    install: PlaceholderInstall, relative: Path, mutate: Callable[[dict[str, Any]], None]
) -> None:
    """Edit one artifact entry in the committed manifest, keeping it canonical."""
    manifest = json.loads(_manifest_bytes(install))
    mutate(next(a for a in manifest["artifacts"] if a["path"] == relative.as_posix()))
    (install.repo / installer.MANIFEST_PATH).write_bytes(installer._canonical_json(manifest))
    _commit_all(install.repo, f"edit manifest entry {relative.as_posix()}")


def _flip(value: str, index: int = -1) -> str:
    """Change exactly one character, keeping hex digests hex."""
    replacement = "1" if value[index] == "0" else "0"
    return value[:index] + replacement + value[index:][1:]


def _artifact(install: PlaceholderInstall, relative: Path) -> dict[str, Any]:
    manifest = json.loads(_manifest_bytes(install))
    return next(a for a in manifest["artifacts"] if a["path"] == relative.as_posix())


def _rewrite_managed(install: PlaceholderInstall, relative: Path, content: bytes) -> None:
    """Rewrite one managed artifact and keep the manifest digest consistent with it."""
    (install.repo / relative).write_bytes(content)
    manifest = json.loads(_manifest_bytes(install))
    for artifact in manifest["artifacts"]:
        if artifact["path"] == relative.as_posix():
            artifact["after_sha256"] = hashlib.sha256(content).hexdigest()
            if not artifact["owned"] and artifact["kind"] == "file":
                artifact["before_sha256"] = artifact["after_sha256"]
    (install.repo / installer.MANIFEST_PATH).write_bytes(installer._canonical_json(manifest))


def _recommit_managed(install: PlaceholderInstall, relative: Path, content: bytes) -> None:
    _rewrite_managed(install, relative, content)
    _commit_all(install.repo, f"alter {relative.as_posix()}")


def _recommit_block(
    install: PlaceholderInstall, relative: Path, prefix: bytes, fragment: bytes
) -> None:
    """Rewrite a block artifact as prefix + fragment with a fully consistent manifest."""
    content = prefix + fragment
    (install.repo / relative).write_bytes(content)
    manifest = json.loads(_manifest_bytes(install))
    for artifact in manifest["artifacts"]:
        if artifact["path"] == relative.as_posix():
            artifact["before_sha256"] = hashlib.sha256(prefix).hexdigest()
            artifact["after_sha256"] = hashlib.sha256(content).hexdigest()
            artifact["fragment"] = fragment.decode("utf-8")
    (install.repo / installer.MANIFEST_PATH).write_bytes(installer._canonical_json(manifest))
    _commit_all(install.repo, f"alter block {relative.as_posix()}")


def _assert_refused_without_writes(
    install: PlaceholderInstall, *present: str, absent: str | None = None
) -> None:
    before = _snapshot(install)
    with pytest.raises(InstallerError) as refusal:
        plan_init(install.repo)
    message = str(refusal.value)
    for fragment in present:
        assert fragment in message, message
    if absent is not None:
        assert absent not in message, message
    result = runner.invoke(app, ["init", str(install.repo), "--apply", "--json"])
    assert result.exit_code != 0
    assert json.loads(result.stdout)["error"] == message
    assert _snapshot(install) == before


def _snapshot(install: PlaceholderInstall) -> dict[str, tuple[object, ...]]:
    snapshot: dict[str, tuple[object, ...]] = {}
    roots = [(install.repo, ""), (install.trusted_root / "agentic-task", "<trusted>/")]
    for root, label in roots:
        if not root.exists():
            continue
        for current, directories, filenames in os.walk(root):
            if ".git" in Path(current).relative_to(root).parts:
                directories[:] = []
                continue
            for name in directories + filenames:
                path = Path(current) / name
                key = f"{label}{path.relative_to(root).as_posix()}"
                if path.is_symlink():
                    snapshot[key] = ("symlink", os.readlink(path))
                elif path.is_dir():
                    snapshot[key] = ("dir",)
                else:
                    snapshot[key] = (path.read_bytes(), stat.S_IMODE(path.stat().st_mode))
    return snapshot


def _git_init(repo: Path) -> None:
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    _configure_identity(repo)


def _configure_identity(repo: Path) -> None:
    # Repository-local, so tests never depend on the host's global git config.
    for key, value in (
        ("user.name", "test"),
        ("user.email", "test@example.invalid"),
        ("commit.gpgsign", "false"),
    ):
        _git(repo, "config", key, value)


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True
    ).stdout


def _commit_all(repo: Path, message: str) -> None:
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", message)


def _status(repo: Path) -> str:
    return _git(repo, "status", "--porcelain=v1", "--untracked-files=all")


@pytest.mark.parametrize("instruction_files", [False, True])
def test_previous_v4_claude_block_is_recovered_then_refreshed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, instruction_files: bool
) -> None:
    """Installs through 0.7.7 carry the previous Claude block (task 0102)."""
    previous = _RESOURCES.joinpath("claude-block-installer-v4.md").read_bytes()
    current = installer._instruction_blocks()[Path("CLAUDE.md")]
    assert previous.decode() != current
    original = installer._resource_bytes
    with monkeypatch.context() as patch:
        patch.setattr(
            installer,
            "_resource_bytes",
            lambda name: previous if name == "claude-block.md" else original(name),
        )
        install = _make_install(tmp_path, instruction_files=instruction_files)
    install.receipt.unlink()

    plan = plan_init(install.repo)

    assert "recover trusted receipt (missing)" in {a["action"] for a in plan.actions}
    apply_plan(plan)
    assert (install.repo / "CLAUDE.md").read_text().endswith(
        installer._managed_fragment("", current)
    )
    assert plan_init(install.repo).status == "unchanged"
