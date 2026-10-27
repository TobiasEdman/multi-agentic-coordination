#!/usr/bin/python3 -I
"""Upgrade one preserved coordination worktree to multimodel continuity v4."""

from __future__ import annotations

import sys

if __name__ == "__main__" and not sys.flags.isolated:
    sys.stdout.write('{"error": "operator must run via /usr/bin/python3 -I", "status": "error"}\n')
    raise SystemExit(2)

import argparse
import importlib.util
import json
import os
import re
from pathlib import Path
from typing import Mapping


ROOT = Path(__file__).resolve().parents[1]
ROLLOUT_SCRIPT = Path(__file__).with_name("rollout_coordination_protection.py")
SPEC = importlib.util.spec_from_file_location("multimodel_rollout_core", ROLLOUT_SCRIPT)
if SPEC is None or SPEC.loader is None:  # pragma: no cover - installation corruption
    raise RuntimeError("could not load rollout operator core")
rollout = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = rollout
SPEC.loader.exec_module(rollout)

V4_INSTALLER_FILES = {
    "agentic_task/__init__.py": "9fd9db2eb604da17dd3ba834085f00dcdb183165e159bb0259d573a018bd8d29",
    "agentic_task/governance_git.py": "5c9574ba20a94e5d7ed67db4aba23a0a21f6eb7721400f9d4b8134a1ec698b63",
    "agentic_task/installer.py": "6b9dd00d52a0d102731a0990d71e1815cf2a5e1e0420f1daed92b968eff92af3",
    "agentic_task/resources/__init__.py": "65d6544105f4a849122aa0fa2fe35ac5678bbbbc21ef35c8b6b17ecf3742aa97",
    "agentic_task/resources/agent-review-installer-v3.yml": "a3130e81fa381fb4348515e73da480349de3edd2d52b126cd8e0ebc53a6b1ee6",
    "agentic_task/resources/agent-review-installer-v4.yml": "20c96927fc3f26f93b65b668ab2bcf1a260f897c6527dc4d56b3b6addbb3eff1",
    "agentic_task/resources/agent-review.yml": "d5b5ae5e56d28d0f05c7cf496932b40c20b5513a5cb00096170b1dc9dd20e4b2",
    "agentic_task/resources/agents-block-installer-v1.md": "39c3f991db927ee97924d391fed3be6596032d021c0cb889c18a18c3901d1a26",
    "agentic_task/resources/agents-block-installer-v2.md": "ef274e0ac0349ea70197916b06288e4685ee2965f3bc29b1e48f6337c9d1f7ef",
    "agentic_task/resources/agents-block-installer-v3.md": "6eb06e0e96bd70d759a7985b8560351f0fe3dd4cde0edb3a80befab0b6bb8822",
    "agentic_task/resources/agents-block.md": "394c8744f95727f56a515584d59c847a7aca3571892963248afa354dc2e3a494",
    "agentic_task/resources/agents-readme-installer-v1.md": "a746f158a6d68672b83fb77701307b16b5746247a7b7678dd796bf9035ccacb3",
    "agentic_task/resources/agents-readme-installer-v2.md": "6838c4f7586b753a9161fa880d8c87167502bdbcfa12d5db626a155c721a1d85",
    "agentic_task/resources/agents-readme-installer-v3.md": "59ef92bba167614695916aa46c252194d39e6c869f250907ee01673bbc852068",
    "agentic_task/resources/agents-readme-installer-v4-initial.md": "97e1f5782e0178d2fafd30d4d366d7968632eaa3b010d62784ac6e6e1ad15509",
    "agentic_task/resources/agents-readme-installer-v4.md": "a42e68e9329efb1edaae33db6ac4e86080fbc167206e316ee2f343139302a671",
    "agentic_task/resources/agents-readme-legacy-v1.md": "1c4835470f9164e7686cb99177b9a0819d7998e0a2a8c739615626c99d2e7cc9",
    "agentic_task/resources/agents-readme-legacy-v2.md": "a24b9a1ca78aa2d37a2ca1ebe0269fe576727b4cddd526c9c0dd1de27e25f0d2",
    "agentic_task/resources/agents-readme-legacy-v3.md": "93473bc292b1d263c96455efbe1e8bfd4d849b214d0e1696a824abbf523a72e4",
    "agentic_task/resources/agents-readme.md": "81a342b69bb2b621812ca46517e599ee4eaf2dd24a0cb63efa3b1dd3d273f8bb",
    "agentic_task/resources/claude-block-installer-v1.md": "a09852ae44186ea824554a23f3707d9cbb53570ab7c6136e46e81e32d2632cc3",
    "agentic_task/resources/claude-block-installer-v2.md": "9c1ee5230c4aa5e9443182cf1e7e8276aaa6a6a2081379a0c48c571804c058d1",
    "agentic_task/resources/claude-block-installer-v3.md": "d519db6287f42f19b504c1bbfdbc29dbb4c892d4306f2bbf813996470b9fa814",
    "agentic_task/resources/claude-block-installer-v4.md": "427406bb3804062eac4dcf8fd2bb85d35f6810da9b0af3a72d4d61aafbdc0416",
    "agentic_task/resources/claude-block.md": "8be685c88aad77eb2ba20a9adc01b922d21687cd0c04b8392e38522a57a6c0d3",
    "agentic_task/resources/docs-reviewer-installer-v3.md": "030d3ad225510eeff93442f7b9f5cc2c7ee030a6ab2ebfaf503bf4e3b5d1094e",
    "agentic_task/resources/docs-reviewer-installer-v4.md": "a0bfbf91727d39d31ec1af42c4804390986fd0d02d43bb4ac178abee73e6ade9",
    "agentic_task/resources/docs-reviewer.md": "8740a21a7a421b88fb3d4341dc9ecd3d64d2a69b3a1552aca2fad3143ccf1ff4",
    "agentic_task/resources/handoff-schema-installer-v3.json": "4b04d30517d769c67039b2ae006dc9ec16c2dc186334f6525a8ce946f115eb43",
    "agentic_task/resources/handoff-schema-installer-v4.json": "cc0bb7bafda1da5388a61563ef45b89a93f97fa1e149eecadb86d7eeece0e46c",
    "agentic_task/resources/handoff-schema.json": "66ed198278b4ed76ccf9c54f5d32b00002ef36a10e88939b0da32815a3ca946f",
    "agentic_task/resources/handoffs.gitkeep": "01ba4719c80b6fe911b091a7c05124b64eeece964e09c058ef8f9805daca546b",
    "agentic_task/resources/pragmatic-reviewer-installer-v3.md": "6eb2c392a1a61d3bc02b8e9090fcf4ebed3a529231832fe76113ab55d925f968",
    "agentic_task/resources/pragmatic-reviewer-installer-v4.md": "e72aac13fc7669c4f07a9b211ee42686e70af22244460b616bbc4dc7aa89101d",
    "agentic_task/resources/pragmatic-reviewer.md": "01dca059426c1dc0b7ebad8f022af8eeffd50d1859beb07658e2b3bfabbbdb54",
    "agentic_task/resources/review-resource-check-installer-v4.py": "129b8d95ae3493b9b44a317394156cfb40ebf9aef13f49bd5cb69ecea9619ac5",
    "agentic_task/resources/review-resource-check.py": "b10e732d30f46740ff936fedcbc1a70c9b72ab7bca1602b013eac880afb59cd8",
    "agentic_task/resources/review-resources-installer-v4.json": "cc4fc27252530407127d32fa71f8521cfaf6ffb6c6ef0bcaec0aa55dc2ce0482",
    "agentic_task/resources/review-resources.json": "cefbf066ecbc73c0a519e7c65d853efc59afca9aa0b1fdf42656ffe66fdbfcdb",
    "agentic_task/resources/reviewer-system-contract.md": "6bebbc4f67204fd6840c1a45f0f24584eb2dd68ab89ff3ba9c8cafe716e45c82",
    "agentic_task/resources/schema-installer-v1.json": "3e0c5f42d05e87decc36fa234336f3c8d161489f09c818cb9bcd865d14f17894",
    "agentic_task/resources/schema-installer-v3.json": "3979a5a7446596622ec7a8f2824b433aaee568ea8e08245c91e3a192fe06481f",
    "agentic_task/resources/schema-installer-v4.json": "25e3e2211422a560381bf23b4364c8bdeccee46ec37e96bcf80bcd952dc809c4",
    "agentic_task/resources/schema.json": "cf505b5c0fd8e3fe27db503a0cc7479723f207713b1444a4868da62c843d7d2a",
    "agentic_task/resources/security-reviewer-installer-v3.md": "b6f14345ebf2a5c3640310b043e01be99fb95104583b6d3d0a328d1aea8fba20",
    "agentic_task/resources/security-reviewer-installer-v4.md": "8c942781f06dac69f1b27fdaa5a2c1f7b72aaf097144f18b722e5cb0645b20c0",
    "agentic_task/resources/security-reviewer.md": "355d8e86529145c56ad7f5e5a3aaf78b9bf06ab971c0420f1bd856f0d4475ca7",
    "agentic_task/resources/tasks.gitkeep": "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
    "agentic_task/resources/toolchain-lock-installer-v4.json": "f254e347071d396229c5e7c18849fc47c86b58da8e673d0bd7c7ec03bcfc44c3",
    "agentic_task/resources/toolchain-lock.json": "a38b6c4d7ed75d9916fe6fe8d5b7e5b05c5f279a6903916348c1e36cd7da5c64",
    "agentic_task/verified_context.py": "7c35f926c5c6098a41d2000165f2b8d5797bd12cc8768e158a8b11aad2974ad5"
}

