"""Read-only inspection of the personal runtime installation.

Compare with the package running doctor, not with an assumed latest release.
Never execute an installed launcher, import its code, trust hooks, or promote
same-UID records to proof of native enforcement. This is a diagnostic, not a
merge gate or an installation authorization.
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import shlex
import shutil
import stat
from pathlib import Path

from agentic_task.doctor import Finding

_MAX_BYTES = 4 * 1024 * 1024
_PAYLOADS = {
    "continuity.py": "agentic-continuity.py",
    "comms_protocol.py": "agentic-comms-protocol.py",
    "commit_trailers.py": "agentic-commit-trailers.py",
}
_CLI_FILES = (
    "cli.py", "coordinator_comment.py", "pull_integration.py", "comms_protocol.py",
    "github_app.py", "github_integration.py", "http_worker.py",
)


def _read(path: Path) -> bytes:
    """Bound reads and reject non-regular files without blocking on a FIFO."""
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    try:
        metadata = os.fstat(fd)
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_size > _MAX_BYTES:
            raise ValueError("not a bounded regular file")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            data = stream.read(_MAX_BYTES + 1)
        if len(data) > _MAX_BYTES:
            raise ValueError("file exceeds read limit")
        return data
    finally:
        os.close(fd)


def _json(path: Path) -> dict:
    value = json.loads(_read(path))
    if not isinstance(value, dict):
        raise ValueError("expected a JSON object")
    return value


def _digest(path: Path) -> str:
    return hashlib.sha256(_read(path)).hexdigest()


def _compare(reference: Path, installed: Path, label: str) -> list[Finding]:
    try:
        expected, actual = _digest(reference), _digest(installed)
    except (OSError, ValueError):
        return [Finding(
            "error", "runtime-file-unreadable",
            f"{label}: could not compare reference {reference} with installed {installed}",
        )]
    if actual != expected:
        return [
            Finding(
                "error",
                "runtime-file-drift",
                f"{label}: {installed}; installed sha256={actual}, reference sha256={expected}",
            )
        ]
    return []


def _python_exists(path: str) -> bool:
    # Do not resolve the interpreter symlink: its venv path selects packages.
    return Path(path).is_absolute() and Path(path).is_file() and os.access(path, os.X_OK)


def _launcher(home: Path) -> list[Finding]:
    path = home / ".agents/bin/agentic-continuity"
    payload = home / ".agents/lib/agentic-continuity.py"
    try:
        lines = _read(path).decode("utf-8").splitlines()
        commands = [line for line in lines if line.strip() and not line.startswith("#")]
        words = shlex.split(commands[0]) if len(commands) == 1 else []
        valid = (
            len(words) == 5
            and words[0] == "exec"
            and _python_exists(words[1])
            and words[2:] == ["-I", str(payload), "$@"]
            and commands[0] == (f'exec {shlex.quote(words[1])} -I {shlex.quote(str(payload))} "$@"')
            and lines[0] == "#!/bin/sh"
            and os.access(path, os.X_OK)
        )
    except (OSError, ValueError, UnicodeError):
        valid = False
    if valid:
        return []
    return [
        Finding(
            "error",
            "runtime-launcher-unverified",
            f"{path}: missing, non-executable, or not the managed absolute-interpreter launcher",
        )
    ]


def _gate_configuration(home: Path, runtime: str) -> list[Finding]:
    path = home / (".codex/hooks.json" if runtime == "codex" else ".claude/settings.json")
    payload = str(home / ".agents/lib/agentic-comms-protocol.py")
    try:
        config = _json(path)
        entries = config.get("hooks", {}).get("PreToolUse", [])
        if not isinstance(entries, list) or config.get("disableAllHooks", False) is not False:
            raise ValueError("hooks are disabled or malformed")
        candidates = []
        for entry in entries:
            if not isinstance(entry, dict) or not isinstance(entry.get("hooks"), list):
                raise ValueError("malformed hook entry")
            for hook in entry["hooks"]:
                if not isinstance(hook, dict):
                    raise ValueError("malformed hook")
                # Other supported handler types do not execute the managed
                # command payload. Preserve them without treating them as gates.
                hook_type = hook.get("type")
                if hook_type in ("prompt", "agent") and "command" not in hook:
                    if not isinstance(hook.get("prompt"), str) or not hook["prompt"].strip():
                        raise ValueError("malformed prompt hook")
                    continue
                if hook_type == "http" and "command" not in hook:
                    if not isinstance(hook.get("url"), str) or not hook["url"].strip():
                        raise ValueError("malformed HTTP hook")
                    continue
                if hook_type == "mcp_tool" and "command" not in hook:
                    if not all(isinstance(hook.get(key), str) and hook[key].strip()
                               for key in ("server", "tool")):
                        raise ValueError("malformed MCP hook")
                    continue
                if not isinstance(hook.get("command"), str):
                    raise ValueError("malformed command hook")
                words = shlex.split(hook["command"])
                if payload not in words:
                    continue
                candidates.append(
                    entry.get("matcher") == "Bash"
                    and entry.get("disabled", False) is False
                    and hook.get("type") == "command"
                    and hook.get("async", False) is False
                    and hook.get("asyncRewake", False) is False
                    and hook.get("disabled", False) is False
                    and len(words) == 5
                    and _python_exists(words[0])
                    and words[1:] == ["-I", payload, "--hook-runtime", runtime]
                )
        valid = candidates == [True]
    except (OSError, ValueError, AttributeError, UnicodeError, RecursionError):
        valid = False
    if valid:
        return []
    return [
        Finding(
            "error",
            "runtime-gate-config-unverified",
            f"{runtime}: {path} must contain one synchronous managed Bash merge-gate command; "
            "missing, duplicate, disabled or unfamiliar configurations need inspection",
        )
    ]


def _console_script_ok(source: str) -> bool:
    """Recognize supported generated scripts, retaining control flow semantics."""
    prefix = "import sys\nfrom agentic_task.cli import main\nif __name__ == '__main__':\n"
    simple = "    sys.exit(main())\n"
    uv_normalization = (
        "    if sys.argv[0].endswith('-script.pyw'):\n"
        "        sys.argv[0] = sys.argv[0][:-11]\n"
        "    elif sys.argv[0].endswith('.exe'):\n"
        "        sys.argv[0] = sys.argv[0][:-4]\n"
    )
    try:
        observed = ast.dump(ast.parse(source))
        return observed in {
            ast.dump(ast.parse(prefix + simple)),
            ast.dump(ast.parse(prefix + uv_normalization + simple)),
            ast.dump(
                ast.parse(
                    prefix + "    if sys.argv[0].endswith('.exe'):\n"
                    "        sys.argv[0] = sys.argv[0][:-4]\n" + simple
                )
            ),
            ast.dump(
                ast.parse(prefix + "    sys.argv[0] = sys.argv[0].removesuffix('.exe')\n" + simple)
            ),
        }
    except (SyntaxError, ValueError, RecursionError):
        return False


def _inbox_configuration(home: Path, runtime: str) -> list[Finding]:
    """Inspect the managed delivery/ack routes and Claude's isolated Stop wake.

    Registration is a static observation, not evidence that a recipient was
    selected, that Codex queue is supported, or that either runtime woke.
    """
    path = home / (".codex/hooks.json" if runtime == "codex" else ".claude/settings.json")
    launcher = str(home / ".agents/bin/agentic-continuity")
    expected = [
        ("SessionStart", None, "inbox"), ("PreToolUse", "Bash", "inbox"),
        ("Stop", None, "inbox-ack"), ("SessionEnd", None, "inbox-ack"),
    ]
    if runtime == "claude":
        expected.append(("Stop", None, "inbox-wake"))
    detail = ""
    try:
        config = _json(path)
        hooks = config.get("hooks")
        if not isinstance(hooks, dict) or config.get("disableAllHooks", False) is not False:
            raise ValueError("hooks are disabled or malformed")
        seen = []
        for event, groups in hooks.items():
            if not isinstance(groups, list):
                raise ValueError("malformed hook event")
            for group in groups:
                if not isinstance(group, dict) or not isinstance(group.get("hooks"), list):
                    raise ValueError("malformed hook group")
                for hook in group["hooks"]:
                    if not isinstance(hook, dict):
                        raise ValueError("malformed hook")
                    if not isinstance(hook.get("command"), str):
                        # Prompt/agent hooks are unrelated to the managed
                        # command routes. Missing managed commands are still
                        # caught by the complete expected-route comparison.
                        continue
                    try:
                        words = shlex.split(hook["command"])
                    except ValueError:
                        # Do not echo command arguments, which can be private.
                        detail = (f"; unparseable hook command in event {event!r}; "
                                  "managed routes could not be fully checked")
                        raise
                    operations = [word for word in words if word.startswith("inbox")]
                    if launcher not in words or not operations:
                        continue
                    operation = operations[0]
                    valid = (
                        words == [launcher, "hook", "--runtime", runtime, operation]
                        and hook.get("type") == "command"
                        and group.get("disabled", False) is False
                        and hook.get("disabled", False) is False
                        and hook.get("async", False) is False
                    )
                    if operation == "inbox-wake":
                        valid = (
                            valid and hook.get("asyncRewake") is True
                            and hook.get("timeout") == 86400
                            and len(group["hooks"]) == 1
                        )
                    else:
                        valid = valid and hook.get("asyncRewake", False) is False
                    seen.append(((event, group.get("matcher"), operation), valid))
        valid = len(seen) == len(expected) and all(
            [ok for signature, ok in seen if signature == route] == [True]
            for route in expected
        )
    except (OSError, ValueError, UnicodeError, RecursionError):
        valid = False
    if valid:
        return []
    return [Finding(
        "error", "runtime-inbox-config-unverified",
        f"{runtime}: {path} needs one synchronous inbox registration at SessionStart and "
        "PreToolUse/Bash, plus inbox-ack at Stop and SessionEnd"
        + ("; Claude also needs one separate Stop inbox-wake with asyncRewake=true and "
           "timeout=86400" if runtime == "claude" else "")
        + ". Inspect missing, duplicate, disabled or unfamiliar managed-launcher routes"
        + detail + "; no configuration was changed",
    )]


def _cli_package(executable: Path, reference: Path) -> list[Finding]:
    """Inspect ordinary venv console scripts without executing their interpreter.

    Other layouts (including editable installs and shell wrappers) remain
    unverified. No .pth file, wrapper or sitecustomize is evaluated by doctor.
    """
    try:
        launcher_bytes = _read(executable.resolve(strict=True))
        first = launcher_bytes.split(b"\n", 1)[0].rstrip(b"\r").decode("utf-8")
        interpreter = first.removeprefix("#!")
        if (
            not first.startswith("#!/")
            or len(interpreter.split()) != 1
            or not _python_exists(interpreter)
        ):
            raise ValueError("unsupported entry point")
        prefix = Path(interpreter).parent.parent
        if not (prefix / "pyvenv.cfg").is_file():
            raise ValueError("not an identifiable venv")
        packages = sorted((prefix / "lib").glob("python*/site-packages/agentic_task"))
        if len(packages) != 1:
            raise ValueError("package missing or ambiguous; may be editable")
        installed = packages[0]
        # A recognizable interpreter/package location is enough to reject
        # self-comparison. Unknown generated launcher syntax must not bypass
        # this refusal and reach byte comparisons against the installed tree.
        if installed.resolve() == reference.resolve():
            return [
                Finding(
                    "error",
                    "runtime-reference-is-installed",
                    f"{reference}: CLI reference and installed package are the same directory; "
                    "run doctor from a separate reviewed source and select --runtime-cli explicitly",
                )
            ]
        if not os.access(executable, os.X_OK) or not _console_script_ok(
            launcher_bytes.decode("utf-8")
        ):
            raise ValueError("unsupported entry point")
    except (OSError, ValueError, UnicodeError, IndexError):
        return [
            Finding(
                "error",
                "runtime-cli-unverified",
                f"{executable}: cannot statically identify one venv package; no launcher was executed",
            )
        ]
    findings = []
    for name in _CLI_FILES:
        findings.extend(_compare(reference / name, installed / name, f"CLI {name}"))
    return findings


def inspect_runtime(
    home: Path, reference: Path | None = None, *, runtime_cli: Path | None = None
) -> list[Finding]:
    """Inspect managed files; unknown runtime evidence stays explicitly unknown."""
    home = home.expanduser().absolute()
    reference = reference or Path(__file__).parent
    executable = runtime_cli or shutil.which("agentic-task")
    findings = (
        _cli_package(Path(executable), reference)
        if executable
        else [Finding("error", "runtime-cli-missing", "agentic-task is absent from PATH")]
    )
    # An identified self-reference suppresses all byte comparisons. When CLI
    # identification fails, payload comparisons remain useful diagnostics,
    # but the CLI error still prevents a successful audit or freshness claim.
    if not any(f.code == "runtime-reference-is-installed" for f in findings):
        for source, payload in _PAYLOADS.items():
            findings.extend(_compare(reference / source, home / ".agents/lib" / payload, payload))
    findings.extend(_launcher(home))
    for runtime in ("claude", "codex"):
        findings.extend(_gate_configuration(home, runtime))
        findings.extend(_inbox_configuration(home, runtime))
    findings.append(
        Finding(
            "warning",
            "runtime-scope-limited",
            f"Only user hook sources {home / '.claude/settings.json'} and "
            f"{home / '.codex/hooks.json'} were inspected. Local/project/managed/plugin "
            "configuration layers and auxiliary hook scripts were not inspected; "
            "this is not a merged effective-configuration audit",
        )
    )
    findings.append(
        Finding(
            "warning",
            "runtime-release-unverified",
            f"Comparands are the executing doctor package at {reference}; "
            "matching bytes do not attest a reviewed release or its dependency environment",
        )
    )
    findings.append(
        Finding(
            "warning",
            "runtime-native-unverified",
            "Static configuration is not evidence of trust, native invocation or merge-gate effect "
            "in either runtime. Fresh native tests through both actual tool paths are still required; "
            "migration receipts and same-UID session records do not prove this",
        )
    )
    return findings
