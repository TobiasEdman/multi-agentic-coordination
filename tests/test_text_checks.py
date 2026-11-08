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
    ('{"forbidden": ["not-an-object"]}', "'forbidden' entries are"),
    ('{"required": [{"glob": "x"}]}', "'required' entries are"),
    # Review of PR152: each of these used to run, and the first two passed.
    ('{"text_globs": {}}', "'text_globs' must be a list"),
    ('{"text_globs": []}', "'text_globs' may not be empty"),
    ('{"forbidden_globs": []}', "'forbidden_globs' may not be empty"),
    ('{"required": {}}', "'required' must be a list"),
    ('{"required": [{"glob": "x", "files": "README.md"}]}', "'required.files' must be a list"),
    ('{"forbidden": [{"pattern": "["}]}', "invalid forbidden pattern"),
    ('{"forbidden": [{"pattern": "x", "severity": 1}]}', "'forbidden' entries are"),
    ('{"exclude_dirs": "build"}', "'exclude_dirs' must be a list"),
    ('{"bib_globs": [1]}', "'bib_globs' must be a list"),
    # Second Codex review of PR152: pathlib raises on absolute patterns.
    ('{"text_globs": ["/etc/*.md"]}', "'text_globs' patterns must be relative"),
    ('{"forbidden_globs": ["../**/*"]}', "'forbidden_globs' patterns must be relative"),
    ('{"required": [{"glob": "/tmp/*", "files": ["README.md"]}]}', "'required.glob' patterns must be relative"),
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


# ------------------------------------------------- regressions from PR152 review
#
# One test per reproduced probe in the Codex review of PR152. Each asserts the
# exact finding (or its absence), not only the exit code, so a fix that fails
# for a different reason does not pass.

KEY_HEADER = "-----BEGIN RSA PRIVATE KEY-----"


def test_malformed_text_globs_never_disables_the_forbidden_scan(tmp_path, capsys):
    root = _repo(tmp_path, {"a.md": KEY_HEADER + "\n"}, config={"text_globs": {}})
    code = text_checks.main(["--root", str(root)])
    captured = capsys.readouterr()
    assert code == 2 and captured.out == ""


@pytest.mark.parametrize("name,content", [
    ("references.bib", "@misc{x, note={" + KEY_HEADER + "}}\n"),
    (".env", "KEY=" + KEY_HEADER + "\n"),
    ("notes/config.yaml", "key: " + KEY_HEADER + "\n"),
])
def test_forbidden_scan_covers_non_prose_text_files(tmp_path, capsys, name, content):
    root = _repo(tmp_path, {name: content})
    code, findings = _run_json(root, capsys, "--check", "forbidden")
    assert code == 1
    assert [(f["path"], f["line"]) for f in findings] == [(name, 1)]


def test_forbidden_scan_skips_binary_files(tmp_path, capsys):
    (tmp_path / "figure.png").write_bytes(b"\x89PNG\0\0" + KEY_HEADER.encode())
    code, findings = _run_json(tmp_path, capsys, "--check", "forbidden")
    assert code == 0 and findings == []


def test_forbidden_globs_narrow_the_scan(tmp_path, capsys):
    root = _repo(tmp_path, {"a.md": KEY_HEADER + "\n", "vendor/b.txt": KEY_HEADER + "\n"},
                 config={"forbidden_globs": ["**/*.md"]})
    code, findings = _run_json(root, capsys, "--check", "forbidden")
    assert code == 1 and [f["path"] for f in findings] == ["a.md"]


@pytest.mark.parametrize("readme,files", [
    ("[notes](notes(v1).md)\n", {"notes(v1).md": "ok\n"}),
    ("[notes](my%20notes.md)\n", {"my notes.md": "ok\n"}),
    ("[notes](<my notes.md>)\n", {"my notes.md": "ok\n"}),
    ("[notes](a\\(b.md)\n", {"a(b.md": "ok\n"}),
    ("[notes](notes.md \"title\")\n", {"notes.md": "ok\n"}),
    ("[^1]: a footnote, not a link\n", {}),
    # Prose that merely starts with a bracketed label is not a definition.
    ("[user-stated 2026-08-31]: **the cluster runs on cluster, but\n", {}),
    ("[ref]: notes.md \"Title\"\n", {"notes.md": "ok\n"}),
])
def test_existing_link_forms_pass(tmp_path, capsys, readme, files):
    root = _repo(tmp_path, {"README.md": readme, **files})
    code, findings = _run_json(root, capsys, "--check", "links")
    assert code == 0 and findings == []


