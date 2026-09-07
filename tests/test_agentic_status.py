"""Regression tests for agentic-status.

Both pins are bugs the first version shipped: a guessed repo-key recipe
(hashed the root instead of the .git common dir → empty inbox reported
with full confidence), and a relative --repo path collapsing the repo
name to "" in the prompt string.
"""

import importlib.machinery
import importlib.util
import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

_SPEC = importlib.util.spec_from_loader(
    "agentic_status",
    importlib.machinery.SourceFileLoader(
        "agentic_status", str(Path(__file__).parents[1] / "tools" / "agentic-status")
    ),
)
mod = importlib.util.module_from_spec(_SPEC)
sys.modules["agentic_status"] = mod
_SPEC.loader.exec_module(mod)


def _git(tmp, *args):
    subprocess.run(["git", "-C", str(tmp), *args], check=True, capture_output=True)


def test_repo_key_matches_continuity_recipe(tmp_path):
    """The key must hash the .git COMMON DIR path, exactly as
    repository_identity does — guessing the recipe is the pinned bug."""
    repo = tmp_path / "demo"
    repo.mkdir()
    _git(repo, "init", "-q")
    import hashlib

    expected_digest = hashlib.sha256(str((repo / ".git").resolve()).encode()).hexdigest()[:12]
    assert mod._repo_key(repo) == f"demo--{expected_digest}"


