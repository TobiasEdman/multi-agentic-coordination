"""Text CI for Tier 1 repositories: references, links, forbidden content, structure.

Materialised at ``<target-repo>/.github/scripts/text_checks.py`` and run by
the ``text-checks`` workflow. Offline, standard library only, read-only.
Every check reports findings; the exit code is 1 when any finding exists.

Configuration is a JSON file in the target repository (default
``.agents/text-checks.json``). Every key is optional::

    {
      "text_globs": ["**/*.md", "**/*.tex"],
      "bib_globs": ["references.bib", "**/*.bib"],
      "forbidden_globs": ["**/*"],
      "exclude_dirs": [".git", "build", "node_modules", ".venv"],
      "frozen_dirs": ["submitted"],
      "forbidden": [{"pattern": "regex", "reason": "why it may not appear"}],
      "required": [{"glob": "20*/", "files": ["README.md"]}],
      "singleton_files": ["references.bib"]
    }

``frozen_dirs`` name directories whose contents are build artefacts: they are
skipped by the reference and link checks and are the only place a
``singleton_file`` may be duplicated. The built-in secret patterns always
apply; ``forbidden`` adds repository-specific ones. The forbidden scan has its
own file selection, ``forbidden_globs`` (default: every non-binary file,
frozen directories included), independent of the citation inputs.

The whole configuration is validated before any check runs. A wrong type, an
empty file selection, an unknown key or an invalid regex exits 2, so a broken
configuration can never pass as a clean run. So does a list the configuration
sets that, as a whole, matches no file once exclusions apply, for each check
that runs: ``text_globs`` for the reference and link checks, ``forbidden_globs``
(non-binary files) for the forbidden scan. One mistyped pattern among others
that still match is not caught. The defaults may match nothing, so the workflow
still runs unedited on an empty repository.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from urllib.parse import unquote

DEFAULTS: dict = {
    "text_globs": ["**/*.md", "**/*.tex"],
    "bib_globs": ["references.bib", "**/*.bib"],
    "forbidden_globs": ["**/*"],
    "exclude_dirs": [".git", "build", "node_modules", ".venv", "__pycache__"],
    "frozen_dirs": ["submitted"],
    "forbidden": [],
    "required": [],
    "singleton_files": [],
}

SECRET_PATTERNS = [
    (r"-----BEGIN [A-Z ]*PRIVATE KEY-----", "private key block"),
    (r"\bghp_[A-Za-z0-9]{36}\b", "GitHub personal access token"),
    (r"\bgithub_pat_[A-Za-z0-9_]{22,}\b", "GitHub fine-grained token"),
    (r"\bsk-[A-Za-z0-9_-]{20,}\b", "API secret key"),
    (r"\bAKIA[0-9A-Z]{16}\b", "AWS access key id"),
    (r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b", "Slack token"),
]

LATEX_CITE_RE = re.compile(
    r"\\(?:[Cc]ite[a-zA-Z]*|[Tt]extcite|[Pp]arencite|[Aa]utocite|[Ff]ootcite)(?![a-zA-Z])"
    r"\s*\*?\s*(?:\[[^\]]*\]\s*){0,2}\{([^}]*)\}"
)
# Pandoc citations count only inside square brackets: `[@key]`, `[see @a; @b, p. 3]`.
# A bare `@name` in prose is a mention, an e-mail or an import, not a citation.
PANDOC_BRACKET_RE = re.compile(r"\[[^\]\n]*@[^\]\n]*\]")
PANDOC_KEY_RE = re.compile(r"(?<![\w@])@\{?([A-Za-z0-9_][A-Za-z0-9_:.\-]*)\}?")
BIB_ENTRY_RE = re.compile(r"@(?!comment\b|string\b|preamble\b)(\w+)\s*\{\s*([^,\s]+)\s*,", re.IGNORECASE)
# Inline link destinations are parsed by hand (``_inline_destination``): a
# regex cannot balance parentheses. Reference definitions are line-anchored
# and, as in CommonMark, end after the destination or a quoted title: prose
# such as ``[note]: **bold** text`` is not a definition. The destination may
# sit on the line after the colon. ``[^n]:`` is a Pandoc
# footnote, not a link.
MD_INLINE_OPEN_RE = re.compile(r"\]\(")
MD_REFERENCE_DEF_RE = re.compile(
    r"^ {0,3}\[(?!\^)(?:[^\]\\\n]|\\.)+\]:[ \t]*(?:\n[ \t]*)?(<[^<>\n]*>|\S+)"
    r"""(?:[ \t]+(?:"[^"\n]*"|'[^'\n]*'|\([^()\n]*\)))?[ \t]*$""",
    re.MULTILINE,
)
MD_FENCE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
MD_INLINE_CODE_RE = re.compile(r"(`+)(?!`).*?(?<!`)\1(?!`)", re.DOTALL)
# Lines that start a new Markdown block. A code span never continues past one.
MD_SINGLE_LINE_BLOCK_RE = re.compile(r"^ {0,3}(?:#{1,6}(?:[ \t]|$)|([-*_])(?:[ \t]*\1){2,}[ \t]*$)")
MD_QUOTE_PREFIX_RE = re.compile(r" {0,3}> ?")
MD_BULLET_RE = re.compile(r"^ {0,3}[-+*](?:[ \t]|$)")
MD_ORDERED_RE = re.compile(r"^ {0,3}(\d{1,9})[.)](?:[ \t]|$)")
MD_LIST_MARKER_RE = re.compile(r"^( {0,3})([-+*]|\d{1,9}[.)])([ \t]*)")
MD_SUFFIXES = (".md", ".markdown")
MD_ESCAPABLE = set("!\"#$%&'()*+,-./:;<=>?@[\\]^_`{|}~")
LATEX_COMMENT_RE = re.compile(r"(?<!\\)%.*$", re.MULTILINE)
SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*:")
CONFIG_LIST_KEYS = ("text_globs", "bib_globs", "forbidden_globs", "exclude_dirs", "frozen_dirs", "singleton_files")
NON_EMPTY_KEYS = ("text_globs", "forbidden_globs")
BINARY_SNIFF_BYTES = 8192