@pytest.mark.parametrize("readme,target,line", [
    ("[notes][n]\n\n[n]: does-not-exist.md\n", "does-not-exist.md", 3),
    ("[n]: <missing file.md>\n", "missing file.md", 1),
    ("[n]: missing.md 'Title'\n", "missing.md", 1),
    ("ok\n[notes](gone(v2).md)\n", "gone(v2).md", 2),
    ("[notes](missing%20notes.md)\n", "missing%20notes.md", 1),
])
def test_broken_link_forms_are_reported(tmp_path, capsys, readme, target, line):
    root = _repo(tmp_path, {"README.md": readme})
    code, findings = _run_json(root, capsys, "--check", "links")
    assert code == 1
    assert findings == [{"check": "links", "path": "README.md", "line": line,
                         "message": f"link target '{target}' does not exist"}]


def test_markdown_files_are_selected_after_glob_expansion(tmp_path, capsys):
    root = _repo(tmp_path, {"README.md": "[missing](does-not-exist.md)\n"},
                 config={"text_globs": ["**/*"]})
    code, findings = _run_json(root, capsys, "--check", "links")
    assert code == 1 and [f["path"] for f in findings] == ["README.md"]


def test_tilde_fenced_code_is_not_scanned_for_citations(tmp_path, capsys):
    root = _repo(tmp_path, {"references.bib": BIB, "README.md": "~~~text\n[@example]\n~~~\n"})
    code, findings = _run_json(root, capsys, "--check", "references")
    assert code == 0 and findings == []


def test_line_numbers_survive_fenced_code_masking(tmp_path, capsys):
    root = _repo(tmp_path, {"references.bib": BIB,
                            "README.md": "```text\nexample\n```\n\n[@missing]\n"})
    code, findings = _run_json(root, capsys, "--check", "references")
    assert code == 1 and [(f["path"], f["line"]) for f in findings] == [("README.md", 5)]


def test_latex_cite_with_whitespace_is_checked(tmp_path, capsys):
    root = _repo(tmp_path, {"references.bib": BIB,
                            "draft.tex": "\\cite {missing2099}\n\\citep * [p.~3] {jones2020bar}\n"})
    code, findings = _run_json(root, capsys, "--check", "references")
    assert code == 1
    assert [(f["line"], f["message"]) for f in findings] == [
        (1, "cited key 'missing2099' is not in any bibliography")]


def test_a_directory_does_not_satisfy_a_required_file(tmp_path, capsys):
    root = _repo(tmp_path, {"2026-paper/README.md/placeholder": ""},
                 config={"required": [{"glob": "2026-*", "files": ["README.md"]}]})
    code, findings = _run_json(root, capsys, "--check", "structure")
    assert code == 1
    assert findings == [{"check": "structure", "path": "2026-paper", "line": None,
                         "message": "required file 'README.md' is missing"}]