# The historical v1/v2 operators stay byte-pinned. This operator reuses only
# their hardened Git/process primitives and binds a separate v4 source set.
rollout.INSTALLER_SOURCE_ROOT = ROOT / "src" / "agentic_task"
rollout.PINNED_INSTALLER_FILES = V4_INSTALLER_FILES
rollout.PINNED_INSTALLER_VERSION = "4"
rollout.ALLOWED_PATHS = {
    ".agents/README.md",
    ".agents/handoff-schema.json",
    ".agents/handoffs/.gitkeep",
    ".agents/install-manifest.json",
    ".agents/schema.json",
    ".agents/tasks/.gitkeep",
    ".agents/toolchain-lock.json",
    "AGENTS.md",
    "CLAUDE.md",
}
_expected_content_from_receipt = rollout.expected_content_from_receipt


def _v4_expected_content_from_receipt(
    receipt: Path,
    worktree: Path,
    expected_receipt_sha256: str,
    *,
    installer_version: str = "4",
) -> dict[str, str]:
    return _expected_content_from_receipt(
        receipt,
        worktree,
        expected_receipt_sha256,
        installer_version=installer_version,
    )


rollout.expected_content_from_receipt = _v4_expected_content_from_receipt

COMMIT_MESSAGE_TEMPLATE = """Harden multimodel continuity baseline

Upgrade the shared coordination baseline to installer v4. Bind the installed
review contract to reviewed immutable provenance, add the verified toolchain
lock, and keep the immutable task-scoped handoff layer.

Preserve the original installer rollback boundary and trusted local receipt.

Not in this commit: pushes, merges, or primary-worktree changes.

Verified-by: agentic-task init --apply --json — unchanged on repeat
Verified-by: agentic-task uninit --json — original rollback planned
Co-Authored-By: {model} <{email}>
"""