class Finding:
    __slots__ = ("check", "path", "line", "message")

    def __init__(self, check: str, path: str, line: int | None, message: str) -> None:
        self.check, self.path, self.line, self.message = check, path, line, message

    def as_dict(self) -> dict:
        return {"check": self.check, "path": self.path, "line": self.line, "message": self.message}

    def __str__(self) -> str:
        where = f"{self.path}:{self.line}" if self.line else self.path
        return f"{self.check}: {where}: {self.message}"


def load_config(root: Path, config_path: Path | None) -> dict:
    config = dict(DEFAULTS)
    configured: frozenset[str] = frozenset()
    if config_path is None:
        candidate = root / ".agents" / "text-checks.json"
        config_path = candidate if candidate.is_file() else None
    if config_path is not None:
        loaded = json.loads(config_path.read_text(encoding="utf-8"))
        if not isinstance(loaded, dict):
            raise ValueError("text-checks config must be a JSON object")
        unknown = set(loaded) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"unknown text-checks config keys: {sorted(unknown)}")
        config.update(loaded)
        configured = frozenset(loaded)
    validated = validate_config(config)
    validated["_config_path"] = config_path.resolve() if config_path is not None else None
    validated["_configured"] = configured
    return validated


def _string_list(value: object, label: str) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(item, str) and item for item in value):
        raise ValueError(f"'{label}' must be a list of non-empty strings")
    return value


def _relative_glob(pattern: str, label: str) -> None:
    if pattern.startswith(("/", "\\")) or Path(pattern).is_absolute() or ".." in Path(pattern).parts:
        raise ValueError(f"'{label}' patterns must be relative to the repository root: {pattern!r}")


def validate_config(config: dict) -> dict:
    """Reject every malformed value before a check can run on it.

    Returns the configuration with ``forbidden`` patterns compiled under
    ``_forbidden_compiled``. Raises ValueError, which ``main`` turns into exit 2.
    """
    for key in CONFIG_LIST_KEYS:
        _string_list(config[key], key)
    for key in ("text_globs", "bib_globs", "forbidden_globs"):
        for pattern in config[key]:
            _relative_glob(pattern, key)
    for key in NON_EMPTY_KEYS:
        if not config[key]:
            raise ValueError(f"'{key}' may not be empty: it would silently disable a check")
    if not isinstance(config["forbidden"], list):
        raise ValueError("'forbidden' must be a list")
    compiled = [(re.compile(p), reason) for p, reason in SECRET_PATTERNS]
    for entry in config["forbidden"]:
        if (not isinstance(entry, dict) or set(entry) - {"pattern", "reason"}
                or not isinstance(entry.get("pattern"), str) or not entry["pattern"]
                or not isinstance(entry.get("reason", ""), str)):
            raise ValueError("'forbidden' entries are {\"pattern\": non-empty string, \"reason\": string}")
        try:
            pattern = re.compile(entry["pattern"])
        except re.error as exc:
            raise ValueError(f"invalid forbidden pattern {entry['pattern']!r}: {exc}") from exc
        compiled.append((pattern, entry.get("reason") or "forbidden pattern"))
    if not isinstance(config["required"], list):
        raise ValueError("'required' must be a list")
    for rule in config["required"]:
        if (not isinstance(rule, dict) or set(rule) != {"glob", "files"}
                or not isinstance(rule["glob"], str) or not rule["glob"]):
            raise ValueError("'required' entries are {\"glob\": non-empty string, \"files\": [names]}")
        _relative_glob(rule["glob"], "required.glob")
        _string_list(rule["files"], "required.files")
    validated = dict(config)
    validated["_forbidden_compiled"] = compiled
    return validated


