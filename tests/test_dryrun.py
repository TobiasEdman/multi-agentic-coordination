"""Tests for the pre-write dry-run substrate.

Proves the two properties that make it useful: it correctly reports
pass/fail of a proposed change against the verification command, and it is
fully isolated — the real working tree is never modified and no sandbox
worktree is left behind.
"""
import json
import subprocess
from pathlib import Path

from agentic_task.dryrun import dry_run
from agentic_task.surrogate import FEATURE_NAMES, Surrogate


def _run(cwd: Path, *args: str) -> None:
    subprocess.run(args, cwd=cwd, check=True, capture_output=True, text=True)


def _make_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _run(repo, "git", "init", "-q")
    _run(repo, "git", "config", "user.email", "t@example.com")
    _run(repo, "git", "config", "user.name", "t")
    (repo / "val.py").write_text("VALUE = 1\n")
    _run(repo, "git", "add", "val.py")
    _run(repo, "git", "commit", "-qm", "init")
    return repo


def _patch_setting(repo: Path, value: int) -> Path:
    """A patch that sets VALUE = <value>, produced without leaving repo dirty."""
    (repo / "val.py").write_text(f"VALUE = {value}\n")
    diff = subprocess.run(
        ["git", "-C", str(repo), "diff"], capture_output=True, text=True
    ).stdout
    _run(repo, "git", "checkout", "--", "val.py")
    p = repo.parent / f"patch_{value}.patch"
    p.write_text(diff)
    return p


def test_dryrun_reports_pass_and_fail_and_stays_isolated(tmp_path):
    repo = _make_repo(tmp_path)
    test_cmd = 'python3 -c "import val; assert val.VALUE == 2"'

    # patch -> VALUE=2 makes the test pass; patch -> VALUE=3 makes it fail.
    r_pass = dry_run(repo, _patch_setting(repo, 2), test_cmd)
    assert r_pass.applied and r_pass.passed

    r_fail = dry_run(repo, _patch_setting(repo, 3), test_cmd)
    assert r_fail.applied and not r_fail.passed and r_fail.exit_code != 0

    # Isolation: the real tree is untouched by either dry-run.
    assert (repo / "val.py").read_text() == "VALUE = 1\n"
    # And no sandbox worktree leaked (only the main worktree remains).
    wl = subprocess.run(
        ["git", "-C", str(repo), "worktree", "list"], capture_output=True, text=True
    ).stdout
    assert wl.strip().count("\n") == 0  # single line == main worktree only


def test_dryrun_logs_change_outcome_dataset(tmp_path):
    repo = _make_repo(tmp_path)
    test_cmd = 'python3 -c "import val; assert val.VALUE == 2"'
    log = tmp_path / "dataset.jsonl"

    dry_run(repo, _patch_setting(repo, 2), test_cmd, log_path=log)  # passes
    dry_run(repo, _patch_setting(repo, 3), test_cmd, log_path=log)  # fails

    rows = [json.loads(line) for line in log.read_text().splitlines()]
    assert len(rows) == 2
    passed_row, failed_row = rows
    assert passed_row["passed"] is True and passed_row["applied"] is True
    assert failed_row["passed"] is False and failed_row["applied"] is True
    # every row is a self-contained (features -> label) training example
    for r in rows:
        assert r["schema_version"] == 1
        assert "val.py" in r["files_changed"]
        assert r["lines_added"] >= 1
        assert r["patch"].strip()
        assert len(r["patch_sha256"]) == 64


def test_dryrun_working_tree_mode(tmp_path):
    # patch=None -> dry-run the repo's own uncommitted change, no patch file.
    repo = _make_repo(tmp_path)
    (repo / "val.py").write_text("VALUE = 2\n")  # uncommitted change vs HEAD
    r = dry_run(repo, None, 'python3 -c "import val; assert val.VALUE == 2"')
    assert r.applied and r.passed
    # the real working tree keeps the user's change (dry-run doesn't revert it)
    assert (repo / "val.py").read_text() == "VALUE = 2\n"


def test_dryrun_timeout_is_a_fail(tmp_path):
    repo = _make_repo(tmp_path)
    r = dry_run(repo, _patch_setting(repo, 2), "sleep 5", timeout=1)
    assert not r.passed and r.applied and r.exit_code != 0
    assert "TIMED OUT" in r.detail


def test_dryrun_skips_trivial_change(tmp_path):
    repo = _make_repo(tmp_path)
    # 2 changed lines; threshold 10 -> skipped, treated as pass, test never runs
    r = dry_run(repo, _patch_setting(repo, 2), 'python3 -c "assert False"', min_changed_lines=10)
    assert r.skipped and r.passed and not r.applied


def test_dryrun_reports_apply_failure(tmp_path):
    repo = _make_repo(tmp_path)
    bad = repo.parent / "bad.patch"
    bad.write_text(
        "diff --git a/nope.py b/nope.py\n"
        "--- a/nope.py\n+++ b/nope.py\n@@ -1 +1 @@\n-x\n+y\n"
    )
    r = dry_run(repo, bad, 'python3 -c "pass"')
    assert not r.applied and not r.passed


def _patch_comment(repo: Path) -> Path:
    (repo / "val.py").write_text((repo / "val.py").read_text() + "# harmless comment\n")
    diff = subprocess.run(
        ["git", "-C", str(repo), "diff"], capture_output=True, text=True
    ).stdout
    _run(repo, "git", "checkout", "--", "val.py")
    p = repo.parent / "comment.patch"
    p.write_text(diff)
    return p


def _comment_favoring_model() -> Surrogate:
    m = Surrogate()
    d = len(FEATURE_NAMES)
    m.mean = [0.0] * d
    m.std = [1.0] * d
    m.weights = [0.0] * d
    m.weights[FEATURE_NAMES.index("added_comment_lines")] = 5.0
    return m


def test_dryrun_surrogate_skips_when_confident(tmp_path):
    # A confident surrogate PASS returns without running the (failing) command.
    repo = _make_repo(tmp_path)
    r = dry_run(repo, _patch_comment(repo), "exit 1",
                surrogate=_comment_favoring_model(), confidence=0.85)
    assert r.source == "surrogate" and r.passed  # 'exit 1' was never run


def test_dryrun_surrogate_falls_back_when_unsure(tmp_path):
    # A 50/50 surrogate falls through to the real dry-run (which runs 'exit 1').
    repo = _make_repo(tmp_path)
    m = Surrogate()
    d = len(FEATURE_NAMES)
    m.mean, m.std, m.weights, m.bias = [0.0] * d, [1.0] * d, [0.0] * d, 0.0
    r = dry_run(repo, _patch_comment(repo), "exit 1", surrogate=m, confidence=0.85)
    assert r.source == "executable" and not r.passed