def commit_message() -> str:
    _, email, model = rollout.rollout_attribution()
    return COMMIT_MESSAGE_TEMPLATE.format(model=model, email=email)


def _head_manifest_version(worktree: Path, head: str) -> str | None:
    result = rollout.git_bytes(
        worktree,
        "show",
        f"{head}:.agents/install-manifest.json",
        allowed_codes=frozenset({0, 128}),
        attribute_source=head,
    )
    if result.returncode == 128:
        return None
    try:
        value = json.loads(rollout.bytes_output(result))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise rollout.RolloutError("committed installer manifest is invalid") from exc
    version = value.get("installer_version") if isinstance(value, dict) else None
    if version not in {"1", "2", "3", "4"}:
        raise rollout.RolloutError("committed installer version is unsupported")
    return str(version)


def _locate(repo_argument: Path) -> tuple[Path, Path, Path, str]:
    repo, common = rollout.require_primary_repository(repo_argument)
    worktree = rollout.worktree_path(repo, common)
    if not os.path.lexists(worktree):
        registered = rollout.text(rollout.git(repo, "worktree", "list", "--porcelain"))
        candidates: list[Path] = []
        current: Path | None = None
        for line in registered.splitlines():
            if line.startswith("worktree "):
                current = Path(line.removeprefix("worktree "))
            elif line == f"branch refs/heads/{rollout.BRANCH}" and current is not None:
                candidates.append(current)
        if len(candidates) != 1:
            raise rollout.RolloutError(
                "preserved coordination rollout worktree is missing and the "
                f"{rollout.BRANCH!r} branch has {len(candidates)} registered worktrees"
            )
        worktree = candidates[0]
    head = rollout.text(rollout.git(worktree, "rev-parse", "HEAD")).strip()
    rollout.validate_worktree(repo, worktree, common, expected_head=head)
    rollout.verify_direct_rollout_branch(worktree, head)
    changes = rollout.changed_paths(worktree, attribute_source=head)
    unexpected = changes - rollout.ALLOWED_PATHS
    if unexpected:
        raise rollout.RolloutError(f"worktree has unexpected changes: {sorted(unexpected)}")
    return repo, common, worktree, head