def _excluded(relative: Path, config: dict, *, frozen_counts: bool) -> bool:
    parts = set(relative.parts[:-1])
    if parts & set(config["exclude_dirs"]):
        return True
    return frozen_counts and bool(parts & set(config["frozen_dirs"]))


def _files(root: Path, globs: list[str], config: dict, *, skip_frozen: bool) -> list[Path]:
    seen: dict[Path, None] = {}
    for pattern in globs:
        for path in sorted(root.glob(pattern)):
            if not path.is_file():
                continue
            relative = path.relative_to(root)
            if _excluded(relative, config, frozen_counts=skip_frozen):
                continue
            seen[path] = None
    return list(seen)


def _line_of(text: str, index: int) -> int:
    return text.count("\n", 0, index) + 1


def _blank(text: str) -> str:
    """Replace every character except newlines with a space, so offsets and
    line numbers computed on the masked text stay those of the source."""
    return re.sub(r"[^\n]", " ", text)


def _container(line: str) -> tuple[int, str]:
    """Split a line into its blockquote depth and the content inside the quotes."""
    depth = 0
    while match := MD_QUOTE_PREFIX_RE.match(line):
        depth += 1
        line = line[match.end():]
    return depth, line


def _item_content_column(content: str) -> int | None:
    """The column where a list item's content starts, or None if not an item.

    CommonMark: marker indent + marker width + the spaces after it, where more
    than four spaces count as one (the rest is indented code).
    """
    match = MD_LIST_MARKER_RE.match(content)
    if not match or not (MD_BULLET_RE.match(content) or MD_ORDERED_RE.match(content)):
        return None
    spaces = len(match.group(3).expandtabs(4))
    return len(match.group(1)) + len(match.group(2)) + (spaces if 1 <= spaces <= 4 else 1)


def _marker_indent(content: str) -> int:
    return len(content) - len(content.lstrip(" "))


def _interrupts_paragraph(depth: int, content: str, paragraph_depth: int, item_column: int | None) -> bool:
    """Whether a line starts a new block inside an open paragraph.

    CommonMark rules, limited to what bounds a code span. Block rules apply to
    the content inside any blockquote markers. Moving into a deeper quote
    starts a block; a shallower line is a lazy continuation. A bullet item
    always interrupts. An ordered item interrupts a plain paragraph only when
    it starts at 1 (``2. text`` continues it). Inside a list item
    (``item_column`` is its content column) a marker indented less than that
    column is the next sibling item and always ends the paragraph; a marker at
    or beyond it is nested content and follows the plain-paragraph rule.
    """
    if depth > paragraph_depth:
        return True
    if MD_BULLET_RE.match(content):
        return True
    ordered = MD_ORDERED_RE.match(content)
    if not ordered:
        return False
    sibling = item_column is not None and _marker_indent(content) < item_column
    return sibling or int(ordered.group(1)) == 1


def _mask_markdown_code(text: str) -> str:
    """Blank fenced code blocks (backtick or tilde, CommonMark closing rule)
    and inline code spans; keep every newline.

    A code span may continue across lines within a paragraph, so spans are
    matched over each paragraph: a run of prose lines ended by a blank line
    (including an empty ``>`` line inside a quote), a fence, or a line that
    starts another block (see ``_interrupts_paragraph``). Headings and
    thematic breaks, also inside a quote, are blocks of one line.
    """
    out: list[str] = []
    paragraph: list[str] = []
    paragraph_depth = 0
    item_column: int | None = None
    fence: str | None = None

    def flush() -> None:
        if paragraph:
            out.append(MD_INLINE_CODE_RE.sub(lambda m: _blank(m.group(0)), "".join(paragraph)))
            paragraph.clear()

    for line in text.splitlines(keepends=True):
        opener = MD_FENCE_RE.match(line)
        if fence is None:
            if opener and not (opener.group(1)[0] == "`" and "`" in line[opener.end():]):
                flush()
                fence = opener.group(1)
                out.append(_blank(line))
                continue
            depth, content = _container(line)
            if not content.strip():
                flush()
                out.append(line)
            elif MD_SINGLE_LINE_BLOCK_RE.match(content):
                flush()
                paragraph.append(line)
                flush()
            else:
                if paragraph and _interrupts_paragraph(depth, content, paragraph_depth, item_column):
                    flush()
                if not paragraph:
                    paragraph_depth, item_column = depth, _item_content_column(content)
                paragraph.append(line)
            continue
        out.append(_blank(line))
        if (opener and opener.group(1)[0] == fence[0] and len(opener.group(1)) >= len(fence)
                and not line[opener.end():].strip()):
            fence = None
    flush()
    return "".join(out)