def test_workflow_template_runs_unedited_on_an_empty_repository(tmp_path):
    """The documented install route is a plain copy. Run the workflow's own
    command, extracted from the template, in a copied empty repository."""
    import re
    import shlex
    import subprocess
    import sys

    workflow = (ROOT / "templates/_github/workflows/text-checks.yml.tmpl").read_text()
    assert not re.search(r"(?<!\$)\{\{", workflow), "template still carries a placeholder"
    command = re.search(r"^\s+run: (python3 .+)$", workflow, re.MULTILINE).group(1)
    (tmp_path / ".github/scripts").mkdir(parents=True)
    (tmp_path / ".github/scripts/text_checks.py").write_bytes(SCRIPT.read_bytes())
    argv = shlex.split(command)
    argv[0] = sys.executable
    result = subprocess.run(argv, cwd=tmp_path, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert "text-checks: 0 finding(s)" in result.stdout


# ------------------------------------------- regressions from PR152 re-review
#
# The second Codex review (comment 6041884806) at head 1df86eb. Fixtures are
# adopted from its executable test_regressions.py, with exact assertions.


def test_custom_rule_does_not_reject_its_own_declaration(tmp_path, capsys):
    root = _repo(tmp_path, {"README.md": "# clean\n"}, config={"forbidden": [{"pattern": "ACME"}]})
    code, findings = _run_json(root, capsys, "--check", "forbidden")
    assert code == 0 and findings == []


def test_custom_rule_still_matches_real_content(tmp_path, capsys):
    root = _repo(tmp_path, {"README.md": "ACME\n"}, config={"forbidden": [{"pattern": "ACME"}]})
    code, findings = _run_json(root, capsys, "--check", "forbidden")
    assert code == 1 and [(f["path"], f["line"]) for f in findings] == [("README.md", 1)]


def test_builtin_secret_patterns_still_apply_to_the_config_file(tmp_path, capsys):
    root = _repo(tmp_path, {"README.md": "# clean\n"},
                 config={"forbidden": [{"pattern": "ACME", "reason": KEY_HEADER}]})
    code, findings = _run_json(root, capsys, "--check", "forbidden")
    assert code == 1
    assert [f["path"] for f in findings] == [".agents/text-checks.json"]


def test_wrapped_reference_definition_is_checked(tmp_path, capsys):
    root = _repo(tmp_path, {"README.md": "[notes][n]\n\n[n]:\n  gone.md\n"})
    code, findings = _run_json(root, capsys, "--check", "links")
    assert code == 1
    assert findings == [{"check": "links", "path": "README.md", "line": 3,
                         "message": "link target 'gone.md' does not exist"}]


def test_label_line_followed_by_prose_is_not_a_definition(tmp_path, capsys):
    root = _repo(tmp_path, {"README.md": "[note]:\nthis line is prose, not a destination\n"})
    code, findings = _run_json(root, capsys, "--check", "links")
    assert code == 0 and findings == []


@pytest.mark.parametrize("check", ["links", "references"])
def test_multiline_inline_code_is_not_prose(tmp_path, capsys, check):
    root = _repo(tmp_path, {"references.bib": BIB,
                            "README.md": "Example `code\n[missing](gone.md) [@missing]\nend`\n"})
    code, findings = _run_json(root, capsys, "--check", check)
    assert code == 0 and findings == []


def test_a_blank_line_ends_an_unclosed_code_span(tmp_path, capsys):
    root = _repo(tmp_path, {"README.md": "Stray `backtick\n\n[missing](gone.md) and `x`\n"})
    code, findings = _run_json(root, capsys, "--check", "links")
    assert code == 1 and [(f["path"], f["line"]) for f in findings] == [("README.md", 3)]


def test_line_numbers_survive_multiline_code_spans(tmp_path, capsys):
    root = _repo(tmp_path, {"references.bib": BIB,
                            "README.md": "A `span\nacross` lines\n\n[@missing]\n"})
    code, findings = _run_json(root, capsys, "--check", "references")
    assert code == 1 and [(f["path"], f["line"]) for f in findings] == [("README.md", 4)]


def test_protocol_relative_urls_are_external(tmp_path, capsys):
    root = _repo(tmp_path, {"README.md": "[cdn](//example.org/lib.js)\n"})
    code, findings = _run_json(root, capsys, "--check", "links")
    assert code == 0 and findings == []


@pytest.mark.parametrize("make", ["absent", "file"])
def test_root_that_is_not_a_directory_is_an_input_error(tmp_path, capsys, make):
    root = tmp_path / "target"
    if make == "file":
        root.write_text("not a directory\n")
    code = text_checks.main(["--root", str(root), "--json"])
    captured = capsys.readouterr()
    assert code == 2 and captured.out == "" and "not an existing directory" in captured.err


# ----------------------------------------- regression from PR152 third review
#
# Comment 6042334834 at head 0621fea: grouping prose lines across block starts
# let a stray backtick pair with one in a later block and hide a real link.


@pytest.mark.parametrize("content,check,line", [
    ("Stray `backtick\n# Heading\n[missing](gone.md) and `x`\n", "links", 3),
    ("Stray `backtick\n- [missing](gone.md) and `x`\n", "links", 2),
    ("Stray `backtick\n1. [missing](gone.md) and `x`\n", "links", 2),
    ("Stray `backtick\n> [missing](gone.md) and `x`\n", "links", 2),
    ("Stray `backtick\n***\n[missing](gone.md) and `x`\n", "links", 3),
    ("Stray `backtick\n# Heading\n[@missing] and `x`\n", "references", 3),
    ("# Heading with `stray\nprose [missing](gone.md) and `x`\n", "links", 2),
])
def test_code_spans_end_at_block_boundaries(tmp_path, capsys, content, check, line):
    root = _repo(tmp_path, {"references.bib": BIB, "README.md": content})
    code, findings = _run_json(root, capsys, "--check", check)
    assert code == 1 and [(f["path"], f["line"]) for f in findings] == [("README.md", line)]


def test_code_span_continues_within_a_list_item_paragraph(tmp_path, capsys):
    root = _repo(tmp_path, {"README.md": "- item `code\n  [missing](gone.md)\n  end`\n"})
    code, findings = _run_json(root, capsys, "--check", "links")
    assert code == 0 and findings == []


# ----------------------------------------- regression from PR152 fourth review
#
# Comment 6042531435 at head 3162744: the block-start rule split quoted
# paragraphs on every line and let any ordered marker interrupt a paragraph.
# Fixtures from the review's cases.json, with exact assertions.


@pytest.mark.parametrize("content,check", [
    ("> Example `code\n> [missing](gone.md)\n> end`\n", "links"),
    ("> Example `code\n> [@missing]\n> end`\n", "references"),
    ("Example `code\n2. [missing](gone.md)\nend`\n", "links"),
    ("- item `code\n  [missing](gone.md)\n  end`\n", "links"),
])
def test_code_span_continues_where_commonmark_continues_the_paragraph(tmp_path, capsys, content, check):
    root = _repo(tmp_path, {"references.bib": BIB, "README.md": content})
    code, findings = _run_json(root, capsys, "--check", check)
    assert code == 0 and findings == []


@pytest.mark.parametrize("content,line", [
    ("Stray `backtick\n1. [missing](gone.md) and `x`\n", 2),
    ("Stray `backtick\n> [missing](gone.md) and `x`\n", 2),
    # An empty quoted line ends the quoted paragraph.
    ("> Stray `backtick\n>\n> [missing](gone.md) and `x`\n", 3),
])
def test_real_block_transitions_still_end_code_spans(tmp_path, capsys, content, line):
    root = _repo(tmp_path, {"README.md": content})
    code, findings = _run_json(root, capsys, "--check", "links")
    assert code == 1 and [(f["path"], f["line"]) for f in findings] == [("README.md", line)]


# ------------------------------------------ regression from PR152 fifth review
#
# Comment 6042724551 at head 9513ab8: continuing a container (a list, a quote)
# was confused with continuing a paragraph. Fixtures from its cases.json plus
# controls for every container shape the masking now distinguishes.


@pytest.mark.parametrize("content,line", [
    ("1. Stray `backtick\n2. [missing](gone.md) and `x`\n", 2),
    ("- Stray `backtick\n- [missing](gone.md) and `x`\n", 2),
    ("> Stray `backtick\n> # Heading\n> [missing](gone.md) and `x`\n", 3),
    ("> Stray `backtick\n> ***\n> [missing](gone.md) and `x`\n", 3),
    ("> Stray `backtick\n> - [missing](gone.md) and `x`\n", 2),
    ("> Stray `backtick\n> > [missing](gone.md) and `x`\n", 2),
])
def test_container_boundaries_end_code_spans(tmp_path, capsys, content, line):
    root = _repo(tmp_path, {"README.md": content})
    code, findings = _run_json(root, capsys, "--check", "links")
    assert code == 1 and [(f["path"], f["line"]) for f in findings] == [("README.md", line)]


@pytest.mark.parametrize("content", [
    "1. item `code\n   [missing](gone.md)\n   end`\n",
    "> > nested `code\n> > [missing](gone.md)\n> > end`\n",
    "> lazy `code\n[missing](gone.md) end`\n",
])
def test_code_span_continues_inside_one_container_paragraph(tmp_path, capsys, content):
    root = _repo(tmp_path, {"README.md": content})
    code, findings = _run_json(root, capsys, "--check", "links")
    assert code == 0 and findings == []


# ------------------------------------------ regression from PR152 sixth review
#
# Comment 6043332696 at head e4d732b: an indented marker inside a list item is
# nested content, not the next sibling item. Fixtures from parent-results.json.


@pytest.mark.parametrize("content", [
    "1. item `code\n   2. [missing](gone.md)\n   end`\n",
    "> 1. item `code\n>    2. [missing](gone.md)\n>    end`\n",
    "- item `code\n  2. [missing](gone.md)\n  end`\n",
])
def test_nested_ordered_marker_continues_the_item_paragraph(tmp_path, capsys, content):
    root = _repo(tmp_path, {"README.md": content})
    code, findings = _run_json(root, capsys, "--check", "links")
    assert code == 0 and findings == []


@pytest.mark.parametrize("content,line", [
    ("1. Stray `backtick\n2. [missing](gone.md) and `x`\n", 2),
    ("10. Stray `backtick\n11. [missing](gone.md) and `x`\n", 2),
    ("  1. Stray `backtick\n  2. [missing](gone.md) and `x`\n", 2),
    # Left of the item's content column (4 for "10. "), so a sibling, not nested.
    ("10. Stray `backtick\n  2. [missing](gone.md) and `x`\n", 2),
    # A nested list that starts at 1 interrupts the item paragraph.
    ("1. Stray `backtick\n   1. [missing](gone.md) and `x`\n", 2),
])
def test_sibling_or_new_list_markers_still_end_the_item_paragraph(tmp_path, capsys, content, line):
    root = _repo(tmp_path, {"README.md": content})
    code, findings = _run_json(root, capsys, "--check", "links")
    assert code == 1 and [(f["path"], f["line"]) for f in findings] == [("README.md", line)]


# ------------------------------- regression from consumer-b PR #5 review
#
# Codex BLOCK of 4 November 2026: a non-empty glob list that matched no file
# disabled its checks and the run passed with zero findings. Ported from the
# reviewed proposal in that review's record, narrowed to selections the
# configuration sets (Tobias, 9 November 2026): the defaults may match nothing,
# so the template still runs unedited on an empty repository.


def _run_selection(tmp_path: Path, capsys, files: dict, config: dict | None = None,
                   checks: tuple[str, ...] = ()) -> tuple[int, str, str]:
    # The configuration lives outside the root so it never enters a selection.
    root = tmp_path / "repo"
    root.mkdir(parents=True)
    for relative, content in files.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content if isinstance(content, bytes) else content.encode())
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(config or {}))
    argv = ["--root", str(root), "--config", str(config_path), "--json"]
    for check in checks:
        argv += ["--check", check]
    code = text_checks.main(argv)
    out, err = capsys.readouterr()
    return code, out, err


