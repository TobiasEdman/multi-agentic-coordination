#!/usr/bin/python3 -I
"""Upgrade one preserved coordination rollout without touching its primary worktree."""

from __future__ import annotations

import sys

if __name__ == "__main__" and not sys.flags.isolated:
    sys.stdout.write('{"error": "operator must run via /usr/bin/python3 -I", "status": "error"}\n')
    raise SystemExit(2)

import argparse
import hashlib
import importlib.util
import json
import os
import re
import uuid
from pathlib import Path
from typing import Mapping


ROLLOUT_SCRIPT = Path(__file__).with_name("rollout_coordination_protection.py")
SPEC = importlib.util.spec_from_file_location("coordination_rollout_core", ROLLOUT_SCRIPT)
if SPEC is None or SPEC.loader is None:  # pragma: no cover - installation corruption
    raise RuntimeError("could not load rollout operator core")
rollout = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = rollout
SPEC.loader.exec_module(rollout)

PHASES = (
    "prepared",
    "planned",
    "applying",
    "upgraded",
    "staged",
    "committed",
    "preserved",
)
UPGRADE_MESSAGE_TEMPLATE = """Upgrade coordination protection

The first rollout described path-level arbitration that its CLI did not
actually enforce. Upgrade the managed protocol to authoritative per-task refs
with explicit compare-and-swap publication and runtime attribution.

Keep the original installer rollback boundary and its trusted local receipt.

Not in this commit: pushes, merges, or primary-worktree changes.

Verified-by: agentic-task init --apply --json — unchanged on repeat
Verified-by: agentic-task uninit --json — original rollback planned
Co-Authored-By: {model} <{email}>
"""


def upgrade_message() -> str:
    _, email, model = rollout.rollout_attribution()
    return UPGRADE_MESSAGE_TEMPLATE.format(model=model, email=email)


def _upgrade_message_ok(message: bytes) -> bool:
    """Accept a preserved upgrade commit's message: the pre-ruling literal or
    the template rendered with a safe model under a registered vendor domain."""
    legacy = UPGRADE_MESSAGE_TEMPLATE.format(
        model="Codex GPT-5", email="noreply@openai.com"
    ).encode("utf-8")
    if message == legacy:
        return True
    emails = "|".join(
        re.escape(email) for _, email in rollout.AGENT_IDENTITIES.values()
    )
    pattern = (
        re.escape(UPGRADE_MESSAGE_TEMPLATE)
        .replace(re.escape("{model}"), r"[A-Za-z0-9][A-Za-z0-9 ._/-]{0,63}")
        .replace(re.escape("{email}"), f"(?:{emails})")
    )
    return re.fullmatch(pattern.encode("utf-8"), message) is not None


def _upgrade_runs(common: Path) -> Path:
    rollout.require_real_owned_directory(common)
    agentic = common / "agentic-task"
    runs = agentic / "upgrade-runs"
    rollout.require_real_owned_directory(agentic, create=True)
    rollout.require_real_owned_directory(runs, create=True)
    return runs


def _receipt_id(repo: Path, common: Path) -> str:
    return hashlib.sha256(f"{repo}\0{common}\0{rollout.BRANCH}".encode()).hexdigest()


def _source_state_path(common: Path, receipt_id: str) -> Path:
    return common / "agentic-task/rollout-runs" / f"{receipt_id}.json"


def _local_base_from_source(source: Mapping[str, object]) -> bool:
    return source.get("schema_version") == "2" and source.get("base_mode") == (
        "local-main-explicit"
    )