def _strip(text: str, suffix: str) -> str:
    if suffix == ".tex":
        return LATEX_COMMENT_RE.sub(lambda m: _blank(m.group(0)), text)
    if suffix in MD_SUFFIXES:
        return _mask_markdown_code(text)
    return text


def check_references(root: Path, config: dict) -> list[Finding]:
    findings: list[Finding] = []
    keys: dict[str, str] = {}
    for bib in _files(root, config["bib_globs"], config, skip_frozen=True):
        text = bib.read_text(encoding="utf-8", errors="replace")
        for match in BIB_ENTRY_RE.finditer(text):
            key = match.group(2)
            if key in keys:
                findings.append(Finding("references", str(bib.relative_to(root)), _line_of(text, match.start()),
                                        f"duplicate bibliography key '{key}' (also in {keys[key]})"))
            else:
                keys[key] = str(bib.relative_to(root))
    for path in _files(root, config["text_globs"], config, skip_frozen=True):
        text = _strip(path.read_text(encoding="utf-8", errors="replace"), path.suffix)
        cited: list[tuple[str, int]] = []
        for match in LATEX_CITE_RE.finditer(text):
            for key in match.group(1).split(","):
                key = key.strip()
                if key:
                    cited.append((key, _line_of(text, match.start())))
        if path.suffix in MD_SUFFIXES:
            for bracket in PANDOC_BRACKET_RE.finditer(text):
                for match in PANDOC_KEY_RE.finditer(bracket.group(0)):
                    cited.append((match.group(1).rstrip(".:"), _line_of(text, bracket.start())))
        for key, line in cited:
            if key not in keys:
                findings.append(Finding("references", str(path.relative_to(root)), line,
                                        f"cited key '{key}' is not in any bibliography"))
    return findings


def _unescape(destination: str) -> str:
    return re.sub(r"\\(.)", lambda m: m.group(1) if m.group(1) in MD_ESCAPABLE else m.group(0), destination)


def _inline_destination(text: str, start: int) -> str | None:
    """Parse a CommonMark inline link destination beginning at ``start``
    (just after ``](``). Returns the raw destination, or None when the text
    there is not a link destination."""
    index = start
    while index < len(text) and text[index] in " \t\n":
        index += 1
    if index < len(text) and text[index] == "<":
        end = index + 1
        while end < len(text) and text[end] not in "<>\n":
            end += 2 if text[end] == "\\" else 1
        return text[index + 1:end] if end < len(text) and text[end] == ">" else None
    depth = 0
    end = index
    while end < len(text):
        char = text[end]
        if char == "\\" and end + 1 < len(text):
            end += 2
            continue
        if char.isspace() or ord(char) < 0x20:
            break
        if char == "(":
            depth += 1
        elif char == ")":
            if depth == 0:
                break
            depth -= 1
        end += 1
    if depth != 0:
        return None
    return text[index:end]


def _link_targets(text: str) -> list[tuple[str, int]]:
    """Every local-candidate destination in Markdown text with its offset:
    inline links and images, and reference definitions."""
    targets: list[tuple[str, int]] = []
    for match in MD_INLINE_OPEN_RE.finditer(text):
        destination = _inline_destination(text, match.end())
        if destination:
            targets.append((destination, match.start()))
    for match in MD_REFERENCE_DEF_RE.finditer(text):
        destination = match.group(1)
        if destination.startswith("<"):
            destination = destination[1:-1]
        if destination:
            targets.append((destination, match.start()))
    return sorted(targets, key=lambda item: item[1])


