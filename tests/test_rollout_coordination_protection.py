from __future__ import annotations

import ast
import hashlib
import importlib.util
import json
import os
import shlex
import signal
import stat
import subprocess
import sys
import time
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path

import pytest

from agentic_task import installer as installer_module
from tests import test_installer_receipt_recovery as recovery
from tests.test_installer_receipt_recovery import placeholder_install as placeholder_install


SCRIPT = Path(__file__).resolve().parents[1] / "scripts/rollout_coordination_protection.py"
SPEC = importlib.util.spec_from_file_location("coordination_rollout_one", SCRIPT)
assert SPEC is not None and SPEC.loader is not None
rollout = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = rollout
SPEC.loader.exec_module(rollout)

pytestmark = pytest.mark.usefixtures("portable_rollout_runtime")


@pytest.fixture(autouse=True)
def _bound_rollout_attribution(monkeypatch: pytest.MonkeyPatch) -> None:
    """Bind a runtime identity so tests exercising git do not fail unbound.

    Tests that assert the unbound behaviour override this explicitly.
    """
    monkeypatch.setattr(
        rollout,
        "_ROLLOUT_ATTRIBUTION",
        ("claude-agent", "noreply@anthropic.com", "Claude Opus 5"),
    )


def init_repository(repo: Path) -> str:
    subprocess.run(["/usr/bin/git", "init", "-q", "-b", "main", repo], check=True)
    subprocess.run(
        ["/usr/bin/git", "-C", repo, "config", "user.name", "Rollout Test"],
        check=True,
    )
    subprocess.run(
        [
            "/usr/bin/git",
            "-C",
            repo,
            "config",
            "user.email",
            "test@example.invalid",
        ],
        check=True,
    )
    (repo / "base.txt").write_text("base\n", encoding="utf-8")
    subprocess.run(["/usr/bin/git", "-C", repo, "add", "base.txt"], check=True)
    subprocess.run(["/usr/bin/git", "-C", repo, "commit", "-q", "-m", "base"], check=True)
    return subprocess.run(
        ["/usr/bin/git", "-C", repo, "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def write_managed_files(repo: Path, *, agents: str) -> dict[str, str]:
    content: dict[str, bytes] = {}
    for relative in sorted(rollout.ALLOWED_PATHS):
        value = agents.encode() if relative == "AGENTS.md" else f"{relative}\n".encode()
        path = repo / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(value)
        content[relative] = value
    return {relative: hashlib.sha256(value).hexdigest() for relative, value in content.items()}


def managed_content_sha256(repo: Path) -> dict[str, str]:
    return {
        relative: hashlib.sha256((repo / relative).read_bytes()).hexdigest()
        for relative in sorted(rollout.ALLOWED_PATHS)
    }


def test_command_environment_scrubs_inherited_git_and_prompt_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GIT_DIR", "/tmp/escape.git")
    monkeypatch.setenv("GIT_WORK_TREE", "/tmp/escape")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "9")
    monkeypatch.setenv("SSH_ASKPASS", "/tmp/prompt")
    hostile_environment = {
        "PYTHONPATH": "/tmp/python-shadow",
        "PYTHONHOME": "/tmp/python-home",
        "DYLD_INSERT_LIBRARIES": "/tmp/dyld.dylib",
        "LD_PRELOAD": "/tmp/preload.so",
        "BASH_ENV": "/tmp/bash-env",
        "ENV": "/tmp/sh-env",
        "HTTPS_PROXY": "https://proxy.invalid",
        "SSL_CERT_FILE": "/tmp/attacker-ca.pem",
    }
    for key, value in hostile_environment.items():
        monkeypatch.setenv(key, value)

    environment = rollout.command_environment()

    assert environment["GIT_TERMINAL_PROMPT"] == "0"
    assert environment["GIT_CONFIG_NOSYSTEM"] == "1"
    assert environment["GIT_CONFIG_GLOBAL"] == "/dev/null"
    assert environment["GIT_NO_REPLACE_OBJECTS"] == "1"
    assert environment["GIT_NO_LAZY_FETCH"] == "1"
    assert environment["GIT_AUTHOR_NAME"] == "claude-agent"
    assert environment["GIT_AUTHOR_EMAIL"] == "noreply@anthropic.com"
    assert environment["GIT_COMMITTER_NAME"] == environment["GIT_AUTHOR_NAME"]
    assert environment["GIT_COMMITTER_EMAIL"] == environment["GIT_AUTHOR_EMAIL"]
    assert environment["GIT_SSH_COMMAND"].startswith("/usr/bin/ssh -F /dev/null")
    assert environment["PATH"] == "/usr/bin:/bin:/usr/sbin:/sbin"
    assert "GIT_DIR" not in environment
    assert "GIT_WORK_TREE" not in environment
    assert "SSH_ASKPASS" not in environment
    assert hostile_environment.keys().isdisjoint(environment)
    assignments = rollout.SAFE_GIT_CONFIG[1::2]
    assert environment["GIT_CONFIG_COUNT"] == str(len(assignments))
    assert [
        f"{environment[f'GIT_CONFIG_KEY_{index}']}={environment[f'GIT_CONFIG_VALUE_{index}']}"
        for index in range(len(assignments))
    ] == list(assignments)


def test_pinned_installer_cannot_be_shadowed_by_inherited_pythonpath(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    base = init_repository(repo)
    shadow_root = tmp_path / "shadow"
    shadow_package = shadow_root / "agentic_task"
    shadow_package.mkdir(parents=True)
    marker = tmp_path / "shadow-imported"
    (shadow_package / "__init__.py").write_text("", encoding="utf-8")
    (shadow_package / "installer.py").write_text(
        f"from pathlib import Path\nPath({str(marker)!r}).write_text('unsafe')\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("PYTHONPATH", str(shadow_root))

    with rollout.pinned_installer() as installer:
        payload = rollout.json_command(
            installer,
            "init",
            repo,
            "--json",
            cwd=repo,
            attribute_source=base,
        )

    assert payload["status"] == "planned"
    assert not marker.exists()


def test_operator_shebang_enforces_isolated_python_startup(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    marker = tmp_path / "argparse-shadowed"
    (tmp_path / "argparse.py").write_text(
        f"from pathlib import Path\nPath({str(marker)!r}).write_text('unsafe')\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))

    isolated = subprocess.run(
        [SCRIPT, "--help"],
        check=False,
        capture_output=True,
        text=True,
    )
    assert not marker.exists()
    nonisolated = subprocess.run(
        [sys.executable, SCRIPT, "--help"],
        check=False,
        capture_output=True,
        text=True,
    )

    assert SCRIPT.read_text().splitlines()[0] == "#!/usr/bin/python3 -I"
    assert isolated.returncode == 0
    assert not marker.exists()
    assert nonisolated.returncode == 2
    assert "must run via /usr/bin/python3 -I" in nonisolated.stdout


def test_pinned_installer_runs_from_held_descriptor(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    base = init_repository(repo)
    with rollout.pinned_installer() as installer:
        rollout.validate_installer_binding(installer)
        payload = rollout.json_command(
            installer,
            "init",
            repo,
            "--json",
            cwd=repo,
            attribute_source=base,
        )
        rollout.validate_installer_binding(installer)

    assert payload["status"] == "planned"
    assert payload["trusted_receipt_path"] == str(
        rollout.expected_installer_receipt(repo / ".git", repo)
    )
    assert len(str(payload["trusted_receipt_sha256"])) == 64


def test_pinned_runner_recovers_stale_receipt_and_preserves_repeat(
    monkeypatch: pytest.MonkeyPatch,
    placeholder_install: recovery.PlaceholderInstall,
) -> None:
    """Use actual v4 recovery, held archive and child; fixture pins are source-only."""
    install = placeholder_install
    stale = recovery._write_stale_receipt(install)
    plan = installer_module.plan_init(install.repo)
    trusted = [change for change in plan.changes if change.scope == "trusted"]
    assert len(trusted) == 2
    expected = next(
        change for change in trusted if change.path == installer_module._receipt_path(plan.repo)
    )
    assert expected.after is not None
    source = SCRIPT.parents[1] / "src/agentic_task"
    monkeypatch.setattr(rollout, "INSTALLER_SOURCE_ROOT", source)
    monkeypatch.setattr(rollout, "PINNED_INSTALLER_VERSION", "4")
    monkeypatch.setattr(
        rollout,
        "PINNED_INSTALLER_FILES",
        {
            name: hashlib.sha256((source.parent / name).read_bytes()).hexdigest()
            for name in rollout.PINNED_INSTALLER_FILES
        },
    )
    base = recovery._git(install.repo, "rev-parse", "HEAD").strip()

    with rollout.pinned_installer() as binding:
        applied = rollout.json_command(
            binding,
            "init",
            install.repo,
            "--apply",
            "--json",
            cwd=install.repo,
            attribute_source=base,
        )
        repeated = rollout.json_command(
            binding,
            "init",
            install.repo,
            "--apply",
            "--json",
            cwd=install.repo,
            attribute_source=base,
        )

    assert applied["status"] == "applied"
    assert repeated["status"] == "unchanged"
    for payload in (applied, repeated):
        assert payload["trusted_receipt_path"] == str(install.receipt)
        assert payload["trusted_receipt_sha256"] == hashlib.sha256(expected.after).hexdigest()
    assert install.receipt.read_bytes() == expected.after
    assert recovery._superseded_path(install, stale).read_bytes() == stale
    assert stat.S_IMODE(install.receipt.stat().st_mode) == 0o600


@pytest.mark.parametrize(
    "malformation",
    [
        "missing",
        "empty-planned",
        "superseded-only",
        "wrong-scope",
        "duplicate",
        "duplicate-deletion",
        "deletion",
    ],
)
def test_pinned_runner_refuses_missing_or_duplicate_exact_receipt_before_apply(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    placeholder_install: recovery.PlaceholderInstall,
    malformation: str,
) -> None:
    """An existing readable stale receipt cannot rescue a malformed changed plan."""
    install = placeholder_install
    stale = recovery._write_stale_receipt(install)
    plan = installer_module.plan_init(install.repo)
    expected_path = installer_module._receipt_path(plan.repo)
    receipt = next(
        change
        for change in plan.changes
        if change.scope == "trusted" and change.path == expected_path
    )
    superseded = next(
        change
        for change in plan.changes
        if change.scope == "trusted" and change.path != expected_path
    )
    changes = {
        "missing": tuple(change for change in plan.changes if change.scope == "repo"),
        "empty-planned": (),
        "superseded-only": (superseded,),
        "wrong-scope": (replace(receipt, scope="repo"),),
        "duplicate": (receipt, receipt),
        "duplicate-deletion": (receipt, replace(receipt, after=None)),
        "deletion": (replace(receipt, after=None),),
    }[malformation]
    malformed = replace(plan, changes=changes)
    applied = []
    monkeypatch.setattr(installer_module, "plan_init", lambda *_args: malformed)
    monkeypatch.setattr(
        installer_module,
        "apply_plan",
        lambda candidate: applied.append(candidate) or candidate.result(applied=True),
    )
    monkeypatch.setattr(sys, "path", sys.path.copy())
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "pinned-runner",
            str(install.repo / "unused-archive"),
            "init",
            str(install.repo),
            "--apply",
            "--json",
        ],
    )

    with pytest.raises(SystemExit) as refused:
        exec(compile(rollout.INSTALLER_RUNNER, "<actual-pinned-installer-runner>", "exec"), {})

    assert refused.value.code == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload == {"status": "error", "error": "ambiguous trusted receipt plan"}
    assert applied == []
    assert install.receipt.read_bytes() == stale
    assert not recovery._superseded_path(install, stale).exists()


def test_unsealed_python_runtime_is_rejected(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    fake_python = tmp_path / "python3"
    fake_python.write_text("not trusted\n", encoding="utf-8")
    monkeypatch.setattr(rollout, "SYSTEM_PYTHON", fake_python)

    with pytest.raises(rollout.RolloutError, match="system Python runtime path"):
        rollout.validate_sealed_system_runtime()


def test_pinned_installer_source_digest_mismatch_is_rejected(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    package = tmp_path / "agentic_task"
    package.mkdir()
    (package / "__init__.py").write_text("changed\n", encoding="utf-8")
    monkeypatch.setattr(rollout, "INSTALLER_SOURCE_ROOT", package)
    monkeypatch.setattr(
        rollout,
        "PINNED_INSTALLER_FILES",
        {"agentic_task/__init__.py": "0" * 64},
    )

    with pytest.raises(rollout.RolloutError, match="source changed"):
        rollout.installer_source_bytes()


def test_safe_git_configuration_disables_execution_sinks() -> None:
    joined = "\n".join(rollout.SAFE_GIT_CONFIG)
    assert "core.hooksPath=/dev/null" in joined
    assert "core.fsmonitor=false" in joined
    assert "diff.external=" in joined
    assert "interactive.diffFilter=" in joined
    assert "commit.gpgsign=false" in joined
    assert "credential.helper=" in joined
    assert "protocol.ext.allow=never" in joined
    assert "core.gitProxy=none" in joined
    assert "commit.cleanup=verbatim" in joined
    assert "i18n.commitEncoding=UTF-8" in joined
    assert "http.sslVerify=true" in joined
    assert "http.proxy=" in joined
    assert "core.alternateRefsCommand=" in joined


@pytest.mark.parametrize(
    "url",
    [
        "ext::sh -c bad",
        "hg::https://example.invalid/repo",
        "https://token@example.invalid/repo.git",
        "https://user:password@example.invalid/repo.git",
        "ssh://user:password@example.invalid/repo.git",
        "https://example.invalid/repo.git\nmalformed",
    ],
)
def test_unsafe_remote_urls_are_rejected(url: str) -> None:
    with pytest.raises(rollout.RolloutError):
        rollout.validate_remote_url(url)


@pytest.mark.parametrize(
    "url",
    [
        "https://github.com/example/repo.git",
        "git@github.com:example/repo.git",
        "ssh://git@github.com/example/repo.git",
        "file:///private/tmp/repo.git",
        "/private/tmp/repo.git",
    ],
)
def test_standard_remote_urls_are_accepted(url: str, tmp_path: Path) -> None:
    if url.startswith("/private/tmp"):
        local = tmp_path / "repo.git"
        local.mkdir()
        url = str(local)
    rollout.validate_remote_url(url)


def test_invalid_absolute_origin_does_not_leak_its_path(tmp_path: Path) -> None:
    secret = tmp_path / "origin-token-super-secret.git"

    with pytest.raises(rollout.RolloutError) as captured:
        rollout.validate_remote_url(str(secret))

    assert str(secret) not in str(captured.value)
    assert str(captured.value) == "local origin path is invalid"


def test_redaction_removes_credentials_and_tokens() -> None:
    value = (
        "https://user:pass@example.invalid/x token=secret "
        "ssh://user:pass@example.invalid/y Bearer abc123 "
        "ghp_abcdefghijklmnopqrstuvwxyz"
    )
    redacted = rollout.redact(value)
    assert "user:pass" not in redacted
    assert "secret" not in redacted
    assert "abc123" not in redacted
    assert "ghp_" not in redacted


def test_active_url_rewrite_is_rejected_in_real_repository(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    subprocess.run(["/usr/bin/git", "init", "-q", repo], check=True)
    subprocess.run(
        [
            "/usr/bin/git",
            "-C",
            repo,
            "config",
            "remote.origin.url",
            "https://trusted.invalid/repo.git",
        ],
        check=True,
    )
    subprocess.run(
        [
            "/usr/bin/git",
            "-C",
            repo,
            "config",
            "url.file:///private/tmp/attacker/.insteadOf",
            "https://trusted.invalid/",
        ],
        check=True,
    )

    with pytest.raises(rollout.RolloutError, match="rewrite"):
        rollout.raw_origin_url(repo)


def test_url_scoped_http_override_is_rejected_with_real_git_wrapper(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    url = "https://trusted.invalid/repo.git"
    subprocess.run(["/usr/bin/git", "init", "-q", repo], check=True)
    subprocess.run(
        [
            "/usr/bin/git",
            "-C",
            repo,
            "config",
            "http.https://trusted.invalid/.sslVerify",
            "false",
        ],
        check=True,
    )
    effective = rollout.text(
        rollout.git(repo, "config", "--get-urlmatch", "http.sslVerify", url)
    ).strip()
    assert effective == "false"

    with pytest.raises(rollout.RolloutError, match="HTTP transport"):
        rollout.reject_transport_overrides(repo)


def test_linked_worktree_conditional_filter_is_rejected_without_execution(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    base = init_repository(repo)
    worktree = tmp_path / "linked-filter-target"
    marker = tmp_path / "filter-executed"
    external_attributes = tmp_path / "hostile.attributes"
    external_attributes.write_text("* filter=attack\n", encoding="utf-8")
    included_config = tmp_path / "linked-only.config"
    included_config.write_text(
        "[core]\n"
        f"\tattributesFile = {external_attributes}\n"
        '[filter "attack"]\n'
        f"\tclean = /usr/bin/touch {marker}\n"
        f"\tsmudge = /usr/bin/touch {marker}\n"
        f"\tprocess = /usr/bin/touch {marker}\n",
        encoding="utf-8",
    )
    subprocess.run(
        [
            "/usr/bin/git",
            "-C",
            repo,
            "config",
            "--add",
            f"includeIf.gitdir:**/worktrees/{worktree.name}.path",
            str(included_config),
        ],
        check=True,
    )

    rollout.assert_no_checkout_filters(repo, base)
    with pytest.raises(rollout.RolloutError, match="filter drivers"):
        rollout.reconcile_worktree_creation(
            repo,
            worktree,
            repo / ".git",
            base,
        )

    configured = rollout.text(
        rollout.git(worktree, "config", "--get", "filter.attack.clean")
    ).strip()
    assert configured == f"/usr/bin/touch {marker}"
    assert not marker.exists()


def test_alternate_refs_command_cannot_execute_during_real_fetch(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    remote = tmp_path / "remote.git"
    target = tmp_path / "target"
    marker = tmp_path / "alternate-command-ran"
    subprocess.run(["/usr/bin/git", "init", "-q", "-b", "main", source], check=True)
    subprocess.run(
        ["/usr/bin/git", "-C", source, "config", "user.name", "Rollout Test"],
        check=True,
    )
    subprocess.run(
        ["/usr/bin/git", "-C", source, "config", "user.email", "test@example.invalid"],
        check=True,
    )
    (source / "tracked.txt").write_text("tracked\n", encoding="utf-8")
    subprocess.run(["/usr/bin/git", "-C", source, "add", "tracked.txt"], check=True)
    subprocess.run(["/usr/bin/git", "-C", source, "commit", "-q", "-m", "base"], check=True)
    commit = subprocess.run(
        ["/usr/bin/git", "-C", source, "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    subprocess.run(["/usr/bin/git", "clone", "-q", "--bare", source, remote], check=True)
    subprocess.run(["/usr/bin/git", "init", "-q", target], check=True)
    alternates = target / ".git/objects/info/alternates"
    alternates.parent.mkdir(parents=True, exist_ok=True)
    alternates.write_text(f"{remote / 'objects'}\n", encoding="utf-8")
    command = f"/usr/bin/touch {shlex.quote(str(marker))}; /bin/echo {commit}"
    subprocess.run(
        [
            "/usr/bin/git",
            "-C",
            target,
            "config",
            "core.alternateRefsCommand",
            command,
        ],
        check=True,
    )

    rollout.git(
        target,
        "fetch",
        "--no-tags",
        "--no-write-fetch-head",
        "--recurse-submodules=no",
        "--no-auto-maintenance",
        str(remote),
        "refs/heads/main:refs/remotes/origin/main",
    )

    assert not marker.exists()
    with pytest.raises(rollout.RolloutError, match="alternates"):
        rollout.materialize_base(
            target,
            rollout.BaseSpec("main", "main", None, None, None),
        )


def test_partial_clone_is_completed_before_base_is_frozen(tmp_path: Path) -> None:
    source = tmp_path / "source"
    remote = tmp_path / "remote.git"
    partial = tmp_path / "partial"
    subprocess.run(["/usr/bin/git", "init", "-q", "-b", "main", source], check=True)
    subprocess.run(
        ["/usr/bin/git", "-C", source, "config", "user.name", "Rollout Test"],
        check=True,
    )
    subprocess.run(
        ["/usr/bin/git", "-C", source, "config", "user.email", "test@example.invalid"],
        check=True,
    )
    (source / "payload.bin").write_bytes(b"partial-clone-payload" * 4096)
    subprocess.run(["/usr/bin/git", "-C", source, "add", "payload.bin"], check=True)
    subprocess.run(["/usr/bin/git", "-C", source, "commit", "-q", "-m", "base"], check=True)
    subprocess.run(["/usr/bin/git", "clone", "-q", "--bare", source, remote], check=True)
    subprocess.run(
        ["/usr/bin/git", "-C", remote, "config", "uploadpack.allowFilter", "true"],
        check=True,
    )
    subprocess.run(
        [
            "/usr/bin/git",
            "clone",
            "-q",
            "--no-checkout",
            "--filter=blob:none",
            f"file://{remote}",
            partial,
        ],
        check=True,
    )
    initial = subprocess.run(
        ["/usr/bin/git", "-C", partial, "rev-parse", "origin/main"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    assert rollout.missing_reachable_objects(partial, initial)

    spec = rollout.discover_base(partial)
    base_sha = rollout.materialize_base(partial, spec)

    assert rollout.missing_reachable_objects(partial, base_sha) == []


def test_shallow_repository_is_rejected_even_when_missing_report_is_empty(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    remote = tmp_path / "remote.git"
    shallow = tmp_path / "shallow"
    subprocess.run(["/usr/bin/git", "init", "-q", "-b", "main", source], check=True)
    subprocess.run(
        ["/usr/bin/git", "-C", source, "config", "user.name", "Rollout Test"],
        check=True,
    )
    subprocess.run(
        ["/usr/bin/git", "-C", source, "config", "user.email", "test@example.invalid"],
        check=True,
    )
    tracked = source / "tracked.txt"
    for index in range(2):
        tracked.write_text(f"commit-{index}\n", encoding="utf-8")
        subprocess.run(["/usr/bin/git", "-C", source, "add", "tracked.txt"], check=True)
        subprocess.run(
            ["/usr/bin/git", "-C", source, "commit", "-q", "-m", f"commit {index}"],
            check=True,
        )
    subprocess.run(["/usr/bin/git", "clone", "-q", "--bare", source, remote], check=True)
    subprocess.run(
        [
            "/usr/bin/git",
            "clone",
            "-q",
            "--depth=1",
            "--no-checkout",
            f"file://{remote}",
            shallow,
        ],
        check=True,
    )
    head = subprocess.run(
        ["/usr/bin/git", "-C", shallow, "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    assert rollout.missing_reachable_objects(shallow, head) == []

    with pytest.raises(rollout.RolloutError, match="shallow"):
        rollout.validate_frozen_base(shallow, head)


def test_remote_default_branch_is_always_queried(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    calls: list[tuple[str, ...]] = []
    remote_url = "ssh://git@example.invalid/repo.git"
    monkeypatch.setattr(rollout, "raw_origin_url", lambda _repo: remote_url)

    def fake_git(_repo: Path, *arguments: str, **_kwargs: object) -> object:
        calls.append(arguments)
        if arguments[0] == "ls-remote":
            return rollout.CommandResult(
                0,
                f"ref: refs/heads/current\tHEAD\n{'c' * 40}\tHEAD\n",
                "",
            )
        return rollout.CommandResult(0, "", "")

    monkeypatch.setattr(rollout, "git", fake_git)

    spec = rollout.discover_base(tmp_path)

    assert spec.branch_name == "current"
    assert ("ls-remote", "--symref", remote_url, "HEAD") in calls
    assert all(arguments[0] != "symbolic-ref" for arguments in calls)


def test_explicit_local_base_ignores_configured_origin(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    original = init_repository(repo)
    subprocess.run(
        [
            "/usr/bin/git",
            "-C",
            repo,
            "remote",
            "add",
            "origin",
            "ssh://unreachable.example.invalid/private.git",
        ],
        check=True,
    )
    monkeypatch.setattr(
        rollout,
        "raw_origin_url",
        lambda _repo: pytest.fail("explicit local mode must not inspect origin"),
    )

    spec = rollout.discover_base(repo, local_base=True)

    assert spec == rollout.BaseSpec("main", "main", None, None, original)
    assert rollout.materialize_base(repo, spec) == original


def test_explicit_local_base_requires_main(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    subprocess.run(["/usr/bin/git", "init", "-q", "-b", "master", repo], check=True)
    subprocess.run(
        ["/usr/bin/git", "-C", repo, "config", "user.name", "Rollout Test"],
        check=True,
    )
    subprocess.run(
        ["/usr/bin/git", "-C", repo, "config", "user.email", "test@example.invalid"],
        check=True,
    )
    tracked = repo / "base.txt"
    tracked.write_text("base\n", encoding="utf-8")
    subprocess.run(["/usr/bin/git", "-C", repo, "add", "base.txt"], check=True)
    subprocess.run(["/usr/bin/git", "-C", repo, "commit", "-q", "-m", "base"], check=True)

    with pytest.raises(rollout.RolloutError, match="requires refs/heads/main"):
        rollout.discover_base(repo, local_base=True)


def test_local_base_is_bound_before_materialization(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    original = init_repository(repo)
    spec = rollout.discover_base(repo)
    assert spec.advertised_sha == original

    (repo / "base.txt").write_text("moved\n", encoding="utf-8")
    subprocess.run(
        ["/usr/bin/git", "-C", repo, "commit", "-q", "-am", "move base"],
        check=True,
    )

    with pytest.raises(rollout.RolloutError, match="changed before"):
        rollout.materialize_base(repo, spec)


def test_local_base_uses_exact_branch_when_tag_name_collides(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    tag_target = init_repository(repo)
    subprocess.run(
        ["/usr/bin/git", "-C", repo, "tag", "main", tag_target],
        check=True,
    )
    (repo / "base.txt").write_text("branch moved\n", encoding="utf-8")
    subprocess.run(
        ["/usr/bin/git", "-C", repo, "commit", "-q", "-am", "advance branch"],
        check=True,
    )
    branch_target = subprocess.run(
        ["/usr/bin/git", "-C", repo, "rev-parse", "refs/heads/main"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    assert branch_target != tag_target

    spec = rollout.discover_base(repo)

    assert spec.advertised_sha == branch_target
    assert rollout.materialize_base(repo, spec) == branch_target


def test_remote_head_change_between_discovery_and_fetch_is_rejected(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    remote = tmp_path / "remote.git"
    target = tmp_path / "target"
    subprocess.run(["/usr/bin/git", "init", "-q", "-b", "main", source], check=True)
    subprocess.run(
        ["/usr/bin/git", "-C", source, "config", "user.name", "Rollout Test"],
        check=True,
    )
    subprocess.run(
        ["/usr/bin/git", "-C", source, "config", "user.email", "test@example.invalid"],
        check=True,
    )
    tracked = source / "tracked.txt"
    tracked.write_text("main\n", encoding="utf-8")
    subprocess.run(["/usr/bin/git", "-C", source, "add", "tracked.txt"], check=True)
    subprocess.run(["/usr/bin/git", "-C", source, "commit", "-q", "-m", "main"], check=True)
    subprocess.run(
        ["/usr/bin/git", "-C", source, "switch", "-q", "-c", "replacement"],
        check=True,
    )
    tracked.write_text("replacement\n", encoding="utf-8")
    subprocess.run(["/usr/bin/git", "-C", source, "commit", "-q", "-am", "replacement"], check=True)
    subprocess.run(["/usr/bin/git", "-C", source, "switch", "-q", "main"], check=True)
    subprocess.run(["/usr/bin/git", "clone", "-q", "--bare", source, remote], check=True)
    subprocess.run(
        [
            "/usr/bin/git",
            "--git-dir",
            remote,
            "symbolic-ref",
            "HEAD",
            "refs/heads/main",
        ],
        check=True,
    )
    subprocess.run(["/usr/bin/git", "clone", "-q", "--no-checkout", remote, target], check=True)
    spec = rollout.discover_base(target)
    subprocess.run(
        [
            "/usr/bin/git",
            "--git-dir",
            remote,
            "symbolic-ref",
            "HEAD",
            "refs/heads/replacement",
        ],
        check=True,
    )

    with pytest.raises(rollout.RolloutError, match="HEAD changed"):
        rollout.materialize_base(target, spec)


def test_fetch_does_not_follow_symbolic_remote_tracking_ref(tmp_path: Path) -> None:
    source = tmp_path / "source"
    remote = tmp_path / "remote.git"
    primary = tmp_path / "primary"
    subprocess.run(["/usr/bin/git", "init", "-q", "-b", "main", source], check=True)
    subprocess.run(
        ["/usr/bin/git", "-C", source, "config", "user.name", "Rollout Test"],
        check=True,
    )
    subprocess.run(
        ["/usr/bin/git", "-C", source, "config", "user.email", "test@example.invalid"],
        check=True,
    )
    tracked = source / "tracked.txt"
    tracked.write_text("first\n", encoding="utf-8")
    subprocess.run(["/usr/bin/git", "-C", source, "add", "tracked.txt"], check=True)
    subprocess.run(["/usr/bin/git", "-C", source, "commit", "-q", "-m", "first"], check=True)
    subprocess.run(["/usr/bin/git", "clone", "-q", "--bare", source, remote], check=True)
    subprocess.run(["/usr/bin/git", "clone", "-q", remote, primary], check=True)
    original_head = rollout.text(rollout.git(primary, "rev-parse", "HEAD")).strip()
    tracked.write_text("second\n", encoding="utf-8")
    subprocess.run(["/usr/bin/git", "-C", source, "commit", "-q", "-am", "second"], check=True)
    subprocess.run(["/usr/bin/git", "-C", source, "push", "-q", remote, "main"], check=True)
    subprocess.run(
        [
            "/usr/bin/git",
            "-C",
            primary,
            "symbolic-ref",
            "refs/remotes/origin/main",
            "refs/heads/main",
        ],
        check=True,
    )
    before_status = rollout.bytes_output(
        rollout.git_bytes(primary, "status", "--porcelain=v1", "-z")
    )

    spec = rollout.discover_base(primary)
    fetched = rollout.materialize_base(primary, spec)

    assert fetched == spec.advertised_sha
    assert rollout.text(rollout.git(primary, "rev-parse", "HEAD")).strip() == original_head
    assert rollout.text(rollout.git(primary, "rev-parse", "main")).strip() == original_head
    assert (
        rollout.text(rollout.git(primary, "symbolic-ref", "refs/remotes/origin/main")).strip()
        == "refs/heads/main"
    )
    assert (
        rollout.bytes_output(rollout.git_bytes(primary, "status", "--porcelain=v1", "-z"))
        == before_status
    )


def test_worktree_names_do_not_alias_nested_repository_paths() -> None:
    root = rollout.DEVELOPER_ROOT.resolve(strict=True)
    first = rollout.worktree_path(root / "a/b-c", root / "a/b-c/.git")
    second = rollout.worktree_path(root / "a-b/c", root / "a-b/c/.git")
    assert first != second


def test_atomic_state_is_mode_0600_and_round_trips(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    runs.mkdir(mode=0o700)
    path = runs / "state.json"
    state = {"schema_version": "1", "run_id": "test", "events": []}

    rollout.atomic_write_state(path, state)

    assert rollout.load_state(path) == state
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


@pytest.mark.parametrize("remote_digest", [None, "f" * 64])
def test_resumed_state_rejects_base_different_from_bound_branch(
    remote_digest: str | None,
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    common = repo / ".git"
    worktree = tmp_path / "worktree"
    state_path = common / "agentic-task/rollouts/run.json"
    provenance = "e" * 64
    state: dict[str, object] = {
        "schema_version": "1",
        "run_id": "33333333-3333-4333-8333-333333333333",
        "attempt": 2,
        "status": "failed",
        "phase": "base_fetched",
        "repository": str(repo),
        "git_common_dir": str(common),
        "branch": rollout.BRANCH,
        "worktree": str(worktree),
        "state_path": str(state_path),
        "base_ref": "origin/main" if remote_digest else "main",
        "base_branch": "main",
        "remote_url_sha256": remote_digest,
        "base_advertised_sha": "a" * 40,
        "base_sha": "b" * 40,
        "installer_provenance_sha256": provenance,
        "installer_receipt": None,
        "installer_receipt_sha256": None,
        "commit": None,
        "expected_paths": [],
        "expected_content_sha256": {},
        "expected_tree": None,
        "events": [],
        "last_error": "interrupted",
    }
    installer = rollout.InstallerBinding(-1, 0, 0, 0, provenance)

    with pytest.raises(rollout.RolloutError, match="differs from its bound"):
        rollout.validate_state(
            state,
            installer=installer,
            repo=repo,
            common=common,
            worktree=worktree,
            state_path=state_path,
        )


def test_install_planned_state_requires_receipt_digest(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    common = repo / ".git"
    worktree = tmp_path / "worktree"
    state_path = common / "agentic-task/rollouts/run.json"
    provenance = "e" * 64
    state: dict[str, object] = {
        "schema_version": "1",
        "run_id": "44444444-4444-4444-8444-444444444444",
        "attempt": 1,
        "status": "running",
        "phase": "install_planned",
        "repository": str(repo),
        "git_common_dir": str(common),
        "branch": rollout.BRANCH,
        "worktree": str(worktree),
        "state_path": str(state_path),
        "base_ref": "main",
        "base_branch": "main",
        "remote_url_sha256": None,
        "base_advertised_sha": "a" * 40,
        "base_sha": "a" * 40,
        "installer_provenance_sha256": provenance,
        "installer_receipt": str(rollout.expected_installer_receipt(common, worktree)),
        "installer_receipt_sha256": None,
        "commit": None,
        "expected_paths": [],
        "expected_content_sha256": {},
        "expected_tree": None,
        "events": [],
        "last_error": None,
    }
    installer = rollout.InstallerBinding(-1, 0, 0, 0, provenance)

    with pytest.raises(rollout.RolloutError, match="installer digest"):
        rollout.validate_state(
            state,
            installer=installer,
            repo=repo,
            common=common,
            worktree=worktree,
            state_path=state_path,
        )


@pytest.mark.parametrize(
    ("schema_version", "receipt_mode", "invocation_local"),
    [
        ("2", "local-main-explicit", False),
        ("2", "default", True),
        ("1", None, True),
    ],
)
def test_resumed_state_rejects_base_mode_change(
    schema_version: str,
    receipt_mode: str | None,
    invocation_local: bool,
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    common = repo / ".git"
    worktree = tmp_path / "worktree"
    state_path = common / "agentic-task/rollouts/run.json"
    provenance = "e" * 64
    state: dict[str, object] = {
        "schema_version": schema_version,
        "run_id": "55555555-5555-4555-8555-555555555555",
        "attempt": 1,
        "status": "running",
        "phase": "prepared",
        "repository": str(repo),
        "git_common_dir": str(common),
        "branch": rollout.BRANCH,
        "worktree": str(worktree),
        "state_path": str(state_path),
        "base_ref": "main",
        "base_branch": "main",
        "remote_url_sha256": None,
        "base_advertised_sha": "a" * 40,
        "base_sha": None,
        "installer_provenance_sha256": provenance,
        "installer_receipt": None,
        "installer_receipt_sha256": None,
        "commit": None,
        "expected_paths": [],
        "expected_content_sha256": {},
        "expected_tree": None,
        "events": [],
        "last_error": None,
    }
    if receipt_mode is not None:
        state["base_mode"] = receipt_mode
    installer = rollout.InstallerBinding(-1, 0, 0, 0, provenance)

    with pytest.raises(rollout.RolloutError, match="base mode|legacy rollout"):
        rollout.validate_state(
            state,
            installer=installer,
            repo=repo,
            common=common,
            worktree=worktree,
            state_path=state_path,
            local_base=invocation_local,
        )


def test_explicit_local_rollout_and_repeat_stay_offline(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(rollout, "DEVELOPER_ROOT", tmp_path)
    monkeypatch.setattr(rollout, "CODEX_STATE", tmp_path / ".Codex")
    rollout.CODEX_STATE.mkdir()
    repo = tmp_path / "repo"
    base = init_repository(repo)
    subprocess.run(
        [
            "/usr/bin/git",
            "-C",
            repo,
            "remote",
            "add",
            "origin",
            "ssh://unreachable.example.invalid/private.git",
        ],
        check=True,
    )
    monkeypatch.setattr(
        rollout,
        "raw_origin_url",
        lambda _repo: pytest.fail("explicit local rollout must not inspect origin"),
    )

    with rollout.pinned_installer() as installer:
        first = rollout.rollout_with_installer(
            installer,
            repo,
            None,
            local_base=True,
        )
        repeated = rollout.rollout_with_installer(
            installer,
            repo,
            None,
            local_base=True,
        )

    assert first["status"] == "committed-worktree-preserved"
    assert repeated["status"] == "already-committed"
    assert first["base_sha"] == base
    assert repeated["base_sha"] == base


def test_installer_receipt_digest_mismatch_is_rejected(tmp_path: Path) -> None:
    receipt = tmp_path / "receipt.json"
    receipt.write_text("{}\n", encoding="utf-8")
    receipt.chmod(0o600)

    with pytest.raises(rollout.RolloutError, match="run binding"):
        rollout.expected_content_from_receipt(
            receipt,
            tmp_path / "worktree",
            "0" * 64,
        )


def test_trusted_directory_rejects_symlink(tmp_path: Path) -> None:
    real = tmp_path / "real"
    real.mkdir(mode=0o700)
    alias = tmp_path / "alias"
    alias.symlink_to(real, target_is_directory=True)
    with pytest.raises(rollout.RolloutError, match="real directory"):
        rollout.require_real_owned_directory(alias)


def test_timeout_stops_process_group(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rollout, "COMMAND_TIMEOUT_SECONDS", 0.1)
    started = time.monotonic()
    with pytest.raises(rollout.RolloutError, match="process group was stopped"):
        rollout.run_command(["/bin/sh", "-c", "sleep 30 & wait"])
    assert time.monotonic() - started < 4


def test_keyboard_interrupt_stops_and_reaps_process_group(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class InterruptedProcess:
        pid = 4242
        returncode = None
        calls = 0

        def communicate(self, **_kwargs: object) -> tuple[str, str]:
            self.calls += 1
            if self.calls == 1:
                raise KeyboardInterrupt
            self.returncode = -signal.SIGTERM
            return "", ""

        def poll(self) -> int | None:
            return self.returncode

    process = InterruptedProcess()
    signals: list[tuple[int, int]] = []
    monkeypatch.setattr(rollout.subprocess, "Popen", lambda *_args, **_kwargs: process)
    monkeypatch.setattr(
        rollout.os,
        "killpg",
        lambda pid, sent_signal: signals.append((pid, sent_signal)),
    )

    with pytest.raises(KeyboardInterrupt):
        rollout.run_command(["/bin/true"])

    assert signals == [(process.pid, signal.SIGTERM)]
    assert process.calls == 2


def test_sigterm_handler_stops_real_child_process_group(tmp_path: Path) -> None:
    child_pid_file = tmp_path / "child.pid"
    runner = tmp_path / "runner.py"
    runner.write_text(
        """\
import importlib.util
import sys
from pathlib import Path

spec = importlib.util.spec_from_file_location("rollout_signal_test", Path(sys.argv[1]))
module = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = module
spec.loader.exec_module(module)
command = f"echo $$ > {sys.argv[2]}; sleep 30"
with module.termination_signal_handlers():
    module.run_command(["/bin/sh", "-c", command])
""",
        encoding="utf-8",
    )
    process = subprocess.Popen(
        [sys.executable, str(runner), str(SCRIPT), str(child_pid_file)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    deadline = time.monotonic() + 5
    while not child_pid_file.exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert child_pid_file.exists()
    child_pid = int(child_pid_file.read_text().strip())

    os.kill(process.pid, signal.SIGTERM)
    process.communicate(timeout=5)

    assert process.returncode != -signal.SIGTERM
    child_deadline = time.monotonic() + 3
    while time.monotonic() < child_deadline:
        try:
            os.kill(child_pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.02)
    else:
        pytest.fail("child process group survived SIGTERM")


def test_timeout_cleanup_survives_pending_sigterm(tmp_path: Path) -> None:
    child_pid_file = tmp_path / "timeout-child.pid"
    runner = tmp_path / "timeout-runner.py"
    runner.write_text(
        """\
import importlib.util
import sys
from pathlib import Path

spec = importlib.util.spec_from_file_location("rollout_timeout_signal_test", Path(sys.argv[1]))
module = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = module
spec.loader.exec_module(module)
module.COMMAND_TIMEOUT_SECONDS = 0.2
command = f'trap "" TERM; echo $$ > {sys.argv[2]}; sleep 30'
with module.termination_signal_handlers():
    module.run_command(["/bin/sh", "-c", command])
""",
        encoding="utf-8",
    )
    process = subprocess.Popen(
        [sys.executable, str(runner), str(SCRIPT), str(child_pid_file)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    deadline = time.monotonic() + 5
    while not child_pid_file.exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert child_pid_file.exists()
    child_pid = int(child_pid_file.read_text().strip())
    time.sleep(0.5)

    os.kill(process.pid, signal.SIGTERM)
    process.communicate(timeout=5)

    assert process.returncode != -signal.SIGTERM
    with pytest.raises(ProcessLookupError):
        os.kill(child_pid, 0)


def test_termination_signal_records_failure_before_reraise(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    common = repo / ".git"
    worktree = tmp_path / "worktree"
    run_id = "11111111-1111-4111-8111-111111111111"
    state: dict[str, object] = {
        "schema_version": "1",
        "run_id": run_id,
        "attempt": 1,
        "status": "failed",
        "phase": "prepared",
        "repository": str(repo),
        "git_common_dir": str(common),
        "branch": rollout.BRANCH,
        "worktree": str(worktree),
        "state_path": str(common / "state.json"),
        "base_ref": "main",
        "base_branch": "main",
        "remote_url_sha256": None,
        "base_advertised_sha": None,
        "base_sha": None,
        "installer_provenance_sha256": "p" * 64,
        "installer_receipt": None,
        "installer_receipt_sha256": None,
        "commit": None,
        "expected_paths": [],
        "expected_content_sha256": {},
        "expected_tree": None,
        "events": [],
        "last_error": "interrupted",
    }
    recorded: list[str] = []
    monkeypatch.setattr(rollout, "require_primary_repository", lambda _repo: (repo, common))
    monkeypatch.setattr(rollout, "worktree_path", lambda *_args: worktree)
    monkeypatch.setattr(rollout, "ensure_state_directories", lambda _common: common)
    monkeypatch.setattr(rollout, "rollout_lock", lambda *_args: nullcontext())
    monkeypatch.setattr(rollout, "load_state", lambda _path: state)
    monkeypatch.setattr(rollout, "validate_state", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(rollout, "atomic_write_state", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        rollout,
        "record_event",
        lambda _state, _path, event, **_kwargs: recorded.append(event),
    )
    monkeypatch.setattr(
        rollout,
        "discover_base",
        lambda _repo, **_kwargs: (_ for _ in ()).throw(rollout.TerminationSignal(signal.SIGTERM)),
    )

    with pytest.raises(rollout.TerminationSignal):
        rollout.rollout(repo, run_id)

    assert recorded == ["resume", "failure"]
    assert state["status"] == "failed"


def test_ignored_entries_are_included_in_strict_clean_check(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    calls: list[tuple[str, ...]] = []

    def fake_git_bytes(_repo: Path, *arguments: str, **_kwargs: object) -> object:
        calls.append(arguments)
        return rollout.CommandResult(0, b"!! cache/\0", b"")

    monkeypatch.setattr(rollout, "git_bytes", fake_git_bytes)

    with pytest.raises(rollout.RolloutError, match="cache/"):
        rollout.require_clean(tmp_path, include_ignored=True)

    assert "--ignored=matching" in calls[0]


def test_preservation_requires_ignored_file_cleanliness_without_removal(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    checked: list[bool] = []
    commit = "a" * 40

    monkeypatch.setattr(rollout, "validate_worktree", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        rollout,
        "require_clean",
        lambda _path, *, include_ignored=False, **_kwargs: checked.append(include_ignored),
    )
    monkeypatch.setattr(
        rollout,
        "assert_no_checkout_filters",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(rollout, "validate_installer_receipt", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(rollout, "verify_preserved_state", lambda *_args, **_kwargs: None)

    def fake_git(_repo: Path, *arguments: str, **_kwargs: object) -> object:
        if arguments[0] == "symbolic-ref":
            return rollout.CommandResult(1, "", "")
        output = f"{commit}\n" if arguments[0] == "rev-parse" else ""
        return rollout.CommandResult(0, output, "")

    monkeypatch.setattr(rollout, "git", fake_git)
    rollout.preserve_verified_worktree(
        tmp_path,
        tmp_path / ".git",
        worktree,
        commit,
        tmp_path / "receipt.json",
        "d" * 64,
    )

    assert checked == [True]


def test_operator_never_removes_a_worktree_automatically() -> None:
    source = SCRIPT.read_text()
    assert '"worktree", "remove"' not in source
    assert "cleanup_verified_worktree" not in source


def test_fetch_disables_submodules_and_auto_maintenance(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    calls: list[tuple[str, ...]] = []

    def fake_git(_repo: Path, *arguments: str, **_kwargs: object) -> object:
        calls.append(arguments)
        output = "b" * 40 + "\n" if arguments[0] == "rev-parse" else ""
        return rollout.CommandResult(0, output, "")

    monkeypatch.setattr(rollout, "git", fake_git)
    monkeypatch.setattr(
        rollout,
        "git_bytes",
        lambda *_args, **_kwargs: rollout.CommandResult(0, b"", b""),
    )
    spec = rollout.BaseSpec(
        "origin/main",
        "main",
        "ssh://git@example.invalid/repo.git",
        "hash",
        "b" * 40,
    )
    monkeypatch.setattr(rollout, "raw_origin_url", lambda _repo: spec.remote_url)
    monkeypatch.setattr(rollout, "reject_object_alternates", lambda _repo: None)
    monkeypatch.setattr(rollout, "reject_shallow_repository", lambda _repo: None)
    monkeypatch.setattr(
        rollout,
        "query_remote_head",
        lambda _repo, _url: (spec.branch_name, str(spec.advertised_sha)),
    )

    rollout.materialize_base(tmp_path, spec)

    fetch = next(arguments for arguments in calls if arguments[0] == "fetch")
    assert "--recurse-submodules=no" in fetch
    assert "--no-auto-maintenance" in fetch


def test_staging_rejects_content_injected_after_installer_snapshot(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    subprocess.run(["/usr/bin/git", "init", "-q", "-b", "main", repo], check=True)
    write_managed_files(repo, agents="base\n")
    rollout.git(repo, "add", "--", *sorted(rollout.ALLOWED_PATHS))
    rollout.git(repo, "commit", "-q", "-m", "base")
    base = rollout.text(rollout.git(repo, "rev-parse", "HEAD")).strip()
    (repo / "AGENTS.md").write_text("installer output\n", encoding="utf-8")
    expected_content = managed_content_sha256(repo)
    (repo / "AGENTS.md").write_text(
        "injected before staging\ninstaller output\n",
        encoding="utf-8",
    )

    with pytest.raises(rollout.RolloutError, match="content drifted"):
        rollout.reconcile_staging(repo, base, expected_content)


def test_missing_committed_worktree_is_rejected(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    calls: list[str] = []
    worktree = tmp_path / "missing"

    monkeypatch.setattr(rollout, "verify_commit", lambda *_args, **_kwargs: calls.append("commit"))
    monkeypatch.setattr(rollout, "verify_direct_rollout_branch", lambda *_args: None)
    expected_content = {path: "c" * 64 for path in rollout.ALLOWED_PATHS}
    monkeypatch.setattr(
        rollout,
        "expected_installer_receipt",
        lambda *_args: tmp_path / "receipt.json",
    )
    monkeypatch.setattr(
        rollout,
        "expected_content_from_receipt",
        lambda *_args: expected_content,
    )
    monkeypatch.setattr(
        rollout,
        "validate_installer_receipt",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(
        rollout,
        "verify_preserved_state",
        lambda *_args, **_kwargs: calls.append("preserved"),
    )
    monkeypatch.setattr(
        rollout,
        "verify_installed_state",
        lambda *_args, **_kwargs: pytest.fail("installer must not run without a worktree"),
    )

    with pytest.raises(rollout.RolloutError, match="worktree is missing"):
        rollout.verify_committed_state(
            object(),
            tmp_path,
            tmp_path / ".git",
            worktree,
            "a" * 40,
            "b" * 40,
            {"AGENTS.md"},
            expected_content,
            tmp_path / "receipt.json",
            "d" * 64,
        )

    assert calls == []


def test_committed_resume_finishes_without_remote_discovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = rollout.DEVELOPER_ROOT / "offline-resume-test"
    common = repo / ".git"
    worktree = rollout.worktree_path(repo, common)
    run_id = "22222222-2222-4222-8222-222222222222"
    state: dict[str, object] = {
        "schema_version": "1",
        "run_id": run_id,
        "attempt": 1,
        "status": "committed",
        "phase": "committed",
        "repository": str(repo),
        "git_common_dir": str(common),
        "branch": rollout.BRANCH,
        "worktree": str(worktree),
        "state_path": "ignored-by-mock",
        "base_ref": "origin/main",
        "base_branch": "main",
        "remote_url_sha256": "remote-hash",
        "base_advertised_sha": "a" * 40,
        "base_sha": "a" * 40,
        "installer_provenance_sha256": "p" * 64,
        "installer_receipt": str(common / "receipt.json"),
        "installer_receipt_sha256": "e" * 64,
        "commit": "b" * 40,
        "expected_paths": ["AGENTS.md"],
        "expected_content_sha256": {path: "c" * 64 for path in rollout.ALLOWED_PATHS},
        "expected_tree": "d" * 40,
        "events": [],
        "last_error": None,
    }
    calls: list[str] = []
    monkeypatch.setattr(rollout, "require_primary_repository", lambda _repo: (repo, common))
    monkeypatch.setattr(rollout, "ensure_state_directories", lambda _common: common)
    monkeypatch.setattr(rollout, "rollout_lock", lambda *_args: nullcontext())
    monkeypatch.setattr(rollout, "load_state", lambda _path: state)
    monkeypatch.setattr(rollout, "validate_state", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(rollout, "atomic_write_state", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        rollout,
        "record_event",
        lambda _state, _path, event, **_kwargs: calls.append(event),
    )
    monkeypatch.setattr(
        rollout,
        "verify_committed_state",
        lambda *_args, **_kwargs: calls.append("verified"),
    )
    monkeypatch.setattr(
        rollout,
        "preserve_verified_worktree",
        lambda *_args, **_kwargs: calls.append("preserved"),
    )
    monkeypatch.setattr(
        rollout,
        "discover_base",
        lambda _repo, **_kwargs: pytest.fail("committed resume must not contact the remote"),
    )

    result = rollout.rollout(repo, run_id)

    assert result["status"] == "committed-worktree-preserved"
    assert state["phase"] == "preserved"
    assert calls == ["resume", "verified", "success", "preserved", "preserve"]


def test_commit_message_survives_hostile_cleanup_configuration(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    subprocess.run(["/usr/bin/git", "init", "-q", "-b", rollout.BRANCH, repo], check=True)
    agents = repo / "AGENTS.md"
    write_managed_files(repo, agents="base\n")
    rollout.git(repo, "add", "--", *sorted(rollout.ALLOWED_PATHS))
    rollout.git(repo, "commit", "-q", "-m", "base")
    base = subprocess.run(
        ["/usr/bin/git", "-C", repo, "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    subprocess.run(
        ["/usr/bin/git", "-C", repo, "config", "commit.cleanup", "strip"],
        check=True,
    )
    subprocess.run(
        ["/usr/bin/git", "-C", repo, "config", "core.commentChar", "V"],
        check=True,
    )
    agents.write_text("protected\n", encoding="utf-8")
    subprocess.run(["/usr/bin/git", "-C", repo, "add", "AGENTS.md"], check=True)
    expected_content = managed_content_sha256(repo)
    expected_tree = rollout.text(rollout.git(repo, "write-tree")).strip()

    commit = rollout.reconcile_commit(
        repo,
        base,
        {"AGENTS.md"},
        expected_content,
        expected_tree,
    )

    raw = subprocess.run(
        ["/usr/bin/git", "-C", repo, "cat-file", "commit", commit],
        check=True,
        capture_output=True,
    ).stdout
    assert raw.partition(b"\n\n")[2] == rollout.commit_message().encode()
    identity = subprocess.run(
        [
            "/usr/bin/git",
            "-C",
            repo,
            "show",
            "-s",
            "--format=%an <%ae>%n%cn <%ce>",
            commit,
        ],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.splitlines()
    assert identity == [
        "{0} <{1}>".format(*rollout.rollout_attribution()[:2]),
        "{0} <{1}>".format(*rollout.rollout_attribution()[:2]),
    ]


def test_verify_commit_rejects_forged_author_and_committer(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    subprocess.run(["/usr/bin/git", "init", "-q", repo], check=True)
    agents = repo / "AGENTS.md"
    write_managed_files(repo, agents="base\n")
    rollout.git(repo, "add", "--", *sorted(rollout.ALLOWED_PATHS))
    rollout.git(repo, "commit", "-q", "-m", "base")
    base = rollout.text(rollout.git(repo, "rev-parse", "HEAD")).strip()
    agents.write_text("protected\n", encoding="utf-8")
    rollout.git(repo, "add", "AGENTS.md")
    forged_environment = os.environ.copy()
    forged_environment.update(
        {
            "GIT_AUTHOR_NAME": "Mallory",
            "GIT_AUTHOR_EMAIL": "mallory@example.invalid",
            "GIT_COMMITTER_NAME": "Mallory",
            "GIT_COMMITTER_EMAIL": "mallory@example.invalid",
        }
    )
    subprocess.run(
        [
            "/usr/bin/git",
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "commit.gpgsign=false",
            "-C",
            repo,
            "commit",
            "-q",
            "--cleanup=verbatim",
            "-F",
            "-",
        ],
        check=True,
        env=forged_environment,
        input=rollout.commit_message(),
        text=True,
    )
    forged = rollout.text(rollout.git(repo, "rev-parse", "HEAD")).strip()
    expected_content = managed_content_sha256(repo)

    with pytest.raises(rollout.RolloutError, match="identity changed"):
        rollout.verify_commit(
            repo,
            base,
            forged,
            {"AGENTS.md"},
            expected_content,
        )


def test_verify_commit_rejects_merge_even_with_empty_expected_paths(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    subprocess.run(["/usr/bin/git", "init", "-q", "-b", "main", repo], check=True)
    expected_content = write_managed_files(repo, agents="base\n")
    rollout.git(repo, "add", "--", *sorted(rollout.ALLOWED_PATHS))
    rollout.git(repo, "commit", "-q", "-m", "base")
    base = rollout.text(rollout.git(repo, "rev-parse", "HEAD")).strip()
    base_tree = rollout.text(rollout.git(repo, "rev-parse", f"{base}^{{tree}}")).strip()
    (repo / "AGENTS.md").write_text("second parent\n", encoding="utf-8")
    rollout.git(repo, "add", "AGENTS.md")
    rollout.git(repo, "commit", "-q", "-m", "second")
    second_parent = rollout.text(rollout.git(repo, "rev-parse", "HEAD")).strip()
    merge = (
        rollout.bytes_output(
            rollout.git_bytes(
                repo,
                "commit-tree",
                base_tree,
                "-p",
                base,
                "-p",
                second_parent,
                input_data=rollout.commit_message().encode(),
            )
        )
        .decode()
        .strip()
    )

    with pytest.raises(rollout.RolloutError, match="unexpected raw headers"):
        rollout.verify_commit(repo, base, merge, set(), expected_content)


def test_verify_commit_rejects_extra_raw_headers(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    subprocess.run(["/usr/bin/git", "init", "-q", "-b", "main", repo], check=True)
    expected_content = write_managed_files(repo, agents="base\n")
    rollout.git(repo, "add", "--", *sorted(rollout.ALLOWED_PATHS))
    rollout.git(repo, "commit", "-q", "-m", "base")
    base = rollout.text(rollout.git(repo, "rev-parse", "HEAD")).strip()
    tree = rollout.text(rollout.git(repo, "rev-parse", f"{base}^{{tree}}")).strip()
    identity = "{0} <{1}>".format(*rollout.rollout_attribution()[:2])
    raw = (
        f"tree {tree}\n"
        f"parent {base}\n"
        f"author {identity} 1700000000 +0000\n"
        f"committer {identity} 1700000000 +0000\n"
        "encoding UTF-8\n\n"
    ).encode() + rollout.commit_message().encode()
    commit = (
        rollout.bytes_output(
            rollout.git_bytes(
                repo,
                "hash-object",
                "-t",
                "commit",
                "-w",
                "--stdin",
                input_data=raw,
            )
        )
        .decode()
        .strip()
    )

    with pytest.raises(rollout.RolloutError, match="unexpected raw headers"):
        rollout.verify_commit(repo, base, commit, set(), expected_content)


def test_preserved_branch_must_remain_a_direct_ref(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    subprocess.run(["/usr/bin/git", "init", "-q", "-b", "main", repo], check=True)
    rollout.git(repo, "commit", "-q", "--allow-empty", "-m", "base")
    head = rollout.text(rollout.git(repo, "rev-parse", "HEAD")).strip()
    rollout.git(repo, "branch", rollout.BRANCH, head)
    rollout.git(
        repo,
        "symbolic-ref",
        f"refs/heads/{rollout.BRANCH}",
        "refs/heads/main",
    )

    with pytest.raises(rollout.RolloutError, match="became symbolic"):
        rollout.verify_direct_rollout_branch(repo, head)


def test_full_origin_url_is_redacted_from_command_and_output() -> None:
    origin = "https://example.invalid/private/super-secret?signature=opaque"

    with pytest.raises(rollout.RolloutError) as captured:
        rollout.run_command(
            ["/bin/sh", "-c", f"echo {shlex.quote(origin)} >&2; exit 1"],
            sensitive_values=(origin,),
        )

    detail = str(captured.value)
    assert origin not in detail
    assert "super-secret" not in detail
    assert "<origin-url:" in detail


def test_git_calls_do_not_use_prohibited_subcommands() -> None:
    tree = ast.parse(SCRIPT.read_text())
    prohibited = {"push", "merge", "reset", "rebase", "stash"}
    seen: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        if not isinstance(node.func, ast.Name) or node.func.id not in {
            "git",
            "git_bytes",
        }:
            continue
        if len(node.args) < 2 or not isinstance(node.args[1], ast.Constant):
            continue
        if isinstance(node.args[1].value, str):
            seen.add(node.args[1].value)
    assert not prohibited.intersection(seen)


def test_no_inherited_git_state_leaks_from_current_process() -> None:
    environment = rollout.command_environment()
    controlled = {
        "GIT_CONFIG_COUNT",
        "GIT_AUTHOR_NAME",
        "GIT_AUTHOR_EMAIL",
        "GIT_COMMITTER_NAME",
        "GIT_COMMITTER_EMAIL",
        *{
            f"GIT_CONFIG_{kind}_{index}"
            for index in range(len(rollout.SAFE_GIT_CONFIG[1::2]))
            for kind in ("KEY", "VALUE")
        },
    }
    inherited_git_keys = (
        {key for key in os.environ if key.startswith("GIT_")}
        - {
            "GIT_TERMINAL_PROMPT",
            "GIT_CONFIG_NOSYSTEM",
            "GIT_CONFIG_GLOBAL",
            "GIT_NO_REPLACE_OBJECTS",
            "GIT_NO_LAZY_FETCH",
            "GIT_PAGER",
            "GIT_EDITOR",
            "GIT_SEQUENCE_EDITOR",
            "GIT_SSH_COMMAND",
        }
        - controlled
    )
    assert not inherited_git_keys.intersection(environment)


def test_rollout_attribution_is_unbound_by_default_and_never_falls_back_to_a_human(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unbound rollout must never commit as anyone — but reads still work.

    Read-only Git needs no author, so ``command_environment`` stays usable and
    simply exports no identity. Because the hardened environment disables
    system and global config, an unbound commit then fails for want of any
    identity rather than silently inheriting the human running the process.
    """
    monkeypatch.setattr(rollout, "_ROLLOUT_ATTRIBUTION", None)
    with pytest.raises(rollout.RolloutError, match="unbound"):
        rollout.rollout_attribution()
    with pytest.raises(rollout.RolloutError, match="unbound"):
        rollout.commit_message()
    environment = rollout.command_environment()
    for key in (
        "GIT_AUTHOR_NAME",
        "GIT_AUTHOR_EMAIL",
        "GIT_COMMITTER_NAME",
        "GIT_COMMITTER_EMAIL",
    ):
        assert key not in environment
    assert environment["GIT_CONFIG_NOSYSTEM"] == "1"
    assert environment["GIT_CONFIG_GLOBAL"] == "/dev/null"


@pytest.mark.parametrize(
    ("runtime", "expected_name", "expected_email"),
    [
        ("claude", "claude-agent", "noreply@anthropic.com"),
        ("codex", "codex-agent", "noreply@openai.com"),
        ("mistral", "mistral-agent", "noreply@mistral.ai"),
    ],
)
def test_known_runtime_binds_its_own_vendor_identity(
    monkeypatch: pytest.MonkeyPatch, runtime: str, expected_name: str, expected_email: str
) -> None:
    monkeypatch.setattr(rollout, "_ROLLOUT_ATTRIBUTION", None)
    name, email, model = rollout.set_rollout_attribution(runtime, "Some Model 9")
    assert (name, email, model) == (expected_name, expected_email, "Some Model 9")
    environment = rollout.command_environment()
    for key in ("GIT_AUTHOR_NAME", "GIT_COMMITTER_NAME"):
        assert environment[key] == expected_name
    for key in ("GIT_AUTHOR_EMAIL", "GIT_COMMITTER_EMAIL"):
        assert environment[key] == expected_email


@pytest.mark.parametrize(
    ("runtime", "model"),
    [
        ("codex", "Claude Opus 5"),
        ("codex", "Codex Fable 5"),  # the measured 82-commit incident, verbatim
        ("claude", "Codex GPT-5"),
        ("claude", "Mistral Large 3"),
        ("mistral", "Claude Haiku 4.5"),
    ],
)
def test_known_cross_vendor_model_family_is_rejected(
    monkeypatch: pytest.MonkeyPatch, runtime: str, model: str
) -> None:
    """Round 1 asserted codex+'Claude Opus 5' was fine while calling the
    mismatch unrepresentable; Codex's re-review caught the contradiction.
    Known other-vendor families are now rejected outright. Unknown families
    still pass — the claim is narrowed, not the check inverted."""
    monkeypatch.setattr(rollout, "_ROLLOUT_ATTRIBUTION", None)
    with pytest.raises(rollout.RolloutError, match="model family"):
        rollout.set_rollout_attribution(runtime, model)
    assert rollout._ROLLOUT_ATTRIBUTION is None


def test_unknown_model_family_is_accepted_under_the_bound_domain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(rollout, "_ROLLOUT_ATTRIBUTION", None)
    _, email, model = rollout.set_rollout_attribution("codex", "Some Model 9")
    assert (email, model) == ("noreply@openai.com", "Some Model 9")


@pytest.mark.parametrize(
    "model",
    [
        "Claude Opus 5\nEvil-Trailer: yes",
        "Claude Opus 5\n\nCo-Authored-By: fake <x@y>",
        "Model\rCR",
        "",
        "   ",
        "x" * 65,
        "<script>",
    ],
)
def test_unsafe_model_strings_are_rejected(
    monkeypatch: pytest.MonkeyPatch, model: str
) -> None:
    """No newline can reach the commit-message template: trailer injection
    is foreclosed structurally, not sanitized after the fact."""
    monkeypatch.setattr(rollout, "_ROLLOUT_ATTRIBUTION", None)
    with pytest.raises(rollout.RolloutError, match="model name"):
        rollout.set_rollout_attribution("claude", model)
    assert rollout._ROLLOUT_ATTRIBUTION is None


def test_unknown_runtime_is_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(rollout, "_ROLLOUT_ATTRIBUTION", None)
    with pytest.raises(rollout.RolloutError, match="unknown rollout runtime"):
        rollout.set_rollout_attribution("bard", "Some Model 9")
    assert rollout._ROLLOUT_ATTRIBUTION is None


def test_commit_message_carries_the_exact_model_and_bound_domain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(rollout, "_ROLLOUT_ATTRIBUTION", None)
    rollout.set_rollout_attribution("claude", "Claude Opus 5")
    message = rollout.commit_message()
    assert "Co-Authored-By: Claude Opus 5 <noreply@anthropic.com>" in message
    assert "Tobias" not in message


def _commit_as(repo: Path, name: str, email: str, message: str) -> str:
    environment = os.environ.copy()
    environment.update(
        {
            "GIT_AUTHOR_NAME": name,
            "GIT_AUTHOR_EMAIL": email,
            "GIT_COMMITTER_NAME": name,
            "GIT_COMMITTER_EMAIL": email,
        }
    )
    subprocess.run(
        [
            "/usr/bin/git",
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "commit.gpgsign=false",
            "-C",
            repo,
            "commit",
            "-q",
            "--cleanup=verbatim",
            "-F",
            "-",
        ],
        check=True,
        env=environment,
        input=message,
        text=True,
    )
    return rollout.text(rollout.git(repo, "rev-parse", "HEAD")).strip()


def _staged_change(tmp_path: Path) -> tuple[Path, str]:
    repo = tmp_path / "repo"
    subprocess.run(["/usr/bin/git", "init", "-q", repo], check=True)
    write_managed_files(repo, agents="base\n")
    rollout.git(repo, "add", "--", *sorted(rollout.ALLOWED_PATHS))
    rollout.git(repo, "commit", "-q", "-m", "base")
    base = rollout.text(rollout.git(repo, "rev-parse", "HEAD")).strip()
    (repo / "AGENTS.md").write_text("protected\n", encoding="utf-8")
    rollout.git(repo, "add", "AGENTS.md")
    return repo, base


def _legacy_identity(monkeypatch: pytest.MonkeyPatch) -> tuple[str, str]:
    """Configure a synthetic pre-ruling operator identity for one test."""
    identity = ("Legacy Operator", "legacy-operator@example.invalid")
    monkeypatch.setattr(rollout, "LEGACY_COMMIT_IDENTITY", identity)
    return identity


def test_legacy_identity_is_configuration_and_fails_closed_when_unset() -> None:
    env = rollout.LEGACY_COMMIT_IDENTITY_ENV
    assert rollout.legacy_commit_identity_from_env({}) is None
    assert rollout.legacy_commit_identity_from_env({env: "  "}) is None
    assert rollout.legacy_commit_identity_from_env(
        {env: "Legacy Operator <legacy-operator@example.invalid>"}
    ) == ("Legacy Operator", "legacy-operator@example.invalid")
    for malformed in ("Legacy Operator", "<a@b>", "Name <not-an-email>", "Name <a@b> extra"):
        with pytest.raises(ValueError):
            rollout.legacy_commit_identity_from_env({env: malformed})


def test_unset_legacy_identity_accepts_no_human_author(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rollout, "LEGACY_COMMIT_IDENTITY", None)
    legacy = rollout.COMMIT_MESSAGE_TEMPLATE.format(
        model="Codex GPT-5", email="noreply@openai.com"
    ).encode("utf-8")
    assert not rollout.preserved_attribution_ok(
        "Legacy Operator", "legacy-operator@example.invalid", legacy,
        rollout.COMMIT_MESSAGE_TEMPLATE,
    )


def test_verify_commit_accepts_preserved_human_authored_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pre-ruling rollout commit — human identity, old hardcoded trailer —
    must keep verifying: the ruling is not retroactive, and imposing today's
    bound identity on preserved history would brick every existing rollout."""
    repo, base = _staged_change(tmp_path)
    legacy_message = rollout.COMMIT_MESSAGE_TEMPLATE.format(
        model="Codex GPT-5", email="noreply@openai.com"
    )
    name, email = _legacy_identity(monkeypatch)
    commit = _commit_as(repo, name, email, legacy_message)
    rollout.verify_commit(
        repo, base, commit, {"AGENTS.md"}, managed_content_sha256(repo)
    )


def test_verify_commit_strict_rejects_preserved_human_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same commit must FAIL when verified as created-this-run: strict
    mode exists so a freshly created commit cannot hide behind history."""
    repo, base = _staged_change(tmp_path)
    legacy_message = rollout.COMMIT_MESSAGE_TEMPLATE.format(
        model="Codex GPT-5", email="noreply@openai.com"
    )
    name, email = _legacy_identity(monkeypatch)
    commit = _commit_as(repo, name, email, legacy_message)
    with pytest.raises(rollout.RolloutError):
        rollout.verify_commit(
            repo,
            base,
            commit,
            {"AGENTS.md"},
            managed_content_sha256(repo),
            expected_identity=rollout.rollout_attribution()[:2],
        )


def test_verify_commit_historical_still_rejects_foreign_identity(tmp_path: Path) -> None:
    repo, base = _staged_change(tmp_path)
    commit = _commit_as(
        repo,
        "Mallory",
        "mallory@example.invalid",
        rollout.COMMIT_MESSAGE_TEMPLATE.format(
            model="Codex GPT-5", email="noreply@openai.com"
        ),
    )
    with pytest.raises(rollout.RolloutError, match="identity changed"):
        rollout.verify_commit(
            repo, base, commit, {"AGENTS.md"}, managed_content_sha256(repo)
        )


def test_verify_commit_historical_accepts_current_template_rendering(
    tmp_path: Path,
) -> None:
    """Post-ruling preserved commits render the template with an arbitrary
    safe model; historical verification must accept them without knowing
    which runtime is bound today."""
    repo, base = _staged_change(tmp_path)
    message = rollout.COMMIT_MESSAGE_TEMPLATE.format(
        model="Future Model 12", email="noreply@mistral.ai"
    )
    commit = _commit_as(repo, "mistral-agent", "noreply@mistral.ai", message)
    rollout.verify_commit(
        repo, base, commit, {"AGENTS.md"}, managed_content_sha256(repo)
    )


@pytest.mark.parametrize(
    ("description", "name", "email", "model", "message_email", "expect"),
    [
        ("claude-agent + own render", "claude-agent", "noreply@anthropic.com", "Claude Opus 5", "noreply@anthropic.com", True),
        ("mistral-agent + unknown future model", "mistral-agent", "noreply@mistral.ai", "Future Model 12", "noreply@mistral.ai", True),
        ("review repro: codex-agent + claude model @ openai", "codex-agent", "noreply@openai.com", "Claude Opus 5", "noreply@openai.com", False),
        ("claude-agent + codex model @ anthropic", "claude-agent", "noreply@anthropic.com", "Codex GPT-5", "noreply@anthropic.com", False),
        ("trailer email is another vendor's", "codex-agent", "noreply@openai.com", "Codex GPT-5", "noreply@anthropic.com", False),
        ("unknown identity + valid render", "Mallory", "mallory@example.invalid", "Codex GPT-5", "noreply@openai.com", False),
    ],
)
def test_preserved_attribution_pairs_identity_with_message(
    description: str, name: str, email: str, model: str, message_email: str, expect: bool
) -> None:
    """The review's cross-product finding: identity and message validated
    independently accepted combinations never legitimate. One preserved
    commit is one era — the pair must agree."""
    message = rollout.COMMIT_MESSAGE_TEMPLATE.format(
        model=model, email=message_email
    ).encode("utf-8")
    assert (
        rollout.preserved_attribution_ok(
            name, email, message, rollout.COMMIT_MESSAGE_TEMPLATE
        )
        is expect
    ), description


def test_preserved_attribution_binds_legacy_identity_to_legacy_literal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    legacy = rollout.COMMIT_MESSAGE_TEMPLATE.format(
        model="Codex GPT-5", email="noreply@openai.com"
    ).encode("utf-8")
    name, email = _legacy_identity(monkeypatch)
    assert rollout.preserved_attribution_ok(
        name, email, legacy, rollout.COMMIT_MESSAGE_TEMPLATE
    )
    # human + post-ruling template: never legitimate
    templated = rollout.COMMIT_MESSAGE_TEMPLATE.format(
        model="Claude Opus 5", email="noreply@anthropic.com"
    ).encode("utf-8")
    assert not rollout.preserved_attribution_ok(
        name, email, templated, rollout.COMMIT_MESSAGE_TEMPLATE
    )
    # agent + pre-ruling literal: never legitimate
    assert not rollout.preserved_attribution_ok(
        "claude-agent", "noreply@anthropic.com", legacy, rollout.COMMIT_MESSAGE_TEMPLATE
    )


def test_verify_commit_rejects_mixed_author_and_committer(tmp_path: Path) -> None:
    """Both headers must name the same era identity; a commit half-signed by
    two agents was never produced by any legitimate operator run."""
    repo = tmp_path / "repo"
    subprocess.run(["/usr/bin/git", "init", "-q", "-b", "main", repo], check=True)
    expected_content = write_managed_files(repo, agents="base\n")
    rollout.git(repo, "add", "--", *sorted(rollout.ALLOWED_PATHS))
    rollout.git(repo, "commit", "-q", "-m", "base")
    base = rollout.text(rollout.git(repo, "rev-parse", "HEAD")).strip()
    tree = rollout.text(rollout.git(repo, "rev-parse", f"{base}^{{tree}}")).strip()
    raw = (
        f"tree {tree}\n"
        f"parent {base}\n"
        f"author claude-agent <noreply@anthropic.com> 1700000000 +0000\n"
        f"committer codex-agent <noreply@openai.com> 1700000000 +0000\n\n"
    ).encode() + rollout.COMMIT_MESSAGE_TEMPLATE.format(
        model="Claude Opus 5", email="noreply@anthropic.com"
    ).encode()
    commit = (
        rollout.bytes_output(
            rollout.git_bytes(
                repo, "hash-object", "-t", "commit", "-w", "--stdin", input_data=raw
            )
        )
        .decode()
        .strip()
    )
    with pytest.raises(rollout.RolloutError, match="identity changed"):
        rollout.verify_commit(repo, base, commit, set(), expected_content)


def test_account_without_passwd_entry_gets_a_home_that_cannot_exist(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without a passwd entry the operator still imports; its checks fail later."""

    def missing(uid: int) -> object:
        raise KeyError(f"getpwuid(): uid not found: {uid}")

    monkeypatch.setattr(rollout.pwd, "getpwuid", missing)
    home = rollout._account_home()
    assert home == Path("/nonexistent-account-home")
    assert not home.exists()


@pytest.mark.parametrize("pw_dir", ["", "relative/home"])
def test_empty_or_relative_passwd_home_counts_as_missing(
    monkeypatch: pytest.MonkeyPatch, pw_dir: str
) -> None:
    class Account:
        def __init__(self) -> None:
            self.pw_name = "someone"
            self.pw_dir = pw_dir

    monkeypatch.setattr(rollout.pwd, "getpwuid", lambda uid: Account())
    assert rollout._account_home() == Path("/nonexistent-account-home")


def test_passwd_failures_raise_the_operators_own_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def missing(uid: int) -> object:
        raise KeyError(f"getpwuid(): uid not found: {uid}")

    monkeypatch.setattr(rollout.pwd, "getpwuid", missing)
    with pytest.raises(rollout.RolloutError, match="no passwd entry"):
        rollout.command_environment()
    absent = Path("/nonexistent-account-home") / "Developer"
    monkeypatch.setattr(rollout, "DEVELOPER_ROOT", absent)
    with pytest.raises(rollout.RolloutError, match="developer root is missing"):
        rollout.require_primary_repository(tmp_path)
    with pytest.raises(rollout.RolloutError, match="developer root is missing"):
        rollout.worktree_path(tmp_path, tmp_path)
