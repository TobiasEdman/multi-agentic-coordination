"""Co-Authored-By hook and runtime behaviour of the shared commit-trailer payload.

Ports the owner's regression cases (~/.claude/hooks/tests/test_commit_hooks.py,
written for v3 of 2026-10-07) to the repository copy, run exactly as the
continuity installer registers it, for both runtimes. Claude honours ``ask``;
Codex marks an ``ask`` hook run failed and continues (OpenAI Codex hooks
documentation, see docs/reviews/hook-failure-matrix-codex-2026-10.md), so the
same finding must be a ``deny`` there.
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
TRAILER = "Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
VERIFIED = "Verified-by: pytest tests/ — 4 passed"
FINDING = {"claude": "ask", "codex": "deny"}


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


def _run(env, key: str, payload, runtime: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-I", str(_PAYLOAD), "hook", "--runtime", runtime, key],
        input=payload if isinstance(payload, str) else json.dumps(payload),
        capture_output=True,
        text=True,
        env=env,
    )


def _decision(env, key: str, command, runtime: str) -> str:
    result = _run(env, key, {"tool_name": "Bash", "tool_input": {"command": command}}, runtime)
    assert result.returncode == 0
    if not result.stdout.strip():
        return "allow"
    return json.loads(result.stdout)["hookSpecificOutput"]["permissionDecision"]


@pytest.fixture
def messages(tmp_path: Path) -> dict[str, str]:
    bodies = {
        "good": f"subj\n\nbody\n\n{VERIFIED}\n{TRAILER}\n",
        "good_wrapped": f"subj\n\nbody\n\nVerified-by: first line\n  continued\n{TRAILER}\n",
        "none": "subj\n\nbody\n",
        # The defect found 2026-10-07: Verified-by wraps onto an UNINDENTED
        # line, so git rejects the whole final paragraph as a trailer block
        # and Co-Authored-By is present as text but not as a trailer.
        "unparsed": f"subj\n\nbody\n\nVerified-by: first line\ncontinued unindented\n{TRAILER}\n",
        "vendor_mismatch": "subj\n\nbody\n\nCo-Authored-By: Codex Fable 5 <noreply@anthropic.com>\n",
    }
    paths = {}
    for name, body in bodies.items():
        path = tmp_path / f"{name}.txt"
        path.write_text(body)
        paths[name] = shlex.quote(str(path))
    return paths


def _prescribed(path: str) -> str:
    return f"git -C /tmp/x -c user.name='bot' -c user.email='b@x' commit -q -F {path}"


# (key, command builder, finding?, why) — finding=True means ask/deny.
CASES = [
    ("Co-Authored-By", lambda m: _prescribed(m["none"]), True,
     "§7 form, no trailer at all — was silently allowed"),
    ("Co-Authored-By", lambda m: _prescribed(m["unparsed"]), True,
     "§7 form, trailer present as text but not parseable"),
    ("Co-Authored-By", lambda m: _prescribed(m["good"]), False, "§7 form, valid trailer"),
    ("Co-Authored-By", lambda m: _prescribed(m["good_wrapped"]), False,
     "§7 form, valid trailer after an indented continuation"),
    ("Co-Authored-By", lambda m: "git commit -m 'feat: x'", True,
     "plain -m without trailer"),
    ("Co-Authored-By", lambda m: f"git commit -m 'feat: x' -m '{TRAILER}'", False,
     "plain -m with trailer as its own paragraph"),
    ("Co-Authored-By", lambda m: "git -C /tmp/x commit --file=" + m["none"], True,
     "--file= spelling, no trailer"),
    ("Co-Authored-By", lambda m: "git status && git log --oneline -1", False, "not a commit"),
    ("Co-Authored-By", lambda m: "git commit --amend --no-edit", False,
     "amend with no edit is left alone"),
    ("Verified-by", lambda m: _prescribed(m["none"]), True, "§7 form, no Verified-by"),
    ("Verified-by", lambda m: _prescribed(m["unparsed"]), True,
     "§7 form, Verified-by present but the block does not parse"),
    ("Verified-by", lambda m: _prescribed(m["good"]), False, "§7 form, valid Verified-by"),
    ("Verified-by", lambda m: _prescribed(m["good_wrapped"]), False,
     "§7 form, Verified-by with an indented continuation"),
    ("Co-Authored-By",
     lambda m: f"git commit -m \"$(cat <<'EOF'\nsubj\n\nbody\n\n{TRAILER}\nEOF\n)\"",
     False, "-m $(cat <<'EOF' …) with trailer"),
    ("Co-Authored-By",
     lambda m: "git commit -m \"$(cat <<'EOF'\nsubj\n\nbody\nEOF\n)\"",
     True, "-m $(cat <<'EOF' …) without trailer"),
    ("Co-Authored-By", lambda m: _prescribed(m["vendor_mismatch"]), True,
     "vendor mismatch via -F"),
    ("Co-Authored-By", lambda m: _prescribed("/nonexistent/msg.txt"), True,
     "message file cannot be resolved — refuse rather than allow silently"),
    ("Co-Authored-By", lambda m: "git -C /tmp/x -c a=b commit -qF " + m["good"], False,
     "short-flag cluster -qF <file>"),
]


@pytest.mark.parametrize("runtime", ["claude", "codex"])
@pytest.mark.parametrize("key,build,finding,why", CASES, ids=[case[3] for case in CASES])
def test_owner_regression_cases(hook_env, messages, runtime, key, build, finding, why):
    expected = FINDING[runtime] if finding else "allow"
    assert _decision(hook_env, key, build(messages), runtime) == expected, why


@pytest.mark.parametrize("runtime", ["claude", "codex"])
def test_heredoc_message_wins_over_the_stale_file(hook_env, tmp_path, runtime):
    """At PreToolUse time the file still holds the PREVIOUS run's message."""
    stale_good = tmp_path / "stale-good.txt"
    stale_good.write_text(f"subj\n\nbody\n\n{VERIFIED}\n{TRAILER}\n")
    command = (f"SP={tmp_path}\ncat > $SP/{stale_good.name} <<'MSG'\nsubj\n\n"
               f"body without trailer\nMSG\ngit -c user.name='bot' commit -F $SP/{stale_good.name}")
    assert _decision(hook_env, "Co-Authored-By", command, runtime) == FINDING[runtime]

    stale_bad = tmp_path / "stale-bad.txt"
    stale_bad.write_text("subj\n\nbody\n")
    command = (f"SP={tmp_path}\ncat > $SP/{stale_bad.name} <<'MSG'\nsubj\n\nbody\n\n"
               f"{VERIFIED}\n{TRAILER}\nMSG\ngit -c user.name='bot' commit -F $SP/{stale_bad.name}")
    assert _decision(hook_env, "Co-Authored-By", command, runtime) == "allow"