def check_links(root: Path, config: dict) -> list[Finding]:
    findings: list[Finding] = []
    markdown = [p for p in _files(root, config["text_globs"], config, skip_frozen=True)
                if p.suffix.lower() in MD_SUFFIXES]
    for path in markdown:
        text = _strip(path.read_text(encoding="utf-8", errors="replace"), ".md")
        for target, offset in _link_targets(text):
            if SCHEME_RE.match(target) or target.startswith(("#", "//")):
                continue
            clean = unquote(_unescape(target).split("#", 1)[0].split("?", 1)[0])
            if not clean:
                continue
            resolved = (path.parent / clean).resolve() if not clean.startswith("/") else (root / clean.lstrip("/")).resolve()
            if not resolved.exists():
                findings.append(Finding("links", str(path.relative_to(root)), _line_of(text, offset),
                                        f"link target '{target}' does not exist"))
    return findings


def _is_binary(path: Path) -> bool:
    with path.open("rb") as handle:
        return b"\0" in handle.read(BINARY_SNIFF_BYTES)


def check_forbidden(root: Path, config: dict) -> list[Finding]:
    patterns = config["_forbidden_compiled"]
    builtin = patterns[:len(SECRET_PATTERNS)]
    declaration = config.get("_config_path")
    findings: list[Finding] = []
    for path in _files(root, config["forbidden_globs"], config, skip_frozen=False):
        if _is_binary(path):
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        # The configuration file declares the repository's own patterns, so
        # only the built-in secret patterns apply to it.
        applicable = builtin if declaration is not None and path.resolve() == declaration else patterns
        for pattern, reason in applicable:
            for match in pattern.finditer(text):
                findings.append(Finding("forbidden", str(path.relative_to(root)), _line_of(text, match.start()),
                                        f"{reason} (pattern {pattern.pattern!r})"))
    return findings


def check_structure(root: Path, config: dict) -> list[Finding]:
    findings: list[Finding] = []
    for rule in config["required"]:
        for directory in sorted(root.glob(rule["glob"].rstrip("/"))):
            if not directory.is_dir() or _excluded(directory.relative_to(root) / "x", config, frozen_counts=False):
                continue
            for name in rule["files"]:
                if not (directory / name).is_file():
                    findings.append(Finding("structure", str(directory.relative_to(root)), None,
                                            f"required file '{name}' is missing"))
    for name in config["singleton_files"]:
        copies = [p for p in root.rglob(name) if p.is_file()
                  and not _excluded(p.relative_to(root), config, frozen_counts=True)]
        for copy in copies:
            if copy.parent != root:
                findings.append(Finding("structure", str(copy.relative_to(root)), None,
                                        f"'{name}' may exist only at the repository root or under {config['frozen_dirs']}"))
    return findings


CHECKS = {
    "references": check_references,
    "links": check_links,
    "forbidden": check_forbidden,
    "structure": check_structure,
}


def run(root: Path, config: dict, checks: list[str]) -> list[Finding]:
    # Only selections the repository configured: a default may match nothing.
    configured = config.get("_configured", frozenset())
    uses_text = bool({"references", "links"}.intersection(checks))
    if "text_globs" in configured and uses_text and not _files(
        root, config["text_globs"], config, skip_frozen=True
    ):
        raise ValueError("'text_globs' selected no files after exclusions")
    if "forbidden_globs" in configured and "forbidden" in checks:
        candidates = _files(root, config["forbidden_globs"], config, skip_frozen=False)
        if not any(not _is_binary(path) for path in candidates):
            raise ValueError("'forbidden_globs' selected no non-binary files after exclusions")
    findings: list[Finding] = []
    for name in checks:
        findings.extend(CHECKS[name](root, config))
    return findings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", default=".", help="repository root")
    parser.add_argument("--config", default=None, help="JSON config (default: <root>/.agents/text-checks.json)")
    parser.add_argument("--check", action="append", choices=sorted(CHECKS), help="run only these checks")
    parser.add_argument("--json", action="store_true", help="emit findings as JSON")
    args = parser.parse_args(argv)
    root = Path(args.root).resolve()
    if not root.is_dir():
        print(f"text-checks: input error: root {str(root)!r} is not an existing directory", file=sys.stderr)
        return 2
    try:
        config = load_config(root, Path(args.config).resolve() if args.config else None)
        findings = run(root, config, args.check or sorted(CHECKS))
    except (ValueError, json.JSONDecodeError, OSError) as exc:
        print(f"text-checks: configuration error: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps({"root": str(root), "findings": [f.as_dict() for f in findings]}, indent=1, sort_keys=True))
    else:
        for finding in findings:
            print(finding)
        print(f"text-checks: {len(findings)} finding(s)")
    return 1 if findings else 0


if __name__ == "__main__":
    raise SystemExit(main())
