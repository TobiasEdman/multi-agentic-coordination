"""The documentation index and the start page stay complete and resolvable.

The consumer behind issue #2 read for about six hours before finding why
dispatch never ran. ``docs/README.md`` sorts every document by audience so a
reader can skip the rest; these tests keep that true as documents are added,
and keep the start page short and its links live.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
DOCS = ROOT / "docs"
INDEX = DOCS / "README.md"
START = DOCS / "start.md"
_LINK = re.compile(r"\]\(([^)\s]+)\)")


def _links(path: Path) -> list[str]:
    return [target for target in _LINK.findall(path.read_text(encoding="utf-8"))
            if not re.match(r"^[a-z]+:", target)]


def _slug(heading: str) -> str:
    """GitHub's anchor for a Markdown heading."""
    text = re.sub(r"[^\w\- ]", "", heading.strip().lower())
    return text.replace(" ", "-")


def _anchors(path: Path) -> set[str]:
    """Heading slugs, plus explicit ``<a id="...">`` anchors, which some
    documents (the conventions) declare inside their headings."""
    text = path.read_text(encoding="utf-8")
    slugs = {_slug(re.sub(r"<[^>]+>", "", line.lstrip("#")))
             for line in text.splitlines() if line.startswith("#")}
    return slugs | set(re.findall(r'<a (?:id|name)="([^"]+)"', text))


def test_every_document_under_docs_is_in_the_index():
    """Mutant: a new document added without a row, which is how a reader ends
    up listing the directory instead of reading the index."""
    linked = {(DOCS / target.split("#", 1)[0]).resolve() for target in _links(INDEX)}
    linked_dirs = [path for path in linked if path.is_dir()]
    missing = [
        str(path.relative_to(DOCS)) for path in sorted(DOCS.rglob("*.md"))
        if path != INDEX and path.resolve() not in linked
        and not any(directory in path.resolve().parents for directory in linked_dirs)
    ]
    assert missing == []


@pytest.mark.parametrize("page", [INDEX, START], ids=["index", "start"])
def test_every_relative_link_and_anchor_resolves(page):
    broken = []
    for target in _links(page):
        file_part, _, anchor = target.partition("#")
        resolved = (page.parent / file_part).resolve() if file_part else page
        if not resolved.exists():
            broken.append(target)
        elif anchor and resolved.suffix == ".md" and anchor not in _anchors(resolved):
            broken.append(target)
    assert broken == []


def test_the_start_page_stays_short_and_states_the_limits_first():
    """The page is for a reader who should not need the rest; the four
    limits come before the steps, because each one stops dispatch."""
    text = START.read_text(encoding="utf-8")
    assert len(text.splitlines()) <= 150
    assert text.index("## Check these four limits first") < text.index("## Try it")


def test_the_readme_sends_a_new_reader_to_the_start_page_first():
    text = (ROOT / "README.md").read_text(encoding="utf-8")
    first_section = text.index("\n## ")
    assert "docs/start.md" in text[:first_section]
    assert "docs/README.md" in text[:first_section]


def test_the_slug_matches_github_for_the_headings_the_pages_link():
    assert _slug("Review-only on an unprotected base") == "review-only-on-an-unprotected-base"
    assert _slug("Vendors: V") == "vendors-v"
    assert _slug("2. Advisory CI review lane (optional)") == "2-advisory-ci-review-lane-optional"
    assert "cooperation-tiers" in _anchors(DOCS / "conventions-multi-agent.md")
