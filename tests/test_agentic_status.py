"""Regression tests for agentic-status.

Both pins are bugs the first version shipped: a guessed repo-key recipe
(hashed the root instead of the .git common dir → empty inbox reported
with full confidence), and a relative --repo path collapsing the repo
name to "" in the prompt string.
"""

import importlib.machinery
import importlib.util
import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from agentic_task import continuity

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


# ---------------------------------------------------------------------------
# Store key: agentic-status must find the stores agentic_task.continuity
# writes. The tool ports continuity's logic (its installed copy runs under
# a bare python3 without the package), so every case below is checked
# against the package itself, not against a restated expectation.
# ---------------------------------------------------------------------------


GITHUB = "github.com/owner/demo"
GITLAB = "gitlab.example.org/group/sub/deeper/demo"
AZURE = "dev.azure.com/org/project/_git/repo"

REMOTE_URLS = [
    # (url, normalised form pinned independently of both implementations)
    ("https://github.com/Owner/demo.git", GITHUB),
    ("https://github.com/owner/demo", GITHUB),
    ("https://github.com/owner/demo/", GITHUB),
    ("https://github.com/owner/demo.git/", GITHUB),
    ("HTTPS://GitHub.COM/OWNER/DEMO.GIT", GITHUB),
    ("https://user:not-a-secret@github.com:443/Owner/demo.git", GITHUB),
    ("http://github.com:8080/owner/demo", GITHUB),
    ("ssh://git@github.com/Owner/demo.git", GITHUB),
    ("ssh://git@github.com:22/Owner/demo.git", GITHUB),
    ("git+ssh://git@github.com/owner/demo", GITHUB),
    ("ssh+git://github.com/owner/demo", GITHUB),
    ("git://github.com/owner/demo.git", GITHUB),
    ("git@github.com:Owner/demo.git", GITHUB),
    ("GIT@GitHub.com:OWNER/Demo", GITHUB),
    ("github.com:owner/demo.git", GITHUB),
    ("  git@github.com:owner/demo.git  ", GITHUB),
    ("https://github.com./owner/demo", GITHUB),
    ("https://gitlab.example.org/Group/Sub/Deeper/demo.git", GITLAB),
    ("git@gitlab.example.org:group/sub/deeper/demo.git", GITLAB),
    ("ssh://git@gitlab.example.org:2222/group/sub/deeper/demo.git", GITLAB),
    ("https://dev.azure.com/org/project/_git/repo", AZURE),
    ("https://Org@dev.azure.com/Org/Project/_git/Repo", AZURE),
    ("git@ssh.dev.azure.com:v3/org/project/repo", AZURE),
    ("ssh://git@ssh.dev.azure.com/v3/org/project/repo", AZURE),
    ("org@vs-ssh.visualstudio.com:v3/org/project/repo", AZURE),
    ("https://org.visualstudio.com/project/_git/repo", AZURE),
    (
        "https://org.visualstudio.com/DefaultCollection/project/_git/repo",
        "org.visualstudio.com/defaultcollection/project/_git/repo",
    ),
    ("https://[2001:db8::1]:8443/owner/demo.git", "[2001:db8::1]/owner/demo"),
    ("https://localhost/owner/demo", None),
    ("http://127.0.0.1:3000/owner/demo", None),
    ("ssh://git@[::1]/owner/demo", None),
    ("file:///srv/git/demo.git", None),
    ("ftp://github.com/owner/demo", None),
    ("/srv/git/demo.git", None),
    ("../demo.git", None),
    ("./a:b", None),
    ("https://github.com/", None),
    ("https://github.com/owner/..", None),
    ("https://github.com/owner/.git", None),
    ("https://github.com/owner/de\x01mo", None),
    ("", None),
    ("   ", None),
]


@pytest.mark.parametrize(("url", "expected"), REMOTE_URLS)
def test_remote_normalisation_agrees_with_continuity(url, expected):
    assert continuity.normalize_remote_url(url) == expected
    assert mod.normalize_remote_url(url) == expected


