# Text checks — the required CI for Tier 1 repositories

Tier 1 repositories (articles, proposals, memos; see
[`conventions-multi-agent.md` §11](conventions-multi-agent.md#cooperation-tiers))
have no tests to run. Their required check is this one: an offline,
standard-library, read-only script that fails a pull request when the text
itself is inconsistent or unsafe to keep. It is deliberately not a model
review; a hosted reviewer is a separate optional addition
([plan decision 2](plans/tiers-2026-10-06.md)).

Source: [`templates/_github/scripts/text_checks.py`](../templates/_github/scripts/text_checks.py),
materialised at `<repo>/.github/scripts/text_checks.py`, run by
[`templates/_github/workflows/text-checks.yml.tmpl`](../templates/_github/workflows/text-checks.yml.tmpl)
as the `text-checks` context on every pull request. Until the `text` installer
profile exists (plan item 4), install it by copying, with no edits:

```bash
mkdir -p .github/scripts .github/workflows
cp <multi-agentic>/templates/_github/scripts/text_checks.py .github/scripts/text_checks.py
cp <multi-agentic>/templates/_github/workflows/text-checks.yml.tmpl .github/workflows/text-checks.yml
```

The workflow has no placeholders; repository settings go in the
configuration file below. Then make `text-checks` a required context on the
protected branch.

## The four checks

| Check | Finding when |
|---|---|
| `references` | A key cited in `*.tex` (`\cite`, `\citep`, `\citet`, `\textcite`, `\parencite`, `\autocite`, `\footcite`, starred, optional-argument and whitespace-separated forms) or in Markdown inside brackets (`[@key]`, `[see @a; @b, p. 3]`) is in no `*.bib` file; or a bibliography key is defined twice. A bare `@name` in prose is not a citation: it is a mention, an e-mail address or an import. LaTeX comments and Markdown code (backtick or tilde fences, inline spans including spans that continue across lines within a paragraph) are not scanned. |
| `links` | A relative destination in a Markdown file (`.md`, `.markdown`, selected from `text_globs` after expansion) does not exist: inline links and images, including balanced parentheses, `<angle brackets>`, backslash escapes and percent-encoding such as `my%20notes.md`, and reference definitions (`[label]: target`). External URLs (including protocol-relative `//host/...`), `mailto:` and `#anchors` are not fetched or checked; a reference definition's destination may be on the line after the colon; `[^n]:` footnotes are not links. |
| `forbidden` | A built-in secret pattern (private key block, GitHub, OpenAI-style, AWS or Slack token shapes) or a repository-declared pattern appears in any file selected by `forbidden_globs` (default: every file), including bibliographies, dotfiles such as `.env` and frozen directories. Binary files are skipped. |
| `structure` | A directory matching a `required` rule lacks one of its required files (a directory of that name does not count); or a `singleton_files` entry exists anywhere except the repository root or a frozen directory. |

## Configuration

`<repo>/.agents/text-checks.json`, every key optional:

```json
{
  "text_globs": ["**/*.md", "**/*.tex"],
  "bib_globs": ["references.bib", "**/*.bib"],
  "forbidden_globs": ["**/*"],
  "exclude_dirs": [".git", "build", "node_modules", ".venv"],
  "frozen_dirs": ["submitted"],
  "forbidden": [{"pattern": "\\bACME\\b", "reason": "partner name outside its consortium folder"}],
  "required": [{"glob": "20*/", "files": ["README.md"]}],
  "singleton_files": ["references.bib"]
}
```

`frozen_dirs` are build artefacts such as a flattened submission: the
reference and link checks skip them, and they are the only place a singleton
file may be duplicated. The forbidden check never skips them, because a leaked
secret in a frozen copy is still a leak. The configuration is validated
before any check runs: an unknown key, a value of the wrong type, an empty
`text_globs` or `forbidden_globs`, a malformed rule, an invalid regular
expression or unreadable JSON exits with code 2 and no findings, so a broken
configuration cannot pass as a clean run. The same holds for a list the
configuration sets that, as a whole, matches no file once `exclude_dirs`
apply, checked for each check that runs: `text_globs` (outside `frozen_dirs`)
for the reference and link checks, and `forbidden_globs` (at least one
non-binary file) for the forbidden scan. So `"text_globs": ["**/*.mdd"]` fails
instead of switching the checks off. Not caught: one mistyped pattern among
others that still match (`["**/*.mdd", "**/*.tex"]` selects only `.tex`
files, so the link check, which reads Markdown, has nothing to read), and
exclusions that remove every file a default would select. The defaults may
match nothing, so the workflow still runs unedited on an empty repository. A
key copied from the example above counts as set, even when it equals the
default, so an empty repository that copies the example exits 2 until it has a
matching file. Glob patterns must be relative to the repository root. A
`--root` that is not an existing directory also exits 2.

The configuration file itself is scanned only for the built-in secret
patterns: it declares the repository's own `forbidden` patterns, so matching
them there would make every rule reject its own declaration.

## Running it locally

```bash
python3 -I .github/scripts/text_checks.py --root . --json
```

Exit code 0 means no findings, 1 means findings (listed with path and line),
2 means a configuration error. `--check references` (repeatable) runs a subset.

## What it does not do

It does not judge whether a citation supports the claim, whether a link
points at the right thing, or whether the prose is any good. Those are the
reviewer's job under the docs and source-fidelity lenses (plan item 5). It
establishes only that the text is internally consistent and free of the
content the repository has said may not appear.
