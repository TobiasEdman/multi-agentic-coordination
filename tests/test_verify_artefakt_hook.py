"""Tests for the Verified-by commit hook (§6 verify-artefakt enforcement).

The hook used to live only in the owner's home (~/.claude/hooks/verify-artefakt.sh
delegating to lib/commit_message.py, v3 of 2026-10-07). It now ships in this
repository as ``agentic_task/commit_trailers.py`` and the continuity installer
registers it for both runtimes, so these tests run the repository copy exactly
as installed (``python -I <payload> hook --runtime <runtime> Verified-by``) in a
temporary home. They no longer depend on, or skip without, the global home.

The hook decides from the message git will actually record, read through
``git interpret-trailers --parse``. Commands here therefore put real newlines
in the message (two ``-m`` values, a newline inside one ``-m`` value, or
``-F``). A Python ``"\\n"`` inside a double-quoted shell argument is NOT a
newline: bash passes the backslash through and git records one line with no
trailer, so the hook must ask — see test_literal_backslash_n_is_not_a_trailer.
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

import agentic_task

_PAYLOAD = Path(agentic_task.__file__).resolve().parent / "commit_trailers.py"


@pytest.fixture
def hook_env(tmp_path: Path) -> dict[str, str]:
    home = tmp_path / "home"
    home.mkdir()
    return {
        "HOME": str(home),
        "AGENT_CONTINUITY_HOME": str(home / ".agents" / "continuity"),
        "PATH": os.environ.get("PATH", ""),
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
    }


def _run(env: dict[str, str], payload: dict | str, runtime: str = "claude") -> tuple[int, str]:
    """Pipe the payload to the hook as installed; return (returncode, stdout)."""
    r = subprocess.run(
        [sys.executable, "-I", str(_PAYLOAD), "hook", "--runtime", runtime, "Verified-by"],
        input=payload if isinstance(payload, str) else json.dumps(payload),
        capture_output=True,
        text=True,
        env=env,
    )
    return r.returncode, r.stdout


def _bash_commit(command: str) -> dict:
    return {"tool_name": "Bash", "tool_input": {"command": command}}


def _decision(out: str) -> str:
    return json.loads(out)["hookSpecificOutput"]["permissionDecision"] if out else "allow"


VALID_TRAILERS = [
    "Verified-by: pytest tests/ — 78 passed",
    "Verified-by: smoke — import succeeded",
    "Verified-by: trivial — typo fix",
    "Verified-by: cannot-verify — env-dependent",
    "Verified-by: pytest tests/ – 78 passed",  # en dash
    "Verified-by: pytest tests/ -- 78 passed",
    "verified-by: pytest",  # case variant
    "Verified-By: pytest",  # case variant
    "VERIFIED-BY: pytest",  # case variant
]


# --- Pass: trailer present (any key case, any non-empty value) ------------


@pytest.mark.parametrize("trailer", VALID_TRAILERS)
@pytest.mark.parametrize("form", ["two -m", "newline in -m", "-F file"])
def test_trailer_present_silent(hook_env, tmp_path: Path, trailer: str, form: str) -> None:
    if form == "two -m":
        cmd = f'git commit -m "feat: x" -m "{trailer}"'
    elif form == "newline in -m":
        cmd = f'git commit -m "feat: x\n\n{trailer}"'
    else:
        message = tmp_path / "msg.txt"
        message.write_text(f"feat: x\n\nbody\n\n{trailer}\n")
        cmd = f"git -c user.name=bot -c user.email=b@x commit -F {shlex.quote(str(message))}"
    rc, out = _run(hook_env, _bash_commit(cmd))
    assert rc == 0, f"hook returned {rc} for trailer {trailer!r}"
    assert out == "", f"hook emitted output for valid trailer {trailer!r}: {out!r}"


def test_literal_backslash_n_is_not_a_trailer(hook_env) -> None:
    """`-m "feat: x\\n\\nVerified-by: …"` records ONE line: bash keeps the
    backslash-n literal inside double quotes. There is no trailer, so ask."""
    cmd = 'git commit -m "feat: x\\n\\nVerified-by: pytest tests/ — 78 passed"'
    assert "\n" not in cmd
    rc, out = _run(hook_env, _bash_commit(cmd))
    assert rc == 0
    assert _decision(out) == "ask"


@pytest.mark.parametrize(
    "message_args",
    [
        ['-m', 'feat: x\\n\\nVerified-by: pytest'],          # literal backslash-n
        ['-m', 'feat: x', '-m', 'Verified-by: pytest — 3 passed'],
        ['-m', 'feat: x\n\nVERIFIED-BY: pytest — 3 passed'],
    ],
)
def test_hook_agrees_with_what_git_records(hook_env, tmp_path: Path, message_args) -> None:
    """Ground truth: run the same command through bash into a real repository
    and ask git whether the recorded message carries the trailer."""
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", str(repo)], check=True, env=hook_env)
    quoted = " ".join(f'"{arg}"' for arg in message_args)
    cmd = (f"git -C {shlex.quote(str(repo))} -c user.name=bot -c user.email=b@x "
           f"commit -q --allow-empty {quoted}")
    rc, out = _run(hook_env, _bash_commit(cmd))
    assert rc == 0
    subprocess.run(["bash", "-c", cmd], check=True, env=hook_env)
    recorded = subprocess.run(
        ["git", "-C", str(repo), "log", "-1", "--format=%B"],
        check=True, capture_output=True, text=True, env=hook_env,
    ).stdout
    parsed = subprocess.run(
        ["git", "interpret-trailers", "--parse"],
        input=recorded, check=True, capture_output=True, text=True, env=hook_env,
    ).stdout
    has_trailer = any(line.lower().startswith("verified-by:") for line in parsed.splitlines())
    assert _decision(out) == ("allow" if has_trailer else "ask")


# --- Pass: not a commit ----------------------------------------------------


@pytest.mark.parametrize(
    "command",
    [
        "ls -la",
        "pytest tests/",
        "git status",
        "git log --oneline",
        "git diff",
        "git stash",
        "echo 'git commit' # not actually a commit",
    ],
)
def test_non_commit_silent(hook_env, command: str) -> None:
    rc, out = _run(hook_env, _bash_commit(command))
    assert rc == 0
    assert out == ""


# --- Pass: not a shell tool ------------------------------------------------


def test_non_bash_tool_silent(hook_env) -> None:
    rc, out = _run(hook_env, {"tool_name": "Read", "tool_input": {"command": "git commit -m foo"}})
    assert rc == 0
    assert out == ""


def test_edit_tool_silent(hook_env) -> None:
    rc, out = _run(hook_env, {"tool_name": "Edit", "tool_input": {"command": "git commit"}})
    assert rc == 0
    assert out == ""


# --- Pass: amend with no-edit (can't inject safely) -----------------------


def test_amend_no_edit_silent(hook_env) -> None:
    rc, out = _run(hook_env, _bash_commit("git commit --amend --no-edit"))
    assert rc == 0
    assert out == ""


# --- Pass: commit without -m (no message to inject into) ------------------


def test_commit_no_m_flag_silent(hook_env) -> None:
    rc, out = _run(hook_env, _bash_commit("git commit"))
    assert rc == 0, "git commit without -m opens $EDITOR; hook can't help, must defer"
    assert out == ""


# --- Ask: missing trailer --------------------------------------------------


def test_missing_trailer_asks(hook_env) -> None:
    rc, out = _run(hook_env, _bash_commit('git commit -m "feat: x"'))
    assert rc == 0, "hook always exits 0; signals via permissionDecision in JSON"
    payload = json.loads(out)
    assert payload["hookSpecificOutput"]["hookEventName"] == "PreToolUse"
    assert payload["hookSpecificOutput"]["permissionDecision"] == "ask"
    assert "Verified-by" in payload["hookSpecificOutput"]["permissionDecisionReason"]
    assert "§6" in payload["hookSpecificOutput"]["permissionDecisionReason"]


def test_missing_trailer_with_body_asks(hook_env) -> None:
    cmd = ('git commit -m "feat: x" -m "Long body explaining the change" '
           '-m "Co-Authored-By: Claude Opus 4.6 <noreply@anthropic.com>"')
    rc, out = _run(hook_env, _bash_commit(cmd))
    assert _decision(out) == "ask", (
        "Co-Authored-By alone (no Verified-by) must still ask — §6 is independent of §7"
    )


def test_empty_trailer_value_asks(hook_env) -> None:
    """`Verified-by:` with no value must not satisfy the hook —
    the point is to force a verification claim, not just a label."""
    cmd = 'git commit -m "feat: x" -m "Verified-by: "'
    rc, out = _run(hook_env, _bash_commit(cmd))
    assert _decision(out) == "ask"


def test_unindented_wrap_voids_the_trailer_block(hook_env, tmp_path: Path) -> None:
    message = tmp_path / "msg.txt"
    message.write_text("feat: x\n\nVerified-by: first line\ncontinued unindented\n")
    rc, out = _run(hook_env, _bash_commit(f"git commit -F {shlex.quote(str(message))}"))
    assert _decision(out) == "ask"
    assert "does not parse as a git trailer" in out


# --- Hook composition: §6 and §7 are independent --------------------------


def test_only_co_authored_by_still_asks_verify(hook_env) -> None:
    """A commit with only Co-Authored-By (§7) but no Verified-by (§6)
    must still trigger this hook. The two rules are orthogonal."""
    cmd = 'git commit -m "feat: x" -m "Co-Authored-By: Claude Opus 4.6 <noreply@anthropic.com>"'
    rc, out = _run(hook_env, _bash_commit(cmd))
    assert _decision(out) == "ask"


def test_both_trailers_silent(hook_env) -> None:
    """A commit with both §6 and §7 trailers passes both hooks."""
    cmd = (
        'git commit -m "feat: x" -m "'
        'Verified-by: pytest tests/ — 78 passed\n'
        'Co-Authored-By: Claude Opus 4.6 <noreply@anthropic.com>"'
    )
    rc, out = _run(hook_env, _bash_commit(cmd))
    assert rc == 0
    assert out == ""


# --- Codex: the same finding is a deny ------------------------------------


def test_codex_missing_trailer_denies(hook_env) -> None:
    rc, out = _run(hook_env, _bash_commit('git commit -m "feat: x"'), runtime="codex")
    assert rc == 0
    decision = json.loads(out)["hookSpecificOutput"]
    assert decision["permissionDecision"] == "deny"
    assert "~/.codex/AGENTS.md §6" in decision["permissionDecisionReason"]


def test_codex_valid_trailer_silent(hook_env) -> None:
    cmd = 'git commit -m "feat: x" -m "Verified-by: pytest tests/ — 78 passed"'
    rc, out = _run(hook_env, _bash_commit(cmd), runtime="codex")
    assert (rc, out) == (0, "")


# --- Robustness: malformed payload ----------------------------------------


def test_empty_payload_silent(hook_env) -> None:
    """Malformed JSON should not crash; hook should fail open."""
    assert _run(hook_env, "") == (0, "")
    assert _run(hook_env, "not json") == (0, "")


def test_unknown_tool_silent(hook_env) -> None:
    rc, out = _run(hook_env, {"tool_name": "Glob", "tool_input": {"pattern": "*.py"}})
    assert rc == 0
    assert out == ""
