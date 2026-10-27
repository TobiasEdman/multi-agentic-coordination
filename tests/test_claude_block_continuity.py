"""The managed Claude block must route exactly what the launcher admits.

Found in the review of TobiasEdman/consumer-d PR #2 (0.7.7): the block
sent every continuity command through the operator wheel runtime, but the
launcher grammar refuses ``active-job``, which governance requires for
running-code locks.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from agentic_task import verified_toolchain as toolchain
from agentic_task.continuity import build_parser
from tests.test_installed_review_resources import RESOURCE_ROOT

BLOCK = RESOURCE_ROOT.joinpath("claude-block.md").read_text()
# The operator's one-time activation step (docs/installation.md), admitted only
# as `key-scheme enable --repo REPO --root ROOT`; never a session command.
OPERATOR_COMMANDS = {"key-scheme"}


def _continuity_commands() -> set[str]:
    parser = build_parser()
    (subparsers,) = (
        action for action in parser._actions if action.dest == "command"
    )
    return set(subparsers.choices)


def _admitted(command: str, repo: Path) -> bool:
    try:
        toolchain._require_bound_repo("agentic-continuity", [command, "--repo", str(repo)], repo)
    except toolchain.VerificationError:
        return False
    return True


def _named(text: str) -> set[str]:
    return set(re.findall(r"`([a-z-]+)`", text))


def test_block_names_every_session_continuity_command_the_launcher_admits(tmp_path):
    session = _continuity_commands() - OPERATOR_COMMANDS
    admitted = {command for command in session if _admitted(command, tmp_path)}

    assert admitted and "active-job" in session - admitted
    assert admitted <= _named(BLOCK)


def test_block_puts_running_code_locks_outside_verified_dispatch(tmp_path):
    assert "active-job" in _continuity_commands()
    with pytest.raises(toolchain.VerificationError, match="outside verified dispatch: active-job"):
        toolchain._require_bound_repo(
            "agentic-continuity", ["active-job", "add", "job", "src/**"], tmp_path
        )

    sentences = [
        sentence
        for sentence in re.split(r"(?<=\.)\s+", " ".join(BLOCK.split()))
        if "active-job" in sentence
    ]
    assert len(sentences) == 1, sentences
    assert "outside verified dispatch" in sentences[0]
    assert "~/.agents/continuity/" in sentences[0]
