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
profile exists (plan item 4), copy both files into the repository by hand and
make `text-checks` a required context on its protected branch.

## The four checks

| Check | Finding when |
|---|---|
| `references` | A key cited in `*.tex` (`\cite`, `\citep`, `\citet`, `\textcite`, `\parencite`, `\autocite`, `\footcite`, starred and optional-argument forms) or `*.md` (`[@key]`, `@key`) is in no `*.bib` file; or a bibliography key is defined twice. LaTeX comments and Markdown code are not scanned. |
| `links` | A relative Markdown link or image target does not exist. External URLs, `mailto:` and `#anchors` are not fetched or checked. |
| `forbidden` | A built-in secret pattern (private key block, GitHub, OpenAI-style, AWS or Slack token shapes) or a repository-declared pattern appears anywhere, including frozen directories. |
| `structure` | A directory matching a `required` rule lacks one of its required files; or a `singleton_files` entry exists anywhere except the repository root or a frozen directory. |

## Configuration

`<repo>/.agents/text-checks.json`, every key optional:

```json
{
  "text_globs": ["**/*.md", "**/*.tex"],
  "bib_globs": ["references.bib", "**/*.bib"],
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
secret in a frozen copy is still a leak. An unknown key, a malformed rule or
unreadable JSON exits with code 2 and no findings, so a broken configuration
cannot pass as a clean run.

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