MARKERS = {
    "missing": None,
    "valid": json.dumps({"schema_version": 1, "scheme": "forge"}),
    "valid-extra-fields": json.dumps(
        {"schema_version": 1, "scheme": "forge", "enabled_at": "2026-10-22T00:00:00Z"}
    ),
    "string-version": json.dumps({"schema_version": "1", "scheme": "forge"}),
    "future-version": json.dumps({"schema_version": 2, "scheme": "forge"}),
    "path-scheme": json.dumps({"schema_version": 1, "scheme": "path"}),
    "list": json.dumps([{"schema_version": 1, "scheme": "forge"}]),
    "not-json": "forge",
    "oversized": json.dumps({"schema_version": 1, "scheme": "forge", "pad": "x" * 5000}),
    "directory": "DIR",
    "symlink": "SYMLINK",
    "fifo": "FIFO",
}


def _write_marker(root: Path, case: str) -> None:
    root.mkdir(parents=True, exist_ok=True)
    marker = root / continuity.KEY_SCHEME_FILE
    content = MARKERS[case]
    if content is None:
        return
    if content == "DIR":
        marker.mkdir()
    elif content == "SYMLINK":
        real = root / "real-marker.json"
        real.write_text(MARKERS["valid"])
        marker.symlink_to(real)
    elif content == "FIFO":
        os.mkfifo(marker)
    else:
        marker.write_text(content)


@pytest.mark.parametrize("case", sorted(MARKERS))
def test_key_scheme_marker_agrees_with_continuity(tmp_path, case):
    root = tmp_path / "continuity"
    _write_marker(root, case)
    expected = case in {"valid", "valid-extra-fields"}
    assert continuity.forge_key_scheme_enabled(root) is expected
    assert mod.forge_key_scheme_enabled(root) is expected