def _recreate_preserved_worktree(
    repo: Path,
    common: Path,
    worktree: Path,
    source_commit: str,
) -> None:
    registered = rollout.text(rollout.git(repo, "worktree", "list", "--porcelain"))
    expected_record = f"worktree {worktree}\n"
    if os.path.lexists(worktree):
        rollout.validate_worktree(
            repo,
            worktree,
            common,
            expected_head=source_commit,
        )
        return
    if expected_record in registered:
        raise rollout.RolloutError("missing rollout worktree is still registered")
    branch_head = rollout.text(
        rollout.git(repo, "rev-parse", "--verify", f"refs/heads/{rollout.BRANCH}^{{commit}}")
    ).strip()
    if branch_head != source_commit:
        raise rollout.RolloutError("rollout branch no longer preserves its source commit")
    rollout.assert_no_checkout_filters(repo, source_commit)
    rollout.git(
        repo,
        "worktree",
        "add",
        worktree,
        rollout.BRANCH,
        attribute_source=source_commit,
    )
    rollout.validate_worktree(repo, worktree, common, expected_head=source_commit)
    rollout.require_clean(
        worktree,
        include_ignored=True,
        attribute_source=source_commit,
    )


def _load_source_rollout(
    installer: object,
    repo: Path,
    common: Path,
    worktree: Path,
    source_path: Path,
) -> dict[str, object]:
    source = rollout.load_state(source_path)
    if source is None:
        raise rollout.RolloutError("preserved rollout receipt is missing")
    legacy_binding = rollout.InstallerBinding(
        installer.descriptor,
        installer.device,
        installer.inode,
        installer.size,
        rollout.LEGACY_INSTALLER_PROVENANCE_SHA256,
    )
    rollout.validate_state(
        source,
        installer=legacy_binding,
        repo=repo,
        common=common,
        worktree=worktree,
        state_path=source_path,
        local_base=_local_base_from_source(source),
    )
    if source["phase"] != "preserved" or source["status"] != "preserved":
        raise rollout.RolloutError("source rollout is not in its preserved terminal state")
    return source


def _validate_source_rollout(
    installer: object,
    repo: Path,
    common: Path,
    worktree: Path,
    source_path: Path,
) -> dict[str, object]:
    source = _load_source_rollout(installer, repo, common, worktree, source_path)
    source_commit = str(source["commit"])
    _recreate_preserved_worktree(repo, common, worktree, source_commit)
    rollout.verify_direct_rollout_branch(worktree, source_commit)
    rollout.require_clean(
        worktree,
        include_ignored=True,
        attribute_source=source_commit,
    )
    expected_paths = {str(value) for value in source["expected_paths"]}
    expected_content = {
        str(path): str(digest) for path, digest in dict(source["expected_content_sha256"]).items()
    }
    rollout.verify_commit(
        worktree,
        str(source["base_sha"]),
        source_commit,
        expected_paths,
        expected_content,
    )
    receipt = Path(str(source["installer_receipt"]))
    receipt_digest = str(source["installer_receipt_sha256"])
    rollout.validate_installer_receipt(common, worktree, receipt_digest)
    if (
        rollout.expected_content_from_receipt(
            receipt,
            worktree,
            receipt_digest,
            installer_version=rollout.LEGACY_INSTALLER_VERSION,
        )
        != expected_content
    ):
        raise rollout.RolloutError("source rollout receipt content binding changed")
    rollout.verify_worktree_content(worktree, expected_content)
    return source


