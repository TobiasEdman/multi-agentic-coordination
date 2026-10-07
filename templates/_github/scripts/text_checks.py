"""Text CI for Tier 1 repositories: references, links, forbidden content, structure.

Materialised at ``<target-repo>/.github/scripts/text_checks.py`` and run by
the ``text-checks`` workflow. Offline, standard library only, read-only.
Every check reports findings; the exit code is 1 when any finding exists.

Configuration is a JSON file in the target repository (default
``.agents/text-checks.json``). Every key is optional::

    {
      "text_globs": ["**/*.md", "**/*.tex"],
      "bib_globs": ["references.bib", "**/*.bib"],
      "exclude_dirs": [".git", "build", "node_modules", ".venv"],
      "frozen_dirs": ["submitted"],
      "forbidden": [{"pattern": "regex", "reason": "why it may not appear"}],
      "required": [{"glob": "20*/", "files": ["README.md"]}],
      "singleton_files": ["references.bib"]
    }

``frozen_dirs`` name directories whose contents are build artefacts: they are
skipped by the reference and link checks and are the only place a
``singleton_file`` may be duplicated. The built-in secret patterns always
apply; ``forbidden`` adds repository-specific ones.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

DEFAULTS: dict = {
    "text_globs": ["**/*.md", "**/*.tex"],
    "bib_globs": ["references.bib", "**/*.bib"],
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
    r"\\(?:[Cc]ite[a-zA-Z]*|[Tt]extcite|[Pp]arencite|[Aa]utocite|[Ff]ootcite)\*?"
    r"(?:\[[^\]]*\]){0,2}\{([^}]*)\}"
)
# Pandoc citations count only inside square brackets: `[@key]`, `[see @a; @b, p. 3]`.
# A bare `@name` in prose is a mention, an e-mail or an import, not a citation.
PANDOC_BRACKET_RE = re.compile(r"\[[^\]\n]*@[^\]\n]*\]")
PANDOC_KEY_RE = re.compile(r"(?<![\w@])@\{?([A-Za-z0-9_][A-Za-z0-9_:.\-]*)\}?")
BIB_ENTRY_RE = re.compile(r"@(?!comment\b|string\b|preamble\b)(\w+)\s*\{\s*([^,\s]+)\s*,", re.IGNORECASE)
MD_LINK_RE = re.compile(r"!?\[[^\]]*\]\(\s*<?([^)\s>]+)>?(?:\s+\"[^\"]*\")?\s*\)")
LATEX_COMMENT_RE = re.compile(r"(?<!\\)%.*$", re.MULTILINE)
MD_CODE_RE = re.compile(r"```.*?```|`[^`\n]*`", re.DOTALL)
SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*:")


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
    return config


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


def _strip(text: str, suffix: str) -> str:
    if suffix == ".tex":
        return LATEX_COMMENT_RE.sub("", text)
    if suffix == ".md":
        return MD_CODE_RE.sub(lambda m: " " * len(m.group(0)), text)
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
        if path.suffix == ".md":
            for bracket in PANDOC_BRACKET_RE.finditer(text):
                for match in PANDOC_KEY_RE.finditer(bracket.group(0)):
                    cited.append((match.group(1).rstrip(".:"), _line_of(text, bracket.start())))
        for key, line in cited:
            if key not in keys:
                findings.append(Finding("references", str(path.relative_to(root)), line,
                                        f"cited key '{key}' is not in any bibliography"))
    return findings


def check_links(root: Path, config: dict) -> list[Finding]:
    findings: list[Finding] = []
    for path in _files(root, [g for g in config["text_globs"] if g.endswith(".md")], config, skip_frozen=True):
        text = _strip(path.read_text(encoding="utf-8", errors="replace"), ".md")
        for match in MD_LINK_RE.finditer(text):
            target = match.group(1)
            if SCHEME_RE.match(target) or target.startswith("#"):
                continue
            clean = target.split("#", 1)[0].split("?", 1)[0]
            if not clean:
                continue
            resolved = (path.parent / clean).resolve() if not clean.startswith("/") else (root / clean.lstrip("/")).resolve()
            if not resolved.exists():
                findings.append(Finding("links", str(path.relative_to(root)), _line_of(text, match.start()),
                                        f"link target '{target}' does not exist"))
    return findings


def check_forbidden(root: Path, config: dict) -> list[Finding]:
    patterns = [(re.compile(p), reason) for p, reason in SECRET_PATTERNS]
    for entry in config["forbidden"]:
        if not isinstance(entry, dict) or not isinstance(entry.get("pattern"), str):
            raise ValueError("forbidden entries need a 'pattern' string")
        patterns.append((re.compile(entry["pattern"]), str(entry.get("reason", "forbidden pattern"))))
    findings: list[Finding] = []
    for path in _files(root, config["text_globs"], config, skip_frozen=False):
        text = path.read_text(encoding="utf-8", errors="replace")
        for pattern, reason in patterns:
            for match in pattern.finditer(text):
                findings.append(Finding("forbidden", str(path.relative_to(root)), _line_of(text, match.start()),
                                        f"{reason} (pattern {pattern.pattern!r})"))
    return findings


def check_structure(root: Path, config: dict) -> list[Finding]:
    findings: list[Finding] = []
    for rule in config["required"]:
        if not isinstance(rule, dict) or not isinstance(rule.get("glob"), str) or not isinstance(rule.get("files"), list):
            raise ValueError("required entries need 'glob' and 'files'")
        for directory in sorted(root.glob(rule["glob"].rstrip("/"))):
            if not directory.is_dir() or _excluded(directory.relative_to(root) / "x", config, frozen_counts=False):
                continue
            for name in rule["files"]:
                if not (directory / name).exists():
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