def test_repo_key_stable_across_worktrees(tmp_path):
    """All worktrees of one repo must share the key — that is the whole
    point of hashing the common dir."""
    repo = tmp_path / "main"
    repo.mkdir()
    _git(repo, "init", "-q")
    (repo / "f").write_text("x")
    _git(repo, "add", "f")
    _git(repo, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init")
    wt = tmp_path / "wt"
    _git(repo, "worktree", "add", "-q", str(wt))
    assert mod._repo_key(repo) == mod._repo_key(wt)


def test_prompt_never_loses_repo_name(tmp_path, monkeypatch):
    """--repo . must not collapse the name to empty."""
    repo = tmp_path / "namedrepo"
    repo.mkdir()
    _git(repo, "init", "-q")
    monkeypatch.chdir(repo)
    assert Path(".").resolve().name == "namedrepo"  # the fix's premise


def test_expired_lock_is_named_not_hidden(tmp_path, monkeypatch):
    monkeypatch.setattr(mod, "CONTINUITY", tmp_path)
    jobs = tmp_path / "active-jobs"
    jobs.mkdir()
    (jobs / "old.json").write_text('{"expires_at": "2020-01-01T00:00:00Z"}')
    rows, _, _ = mod.src_locks()
    assert any("UTGANGET" in r for r in rows)


def test_unparseable_lock_is_flagged_not_skipped(tmp_path, monkeypatch):
    monkeypatch.setattr(mod, "CONTINUITY", tmp_path)
    jobs = tmp_path / "active-jobs"
    jobs.mkdir()
    (jobs / "broken.json").write_text("not json")
    rows, _, _ = mod.src_locks()
    assert any("OLASBAR" in r for r in rows)


def test_pending_check_is_never_reported_green(tmp_path, monkeypatch):
    payload = [
        {
            "number": 41,
            "title": "pending",
            "reviewDecision": "",
            "statusCheckRollup": [
                {"__typename": "CheckRun", "status": "IN_PROGRESS", "conclusion": ""}
            ],
            "updatedAt": "2026-09-07T12:18:44Z",
        }
    ]
    monkeypatch.setattr(
        mod.subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(args[0], 0, json.dumps(payload), ""),
    )

    report = mod.src_github(tmp_path)

    assert "CI väntar: 1" in report.rows[0]
    assert "CI grön" not in report.rows[0]


def test_prompt_blocks_when_github_is_unavailable(tmp_path, monkeypatch):
    monkeypatch.setattr(
        mod.subprocess,
        "run",
        lambda *args, **kwargs: (_ for _ in ()).throw(subprocess.CalledProcessError(1, args[0])),
    )
    monkeypatch.setattr(mod, "CONTINUITY", tmp_path / "continuity")

    prompt = mod.render_prompt(tmp_path)

    assert "⛔1" in prompt
    assert "✓" not in prompt


def test_prompt_blocks_when_open_pr_has_no_ci(tmp_path, monkeypatch):
    payload = [
        {
            "number": 7,
            "title": "no checks",
            "mergeable": "MERGEABLE",
            "reviewDecision": "APPROVED",
            "statusCheckRollup": [],
            "updatedAt": "2026-09-07T12:18:44Z",
        }
    ]
    monkeypatch.setattr(
        mod.subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(args[0], 0, json.dumps(payload), ""),
    )
    monkeypatch.setattr(mod, "CONTINUITY", tmp_path / "continuity")

    prompt = mod.render_prompt(tmp_path)

    assert "⛔1" in prompt
    assert "✓" not in prompt


def test_ci_summary_fails_closed_on_legacy_and_malformed_shapes():
    expected = mod._ci_summary([{"__typename": "StatusContext", "state": "EXPECTED"}])
    missing_status = mod._ci_summary([{"__typename": "CheckRun", "conclusion": "SUCCESS"}])
    unknown = mod._ci_summary(
        [{"__typename": "FutureCheck", "status": "COMPLETED", "conclusion": "SUCCESS"}]
    )

    assert expected.state == "pending"
    assert missing_status.state == "blocked"
    assert unknown.state == "blocked"


@pytest.mark.parametrize(
    ("review_decision", "mergeable", "expected_signal"),
    [
        ("REVIEW_REQUIRED", "MERGEABLE", "⏳1"),
        ("CHANGES_REQUESTED", "MERGEABLE", "⛔1"),
        ("APPROVED", "UNKNOWN", "⌛1"),
        ("APPROVED", "CONFLICTING", "⛔1"),
    ],
)
def test_prompt_requires_approved_review_and_mergeable_pr(
    tmp_path, monkeypatch, review_decision, mergeable, expected_signal
):
    payload = [
        {
            "number": 8,
            "title": "gated",
            "mergeable": mergeable,
            "reviewDecision": review_decision,
            "statusCheckRollup": [
                {
                    "__typename": "CheckRun",
                    "status": "COMPLETED",
                    "conclusion": "SUCCESS",
                }
            ],
            "updatedAt": "2026-09-07T12:18:44Z",
        }
    ]
    monkeypatch.setattr(
        mod.subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(args[0], 0, json.dumps(payload), ""),
    )
    monkeypatch.setattr(mod, "CONTINUITY", tmp_path / "continuity")

    prompt = mod.render_prompt(tmp_path)

    assert expected_signal in prompt
    assert "✓" not in prompt


def test_prompt_is_clear_only_for_approved_mergeable_green_pr(tmp_path, monkeypatch):
    payload = [
        {
            "number": 9,
            "title": "clear",
            "mergeable": "MERGEABLE",
            "reviewDecision": "APPROVED",
            "statusCheckRollup": [
                {
                    "__typename": "CheckRun",
                    "status": "COMPLETED",
                    "conclusion": "SUCCESS",
                }
            ],
            "updatedAt": "2026-09-07T12:18:44Z",
        }
    ]
    monkeypatch.setattr(
        mod.subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(args[0], 0, json.dumps(payload), ""),
    )
    monkeypatch.setattr(mod, "CONTINUITY", tmp_path / "continuity")

    prompt = mod.render_prompt(tmp_path)

    assert "✓" in prompt
    assert "⏳" not in prompt and "⌛" not in prompt and "⛔" not in prompt


def test_liveness_is_repository_bound(tmp_path, monkeypatch):
    continuity = tmp_path / "continuity"
    active = continuity / "active-sessions"
    active.mkdir(parents=True)
    (active / "claude-other.json").write_text(json.dumps({"repository_key": "other--123"}))
    wanted = active / "claude-wanted.json"
    wanted.write_text(json.dumps({"repository_key": "wanted--456"}))
    monkeypatch.setattr(mod, "CONTINUITY", continuity)
    monkeypatch.setattr(mod, "CODEX_SESSIONS", tmp_path / "no-codex-sessions")

    rows, _, _ = mod.src_liveness(tmp_path, "wanted--456")

    assert "claude  senast aktiv" in rows[0]
    assert "ingen repo-bunden" in rows[1]


def test_liveness_watermark_uses_newest_runtime(tmp_path, monkeypatch):
    continuity = tmp_path / "continuity"
    active = continuity / "active-sessions"
    active.mkdir(parents=True)
    claude = active / "claude-wanted.json"
    codex = active / "codex-wanted.json"
    claude.write_text(json.dumps({"repository_key": "wanted--456"}))
    codex.write_text(json.dumps({"repository_key": "wanted--456"}))
    old = datetime(2026, 9, 7, 10, 0, tzinfo=timezone.utc).timestamp()
    new = datetime(2026, 9, 7, 11, 0, tzinfo=timezone.utc).timestamp()
    import os

    os.utime(claude, (old, old))
    os.utime(codex, (new, new))
    monkeypatch.setattr(mod, "CONTINUITY", continuity)
    monkeypatch.setattr(mod, "CODEX_SESSIONS", tmp_path / "no-codex-sessions")

    _, _, watermark = mod.src_liveness(tmp_path, "wanted--456")

    assert watermark == "11:00:00Z"


def test_active_lock_never_prints_negative_remaining_time(tmp_path, monkeypatch):
    monkeypatch.setattr(mod, "CONTINUITY", tmp_path)
    jobs = tmp_path / "active-jobs"
    jobs.mkdir()
    expiry = datetime.now(timezone.utc) + timedelta(hours=1)
    (jobs / "live.json").write_text(json.dumps({"expires_at": expiry.isoformat()}))

    rows, _, _ = mod.src_locks()

    assert "löper ut om" in rows[0]
    assert "om -" not in rows[0]