def _validate_upgrade_state(
    state: Mapping[str, object],
    *,
    installer: object,
    repo: Path,
    common: Path,
    worktree: Path,
    state_path: Path,
    source_path: Path,
    source_commit: str,
) -> None:
    keys = {
        "schema_version",
        "run_id",
        "attempt",
        "status",
        "phase",
        "repository",
        "git_common_dir",
        "branch",
        "worktree",
        "state_path",
        "source_state_path",
        "base_ref",
        "base_sha",
        "installer_provenance_sha256",
        "installer_receipt",
        "installer_receipt_sha256",
        "expected_paths",
        "expected_content_sha256",
        "expected_tree",
        "commit",
        "events",
        "last_error",
    }
    if set(state) != keys or state.get("schema_version") != "1":
        raise rollout.RolloutError("upgrade receipt has an unexpected shape")
    required = {
        "repository": str(repo),
        "git_common_dir": str(common),
        "branch": rollout.BRANCH,
        "worktree": str(worktree),
        "state_path": str(state_path),
        "source_state_path": str(source_path),
        "base_ref": "coordination-rollout-v1",
        "base_sha": source_commit,
        "installer_provenance_sha256": installer.provenance_sha256,
    }
    for key, value in required.items():
        if state.get(key) != value:
            raise rollout.RolloutError(f"upgrade receipt field {key!r} changed")
    try:
        run_id = uuid.UUID(str(state.get("run_id")))
    except (AttributeError, ValueError) as exc:
        raise rollout.RolloutError("upgrade receipt run ID is invalid") from exc
    if str(run_id) != state.get("run_id"):
        raise rollout.RolloutError("upgrade receipt run ID is invalid")
    if not isinstance(state.get("attempt"), int) or int(state["attempt"]) < 1:
        raise rollout.RolloutError("upgrade receipt attempt is invalid")
    phase = state.get("phase")
    if phase not in PHASES:
        raise rollout.RolloutError("upgrade receipt phase is invalid")
    if state.get("status") not in {"running", "failed", "committed", "preserved"}:
        raise rollout.RolloutError("upgrade receipt status is invalid")
    events = state.get("events")
    if (
        not isinstance(events, list)
        or not all(isinstance(item, str) for item in events)
        or len(events) != len(set(events))
    ):
        raise rollout.RolloutError("upgrade receipt event journal is invalid")
    if state.get("last_error") is not None and not isinstance(state["last_error"], str):
        raise rollout.RolloutError("upgrade receipt error field is invalid")
    receipt = state.get("installer_receipt")
    receipt_digest = state.get("installer_receipt_sha256")
    if PHASES.index(str(phase)) >= PHASES.index("planned"):
        if not isinstance(receipt, str) or Path(receipt) != rollout.expected_installer_receipt(
            common, worktree
        ):
            raise rollout.RolloutError("upgrade receipt installer path is invalid")
        if (
            not isinstance(receipt_digest, str)
            or re.fullmatch(r"[0-9a-f]{64}", receipt_digest) is None
        ):
            raise rollout.RolloutError("upgrade receipt installer digest is invalid")
    elif receipt is not None or receipt_digest is not None:
        raise rollout.RolloutError("upgrade receipt bound installer state too early")
    expected_paths = state.get("expected_paths")
    expected_content = state.get("expected_content_sha256")
    if PHASES.index(str(phase)) >= PHASES.index("upgraded"):
        if not isinstance(expected_paths, list) or not isinstance(expected_content, dict):
            raise rollout.RolloutError("upgrade receipt content binding is invalid")
        paths = {str(value) for value in expected_paths}
        rollout.validate_expected_contract(paths, expected_content)
    elif expected_paths != [] or expected_content != {}:
        raise rollout.RolloutError("upgrade receipt bound content too early")
    tree = state.get("expected_tree")
    if PHASES.index(str(phase)) >= PHASES.index("staged"):
        if (
            not isinstance(tree, str)
            or re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", tree) is None
        ):
            raise rollout.RolloutError("upgrade receipt tree is invalid")
    elif tree is not None:
        raise rollout.RolloutError("upgrade receipt bound a tree too early")
    commit = state.get("commit")
    if PHASES.index(str(phase)) >= PHASES.index("committed"):
        if (
            not isinstance(commit, str)
            or re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", commit) is None
        ):
            raise rollout.RolloutError("upgrade receipt commit is invalid")
    elif commit is not None:
        raise rollout.RolloutError("upgrade receipt bound a commit too early")