def plan(installer: object, repo_argument: Path) -> dict[str, object]:
    repo, common, worktree, head = _locate(repo_argument)
    preview = rollout.json_command(
        installer,
        "init",
        worktree,
        "--json",
        cwd=worktree,
        attribute_source=head,
    )
    if preview.get("status") not in {"planned", "unchanged"}:
        raise rollout.RolloutError("installer preview returned an ambiguous status")
    return {
        "repo": str(repo.relative_to(rollout.DEVELOPER_ROOT)),
        "worktree": str(worktree),
        "head": head,
        "source_installer_version": _head_manifest_version(worktree, head),
        "status": preview["status"],
        "actions": preview.get("actions", []),
        "git_common_dir": str(common),
    }


def _verify_commit(
    worktree: Path,
    parent: str,
    commit: str,
    paths: set[str],
    content: Mapping[str, str],
) -> None:
    raw = rollout.bytes_output(rollout.git_bytes(worktree, "cat-file", "commit", commit))
    headers, separator, message = raw.partition(b"\n\n")
    if not separator or message != commit_message().encode():
        raise rollout.RolloutError("multimodel commit message or trailers changed")
    lines = headers.splitlines()
    if len(lines) != 4 or [line.split(b" ", 1)[0] for line in lines] != [
        b"tree",
        b"parent",
        b"author",
        b"committer",
    ]:
        raise rollout.RolloutError("multimodel commit contains unexpected raw headers")
    tree = lines[0].removeprefix(b"tree ").decode()
    if lines[1].removeprefix(b"parent ").decode() != parent:
        raise rollout.RolloutError("multimodel commit parent changed")
    author_name, author_email, _ = rollout.rollout_attribution()
    identity = f"{author_name} <{author_email}> ".encode()
    for line in lines[2:]:
        value = line.split(b" ", 1)[1]
        if not value.startswith(identity) or re.fullmatch(
            rb"[0-9]+ [+-][0-9]{4}", value[len(identity) :]
        ) is None:
            raise rollout.RolloutError("multimodel commit author identity changed")
    rollout.verify_tree_contract(worktree, parent, tree, paths, content)