@pytest.mark.parametrize("runtime,instruction", [
    ("claude", "~/.claude/CLAUDE.md §7"), ("codex", "~/.codex/AGENTS.md §7"),
])
def test_reason_names_the_runtime_instruction_file(hook_env, runtime, instruction):
    result = _run(hook_env, "Co-Authored-By",
                  {"tool_name": "Bash", "tool_input": {"command": "git commit -m x"}}, runtime)
    reason = json.loads(result.stdout)["hookSpecificOutput"]["permissionDecisionReason"]
    assert instruction in reason
    assert ("cannot ask" in reason) is (runtime == "codex")


@pytest.mark.parametrize("command", [
    "git commit -m x",                                   # missing trailer
    "git -C /tmp/x commit -F /nonexistent/msg.txt",      # unresolvable message
])
def test_codex_refusal_drops_claude_approval_advice(hook_env, command):
    payload = {"tool_name": "Bash", "tool_input": {"command": command}}
    claude = json.loads(_run(hook_env, "Co-Authored-By", payload, "claude").stdout)
    codex = json.loads(_run(hook_env, "Co-Authored-By", payload, "codex").stdout)
    assert "Approve" in claude["hookSpecificOutput"]["permissionDecisionReason"]
    reason = codex["hookSpecificOutput"]["permissionDecisionReason"]
    assert "Approve" not in reason and "cannot ask" in reason


def test_vendor_mismatch_reason_carries_the_validator_finding(hook_env, messages):
    result = _run(hook_env, "Co-Authored-By", {"tool_name": "Bash", "tool_input": {
        "command": _prescribed(messages["vendor_mismatch"])}}, "claude")
    reason = json.loads(result.stdout)["hookSpecificOutput"]["permissionDecisionReason"]
    assert "attribution mismatch:" in reason
    assert "model family 'fable' belongs to anthropic" in reason


def test_codex_argv_list_command_is_checked_not_waved_through(hook_env):
    command = ["bash", "-lc", "git commit -m 'feat: x'"]
    assert _decision(hook_env, "Co-Authored-By", command, "codex") == "deny"


@pytest.mark.parametrize("stdin", ["", "not json", "[]"])
def test_malformed_payload_fails_open(hook_env, stdin):
    result = _run(hook_env, "Co-Authored-By", stdin, "codex")
    assert (result.returncode, result.stdout) == (0, "")


def test_unknown_runtime_is_a_usage_error(hook_env):
    result = _run(hook_env, "Co-Authored-By", "{}", "gemini")
    assert result.returncode == 2


def test_payload_shape_is_logged_in_the_continuity_root_without_content(hook_env):
    secret = "git commit -m 'private message text'"
    _run(hook_env, "Verified-by", {"tool_name": "Bash", "hook_event_name": "PreToolUse",
                                   "tool_input": {"command": secret}}, "codex")
    log = Path(hook_env["AGENT_CONTINUITY_HOME"]) / "diagnostics" / (
        "commit-trailer-payload-shapes.log")
    assert json.loads(log.read_text().splitlines()[-1]) == {
        "runtime": "codex", "tool_name": "Bash", "command_type": "str", "event": "PreToolUse",
    }
    assert "private message" not in log.read_text()
    assert not _PAYLOAD.with_name(".payload-shapes.log").exists()
    assert log.stat().st_mode & 0o777 == 0o600
    assert log.parent.stat().st_mode & 0o777 == 0o700
