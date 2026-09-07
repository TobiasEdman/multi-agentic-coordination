"""Regression tests for agentic-peer-sessions.

Both tests below pin a bug the first version of the tool actually shipped:
selecting content blocks by tag returned zero Codex turns, and deriving the
session date from the path alone silently disabled `--since` for Claude.
Neither failure was visible in the output — the tool printed a confident
zero and a confident everything — which is why they are pinned rather than
merely fixed.
"""

from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

_SPEC = importlib.util.spec_from_loader(
    "peer_sessions",
    importlib.machinery.SourceFileLoader(
        "peer_sessions", str(Path(__file__).parents[1] / "tools" / "agentic-peer-sessions")
    ),
)
peer = importlib.util.module_from_spec(_SPEC)
# Must be registered before exec: @dataclass under `from __future__ import
# annotations` resolves its field types via sys.modules[cls.__module__].
sys.modules["peer_sessions"] = peer
_SPEC.loader.exec_module(peer)


# --------------------------------------------------------------------------
# _flatten — block tags differ per runtime and per direction
# --------------------------------------------------------------------------


@pytest.mark.parametrize("tag", ["text", "input_text", "output_text"])
def test_flatten_accepts_every_runtime_block_tag(tag):
    """Codex emits input_text/output_text; Claude emits text. Selecting on
    the tag is what made the first version report zero Codex turns."""
    assert peer._flatten([{"type": tag, "text": "hej"}]) == "hej"


def test_flatten_accepts_bare_string_and_normalises_whitespace():
    assert peer._flatten("  a\n\n b ") == "a b"


def test_flatten_ignores_blocks_without_text():
    assert peer._flatten([{"type": "image", "url": "x"}, {"text": "kvar"}]) == "kvar"


# --------------------------------------------------------------------------
# _classify — the filtering that makes the counts mean anything
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "opener",
    [
        "# AGENTS.md instructions\nfoo",
        "The following is the Codex agent history whose request you assess",
        "<system-reminder>x</system-reminder>",
        "<task-notification><task-id>1</task-id></task-notification>",
        "Base directory for this skill: /x",
        "This session is being continued from a previous conversation",
    ],
)
def test_harness_openers_are_not_human(opener):
    assert peer._classify("user", opener) == "harness"


def test_long_human_turn_is_not_discarded_by_length():
    assert peer._classify("user", "x" * 5000) == "human"


@pytest.mark.parametrize(
    "text",
    [
        "är exporten klar?",
        "kolla om sessionen har läst blocket",
        "granska abc12345",
    ],
)
def test_typed_human_turns_survive(text):
    assert peer._classify("user", text) == "human"


def test_human_quoting_a_harness_phrase_is_still_human():
    """Prefixes are anchored at the start, so a human quoting one is safe."""
    assert (
        peer._classify("user", "varför säger den 'The following is the Codex agent history'?")
        == "human"
    )


def test_assistant_is_never_human_or_harness():
    assert peer._classify("assistant", "# AGENTS.md instructions") == "agent"


# --------------------------------------------------------------------------
# _session_date — Codex encodes it in the path, Claude does not
# --------------------------------------------------------------------------


def test_session_date_reads_codex_path():
    assert (
        peer._session_date(Path("/x/.codex/sessions/2026/09/06/rollout-abc.jsonl")) == "2026-09-06"
    )


def test_session_date_falls_back_to_mtime_for_claude(tmp_path):
    """A far-future sentinel here silently disables --since for one runtime,
    which is exactly what the first version did."""
    path = tmp_path / "deadbeef.jsonl"
    path.write_text("{}\n")
    assert peer._session_date(path) != "9999-99-99"
    assert peer._session_date(path).startswith("20")


# --------------------------------------------------------------------------
# Readers produce comparable records from the two different envelopes
# --------------------------------------------------------------------------


def test_both_readers_normalise_to_the_same_shape(tmp_path):
    claude = tmp_path / "sess.jsonl"
    claude.write_text(
        json.dumps(
            {
                "type": "user",
                "timestamp": "2026-09-06T10:00:00Z",
                "message": {"role": "user", "content": "hej"},
            }
        )
        + "\n"
    )

    codex = tmp_path / "2026" / "09" / "06"
    codex.mkdir(parents=True)
    codex_file = codex / "rollout-x.jsonl"
    codex_file.write_text(
        json.dumps(
            {
                "timestamp": "2026-09-06T10:00:00Z",
                "payload": {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "hej"}],
                },
            }
        )
        + "\n"
    )

    a = list(peer.read_claude(claude))
    b = list(peer.read_codex(codex_file))
    assert len(a) == len(b) == 1
    assert a[0].text == b[0].text == "hej"
    assert a[0].kind == b[0].kind == "human"
    assert (a[0].runtime, b[0].runtime) == ("claude", "codex")
    assert a[0].ts == b[0].ts


def test_codex_agent_message_is_attributed_to_the_assistant(tmp_path):
    path = tmp_path / "rollout-y.jsonl"
    path.write_text(
        json.dumps(
            {
                "timestamp": "2026-09-06T10:00:00Z",
                "payload": {
                    "type": "agent_message",
                    "content": [{"type": "output_text", "text": "svar"}],
                },
            }
        )
        + "\n"
    )
    turn = next(iter(peer.read_codex(path)))
    assert (turn.role, turn.kind) == ("assistant", "agent")


def test_session_discovery_ignores_repo_name_in_prose(tmp_path, monkeypatch):
    def run_git(repo, *args):
        subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)

    wanted = tmp_path / "wanted"
    wanted.mkdir()
    run_git(wanted, "init", "-q")
    other = tmp_path / "other"
    other.mkdir()
    run_git(other, "init", "-q")
    sessions = tmp_path / "sessions"
    path = sessions / "2026" / "09" / "07" / "rollout.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text(
        json.dumps(
            {
                "payload": {"cwd": str(other)},
                "message": f"discussion mentions {wanted.name}",
            }
        )
        + "\n"
    )
    monkeypatch.setattr(peer, "CODEX_ROOT", sessions)

    assert peer.find_sessions("codex", wanted, None) == []