def _commit(
    worktree: Path,
    parent: str,
    tree: str,
    paths: set[str],
    content: Mapping[str, str],
) -> str:
    rollout.verify_direct_rollout_branch(worktree, parent)
    commit = (
        rollout.bytes_output(
            rollout.git_bytes(
                worktree,
                "commit-tree",
                tree,
                "-p",
                parent,
                input_data=commit_message().encode(),
                attribute_source=parent,
            )
        )
        .decode("ascii", errors="strict")
        .strip()
    )
    _verify_commit(worktree, parent, commit, paths, content)
    rollout.git(
        worktree,
        "update-ref",
        "--no-deref",
        f"refs/heads/{rollout.BRANCH}",
        commit,
        parent,
        attribute_source=parent,
    )
    if rollout.text(rollout.git(worktree, "rev-parse", "HEAD")).strip() != commit:
        raise rollout.RolloutError("worktree HEAD did not advance to multimodel commit")
    rollout.require_clean(worktree, include_ignored=True, attribute_source=commit)
    return commit


def apply(installer: object, repo_argument: Path) -> dict[str, object]:
    repo, common, worktree, parent = _locate(repo_argument)
    source_version = _head_manifest_version(worktree, parent)
    preview = rollout.json_command(
        installer,
        "init",
        worktree,
        "--json",
        cwd=worktree,
        attribute_source=parent,
    )
    status = preview.get("status")
    if status not in {"planned", "unchanged"}:
        raise rollout.RolloutError("installer preview returned an ambiguous status")
    receipt, receipt_digest = rollout.receipt_binding_from_payload(preview, common, worktree)

    if status == "planned":
        rollout.apply_and_verify_installation(
            installer,
            worktree,
            common,
            receipt_digest,
            parent,
        )
    elif source_version == "4" and not rollout.changed_paths(
        worktree, attribute_source=parent
    ):
        rollout.verify_installed_state(
            installer,
            worktree,
            common,
            receipt_digest,
            parent,
            require_changes=False,
        )
        return {
            "repo": str(repo.relative_to(rollout.DEVELOPER_ROOT)),
            "worktree": str(worktree),
            "commit": parent,
            "status": "already-v4",
        }

    paths = rollout.require_allowed_changes(worktree, attribute_source=parent)
    content = rollout.expected_content_from_receipt(receipt, worktree, receipt_digest)
    staged, tree = rollout.reconcile_staging(worktree, parent, content)
    if staged != paths:
        raise rollout.RolloutError("staged multimodel paths changed")
    commit = _commit(worktree, parent, tree, paths, content)
    _verify_commit(worktree, parent, commit, paths, content)
    rollout.verify_installed_state(
        installer,
        worktree,
        common,
        receipt_digest,
        commit,
        require_changes=False,
    )
    return {
        "repo": str(repo.relative_to(rollout.DEVELOPER_ROOT)),
        "worktree": str(worktree),
        "source_commit": parent,
        "commit": commit,
        "source_installer_version": source_version,
        "installer_receipt": str(receipt),
        "status": "upgraded-worktree-preserved",
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repo", type=Path)
    parser.add_argument("--apply", action="store_true")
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
    try:
        rollout.set_rollout_attribution(args.runtime, args.model)
    except rollout.RolloutError as exc:
        parser.error(str(exc))
    try:
        with rollout.termination_signal_handlers(), rollout.pinned_installer() as installer:
            result = apply(installer, args.repo) if args.apply else plan(installer, args.repo)
    except rollout.TerminationSignal as exc:
        result = {"repo": str(args.repo), "status": "error", "error": rollout.redact(str(exc))}
        print(json.dumps(result, sort_keys=True))
        return 128 + exc.signum
    except (OSError, rollout.RolloutError, UnicodeError) as exc:
        result = {"repo": str(args.repo), "status": "error", "error": rollout.redact(str(exc))}
        print(json.dumps(result, sort_keys=True))
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
