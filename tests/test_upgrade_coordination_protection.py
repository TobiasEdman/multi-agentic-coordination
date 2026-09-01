from __future__ import annotations

import ast
import hashlib
import importlib.util
import json
import signal
import subprocess
import sys
from pathlib import Path

import pytest

from agentic_task import installer as source_installer


SCRIPT = Path(__file__).resolve().parents[1] / "scripts/upgrade_coordination_protection.py"
SPEC = importlib.util.spec_from_file_location("coordination_upgrade_test", SCRIPT)
assert SPEC is not None and SPEC.loader is not None
upgrade = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = upgrade
SPEC.loader.exec_module(upgrade)

pytestmark = pytest.mark.usefixtures("portable_rollout_runtime")


@pytest.fixture(autouse=True)
def _bound_rollout_attribution(monkeypatch) -> None:
    """Bind a runtime identity; commit creation refuses to run unbound."""
    monkeypatch.setattr(
        upgrade.rollout,
        "_ROLLOUT_ATTRIBUTION",
        ("claude-agent", "noreply@anthropic.com", "Claude Opus 5"),
    )


def test_full_v1_upgrade_and_repeat_preserve_primary_worktree(
    tmp_path: Path,
    monkeypatch,
) -> None:
    repo, _common, worktree, base, primary_status, source_commit = _prepare_v1_rollout(
        tmp_path,
        monkeypatch,
    )

    first = upgrade.upgrade(repo, None)
    repeated = upgrade.upgrade(repo, None)

    assert first["status"] == "upgraded-worktree-preserved"
    assert repeated["status"] == "already-upgraded"
    assert first["source_commit"] == source_commit
    assert _head(repo) == base
    assert _status(repo) == primary_status
    assert _status(worktree) == ""
    assert (
        json.loads((worktree / ".agents/install-manifest.json").read_text())["installer_version"]
        == "2"
    )
    raw_message = subprocess.run(
        ["git", "-C", str(worktree), "log", "-1", "--format=%B"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    trailers = subprocess.run(
        ["git", "interpret-trailers", "--parse"],
        input=raw_message,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert "Verified-by: agentic-task init --apply --json — unchanged on repeat" in trailers
    assert "Co-Authored-By: Claude Opus 5 <noreply@anthropic.com>" in trailers


def test_resume_after_apply_before_state_persistence(
    tmp_path: Path,
    monkeypatch,
) -> None:
    repo, common, worktree, base, primary_status, _source_commit = _prepare_v1_rollout(
        tmp_path,
        monkeypatch,
    )
    original = upgrade.rollout.expected_content_from_receipt
    interrupted = False

    def interrupt_after_apply(*args, **kwargs):
        nonlocal interrupted
        result = original(*args, **kwargs)
        receipt = json.loads(Path(args[0]).read_text())
        if receipt["installer_version"] == "2" and not interrupted:
            interrupted = True
            raise upgrade.rollout.TerminationSignal(signal.SIGTERM)
        return result

    monkeypatch.setattr(
        upgrade.rollout,
        "expected_content_from_receipt",
        interrupt_after_apply,
    )
    with pytest.raises(upgrade.rollout.TerminationSignal):
        upgrade.upgrade(repo, None)

    state_path = _upgrade_state_path(repo, common)
    state = json.loads(state_path.read_text())
    assert state["phase"] == "applying"
    assert state["status"] == "failed"
    run_id = state["run_id"]

    monkeypatch.setattr(upgrade.rollout, "expected_content_from_receipt", original)
    result = upgrade.upgrade(repo, run_id)

    assert result["status"] == "upgraded-worktree-preserved"
    assert _head(repo) == base
    assert _status(repo) == primary_status
    assert _status(worktree) == ""


def test_resume_after_partial_staging(
    tmp_path: Path,
    monkeypatch,
) -> None:
    repo, common, worktree, base, primary_status, _source_commit = _prepare_v1_rollout(
        tmp_path,
        monkeypatch,
    )
    original = upgrade.rollout.stage_verified_blob
    interrupted = False

    def interrupt_after_first_blob(*args, **kwargs):
        nonlocal interrupted
        result = original(*args, **kwargs)
        if not interrupted:
            interrupted = True
            raise upgrade.rollout.TerminationSignal(signal.SIGTERM)
        return result

    monkeypatch.setattr(
        upgrade.rollout,
        "stage_verified_blob",
        interrupt_after_first_blob,
    )
    with pytest.raises(upgrade.rollout.TerminationSignal):
        upgrade.upgrade(repo, None)

    state_path = _upgrade_state_path(repo, common)
    state = json.loads(state_path.read_text())
    assert state["phase"] == "upgraded"
    assert state["status"] == "failed"
    run_id = state["run_id"]

    monkeypatch.setattr(upgrade.rollout, "stage_verified_blob", original)
    result = upgrade.upgrade(repo, run_id)

    assert result["status"] == "upgraded-worktree-preserved"
    assert _head(repo) == base
    assert _status(repo) == primary_status
    assert _status(worktree) == ""


def _prepare_v1_rollout(
    tmp_path: Path,
    monkeypatch,
) -> tuple[Path, Path, Path, str, str, str]:
    developer = tmp_path / "Developer"
    developer.mkdir()
    codex_state = tmp_path / ".Codex"
    codex_state.mkdir()
    monkeypatch.setattr(upgrade.rollout, "DEVELOPER_ROOT", developer)
    monkeypatch.setattr(upgrade.rollout, "CODEX_STATE", codex_state)

    repo = developer / "repo"
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    _configure(repo)
    (repo / "base.txt").write_text("base\n")
    subprocess.run(["git", "-C", str(repo), "add", "base.txt"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "base"], check=True)
    base = _head(repo)
    primary_status = _status(repo)
    common = repo / ".git"
    worktree = upgrade.rollout.worktree_path(repo, common)
    subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "worktree",
            "add",
            "-q",
            "-b",
            upgrade.rollout.BRANCH,
            str(worktree),
            base,
        ],
        check=True,
    )
    _install_v1(worktree)
    receipt = upgrade.rollout.expected_installer_receipt(common, worktree)
    receipt_digest = hashlib.sha256(receipt.read_bytes()).hexdigest()
    expected_content = upgrade.rollout.expected_content_from_receipt(
        receipt,
        worktree,
        receipt_digest,
        installer_version=upgrade.rollout.LEGACY_INSTALLER_VERSION,
    )
    paths, tree = upgrade.rollout.reconcile_staging(worktree, base, expected_content)
    source_commit = upgrade.rollout.reconcile_commit(
        worktree,
        base,
        paths,
        expected_content,
        tree,
    )
    receipt_id = upgrade._receipt_id(repo, common)
    source_path = upgrade._source_state_path(common, receipt_id)
    source_path.parent.mkdir(parents=True)
    source = {
        "schema_version": "2",
        "run_id": "11111111-1111-4111-8111-111111111111",
        "attempt": 1,
        "status": "preserved",
        "phase": "preserved",
        "repository": str(repo),
        "git_common_dir": str(common),
        "branch": upgrade.rollout.BRANCH,
        "worktree": str(worktree),
        "state_path": str(source_path),
        "base_mode": "local-main-explicit",
        "base_ref": "main",
        "base_branch": "main",
        "remote_url_sha256": None,
        "base_advertised_sha": base,
        "base_sha": base,
        "installer_provenance_sha256": (upgrade.rollout.LEGACY_INSTALLER_PROVENANCE_SHA256),
        "installer_receipt": str(receipt),
        "installer_receipt_sha256": receipt_digest,
        "commit": source_commit,
        "expected_paths": sorted(paths),
        "expected_content_sha256": expected_content,
        "expected_tree": tree,
        "events": [],
        "last_error": None,
    }
    upgrade.rollout.atomic_write_state(source_path, source)
    return repo, common, worktree, base, primary_status, source_commit


def _upgrade_state_path(repo: Path, common: Path) -> Path:
    receipt_id = upgrade._receipt_id(repo, common)
    return common / "agentic-task" / "upgrade-runs" / f"{receipt_id}.json"


def test_upgrade_operator_does_not_use_prohibited_git_subcommands() -> None:
    tree = ast.parse(SCRIPT.read_text())
    prohibited = {"push", "merge", "reset", "rebase", "stash"}
    seen: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        if not isinstance(node.func, ast.Attribute) or node.func.attr not in {
            "git",
            "git_bytes",
        }:
            continue
        if len(node.args) >= 2 and isinstance(node.args[1], ast.Constant):
            value = node.args[1].value
            if isinstance(value, str):
                seen.add(value)
    assert not prohibited.intersection(seen)


def _install_v1(repo: Path) -> None:
    artifacts: list[dict[str, object]] = []
    changes: list[source_installer.Change] = []
    for relative, block in source_installer._instruction_blocks("1").items():
        change, artifact = source_installer._plan_managed_block(repo, relative, block)
        changes.append(change)
        artifacts.append(artifact)
    for relative, content in source_installer._profile_resources("coordination", "1").items():
        file_changes, artifact = source_installer._plan_file(repo, relative, content)
        changes.extend(file_changes)
        artifacts.append(artifact)
    prospective = [change.path for change in changes] + [source_installer.MANIFEST_PATH]
    created = source_installer._missing_parent_directories(repo, prospective)
    for relative in created:
        (repo / relative).mkdir()
    for change in changes:
        assert change.after is not None
        target = repo / change.path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(change.after)
    manifest = {
        "schema_version": "1",
        "installer_version": "1",
        "profile": "coordination",
        "created_directories": [path.as_posix() for path in created],
        "artifacts": artifacts,
    }
    source_installer._validate_manifest(manifest, Path("<v1 fixture>"))
    manifest_bytes = source_installer._canonical_json(manifest)
    (repo / source_installer.MANIFEST_PATH).write_bytes(manifest_bytes)
    trusted_root = source_installer._git_common_dir(repo)
    receipt_relative = source_installer._receipt_path(repo)
    trusted_created = source_installer._missing_parent_directories(
        trusted_root,
        [receipt_relative],
        enforce_repo_metadata=False,
    )
    for relative in trusted_created:
        (trusted_root / relative).mkdir()
    receipt = source_installer._receipt_document(
        repo,
        manifest,
        manifest_bytes,
        trusted_created,
    )
    receipt_path = trusted_root / receipt_relative
    receipt_path.write_bytes(source_installer._canonical_json(receipt))
    receipt_path.chmod(0o600)


def _configure(repo: Path) -> None:
    for key, value in (
        ("user.name", "test"),
        ("user.email", "test@example.invalid"),
        ("commit.gpgsign", "false"),
    ):
        subprocess.run(["git", "-C", str(repo), "config", key, value], check=True)


def _head(repo: Path) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def _status(repo: Path) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), "status", "--porcelain=v1", "--untracked-files=all"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