@pytest.mark.parametrize("key", ["text_globs", "forbidden_globs"])
def test_glob_matching_no_file_is_a_configuration_error(tmp_path, capsys, key):
    code, _, err = _run_selection(tmp_path, capsys, {"README.md": "# Valid text\n"}, {key: ["**/*.mdd"]})
    assert code == 2 and key in err


def test_both_mistyped_selections_still_fail(tmp_path, capsys):
    files = {"README.md": "[missing](absent.md)\nREVIEW_SENTINEL\n"}
    config = {"text_globs": ["**/*.mdd"], "forbidden_globs": ["**/*.mdd"]}
    code, _, err = _run_selection(tmp_path, capsys, files, config)
    assert code == 2 and "text_globs" in err


@pytest.mark.parametrize("key,check", [("text_globs", "links"), ("forbidden_globs", "forbidden")])
def test_exclusions_cannot_empty_a_configured_selection(tmp_path, capsys, key, check):
    files = {"build/README.md": "# Excluded\n"}
    code, _, err = _run_selection(tmp_path, capsys, files, {key: ["**/*.md"]}, checks=(check,))
    assert code == 2 and key in err


def test_frozen_text_does_not_count_as_link_scope(tmp_path, capsys):
    files = {"submitted/README.md": "[old](missing.md)\n"}
    code, _, err = _run_selection(tmp_path, capsys, files, {"text_globs": ["**/*.md"]}, checks=("links",))
    assert code == 2 and "text_globs" in err