def _verify_upgrade_commit(
    worktree: Path,
    source_commit: str,
    commit: str,
    expected_paths: set[str],
    expected_content: Mapping[str, str],
) -> None:
    raw = rollout.bytes_output(rollout.git_bytes(worktree, "cat-file", "commit", commit))
    headers, separator, message = raw.partition(b"\n\n")
    if not separator or not _upgrade_message_ok(message):
        raise rollout.RolloutError("upgrade commit message or trailers changed")
    lines = headers.splitlines()
    if len(lines) != 4 or [line.split(b" ", 1)[0] for line in lines] != [
        b"tree",
        b"parent",
        b"author",
        b"committer",
    ]:
        raise rollout.RolloutError("upgrade commit contains unexpected raw headers")
    tree = lines[0].removeprefix(b"tree ").decode()
    parent = lines[1].removeprefix(b"parent ").decode()
    if parent != source_commit:
        raise rollout.RolloutError("upgrade commit parent changed")
    # A verified upgrade commit may predate the 2026-09-01 true-contributor
    # ruling (human-authored) or postdate it (agent-authored): accept every
    # identity that was legitimate at some creation time.
    identities = [
        f"{name} <{email}> ".encode() for name, email in rollout.KNOWN_COMMIT_IDENTITIES
    ]
    for line in lines[2:]:
        value = line.split(b" ", 1)[1]
        if not any(
            value.startswith(prefix)
            and re.fullmatch(rb"[0-9]+ [+-][0-9]{4}", value[len(prefix) :]) is not None
            for prefix in identities
        ):
            raise rollout.RolloutError("upgrade commit author identity changed")
    rollout.verify_tree_contract(
        worktree,
        source_commit,
        tree,
        expected_paths,
        expected_content,
    )


def _stage_or_reconcile(
    worktree: Path,
    source_commit: str,
    expected_paths: set[str],
    expected_content: Mapping[str, str],
) -> str:
    head = rollout.text(rollout.git(worktree, "rev-parse", "HEAD")).strip()
    if head != source_commit:
        _verify_upgrade_commit(
            worktree,
            source_commit,
            head,
            expected_paths,
            expected_content,
        )
        rollout.require_clean(worktree, attribute_source=source_commit)
        return rollout.text(rollout.git(worktree, "show", "-s", "--format=%T", head)).strip()

    rollout.assert_no_checkout_filters(worktree, source_commit)
    rollout.verify_worktree_content(worktree, expected_content)
    changed = rollout.changed_paths(worktree, attribute_source=source_commit)
    if changed != expected_paths:
        raise rollout.RolloutError("recovered upgrade path set changed")
    for relative in sorted(expected_paths):
        rollout.stage_verified_blob(
            worktree,
            source_commit,
            relative,
            expected_content[relative],
        )
    rollout.git(
        worktree,
        "diff",
        "--no-ext-diff",
        "--no-textconv",
        "--cached",
        "--check",
        attribute_source=source_commit,
    )
    entries = rollout.porcelain_entries(worktree, attribute_source=source_commit)
    if any(status[1] != " " for status, _ in entries):
        raise rollout.RolloutError("unstaged upgrade changes remain after reconciliation")
    staged = rollout.exact_diff_paths(
        worktree,
        "--cached",
        attribute_source=source_commit,
    )
    if staged != expected_paths:
        raise rollout.RolloutError("upgrade staged path set differs from its receipt")
    tree = rollout.text(rollout.git(worktree, "write-tree")).strip()
    rollout.verify_tree_contract(
        worktree,
        source_commit,
        tree,
        expected_paths,
        expected_content,
    )
    if rollout.text(rollout.git(worktree, "write-tree")).strip() != tree:
        raise rollout.RolloutError("upgrade index changed during tree verification")
    return tree