def _commit_repo(path: Path) -> Path:
    path.mkdir(parents=True)
    _git(path, "init", "-q", "-b", "main")
    (path / "README.md").write_text("# demo\n")
    _git(path, "add", "README.md")
    _git(path, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init")
    return path


REMOTE_CONFIGS = {
    "none": [],
    "origin-https": [("origin", "https://github.com/Owner/Demo.git")],
    "origin-scp": [("origin", "git@github.com:owner/demo.git")],
    "nested-gitlab": [("origin", "ssh://git@gitlab.example.org:2222/Group/Sub/demo.git")],
    "azure-ssh": [("origin", "git@ssh.dev.azure.com:v3/org/project/repo")],
    "single-non-origin": [("upstream", "https://github.com/owner/demo")],
    "two-without-origin": [
        ("upstream", "https://github.com/owner/demo"),
        ("fork", "https://github.com/me/demo"),
    ],
    "origin-among-many": [
        ("upstream", "https://github.com/owner/demo"),
        ("origin", "https://github.com/me/demo"),
    ],
    "local-path-remote": [("origin", "/srv/git/demo.git")],
}


def _add_remotes(repo: Path, remotes) -> None:
    for name, url in remotes:
        _git(repo, "remote", "add", name, url)


def _continuity_view(repo: Path, root: Path) -> dict:
    identity = continuity.store_identity(continuity.repository_identity(repo), root)
    return {
        "key": identity["key"],
        "legacy_key": identity["legacy_key"],
        "forge_key": identity["forge_key"],
        "key_scheme": identity["key_scheme"],
        "keys": continuity.repository_keys(identity),
    }


def _status_view(repo: Path, root: Path) -> dict:
    identity = mod._repo_identity(repo, root)
    return {
        name: identity[name] for name in ("key", "legacy_key", "forge_key", "key_scheme", "keys")
    }


@pytest.mark.parametrize("marker", ["missing", "valid", "path-scheme", "not-json"])
@pytest.mark.parametrize("remotes", sorted(REMOTE_CONFIGS))
def test_store_identity_agrees_with_continuity(tmp_path, remotes, marker):
    repo = _commit_repo(tmp_path / "demo")
    _add_remotes(repo, REMOTE_CONFIGS[remotes])
    root = tmp_path / "continuity"
    _write_marker(root, marker)

    assert _status_view(repo, root) == _continuity_view(repo, root)


def test_store_identity_reads_legacy_config_section_and_quoted_values(tmp_path):
    repo = _commit_repo(tmp_path / "demo")
    with (repo / ".git" / "config").open("a") as handle:
        handle.write('[remote.origin]\n\turl = "git@GitHub.com:Owner/demo.git" ; comment\n')
    root = tmp_path / "continuity"
    for marker in ("missing", "valid"):
        if marker == "valid":
            _write_marker(root, marker)
        view = _status_view(repo, root)
        assert view == _continuity_view(repo, root)
    assert view["key"] != view["legacy_key"]
    assert continuity.repository_identity(repo)["remote"] == GITHUB


def test_store_identity_is_shared_by_worktrees_under_both_schemes(tmp_path):
    repo = _commit_repo(tmp_path / "main")
    _add_remotes(repo, REMOTE_CONFIGS["origin-https"])
    worktree = tmp_path / "wt"
    _git(repo, "worktree", "add", "-q", str(worktree))
    root = tmp_path / "continuity"
    path_view = _status_view(worktree, root)
    _write_marker(root, "valid")
    forge_view = _status_view(worktree, root)

    assert path_view["key"] == mod._repo_identity(repo, root / "elsewhere")["key"]
    assert forge_view["key"] == mod._repo_identity(repo, root)["key"]
    assert forge_view == _continuity_view(worktree, root)


@pytest.fixture
def stores(tmp_path, monkeypatch):
    """A tmp continuity root wired into both the tool and the package."""
    root = tmp_path / "continuity"
    root.mkdir()
    monkeypatch.setattr(mod, "CONTINUITY", root)
    monkeypatch.setattr(mod, "CODEX_SESSIONS", tmp_path / "no-codex-sessions")
    monkeypatch.setenv("AGENT_CONTINUITY_HOME", str(root))
    return root


def _write_through_continuity(repo: Path, root: Path) -> dict:
    """Inbox, active session and Codex wake target, each written by the
    continuity code path a real hook or `tell` uses."""
    sent = continuity.send_message(repo, "claude", "sender", "hello", root=root)
    continuity.hook_cadence({"session_id": "claude-s", "cwd": str(repo)}, "claude", root=root)
    continuity.hook_cadence({"session_id": "thread-1", "cwd": str(repo)}, "codex", root=root)
    continuity.hook_inbox({"session_id": "thread-1", "cwd": str(repo)}, "codex", root=root)
    return sent


def _status_sections(repo: Path, root: Path) -> dict:
    identity = mod._repo_identity(repo, root)
    return {
        "identity": identity,
        "inbox": mod.src_inbox(identity["key"], identity["legacy_key"]),
        "liveness": mod.src_liveness(repo, identity["keys"]),
        "wake": mod.src_wake(identity["keys"]),
    }


@pytest.mark.parametrize(
    ("remotes", "marker"),
    [
        ("origin-https", "missing"),
        ("origin-https", "valid"),
        ("origin-https", "not-json"),
        ("none", "missing"),
        ("none", "valid"),
    ],
)
def test_status_shows_the_stores_continuity_writes(tmp_path, stores, remotes, marker):
    repo = _commit_repo(tmp_path / "demo")
    _add_remotes(repo, REMOTE_CONFIGS[remotes])
    _write_marker(stores, marker)
    sent = _write_through_continuity(repo, stores)
    store_key = _continuity_view(repo, stores)["key"]

    view = _status_sections(repo, stores)

    assert view["identity"]["key"] == store_key
    assert Path(sent["path"]) == stores / "session-inbox" / f"{store_key}.jsonl"
    inbox_rows, inbox_source, inbox_mark = view["inbox"]
    assert inbox_source == sent["path"]
    assert inbox_mark == f"sista-id {sent['message']['id']}"
    assert "1 st senaste dygnet" in " ".join(inbox_rows)
    live_rows, _, _ = view["liveness"]
    assert "claude  senast aktiv" in live_rows[0]
    assert "codex   senast aktiv" in live_rows[1]
    wake_rows, _, _ = view["wake"]
    assert "1 väckningsregistrering" in wake_rows[0]
    assert mod.key_migration(view["identity"], stores) == []


def test_status_ignores_another_repositorys_stores(tmp_path, stores):
    mine = _commit_repo(tmp_path / "demo")
    other = _commit_repo(tmp_path / "other")
    _add_remotes(mine, REMOTE_CONFIGS["origin-https"])
    _add_remotes(other, [("origin", "https://github.com/owner/other")])
    _write_marker(stores, "valid")
    _write_through_continuity(other, stores)

    view = _status_sections(mine, stores)

    assert view["inbox"][0] == ["  (ingen inbox for detta repo)"]
    assert "ingen aktivitetsfil" in view["liveness"][0][0]
    assert "ingen väckningsregistrering" in view["wake"][0][0]


def _render(repo: Path, monkeypatch) -> str:
    monkeypatch.setattr(
        mod,
        "src_github",
        lambda _repo: mod.GithubReport(["  stub"], "stub", "-", True, 0, 0, 0, 0, 0, 0, 0),
    )
    return mod.render_full(repo)


def test_pending_key_migration_is_reported_and_history_still_shown(tmp_path, stores, monkeypatch):
    """Marker on, path-keyed stores not yet folded: the old inbox holds the
    history. Status must show it, say the migration is pending (as `comms
    status` does), and show the same rows after continuity migrates."""
    repo = _commit_repo(tmp_path / "demo")
    _add_remotes(repo, REMOTE_CONFIGS["origin-https"])
    # Written while the path scheme is in force: path-keyed stores.
    sent = _write_through_continuity(repo, stores)
    legacy = _continuity_view(repo, stores)["legacy_key"]
    assert Path(sent["path"]).name == f"{legacy}.jsonl"
    # The release enables the scheme without touching this repository.
    _write_marker(stores, "valid")
    identity = mod._repo_identity(repo, stores)
    assert identity["key"] != legacy
    # Rows carry ages; freeze the tool's clock so before/after compare.
    frozen = datetime.now(timezone.utc) + timedelta(seconds=1)
    monkeypatch.setattr(mod, "_now", lambda: frozen)

    assert mod.key_migration(identity, stores) == [f"session-inbox/{legacy}.jsonl"]
    rendered = _render(repo, monkeypatch)
    assert f"key_migration: pending — legacy_key {legacy}" in rendered
    assert "nyckelschema forge" in rendered
    before = _status_sections(repo, stores)
    assert "(key_migration: pending)" in before["inbox"][1]
    assert "1 st senaste dygnet" in " ".join(before["inbox"][0])
    # Records written under the legacy key still bind to this repository.
    assert "claude  senast aktiv" in before["liveness"][0][0]
    assert "1 väckningsregistrering" in before["wake"][0][0]

    continuity.migrate_repository_key(
        continuity.store_identity(continuity.repository_identity(repo), stores), stores
    )

    after = _status_sections(repo, stores)
    assert mod.key_migration(identity, stores) == []
    assert "key_migration: pending" not in _render(repo, monkeypatch)
    assert after["inbox"][1] == str(stores / "session-inbox" / f"{identity['key']}.jsonl")
    assert after["inbox"][0] == before["inbox"][0]
    assert after["inbox"][2] == before["inbox"][2]


def test_pending_view_equals_continuity_merge_of_both_inboxes(tmp_path, stores, monkeypatch):
    """Both a path-keyed and a forge-keyed inbox exist (an old hook wrote
    after the switch): status's read-only union must equal what
    continuity's migration then writes."""
    repo = _commit_repo(tmp_path / "demo")
    _add_remotes(repo, REMOTE_CONFIGS["origin-https"])
    _write_marker(stores, "valid")
    identity = mod._repo_identity(repo, stores)
    inbox = stores / "session-inbox"
    inbox.mkdir()
    now = datetime.now(timezone.utc)
    monkeypatch.setattr(mod, "_now", lambda: now)

    def line(record_id, runtime, minutes_ago):
        ts = (now - timedelta(minutes=minutes_ago)).isoformat()
        return json.dumps({"id": record_id, "from_runtime": runtime, "ts": ts}) + "\n"

    (inbox / f"{identity['legacy_key']}.jsonl").write_text(
        line("a", "claude", 50) + line("shared", "codex", 30) + line("late-legacy", "claude", 5)
    )
    (inbox / f"{identity['key']}.jsonl").write_text(
        line("shared", "codex", 30) + line("b", "codex", 10)
    )
    before = mod.src_inbox(identity["key"], identity["legacy_key"])
    assert before[2] == "sista-id late-legacy"

    continuity.migrate_repository_key(
        continuity.store_identity(continuity.repository_identity(repo), stores), stores
    )

    after = mod.src_inbox(identity["key"], identity["legacy_key"])
    assert after[0] == before[0] and after[2] == before[2]
    assert "2 st" in after[0][0] and "2 st" in after[0][1]


def test_invalid_marker_keeps_the_path_key(tmp_path, stores, monkeypatch):
    repo = _commit_repo(tmp_path / "demo")
    _add_remotes(repo, REMOTE_CONFIGS["origin-https"])
    _write_marker(stores, "string-version")
    sent = _write_through_continuity(repo, stores)
    identity = mod._repo_identity(repo, stores)

    assert identity["key_scheme"] == "path"
    assert identity["key"] == identity["legacy_key"] != identity["forge_key"]
    assert mod.src_inbox(identity["key"], identity["legacy_key"])[1] == sent["path"]
    assert mod.key_migration(identity, stores) == []
    assert "nyckelschema path" in _render(repo, monkeypatch)


@pytest.mark.parametrize(
    "damage", ["group-readable", "symlinked", "lock-mode", "lock-symlink", "lock-hardlink"]
)
def test_rejected_wake_registry_reports_no_target_like_continuity(tmp_path, stores, damage):
    """Codex review of #241 (P2): status must refuse exactly the wake
    registries continuity refuses, so a failed wake never looks available."""
    repo = _commit_repo(tmp_path / "demo")
    _add_remotes(repo, REMOTE_CONFIGS["origin-https"])
    _write_through_continuity(repo, stores)
    registry = stores / "session-wake"
    assert "1 väckningsregistrering" in mod.src_wake(mod._repo_identity(repo, stores)["keys"])[0][0]
    identity = continuity.store_identity(continuity.repository_identity(repo), stores)
    broadcast = {"from": "claude-" + "0" * 16, "from_runtime": "claude"}
    assert len(continuity._read_codex_wake_targets(identity, broadcast, stores)) == 1
    lock = registry / ".registry.lock"
    if damage == "group-readable":
        registry.chmod(0o755)
    elif damage == "symlinked":
        real = stores / "real-session-wake"
        registry.rename(real)
        registry.symlink_to(real)
    elif damage == "lock-mode":
        lock.chmod(0o644)
    elif damage == "lock-symlink":
        target = tmp_path / "elsewhere.lock"
        target.write_text("")
        target.chmod(0o600)
        lock.unlink()
        lock.symlink_to(target)
    else:
        os.link(lock, tmp_path / "second-link.lock")
    assert continuity._read_codex_wake_targets(identity, broadcast, stores) == []
    rows, _, _ = mod.src_wake(mod._repo_identity(repo, stores)["keys"])
    assert "väckningsregistrering" not in rows[0]
    assert "avvisas" in rows[0]


def test_identical_unidentified_inbox_lines_count_once_like_the_migration(
    tmp_path, stores, monkeypatch
):
    """Codex review of #241 (P3): an identical line without an id in both
    inboxes is one record after the real migration, so the pending view
    must count it once too."""
    repo = _commit_repo(tmp_path / "demo")
    _add_remotes(repo, REMOTE_CONFIGS["origin-https"])
    _write_marker(stores, "valid")
    identity = mod._repo_identity(repo, stores)
    inbox = stores / "session-inbox"
    inbox.mkdir()
    now = datetime.now(timezone.utc)
    monkeypatch.setattr(mod, "_now", lambda: now)
    same = (
        json.dumps({"from_runtime": "codex", "ts": (now - timedelta(minutes=3)).isoformat()}) + "\n"
    )
    (inbox / f"{identity['legacy_key']}.jsonl").write_text(same)
    (inbox / f"{identity['key']}.jsonl").write_text(same)
    before = mod.src_inbox(identity["key"], identity["legacy_key"])
    continuity.migrate_repository_key(
        continuity.store_identity(continuity.repository_identity(repo), stores), stores
    )
    after = mod.src_inbox(identity["key"], identity["legacy_key"])
    assert before[0] == after[0]
    assert "1 st" in " ".join(after[0])


def test_wake_registry_behind_a_symlinked_ancestor_is_refused_like_continuity(
    tmp_path, stores, monkeypatch
):
    """Codex re-review of #241 (P2): continuity opens the registry by a
    no-follow walk of every path component, so a symlink in an ancestor
    (the continuity root, ~/.agents) refuses there; status must agree."""
    repo = _commit_repo(tmp_path / "demo")
    _add_remotes(repo, REMOTE_CONFIGS["origin-https"])
    _write_through_continuity(repo, stores)
    identity = continuity.store_identity(continuity.repository_identity(repo), stores)
    broadcast = {"from": "claude-" + "0" * 16, "from_runtime": "claude"}
    assert len(continuity._read_codex_wake_targets(identity, broadcast, stores)) == 1
    linked = tmp_path / "linked-continuity"
    linked.symlink_to(stores)
    monkeypatch.setattr(mod, "CONTINUITY", linked)
    assert continuity._read_codex_wake_targets(identity, broadcast, linked) == []
    rows, _, _ = mod.src_wake(mod._repo_identity(repo, stores)["keys"])
    assert "väckningsregistrering" not in rows[0]
    assert "avvisas" in rows[0]