def test_default_selections_may_match_nothing(tmp_path, capsys):
    code, out, err = _run_selection(tmp_path, capsys, {"build/README.md": "# Excluded\n"})
    assert code == 0 and json.loads(out)["findings"] == [], err


def test_frozen_content_stays_in_forbidden_scope(tmp_path, capsys):
    code, out, _ = _run_selection(
        tmp_path, capsys, {"submitted/README.md": "REVIEW_SENTINEL\n"},
        {"forbidden": [{"pattern": "REVIEW_SENTINEL"}]}, checks=("forbidden",),
    )
    assert code == 1 and [f["check"] for f in json.loads(out)["findings"]] == ["forbidden"]


def test_binary_only_configured_forbidden_scope_is_rejected(tmp_path, capsys):
    files = {"image.bin": b"binary\x00content"}
    code, _, err = _run_selection(tmp_path, capsys, files, {"forbidden_globs": ["**/*"]}, checks=("forbidden",))
    assert code == 2 and "forbidden_globs" in err


def test_only_the_checks_that_run_need_files(tmp_path, capsys):
    files = {"notes.txt": "Clean text\n"}
    code, _, err = _run_selection(tmp_path, capsys, files, {"text_globs": ["**/*.mdd"]}, checks=("forbidden",))
    assert code == 0, err
    code, _, err = _run_selection(
        tmp_path / "second", capsys, files,
        {"text_globs": ["**/*.mdd"], "forbidden_globs": ["**/*.mdd"]}, checks=("structure",),
    )
    assert code == 0, err


def test_valid_selection_still_reports_violations(tmp_path, capsys):
    code, out, _ = _run_selection(
        tmp_path, capsys, {"README.md": "[missing](absent.md)\nREVIEW_SENTINEL\n"},
        {"forbidden": [{"pattern": "REVIEW_SENTINEL"}]},
    )
    assert code == 1 and {f["check"] for f in json.loads(out)["findings"]} == {"links", "forbidden"}