def _commit_or_reconcile(
    worktree: Path,
    source_commit: str,
    expected_tree: str,
    expected_paths: set[str],
    expected_content: Mapping[str, str],
) -> str:
    head = rollout.text(rollout.git(worktree, "rev-parse", "HEAD")).strip()
    if head == source_commit:
        rollout.verify_direct_rollout_branch(worktree, source_commit)
        if rollout.text(rollout.git(worktree, "write-tree")).strip() != expected_tree:
            raise rollout.RolloutError("upgrade index no longer matches its verified tree")
        commit = (
            rollout.bytes_output(
                rollout.git_bytes(
                    worktree,
                    "commit-tree",
                    expected_tree,
                    "-p",
                    source_commit,
                    input_data=upgrade_message().encode(),
                )
            )
            .decode("ascii", errors="strict")
            .strip()
        )
        _verify_upgrade_commit(
            worktree,
            source_commit,
            commit,
            expected_paths,
            expected_content,
        )
        rollout.verify_direct_rollout_branch(worktree, source_commit)
        rollout.git(
            worktree,
            "update-ref",
            "--no-deref",
            f"refs/heads/{rollout.BRANCH}",
            commit,
            source_commit,
        )
        head = rollout.text(rollout.git(worktree, "rev-parse", "HEAD")).strip()
    _verify_upgrade_commit(
        worktree,
        source_commit,
        head,
        expected_paths,
        expected_content,
    )
    rollout.require_clean(worktree, attribute_source=source_commit)
    return head


def _verify_final(
    installer: object,
    repo: Path,
    common: Path,
    worktree: Path,
    state: Mapping[str, object],
) -> None:
    source_commit = str(state["base_sha"])
    commit = str(state["commit"])
    expected_paths = {str(value) for value in state["expected_paths"]}
    expected_content = {
        str(path): str(digest) for path, digest in dict(state["expected_content_sha256"]).items()
    }
    rollout.validate_worktree(repo, worktree, common, expected_head=commit)
    rollout.require_clean(worktree, include_ignored=True, attribute_source=commit)
    _verify_upgrade_commit(
        worktree,
        source_commit,
        commit,
        expected_paths,
        expected_content,
    )
    receipt_digest = str(state["installer_receipt_sha256"])
    rollout.verify_installed_state(
        installer,
        worktree,
        common,
        receipt_digest,
        commit,
        require_changes=False,
    )
    receipt = Path(str(state["installer_receipt"]))
    if rollout.expected_content_from_receipt(receipt, worktree, receipt_digest) != expected_content:
        raise rollout.RolloutError("upgraded receipt content binding changed")


def _result(state: Mapping[str, object], status: str) -> dict[str, str]:
    return {
        "repo": str(Path(str(state["repository"])).relative_to(rollout.DEVELOPER_ROOT)),
        "branch": str(state["branch"]),
        "source_commit": str(state["base_sha"]),
        "commit": str(state["commit"]),
        "worktree": str(state["worktree"]),
        "installer_receipt": str(state["installer_receipt"]),
        "run_id": str(state["run_id"]),
        "status": status,
    }


