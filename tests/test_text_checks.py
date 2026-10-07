"""The Tier 1 text checker: references, links, forbidden content, structure."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "templates/_github/scripts/text_checks.py"
spec = importlib.util.spec_from_file_location("text_checks", SCRIPT)
text_checks = importlib.util.module_from_spec(spec)
spec.loader.exec_module(text_checks)

BIB = "@article{smith2024foo,\n  title = {Foo},\n}\n@book{jones2020bar,\n  title = {Bar},\n}\n"


def _repo(tmp_path: Path, files: dict[str, str], config: dict | None = None) -> Path:
    for relative, content in files.items():
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    if config is not None:
        (tmp_path / ".agents").mkdir(exist_ok=True)
        (tmp_path / ".agents/text-checks.json").write_text(json.dumps(config))
    return tmp_path


def _run_json(root: Path, capsys, *extra: str) -> tuple[int, list[dict]]:
    code = text_checks.main(["--root", str(root), "--json", *extra])
    out = capsys.readouterr().out
    return code, json.loads(out)["findings"]


def test_clean_repository_passes(tmp_path, capsys):
    root = _repo(tmp_path, {
        "references.bib": BIB,
        "paper/draft.tex": "Intro \\citep{smith2024foo,jones2020bar} and \\cite[p.~3]{smith2024foo}.\n% \\cite{commented2000out}\n",
        "notes/sources.md": "See [the draft](../paper/draft.tex) and [@smith2024foo]. `@notacite` in code.\n",
        "README.md": "# repo\n",
    })
    code, findings = _run_json(root, capsys)
    assert code == 0 and findings == []


def test_unknown_cite_key_is_reported_with_line(tmp_path, capsys):
    root = _repo(tmp_path, {
        "references.bib": BIB,
        "paper/draft.tex": "ok\n\\citep{smith2024foo}\n\\citet{missing2099key}\n",
    })
    code, findings = _run_json(root, capsys)
    assert code == 1
    assert findings == [{"check": "references", "path": "paper/draft.tex", "line": 3,
                         "message": "cited key 'missing2099key' is not in any bibliography"}]


def test_pandoc_citation_in_markdown_is_checked(tmp_path, capsys):
    root = _repo(tmp_path, {"references.bib": BIB, "doc.md": "Text [@jones2020bar; @nope2001] here.\n"})
    code, findings = _run_json(root, capsys)
    assert code == 1 and [f["message"] for f in findings] == ["cited key 'nope2001' is not in any bibliography"]


def test_duplicate_bibliography_key_is_reported(tmp_path, capsys):
    root = _repo(tmp_path, {"references.bib": BIB + "@misc{smith2024foo,\n title={again},\n}\n"})
    code, findings = _run_json(root, capsys)
    assert code == 1 and findings[0]["check"] == "references" and "duplicate bibliography key" in findings[0]["message"]


def test_broken_relative_link_is_reported_and_external_links_are_not_fetched(tmp_path, capsys):
    root = _repo(tmp_path, {
        "README.md": "[gone](docs/nothing.md) [ok](notes.md) [web](https://example.test/x) [anchor](#top) ![img](fig.png)\n",
        "notes.md": "n\n",
    })
    code, findings = _run_json(root, capsys, "--check", "links")
    assert code == 1
    assert sorted(f["message"] for f in findings) == [
        "link target 'docs/nothing.md' does not exist",
        "link target 'fig.png' does not exist",
    ]


@pytest.mark.parametrize("secret", [
    "-----BEGIN RSA PRIVATE KEY-----",
    "ghp_" + "a" * 36,
    "AKIA" + "B" * 16,
])
def test_builtin_secret_patterns_are_caught_even_in_frozen_dirs(tmp_path, capsys, secret):
    root = _repo(tmp_path, {"submitted/paper.tex": f"leak {secret} here\n"})
    code, findings = _run_json(root, capsys, "--check", "forbidden")
    assert code == 1 and findings[0]["check"] == "forbidden" and findings[0]["path"] == "submitted/paper.tex"


def test_repository_forbidden_pattern_from_config(tmp_path, capsys):
    root = _repo(tmp_path, {"concept/plan.md": "Partner ACME draft\n"},
                 config={"forbidden": [{"pattern": r"\bACME\b", "reason": "third-party name outside its folder"}]})
    code, findings = _run_json(root, capsys, "--check", "forbidden")
    assert code == 1 and findings[0]["message"].startswith("third-party name outside its folder")


def test_required_files_and_singleton_bibliography(tmp_path, capsys):
    root = _repo(tmp_path, {
        "references.bib": BIB,
        "2026-a/README.md": "# a\n",
        "2026-b/notes.md": "no readme\n",
        "2026-b/references.bib": BIB,
        "2026-a/submitted/references.bib": BIB,
    }, config={"required": [{"glob": "20*/", "files": ["README.md"]}], "singleton_files": ["references.bib"]})
    code, findings = _run_json(root, capsys, "--check", "structure")
    assert code == 1
    assert sorted((f["path"], f["message"].split(" is ")[0].split(" may ")[0]) for f in findings) == [
        ("2026-b", "required file 'README.md'"),
        ("2026-b/references.bib", "'references.bib'"),
    ]


def test_bare_at_names_in_markdown_prose_are_not_citations(tmp_path, capsys):
    root = _repo(tmp_path, {
        "references.bib": BIB,
        "CLAUDE.md": "@AGENTS.md\n\nContact @alice or mail@example.test; see [@smith2024foo].\n",
    })
    code, findings = _run_json(root, capsys, "--check", "references")
    assert code == 0 and findings == []


def test_frozen_and_excluded_dirs_are_skipped_for_references_and_links(tmp_path, capsys):
    root = _repo(tmp_path, {
        "references.bib": BIB,
        "paper/submitted/frozen.tex": "\\cite{stale1999key}\n",
        "build/out.md": "[x](missing.md)\n",
        "paper/draft.tex": "\\cite{smith2024foo}\n",
    })
    code, findings = _run_json(root, capsys)
    assert code == 0 and findings == []


def test_latex_comments_and_markdown_code_are_not_scanned_for_citations(tmp_path, capsys):
    root = _repo(tmp_path, {
        "references.bib": BIB,
        "a.tex": "real \\cite{smith2024foo} % \\cite{ghost1}\n",
        "b.md": "```\n[@ghost2]\n```\nand `@ghost3` inline\n",
    })
    code, findings = _run_json(root, capsys, "--check", "references")
    assert code == 0 and findings == []


@pytest.mark.parametrize("config,message", [
    ("[]", "must be a JSON object"),
    ('{"unknown_key": 1}', "unknown text-checks config keys"),
    ('{"forbidden": ["not-an-object"]}', "forbidden entries need"),
    ('{"required": [{"glob": "x"}]}', "required entries need"),
])
def test_bad_configuration_exits_2_without_findings(tmp_path, capsys, config, message):
    (tmp_path / ".agents").mkdir()
    (tmp_path / ".agents/text-checks.json").write_text(config)
    code = text_checks.main(["--root", str(tmp_path)])
    captured = capsys.readouterr()
    assert code == 2 and message in captured.err and captured.out == ""


def test_human_output_lists_findings_and_count(tmp_path, capsys):
    root = _repo(tmp_path, {"references.bib": BIB, "a.tex": "\\cite{nope}\n"})
    code = text_checks.main(["--root", str(root)])
    out = capsys.readouterr().out
    assert code == 1 and "references: a.tex:1: cited key 'nope'" in out and "text-checks: 1 finding(s)" in out


def test_workflow_template_runs_the_script_read_only():
    text = (ROOT / "templates/_github/workflows/text-checks.yml.tmpl").read_text()
    assert "pull_request_target" not in text
    assert "persist-credentials: false" in text
    assert "permissions:\n  contents: read" in text
    assert "python3 -I .github/scripts/text_checks.py --root ." in text
    assert "name: text-checks" in text
