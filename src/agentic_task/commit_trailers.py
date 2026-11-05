#!/usr/bin/env python3
"""Commit-trailer hooks shared by Claude and Codex: Co-Authored-By and Verified-by.

Relocated 2026-11-05 from the owner's per-runtime hook copies
(~/.claude/hooks/lib/commit_message.py, v3 of 2026-10-07, and
lib/attribution_check.py) so both runtimes run one reviewed copy. The
continuity installer writes this file to ~/.agents/lib/agentic-commit-trailers.py
and registers it as a PreToolUse Bash hook for each runtime, run by the
interpreter that ran the installer with ``-I``. Keep it standard-library only.

Why this exists. The commit hooks used to inspect the *command string*: they
matched the literal text "git commit" and grepped inline ``-m`` text. The form
~/.claude/CLAUDE.md §7 prescribes —

    git -c user.name='…' -c user.email='…' commit -F <message-file>

— contains neither, so it bypassed every hook: no trailer check, no Verified-by
check, and the vendor validator never ran. Found 2026-10-07 after a full
session of such commits, all of whose trailer blocks failed to parse.

Presence is also not enough. A ``Co-Authored-By:`` line can sit in the message
as text while git refuses to read the final paragraph as a trailer block —
an unindented continuation of a wrapped ``Verified-by:`` is enough — and
GitHub reads co-authors through trailer parsing. So the check here is whether
``git interpret-trailers --parse`` returns the key, not whether the text
contains it. Keys compare case-insensitively and values are free text (an em
dash is fine), exactly as git reads them.

Resolution order for the message:
  1. ``-F``/``--file``: if the same command writes that path from a heredoc
     (``cat > PATH <<'TAG'``) before committing, use the heredoc body — the
     file on disk is the PREVIOUS run's content at PreToolUse time. Otherwise
     read the file.
  2. ``-m``/``--message`` values, joined with blank lines as git does; a value
     of the form ``$(cat <<'TAG' … TAG)`` resolves to its heredoc body.
  3. Neither → the editor would open; reported as ``source="editor"``.

The vendor check: an agent-attribution trailer must name a vendor consistent
with its e-mail domain. Measured 2026-08-23: ``Co-Authored-By: Codex Fable 5
<noreply@anthropic.com>`` — an Anthropic model name and an Anthropic domain on
an OpenAI-authored commit — passed every presence-only check.

CLI, used by the hooks:
    agentic-commit-trailers.py hook --runtime <claude|codex> <trailer-key> < payload.json
prints a PreToolUse JSON decision, or nothing to allow. Claude honours
``ask``, so the user can still approve a commit as-is. Codex parses ``ask``
but marks the hook run failed and carries on (OpenAI Codex hooks
documentation, cited in docs/reviews/hook-failure-matrix-codex-2026-10.md),
so for Codex the same finding is a ``deny``. A hook bug never blocks work:
any exception allows.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

RUNTIMES = ("claude", "codex")

# --- Vendor attribution check (was lib/attribution_check.py) --------------

# Vendor → canonical domain. Names are matched case-insensitively as whole
# words, so "Claude Code" and "claude" both resolve, but "openai-codex" does
# not accidentally match "ai".
VENDOR_DOMAIN = {
    "anthropic": "anthropic.com",
    "claude": "anthropic.com",
    "openai": "openai.com",
    "codex": "openai.com",
    "gpt": "openai.com",
    "mistral": "mistral.ai",
    "devstral": "mistral.ai",
    "gemini": "google.com",
    "google": "google.com",
}

# Model families that belong to a vendor regardless of the name in front of
# them. This is what catches "Codex Fable 5": Fable is Anthropic's.
MODEL_VENDOR = {
    "fable": "anthropic",
    "opus": "anthropic",
    "sonnet": "anthropic",
    "haiku": "anthropic",
    "mythos": "anthropic",
}

ATTRIBUTION_RE = re.compile(
    r"^(?P<key>Co-Authored-By|Assisted-by)\s*:\s*(?P<value>.+)$",
    re.IGNORECASE | re.MULTILINE,
)
EMAIL_RE = re.compile(r"<[^@<>]*@(?P<domain>[^>]+)>")


def _words(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]+", text.lower()))


def attribution_problems(message: str) -> list[str]:
    """Return a list of human-readable problems (empty means clean)."""
    problems: list[str] = []
    for match in ATTRIBUTION_RE.finditer(message):
        value = match.group("value").strip()
        # Only the display name may establish which vendor is claimed. Reading
        # the address too would let "Codex <noreply@anthropic.com>" legitimise
        # its own wrong domain, because the address supplies the word
        # "anthropic".
        words = _words(value.split("<", 1)[0])

        vendors = {VENDOR_DOMAIN[w] for w in words if w in VENDOR_DOMAIN}
        model_vendors = {MODEL_VENDOR[w] for w in words if w in MODEL_VENDOR}

        # A model family from one vendor named alongside another vendor.
        named = {w for w in words if w in VENDOR_DOMAIN}
        for model_word in (w for w in words if w in MODEL_VENDOR):
            owner = MODEL_VENDOR[model_word]
            foreign = {n for n in named if VENDOR_DOMAIN[n] != VENDOR_DOMAIN[owner]}
            if foreign:
                problems.append(
                    f"{value!r}: model family '{model_word}' belongs to "
                    f"{owner}, but the trailer names {sorted(foreign)}"
                )

        email = EMAIL_RE.search(value)
        if not email:
            continue
        domain = email.group("domain").strip().lower()

        expected = vendors | {VENDOR_DOMAIN[v] for v in model_vendors}
        if expected and domain not in expected:
            problems.append(
                f"{value!r}: domain '{domain}' does not match "
                f"{sorted(expected)} implied by the name"
            )
    return problems


# --- Commit message resolution (was lib/commit_message.py) ----------------

GIT_GLOBAL_WITH_ARG = {"-C", "-c", "--git-dir", "--work-tree", "--namespace",
                       "--exec-path", "--super-prefix", "--config-env"}
SEPARATORS = {"&&", "||", ";", "|", "\n", "&", "(", ")"}

HEREDOC_RE = re.compile(
    r"<<-?[ \t]*(?P<q>['\"]?)(?P<tag>[A-Za-z_][A-Za-z0-9_]*)(?P=q)[^\n]*\n"
    r"(?P<body>.*?)\n[ \t]*(?P=tag)[ \t]*(?=\n|$|\))",
    re.DOTALL,
)
REDIRECT_TARGET_RE = re.compile(r"(?:>>?|\btee\s+(?:-a\s+)?)\s*([^\s<>|;&()]+)")


def _expand(value: str, env: dict[str, str]) -> str:
    def sub(m: re.Match) -> str:
        name = m.group(1) or m.group(2)
        return env.get(name, os.environ.get(name, m.group(0)))
    out = re.sub(r"\$\{([A-Za-z_]\w*)\}|\$([A-Za-z_]\w*)", sub, value)
    return os.path.expanduser(out)


def _extract_heredocs(command: str) -> tuple[str, list[dict]]:
    """Replace heredoc bodies with placeholders; record body + redirect target."""
    docs: list[dict] = []

    def repl(m: re.Match) -> str:
        line_start = command.rfind("\n", 0, m.start()) + 1
        prefix = command[line_start:m.start()]
        tgt = REDIRECT_TARGET_RE.search(prefix)
        docs.append({"body": m.group("body"),
                     "target": tgt.group(1) if tgt else None,
                     "pos": m.start()})
        return f"<<{m.group('tag')} __HEREDOC_{len(docs) - 1}__\n"

    return HEREDOC_RE.sub(repl, command), docs


def _tokens(command: str) -> list[str]:
    lx = shlex.shlex(command, posix=True, punctuation_chars=";&|()<>\n")
    lx.whitespace = " \t\r"
    lx.whitespace_split = True
    return list(lx)


def _segments(tokens: list[str]) -> list[list[str]]:
    segs, cur = [], []
    for t in tokens:
        if t in SEPARATORS or set(t) <= set(";&|()\n"):
            if cur:
                segs.append(cur)
            cur = []
        else:
            cur.append(t)
    if cur:
        segs.append(cur)
    return segs


def _git_subcommand(seg: list[str]) -> tuple[str | None, list[str]]:
    if not seg:
        return None, []
    i = 0
    while i < len(seg) and re.fullmatch(r"[A-Za-z_]\w*=.*", seg[i]):
        i += 1                                   # leading VAR=value prefixes
    if i >= len(seg) or os.path.basename(seg[i]) != "git":
        return None, []
    i += 1
    while i < len(seg) and seg[i].startswith("-"):
        opt = seg[i]
        if opt in GIT_GLOBAL_WITH_ARG:
            i += 2
        else:
            i += 1                               # --no-pager, -P, --opt=value
    if i >= len(seg):
        return None, []
    return seg[i], seg[i + 1:]


def _heredoc_body(value: str, docs: list[dict]) -> str | None:
    m = re.search(r"__HEREDOC_(\d+)__", value)
    return docs[int(m.group(1))]["body"] if m and "$(" in value else None


def analyse(command: str) -> dict:
    """Describe the first git commit in ``command``."""
    clean, docs = _extract_heredocs(command)
    try:
        toks = _tokens(clean)
    except ValueError as e:                      # unbalanced quotes etc.
        looks = bool(re.search(r"\bgit\b[^\n]*\bcommit\b", command))
        return {"is_commit": looks, "skip": False, "message": None,
                "source": None, "reason": f"could not tokenize command: {e}"}

    env: dict[str, str] = {}
    for seg in _segments(toks):
        if len(seg) == 1 and re.fullmatch(r"[A-Za-z_]\w*=.*", seg[0]):
            k, v = seg[0].split("=", 1)
            env[k] = _expand(v, env)
            continue
        sub, args = _git_subcommand(seg)
        if sub != "commit":
            continue

        messages, files, amend, no_edit = [], [], False, False
        i = 0
        while i < len(args):
            a = args[i]
            nxt = args[i + 1] if i + 1 < len(args) else None
            if a in ("-m", "--message"):
                messages.append(nxt or "")
                i += 2
                continue
            if a.startswith("--message="):
                messages.append(a.split("=", 1)[1])
                i += 1
                continue
            if a in ("-F", "--file"):
                files.append(nxt or "")
                i += 2
                continue
            if a.startswith("--file="):
                files.append(a.split("=", 1)[1])
                i += 1
                continue
            if a == "--amend":
                amend = True
            elif a == "--no-edit":
                no_edit = True
            elif re.fullmatch(r"-[A-Za-z]+", a):
                # short-flag cluster: -am <msg>, -qF <file>, -mMSG
                body = a[1:]
                for j, ch in enumerate(body):
                    rest = body[j + 1:]
                    if ch == "m":
                        if rest:
                            messages.append(rest)
                        else:
                            messages.append(nxt or "")
                            i += 1
                        break
                    if ch == "F":
                        if rest:
                            files.append(rest)
                        else:
                            files.append(nxt or "")
                            i += 1
                        break
            elif re.fullmatch(r"-m.+", a):
                messages.append(a[2:])
            i += 1

        if amend and no_edit:
            return {"is_commit": True, "skip": True, "message": None,
                    "source": "amend-no-edit", "reason": None}

        if files:
            path = _expand(files[0], env)
            # A heredoc in the same command that writes this path wins: at
            # PreToolUse time the file still holds the previous run's text.
            for d in docs:
                if d["target"] and _expand(d["target"], env) == path:
                    return {"is_commit": True, "skip": False,
                            "message": d["body"] + "\n",
                            "source": "heredoc-file", "reason": None}
            p = Path(path)
            if p.is_file():
                return {"is_commit": True, "skip": False,
                        "message": p.read_text(errors="replace"),
                        "source": "file", "reason": None}
            return {"is_commit": True, "skip": False, "message": None,
                    "source": "file",
                    "reason": f"message file {files[0]!r} (→ {path}) does not "
                              f"exist and is not written by this command"}

        if messages:
            parts = []
            for m in messages:
                body = _heredoc_body(m, docs)
                parts.append(body if body is not None else m)
            return {"is_commit": True, "skip": False,
                    "message": "\n\n".join(p.strip("\n") for p in parts) + "\n",
                    "source": "-m", "reason": None}

        return {"is_commit": True, "skip": True, "message": None,
                "source": "editor", "reason": None}

    return {"is_commit": False, "skip": True, "message": None,
            "source": None, "reason": None}


def parsed_trailers(message: str) -> list[tuple[str, str]]:
    """Trailers exactly as git reads them — the only reading that counts."""
    out = subprocess.run(["git", "interpret-trailers", "--parse"],
                         input=message, capture_output=True, text=True)
    pairs = []
    for line in out.stdout.splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            pairs.append((k.strip(), v.strip()))
    return pairs


CODEX_REFUSAL = (
    "\n\nCodex hooks cannot ask, so this commit is refused rather than held "
    "for approval. Fix the message and commit again; if the user wants it "
    "as-is, they commit it themselves.")


def _decision(reason: str, runtime: str) -> str:
    """The PreToolUse decision this runtime honours for a finding."""
    if runtime == "codex":
        # v3's "Approve …" advice describes Claude's prompt; Codex has none.
        decision, reason = "deny", reason.split("\n\nApprove", 1)[0] + CODEX_REFUSAL
    else:
        decision = "ask"
    return json.dumps({"hookSpecificOutput": {
        "hookEventName": "PreToolUse",
        "permissionDecision": decision,
        "permissionDecisionReason": reason}})


UNPARSED_HELP = (
    "git does not read the final paragraph as a trailer block. Every line of "
    "that paragraph must be a `Key: value` trailer or a continuation line that "
    "STARTS WITH WHITESPACE — an unindented wrap of a long `Verified-by:` is "
    "enough to void the whole block, `Co-Authored-By:` included, and GitHub "
    "then shows no co-author. Check with:\n"
    "  git log -1 --format=%B | git interpret-trailers --parse")


# Claude calls its shell tool "Bash"; Codex's model-facing tool is "exec",
# and its hook layer may or may not translate that. Accept all, so a payload
# naming the tool differently is checked rather than waved through.
SHELL_TOOLS = {"Bash", "exec", "shell", "exec_command", "local_shell"}


def command_text(tool_input) -> str:
    """Normalise a shell tool's command to one string.

    Codex's exec tool takes argv as a LIST — e.g. ["bash", "-lc", "git …"].
    Passed through as-is, a list makes analyse() raise, and the hook's
    blanket except turns that into a silent allow.
    """
    cmd = (tool_input or {}).get("command", "")
    if isinstance(cmd, list):
        args = [str(a) for a in cmd]
        for i, a in enumerate(args[:-1]):
            if a in ("-c", "-lc", "-ic") or re.fullmatch(r"-[a-z]*c", a):
                return args[i + 1]
        return shlex.join(args)
    return str(cmd)


def instruction_file(runtime: str) -> str:
    return "~/.codex/AGENTS.md" if runtime == "codex" else "~/.claude/CLAUDE.md"


def hook(key: str, payload: dict, runtime: str = "claude") -> str:
    """Return the PreToolUse output for trailer ``key``; '' means allow."""
    if payload.get("tool_name") not in SHELL_TOOLS:
        return ""
    command = command_text(payload.get("tool_input"))
    a = analyse(command)
    if not a["is_commit"] or a["skip"]:
        return ""
    msg = a["message"]
    if msg is None:
        return _decision(f"Cannot resolve the commit message to check its `{key}` "
                         f"trailer: {a['reason']}.\n\nApprove only if you have read "
                         f"the message yourself.", runtime)

    subject = msg.lstrip().splitlines()[0] if msg.strip() else ""
    if key.lower() == "verified-by" and re.match(r"(Merge |Revert \")", subject):
        return ""

    trailers = parsed_trailers(msg)
    parsed = [v for k, v in trailers if k.lower() == key.lower()]
    in_text = re.search(rf"^{re.escape(key)}\s*:", msg, re.IGNORECASE | re.MULTILINE)

    if parsed:
        if key.lower() == "co-authored-by":
            problems = attribution_problems(msg)
            if problems:
                details = "\n".join(f"attribution mismatch: {p}" for p in problems)
                return _decision(
                    "Agent-attribution trailer names a vendor that "
                    "contradicts its domain.\n\n" + details +
                    f"\n\nPer {instruction_file(runtime)} §7: name the model actually "
                    "running, paired with its own vendor domain. Do not copy "
                    "a literal from an instruction file.", runtime)
        if key.lower() == "verified-by" and not any(v for v in parsed):
            return _decision("`Verified-by:` is present but empty. Say how the change "
                             "was verified, or `cannot-verify — <why>`.", runtime)
        return ""

    if in_text:
        return _decision(f"`{key}:` is in the commit message ({a['source']}) but does "
                         f"not parse as a git trailer.\n\n{UNPARSED_HELP}", runtime)

    if key.lower() == "co-authored-by":
        return _decision(
            "This commit has no Co-Authored-By trailer, required by "
            f"{instruction_file(runtime)} §7. Add one naming the model actually running "
            "— read it from your runtime, never from a literal in an instruction "
            "file — paired with that vendor's own domain.\n\nApprove to ship as-is "
            "(e.g. the user pre-composed the message).", runtime)
    return _decision(
        "This commit is missing the Verified-by trailer required by "
        f"{instruction_file(runtime)} §6.\n\nExamples:\n"
        "  Verified-by: pytest tests/ — 78 passed\n"
        "  Verified-by: trivial — typo fix, no test needed\n"
        "  Verified-by: cannot-verify — env-dependent; user to verify before close\n"
        "\nKeep it on one line, or indent continuation lines — an unindented "
        "wrap voids the whole trailer block.", runtime)


def _shape_log() -> Path:
    """Diagnostics live in the continuity state root, not beside this payload."""
    override = os.environ.get("AGENT_CONTINUITY_HOME")
    root = Path(override).expanduser() if override else Path.home() / ".agents" / "continuity"
    return root / "diagnostics" / "commit-trailer-payload-shapes.log"


def _record_shape(payload: dict, runtime: str) -> None:
    """Append the payload's SHAPE — tool name, command type — never content.

    Added because Codex's real hook payload was never observed: whether its
    shell tool arrives as "Bash" or "exec", and whether command is a string
    or an argv list, decides whether this hook runs at all. Bounded to 200
    lines.
    """
    try:
        log = _shape_log()
        cmd = (payload.get("tool_input") or {}).get("command")
        line = json.dumps({"runtime": runtime,
                           "tool_name": payload.get("tool_name"),
                           "command_type": type(cmd).__name__,
                           "event": payload.get("hook_event_name")})
        lines = log.read_text().splitlines()[-199:] if log.exists() else []
        if line not in lines[-20:]:
            # Private like the rest of the continuity store.
            log.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            fd = os.open(log, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as handle:
                handle.write("\n".join(lines + [line]) + "\n")
    except Exception:
        pass


def main(argv: list[str]) -> int:
    args = argv[1:]
    if args[:1] == ["hook"]:
        rest, runtime = args[1:], "claude"
        if rest[:1] == ["--runtime"] and len(rest) >= 2:
            runtime, rest = rest[1], rest[2:]
        if len(rest) == 1 and runtime in RUNTIMES:
            try:
                payload = json.loads(sys.stdin.read() or "{}")
                _record_shape(payload, runtime)
                out = hook(rest[0], payload, runtime)
            except Exception:                    # a hook bug must not block work
                return 0
            if out:
                print(out)
            return 0
    if args == ["analyse"]:
        print(json.dumps(analyse(sys.stdin.read()), indent=2))
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