def upgrade(repo_argument: Path, resume_run_id: str | None) -> dict[str, str]:
    with rollout.pinned_installer() as installer:
        repo, common = rollout.require_primary_repository(repo_argument)
        worktree = rollout.worktree_path(repo, common)
        receipt_id = _receipt_id(repo, common)
        lock_runs = rollout.ensure_state_directories(common)
        runs = _upgrade_runs(common)
        source_path = _source_state_path(common, receipt_id)
        state_path = runs / f"{receipt_id}.json"

        with rollout.rollout_lock(lock_runs, receipt_id):
            source = _load_source_rollout(
                installer,
                repo,
                common,
                worktree,
                source_path,
            )
            source_commit = str(source["commit"])
            state = rollout.load_state(state_path)
            try:
                if state is None:
                    source = _validate_source_rollout(
                        installer,
                        repo,
                        common,
                        worktree,
                        source_path,
                    )
                    if resume_run_id is not None:
                        raise rollout.RolloutError(
                            "--resume was provided but no upgrade receipt exists"
                        )
                    state = {
                        "schema_version": "1",
                        "run_id": str(uuid.uuid4()),
                        "attempt": 1,
                        "status": "running",
                        "phase": "prepared",
                        "repository": str(repo),
                        "git_common_dir": str(common),
                        "branch": rollout.BRANCH,
                        "worktree": str(worktree),
                        "state_path": str(state_path),
                        "source_state_path": str(source_path),
                        "base_ref": "coordination-rollout-v1",
                        "base_sha": source_commit,
                        "installer_provenance_sha256": installer.provenance_sha256,
                        "installer_receipt": None,
                        "installer_receipt_sha256": None,
                        "expected_paths": [],
                        "expected_content_sha256": {},
                        "expected_tree": None,
                        "commit": None,
                        "events": [],
                        "last_error": None,
                    }
                    rollout.atomic_write_state(state_path, state)
                    rollout.record_event(state, state_path, "upgrade-start")
                else:
                    _validate_upgrade_state(
                        state,
                        installer=installer,
                        repo=repo,
                        common=common,
                        worktree=worktree,
                        state_path=state_path,
                        source_path=source_path,
                        source_commit=source_commit,
                    )
                    if state["phase"] == "preserved":
                        _verify_final(installer, repo, common, worktree, state)
                        return _result(state, "already-upgraded")
                    if PHASES.index(str(state["phase"])) < PHASES.index("applying"):
                        _validate_source_rollout(
                            installer,
                            repo,
                            common,
                            worktree,
                            source_path,
                        )
                    if resume_run_id != state["run_id"]:
                        raise rollout.RolloutError(
                            "incomplete upgrade exists; retry with "
                            f"--resume {state['run_id']} after inspection"
                        )
                    state["attempt"] = int(state["attempt"]) + 1
                    state["status"] = "running"
                    state["last_error"] = None
                    rollout.atomic_write_state(state_path, state)
                    rollout.record_event(
                        state,
                        state_path,
                        "upgrade-resume",
                        unique_key=f"upgrade-resume:{state['attempt']}",
                    )

                if PHASES.index(str(state["phase"])) < PHASES.index("planned"):
                    preview = rollout.json_command(
                        installer,
                        "init",
                        worktree,
                        "--json",
                        cwd=worktree,
                        attribute_source=source_commit,
                    )
                    rollout.expect_status(preview, "planned", "upgrade preview")
                    receipt, digest = rollout.receipt_binding_from_payload(
                        preview,
                        common,
                        worktree,
                    )
                    state["installer_receipt"] = str(receipt)
                    state["installer_receipt_sha256"] = digest
                    state["phase"] = "planned"
                    rollout.atomic_write_state(state_path, state)

                receipt = Path(str(state["installer_receipt"]))
                receipt_digest = str(state["installer_receipt_sha256"])
                if PHASES.index(str(state["phase"])) < PHASES.index("upgraded"):
                    rollout.validate_worktree(
                        repo,
                        worktree,
                        common,
                        expected_head=source_commit,
                    )
                    rollout.verify_direct_rollout_branch(worktree, source_commit)
                    if state["phase"] == "planned":
                        state["phase"] = "applying"
                        rollout.atomic_write_state(state_path, state)
                    preview = rollout.json_command(
                        installer,
                        "init",
                        worktree,
                        "--json",
                        cwd=worktree,
                        attribute_source=source_commit,
                    )
                    if preview.get("status") == "planned":
                        planned_receipt, planned_digest = rollout.receipt_binding_from_payload(
                            preview,
                            common,
                            worktree,
                        )
                        if planned_receipt != receipt or planned_digest != receipt_digest:
                            raise rollout.RolloutError(
                                "upgrade plan differs from its durable binding"
                            )
                        rollout.apply_and_verify_installation(
                            installer,
                            worktree,
                            common,
                            receipt_digest,
                            source_commit,
                        )
                    elif preview.get("status") == "unchanged":
                        recovered_receipt, recovered_digest = rollout.receipt_binding_from_payload(
                            preview, common, worktree
                        )
                        if recovered_receipt != receipt or recovered_digest != receipt_digest:
                            raise rollout.RolloutError(
                                "recovered upgrade differs from its durable binding"
                            )
                        rollout.verify_installed_state(
                            installer,
                            worktree,
                            common,
                            receipt_digest,
                            source_commit,
                        )
                    else:
                        raise rollout.RolloutError("upgrade installer state is ambiguous")
                    state["expected_paths"] = sorted(
                        rollout.require_allowed_changes(
                            worktree,
                            attribute_source=source_commit,
                        )
                    )
                    state["expected_content_sha256"] = rollout.expected_content_from_receipt(
                        receipt,
                        worktree,
                        receipt_digest,
                    )
                    state["phase"] = "upgraded"
                    rollout.atomic_write_state(state_path, state)

                expected_paths = {str(value) for value in state["expected_paths"]}
                expected_content = {
                    str(path): str(digest)
                    for path, digest in dict(state["expected_content_sha256"]).items()
                }
                if PHASES.index(str(state["phase"])) < PHASES.index("staged"):
                    tree = _stage_or_reconcile(
                        worktree,
                        source_commit,
                        expected_paths,
                        expected_content,
                    )
                    state["expected_tree"] = tree
                    state["phase"] = "staged"
                    rollout.atomic_write_state(state_path, state)

                if PHASES.index(str(state["phase"])) < PHASES.index("committed"):
                    commit = _commit_or_reconcile(
                        worktree,
                        source_commit,
                        str(state["expected_tree"]),
                        expected_paths,
                        expected_content,
                    )
                    state["commit"] = commit
                    state["phase"] = "committed"
                    state["status"] = "committed"
                    rollout.atomic_write_state(state_path, state)

                _verify_final(installer, repo, common, worktree, state)
                rollout.record_event(state, state_path, "upgrade-success")
                state["phase"] = "preserved"
                state["status"] = "preserved"
                state["last_error"] = None
                rollout.atomic_write_state(state_path, state)
                rollout.record_event(state, state_path, "upgrade-preserve")
                return _result(state, "upgraded-worktree-preserved")
            except BaseException as exc:
                if state is not None:
                    state["status"] = "failed"
                    state["last_error"] = rollout.redact(str(exc))
                    rollout.atomic_write_state(state_path, state)
                    try:
                        rollout.record_event(
                            state,
                            state_path,
                            "upgrade-failure",
                            detail=str(exc),
                            unique_key=f"upgrade-failure:{state['attempt']}:{state['phase']}",
                        )
                    except BaseException as record_error:
                        state["last_error"] = rollout.redact(
                            f"{exc}; terminal record failure: {record_error}"
                        )
                        rollout.atomic_write_state(state_path, state)
                if isinstance(
                    exc,
                    (KeyboardInterrupt, SystemExit, rollout.TerminationSignal),
                ):
                    raise
                if state is None:
                    raise rollout.RolloutError(
                        f"upgrade failed before run receipt creation: {rollout.redact(str(exc))}"
                    ) from exc
                raise rollout.RolloutError(
                    f"upgrade run {state['run_id']} failed at phase {state['phase']}: "
                    f"{rollout.redact(str(exc))}; retry only with --resume {state['run_id']}"
                ) from exc


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("repo", type=Path)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--resume", metavar="RUN_ID")
    parser.add_argument(
        "--runtime",
        choices=sorted(rollout.AGENT_IDENTITIES),
        required=True,
        help="runtime performing the upgrade; binds the commit author identity",
    )
    parser.add_argument(
        "--model",
        required=True,
        metavar="NAME",
        help="exact model as the runtime reports it, e.g. 'Claude Opus 5'",
    )
    args = parser.parse_args()
    if not args.apply:
        parser.error("upgrade mutation requires --apply")
    try:
        rollout.set_rollout_attribution(args.runtime, args.model)
    except rollout.RolloutError as exc:
        parser.error(str(exc))
    try:
        with rollout.termination_signal_handlers():
            result = upgrade(args.repo, args.resume)
    except rollout.TerminationSignal as exc:
        print(
            json.dumps(
                {"repo": str(args.repo), "status": "error", "error": rollout.redact(str(exc))},
                sort_keys=True,
            )
        )
        return 128 + exc.signum
    except (OSError, rollout.RolloutError, UnicodeError) as exc:
        print(
            json.dumps(
                {"repo": str(args.repo), "status": "error", "error": rollout.redact(str(exc))},
                sort_keys=True,
            )
        )
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
