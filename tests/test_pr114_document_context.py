"""Refusal regressions for document context and literal bound field values.

Two escapes reached the production paths of PR114 after the per-line rendered
projection landed:

* ``_refuse_revocation`` walks physical lines, so a line that the document
  renders as paragraph continuation or list content was re-read as a block of
  its own. An indented continuation became an indented CODE block, which keeps
  link syntax literal, and a visible revocation was accepted.
* ``_refuse_hidden_block`` prepares each bound field with ``parseInline``, so a
  value whose own characters are markup — ``_main_``, or a branch containing
  literal backticks — could not match the code span that shows it verbatim.

Two further findings are covered here. Forcing one spelling per SOURCE onto
every bound field of a tuple is a limitation that predates this work: a bare
``TobiasEdman/_repo_#1`` beside a code-spanned ``_main_`` needs the rendered
reading for one field and the literal reading for the other, and neither
single projection reads both. Supplying the literal spelling as a second
source pairing, however, was a regression introduced while closing the escape
above: it made the gate declaration counter compare a rendered scan against a
literally spelled canonical id, so an authenticated ``GATE declared _g_`` read
as a hidden declaration that no later canonical clear can repair. Readings are
now resolved per field, which answers both.

All of these are refusal-only readings. The controls below are as load-bearing
as the regressions: a genuine code block must stay inert, a scope on a later
physical line must still not attach to an earlier unscoped revocation, an
unrelated code-spanned branch or work object must not refuse, a genuinely
additional hidden declaration must still refuse, and a rendered tail must
still never be lexed as markup a second time.
"""

import itertools
import re
import time

import pytest
from markdown_it import MarkdownIt

import test_comms_protocol as f
from agentic_task import comms_protocol as cp

RENDERER = MarkdownIt("commonmark")
LINK = "[REVOKE](https://example.test/)"
# A work object whose own characters are emphasis markup, so its rendered and
# literal readings differ. Used to keep the noisy scanners honest.
MARKUP_WO = "TobiasEdman/_repo_#1"


def _branch_block_body(field):
    """The canonical later BLOCK with a linked decision and a code-span branch."""
    return (
        f._later_block_comment()["body"]
        .replace("VERDICT BLOCK", "VERDICT [BLOCK](https://example.test/)")
        .replace("baseRefName=main", "baseRefName=" + field)
    )


@pytest.mark.parametrize(
    "body",
    [
        pytest.param(f"Note:\n    {LINK} merge to claude", id="lazy-continuation"),
        pytest.param(f"- context\n\n    {LINK} merge to claude", id="list-content"),
        pytest.param(
            "Note:\n    [REVOKE][r] merge to claude\n\n[r]: https://example.test/",
            id="continuation-plus-global-reference",
        ),
        pytest.param(
            "Note:\n    [REVOKE][r] merge to claude\n\n[r]:\n  https://example.test/",
            id="continuation-plus-multiline-destination",
        ),
        pytest.param(f"Note:\n\t{LINK} merge to claude", id="tab-indented-continuation"),
    ],
)
def test_document_context_revocation_is_not_hidden_by_line_scanning(monkeypatch, body):
    """A continuation line must project with the context the document gives it."""
    assert '<a href="https://example.test/">REVOKE</a> merge to claude' in RENDERER.render(body)
    grant, _ = f._principal_grant_with_history(monkeypatch, body, scope=f.WO)
    with pytest.raises(cp.ProtocolError, match="revoked"):
        cp._verify_principal_grant(grant)


def test_genuine_code_block_line_stays_inert(monkeypatch):
    """Context, not indentation, decides: a real code block shows its syntax.

    With a blank line before it the indented line is an indented code block
    rather than a continuation, so a reader sees literal brackets and there is
    no visible revocation to refuse. Rendering every line inline regardless of
    context would lose this distinction.
    """
    body = f"Sample of the syntax:\n\n    {LINK} merge to claude"
    rendered = RENDERER.render(body)
    assert "<code>" in rendered and "<a href" not in rendered
    grant, _ = f._principal_grant_with_history(monkeypatch, body, scope=f.WO)
    cp._verify_principal_grant(grant)


def test_continuation_keeps_its_own_adjacent_scope(monkeypatch):
    """A scope on the continuation line itself still binds to that revocation."""
    grant, _ = f._principal_grant_with_history(
        monkeypatch, f"Note:\n    {LINK} merge to claude object=Other/project#1", scope=f.WO
    )
    cp._verify_principal_grant(grant)


def test_following_scope_line_inside_one_paragraph_cannot_narrow_revocation(monkeypatch):
    """Document context must not become line joining.

    Both lines belong to one rendered paragraph, but the scope sits on a later
    physical line, so the revocation above it stays unscoped and kills the
    grant. Joining the paragraph's lines would silently narrow it instead.
    """
    body = f"Note:\n    {LINK} merge to claude\n    object=Other/project#1"
    grant, _ = f._principal_grant_with_history(monkeypatch, body, scope=f.WO)
    with pytest.raises(cp.ProtocolError, match="revoked"):
        cp._verify_principal_grant(grant)


def test_removing_inline_document_context_reopens_the_gate(monkeypatch):
    """Document context closes the continuation escape; references do not.

    Two independent mechanisms now close it, so this test was retargeted when
    the second arrived. The inline-line context renders one physical line the
    way the document reads it; the document scan reads the whole rendering,
    which resolves the same continuation. Dropping EITHER still refuses --
    that redundancy is asserted below as a fact, not assumed -- and dropping
    BOTH reopens the gate, which is what makes document context load-bearing
    rather than decorative.
    """
    real = cp._document_context

    def drop(*, inline: bool = False, blocks: bool = False):
        def context(body):
            references, inline_lines, literal_lines, rendered = real(body)
            return (
                references,
                frozenset() if inline else inline_lines,
                literal_lines,
                () if blocks else rendered,
            )

        return context

    grant, _ = f._principal_grant_with_history(
        monkeypatch, f"Note:\n    {LINK} merge to claude", scope=f.WO
    )
    with pytest.raises(cp.ProtocolError, match="revoked"):
        cp._verify_principal_grant(grant)

    # Either mechanism alone still sees it.
    for dropped in (drop(inline=True), drop(blocks=True)):
        monkeypatch.setattr(cp, "_document_context", dropped)
        with pytest.raises(cp.ProtocolError, match="revoked"):
            cp._verify_principal_grant(grant)

    # Neither: the continuation escape is open again.
    monkeypatch.setattr(cp, "_document_context", drop(inline=True, blocks=True))
    cp._verify_principal_grant(grant)


@pytest.mark.parametrize(
    ("branch", "field"),
    [
        pytest.param("_main_", "`_main_`", id="emphasis-characters"),
        pytest.param("`main`", "`` `main` ``", id="literal-backticks"),
        pytest.param("main", "`main`", id="plain-name-control"),
    ],
)
def test_code_spanned_bound_branch_cannot_hide_a_veto(branch, field):
    """A code span shows the bound value verbatim; the field must match it.

    ``parseInline`` of the field deletes the emphasis or span delimiters, so
    the rendered source has to be read against the literal spelling too. All
    three names pass ``git check-ref-format``.
    """
    body = _branch_block_body(field)
    rendered = RENDERER.render(body)
    assert '<a href="https://example.test/">BLOCK</a>' in rendered
    assert f"baseRefName=<code>{branch}</code>" in rendered
    verdict = f._verdict(base_ref_name=branch)
    with pytest.raises(cp.ProtocolError, match="hidden BLOCK"):
        cp._later_block_count(verdict, [f._later_block_comment(body=body)], 1)


@pytest.mark.parametrize("field", ["`_other_`", "`` `other` ``", "`main-other`"])
def test_unrelated_code_spanned_branch_is_not_a_veto(field):
    """The literal reading matches a bound value, not any code span."""
    verdict = f._verdict(base_ref_name="_main_")
    block = f._later_block_comment(body=_branch_block_body(field))
    assert cp._later_block_count(verdict, [block], 1) == 0


def test_removing_the_literal_field_reading_reopens_the_gate(monkeypatch):
    """The rendered reading alone cannot see a value its own parse deletes."""
    verdict = f._verdict(base_ref_name="_main_")
    block = f._later_block_comment(body=_branch_block_body("`_main_`"))
    with pytest.raises(cp.ProtocolError, match="hidden BLOCK"):
        cp._later_block_count(verdict, [block], 1)
    # Leave the rendered SOURCE in place and drop only its second field
    # reading, so the loss cannot be attributed to losing the source.
    monkeypatch.setattr(cp, "_FIELD_READINGS", {})
    assert cp._later_block_count(verdict, [block], 1) == 0


def test_mixed_bound_fields_each_use_their_own_reading():
    """One projection per SOURCE, one reading per FIELD.

    The work object is emphasised in bare prose, so only its rendered spelling
    appears; the branch is code-spanned, so only its literal spelling does.
    Forcing both fields onto a single projection missed this veto entirely.
    """
    work_object = "TobiasEdman/_repo_#1"
    repo, number = work_object.split("#")
    body = _branch_block_body("`_main_`").replace(f.WO, work_object)
    rendered = RENDERER.render(body)
    assert "TobiasEdman/<em>repo</em>#1" in rendered
    assert "baseRefName=<code>_main_</code>" in rendered
    block = f._later_block_comment(
        body=body,
        html_url=f"https://github.com/{repo}/pull/{number}#issuecomment-101",
        issue_url=f"https://api.github.com/repos/{repo}/issues/{number}",
    )
    verdict = f._verdict(work_object=work_object, base_ref_name="_main_")
    with pytest.raises(cp.ProtocolError, match="hidden BLOCK"):
        cp._later_block_count(verdict, [block], 1)


@pytest.mark.parametrize(
    ("other_object", "other_branch"),
    [
        pytest.param("TobiasEdman/_repo_#2", "_main_", id="foreign-object"),
        pytest.param("TobiasEdman/_repo_#1", "_other_", id="foreign-branch"),
    ],
)
def test_per_field_readings_do_not_match_an_unrelated_tuple(other_object, other_branch):
    """Readings widen a field's spellings, never the set of tuples matched."""
    body = _branch_block_body("`_main_`").replace(f.WO, "TobiasEdman/_repo_#1")
    repo, number = other_object.split("#")
    block = f._later_block_comment(
        body=body,
        html_url=f"https://github.com/{repo}/pull/{number}#issuecomment-101",
        issue_url=f"https://api.github.com/repos/{repo}/issues/{number}",
    )
    verdict = f._verdict(work_object=other_object, base_ref_name=other_branch)
    assert cp._later_block_count(verdict, [block], 1) == 0


def test_literal_field_reading_never_makes_a_rendered_source_raw():
    """A literal reading must stay a reading and never become a raw source.

    Yielding the rendered stream paired with ``str`` would let an already
    projected tail be lexed as markup a second time, so its decoded ``<i>``
    text would attach the foreign scope and leave the revoked grant alive.
    """
    assert cp._rendered_literal_text not in cp._PROJECTED_FIELD_PROJECTIONS
    assert cp._rendered_literal_text not in cp._RENDERED_FIELD_PROJECTIONS
    assert str not in cp._RENDERED_FIELD_PROJECTIONS
    assert set(cp._RENDERED_FIELD_PROJECTIONS) <= set(cp._PROJECTED_FIELD_PROJECTIONS)
    assert cp._FIELD_READINGS[cp._rendered_refusal_text] == (
        cp._rendered_refusal_text,
        cp._rendered_literal_text,
        cp._rendered_paired_text,
    )
    # The paired reading is a reading, not a projection: it must not make the
    # rendered source look raw, exactly like the literal reading above.
    assert cp._rendered_paired_text not in cp._PROJECTED_FIELD_PROJECTIONS
    assert cp._rendered_paired_text not in cp._RENDERED_FIELD_PROJECTIONS
    body = f"{LINK} merge to claude &lt;i&gt;object=Other/project#1&lt;/i&gt;"
    with pytest.raises(cp.ProtocolError, match="revoked"):
        cp._refuse_revocation(body, f._authority("principal-direct", work_object=f.WO))
    # Control: a real tag, not an entity-encoded one, does carry the scope.
    cp._refuse_revocation(
        f"{LINK} merge to claude <i>object=Other/project#1</i>",
        f._authority("principal-direct", work_object=f.WO),
    )


@pytest.mark.parametrize(
    "gate_id",
    [
        pytest.param("g1", id="ordinary-id-control"),
        pytest.param("_g_", id="emphasis-characters"),
        pytest.param("`g`", id="literal-backticks"),
    ],
)
def test_canonical_gate_declaration_is_accounted_for_under_its_own_readings(monkeypatch, gate_id):
    """A canonical declaration is not a hidden one, whatever its id spells.

    The declaration counter compares a scan of the rendered source against the
    canonical line's fields. Reading the id with one fixed spelling made an
    authenticated ``GATE declared _g_`` — or a backticked id — look like an
    extra hidden declaration. That is unrepairable: a later canonical clear
    never replays, because the refusal happens on the earlier declaration.
    """
    declared = f._gate_comment_json(41, "declared", gate_id, "codex")
    f._with_comments(monkeypatch, [declared])
    assert cp.authenticated_gates(f.WO) == [gate_id]
    cleared = f._gate_comment_json(42, "cleared", gate_id, "codex")
    f._with_comments(monkeypatch, [declared, cleared])
    assert cp.authenticated_gates(f.WO) == []


@pytest.mark.parametrize("gate_id", ["g1", "_g_", "`g`"])
def test_additional_hidden_gate_declaration_still_refuses(monkeypatch, gate_id):
    """Accounting for the canonical line must not account for a second one.

    The fenced copy is not visible as a control line, so a declaration hidden
    beside a canonical one — including one whose id is markup — is still an
    unknown gate state. This is the control that keeps the fix from degrading
    into ignoring rendered hidden declarations.
    """
    comment = f._gate_comment_json(41, "declared", gate_id, "codex")
    comment["body"] += f"\nGATE cleared {gate_id} {f.WO} by codex\n```\n{comment['body']}\n```"
    f._with_comments(monkeypatch, [comment])
    with pytest.raises(cp.ProtocolError, match="hidden GATE declaration"):
        cp.authenticated_gates(f.WO)


def test_gate_declaration_for_a_foreign_object_is_not_this_object_s_gate(monkeypatch):
    """Per-field readings must not make an unrelated work object matching."""
    foreign = f._gate_comment_json(41, "declared", "_g_", "codex", obj="TobiasEdman/_repo_#1")
    f._with_comments(monkeypatch, [foreign])
    assert cp.authenticated_gates(f.WO) == []


def test_document_context_reports_inline_lines_and_references():
    """The context comes from the parser, not from a line-shaped regex."""
    references, inline_lines, literal_lines, _blocks = cp._document_context(
        "Note:\n    [REVOKE][r] merge to claude\n\n[r]:\n  https://example.test/"
    )
    assert inline_lines == frozenset({0, 1})
    assert literal_lines == frozenset()
    # The label is normalized by the parser; the point is that a destination on
    # the line after its label resolved at all.
    assert [entry["href"] for entry in references["references"].values()] == [
        "https://example.test/"
    ]
    # A fence holds no inline token, so its content lines are not continuations.
    fenced = cp._document_context("```\nREVOKE merge to claude\n```")
    assert fenced[1] == frozenset()
    # ...and the document reports those lines as LITERAL, which is what stops
    # a fenced example being re-rendered as a document of its own, where its
    # link syntax becomes a live link. Not reporting it is how a documented
    # syntax example revoked the grant it was documenting.
    assert fenced[2] == frozenset({0, 1, 2})
    # The fourth member is the rendering split into VISIBLE lines: the link is
    # resolved across its physical lines, and the scope on the next line stays
    # a line of its own. Two paragraphs stay two entries, never one joined line.
    assert cp._document_context(
        "[REVOKE](\nhttps://example.test/) merge to claude\nobject=Other/project#1"
    )[3] == ("REVOKE merge to claude", "object=Other/project#1")
    assert cp._document_context("one\n\ntwo")[3] == ("one", "two")


# ---------------------------------------------------------------------------
# The per-field reading boundary continues through the NOISY scanners.
#
# Round 2 resolved readings per field for the exact scans only, and the noisy
# fallback kept preparing each bound field with one spelling. Two escapes
# followed: a code-spanned work object beside a bare ``_main_`` branch (whose
# rendering leaves a marker after ``=``, so no exact capture can match) and a
# decision carrying non-ASCII noise beside a code-spanned branch, which round 1
# still refused. Every noisy consumer of the shared boundary — hidden BLOCK,
# GATE candidates and the REVOKE subject/scope — is covered below, together
# with the controls that keep the widening from becoming unbounded: ASCII
# insertions are never noise, foreign fields stay inert, and the alternatives
# per field are fixed by ``_FIELD_READINGS`` rather than by the body.
# ---------------------------------------------------------------------------


def _noisy_block_comment(body_object, branch_field, decision="[BLOCK](https://example.test/)"):
    """A later BLOCK on ``MARKUP_WO``'s issue whose decision is markup.

    A linked or noise-carrying decision is what pushes the tuple past the exact
    scans into the noisy matcher, which is the boundary under test.
    """
    body = (
        f._later_block_comment()["body"]
        .replace(f.WO, body_object)
        .replace("VERDICT BLOCK", "VERDICT " + decision)
        .replace("baseRefName=main", "baseRefName=" + branch_field)
    )
    repo, number = MARKUP_WO.split("#")
    return f._later_block_comment(
        body=body,
        html_url=f"https://github.com/{repo}/pull/{number}#issuecomment-101",
        issue_url=f"https://api.github.com/repos/{repo}/issues/{number}",
    )


@pytest.mark.parametrize("object_in_code", [False, True], ids=["bare-object", "code-object"])
@pytest.mark.parametrize("branch_in_code", [False, True], ids=["bare-branch", "code-branch"])
def test_noisy_matching_carries_every_bound_field_reading(object_in_code, branch_in_code):
    """All four bare/code-spanned combinations of two bound fields refuse.

    ``code-object``/``bare-branch`` is the case that returned 0: the rendered
    branch keeps an erased-emphasis marker next to ``=`` so no exact capture
    matches, while the noisy fallback forced the work object's rendered
    spelling and could not see the code span that shows it verbatim.
    """
    obj = f"`{MARKUP_WO}`" if object_in_code else MARKUP_WO
    branch = "`_main_`" if branch_in_code else "_main_"
    verdict = f._verdict(work_object=MARKUP_WO, base_ref_name="_main_")
    with pytest.raises(cp.ProtocolError, match="hidden BLOCK"):
        cp._later_block_count(verdict, [_noisy_block_comment(obj, branch)], 1)


@pytest.mark.parametrize(
    ("decision", "refuses"),
    [
        pytest.param("[BLOΩCK](https://example.test/)", True, id="non-ascii-in-decision"),
        pytest.param("[BLOxCK](https://example.test/)", False, id="ascii-inserted-near-miss"),
    ],
)
def test_noisy_decision_keeps_the_literal_bound_branch(decision, refuses):
    """The round-1 refusal of a noisy linked decision must survive.

    No exact scan can remove the Ω, so only the noisy matcher can read this
    veto — and it needs the branch's LITERAL reading, because the code span
    carries ``_main_`` through rendering unchanged. The ASCII control is the
    other half: an inserted printable character is not deletable noise, so the
    same shape with ``BLOxCK`` must stay inert.
    """
    body = (
        f._later_block_comment()["body"]
        .replace("VERDICT BLOCK", "VERDICT " + decision)
        .replace("baseRefName=main", "baseRefName=`_main_`")
    )
    comment = f._later_block_comment(body=body)
    verdict = f._verdict(base_ref_name="_main_")
    if refuses:
        with pytest.raises(cp.ProtocolError, match="hidden BLOCK"):
            cp._later_block_count(verdict, [comment], 1)
    else:
        assert cp._later_block_count(verdict, [comment], 1) == 0


@pytest.mark.parametrize(
    ("body_object", "branch_field"),
    [
        pytest.param("Other/_repo_#1", "`_main_`", id="foreign-object"),
        pytest.param(MARKUP_WO, "`_other_`", id="foreign-branch"),
        pytest.param(MARKUP_WO, "`_maxin_`", id="ascii-inserted-branch"),
        pytest.param(MARKUP_WO, "`_ma in_`", id="ascii-space-inserted-branch"),
    ],
)
def test_noisy_readings_never_widen_the_matched_tuple(body_object, branch_field):
    """Readings widen a field's spellings only, and never past printable ASCII.

    An inserted ASCII letter or a mandatory ASCII space inside a bound value is
    not noise the scanner may delete, so these near misses stay inert while the
    genuinely noisy vetoes above refuse.
    """
    verdict = f._verdict(work_object=MARKUP_WO, base_ref_name="_main_")
    comment = _noisy_block_comment(body_object, branch_field)
    assert cp._later_block_count(verdict, [comment], 1) == 0


def test_noisy_field_alternatives_are_bounded_by_the_reading_table():
    """The cap comes from the fixed grammar and reading table, not the input."""
    assert max(len(readings) for readings in cp._FIELD_READINGS.values()) == 3
    readings = cp._field_readings(cp._rendered_refusal_text, "_main_")
    assert readings == ("main", "_main_")
    # The table holds three readings, but a field yields three only when all
    # three differ: a delimiter pair the renderer consumes, the literal
    # spelling, and the spelling with delimiters the DOCUMENT paired away.
    assert len(cp._field_readings(cp._rendered_refusal_text, "_a_b_")) == 3
    assert len(cp._field_readings(cp._rendered_refusal_text, "main")) == 1
    # One alternation per field, longest spelling first so a shorter reading
    # cannot end early and let one source occurrence match twice.
    alternatives = cp._noisy_field(readings, "baseRefName=")
    assert alternatives.count("|") == len(readings) - 1
    assert alternatives.startswith("(?:b\\") and alternatives.index("_") < alternatives.index("|")
    # A single-reading field stays a single alternative: raw sources are
    # unaffected, so the whole BLOCK pattern holds at most 2 x 4 bound-field
    # alternatives inside its 6 fixed positions.
    assert cp._noisy_field(cp._field_readings(str, "main")).count("|") == 0


def test_noisy_scans_stay_bounded_with_every_field_reading():
    """A body of repeated near matches must not become superlinear work."""
    expected = ("BLOCK", MARKUP_WO, "a" * 40, "_main_", "b" * 40)
    payload = (
        "\xa0".join(
            (
                "VERDICT",
                "BLOCK",
                f"`{MARKUP_WO}`",
                "head=" + expected[2],
                "baseRefName=`_main_`",
                "base=" + expected[4],
                "reviewer=x",
            )
        )
        + "\xa0"
    )
    start = time.monotonic()
    assert cp._noisy_block_present(payload * 200 + "wrong", expected)
    # The same repeated prefix without a complete tuple stays negative.
    assert not cp._noisy_block_present(payload.replace("base=", "basis=") * 200, expected)
    assert cp._noisy_gate_candidates("GATE\xa0declared\xa0" * 2000, MARKUP_WO) == []
    assert time.monotonic() - start < 15


def test_noisy_gate_candidates_read_every_object_reading(monkeypatch):
    """The GATE consumer shares the boundary, so it shared the loss.

    Only the document renderer resolves the numeric character references, so
    the lexical views never see a separator here and the rendered view is the
    only one that can. In that view the code span shows the object verbatim,
    which the single prepared spelling could not match.
    """
    body = "GATE&#160;declared&#160;g1&#160;`" + MARKUP_WO + "`&#160;by&#160;codex"
    rendered = cp._rendered_body_text(body)
    assert MARKUP_WO in rendered
    found = cp._noisy_gate_candidates(rendered, MARKUP_WO, cp._rendered_refusal_text)
    assert [(event, gate_id) for event, gate_id, _, _ in found] == [("declared", "g1")]
    # The single prepared spelling this replaced cannot see the code span.
    assert cp._noisy_gate_candidates(rendered, cp._rendered_refusal_text(MARKUP_WO)) == []
    # A foreign object stays inert under every reading.
    assert cp._noisy_gate_candidates(rendered, "Other/_repo_#1", cp._rendered_refusal_text) == []
    comment = f._gate_comment_json(41, "declared", "g1", "codex", obj=MARKUP_WO)
    comment["body"] = "Notes\n\n" + body
    f._with_comments(monkeypatch, [comment])
    with pytest.raises(cp.ProtocolError, match="hidden GATE declaration"):
        cp.authenticated_gates(MARKUP_WO)


@pytest.mark.parametrize(
    ("tail", "refuses"),
    [
        pytest.param("", True, id="noisy-unscoped-revocation"),
        pytest.param(f" object=`{MARKUP_WO}`", True, id="noisy-code-spanned-scope"),
        pytest.param(" object=`Other/project#1`", False, id="foreign-code-spanned-scope"),
    ],
)
def test_noisy_revocation_reads_a_code_spanned_subject_and_scope(tail, refuses):
    """The REVOKE consumer shares the boundary too: subject and scope.

    ``REVOΩKE`` cannot be repaired by any exact scan, so the noisy view decides
    — and it needs the subject's literal reading to see the code span, and the
    work object's literal reading to tell its own scope from a foreign one.
    """
    body = "[REVOΩKE](https://example.test/) `_merge_` to claude" + tail
    record = f._authority("principal-direct", subject="_merge_", work_object=MARKUP_WO)
    if refuses:
        with pytest.raises(cp.ProtocolError, match="revoked"):
            cp._refuse_revocation(body, record)
    else:
        cp._refuse_revocation(body, record)


def test_dropping_the_literal_reading_reopens_both_noisy_paths(monkeypatch):
    """What closes these escapes is the carried reading set, nothing else.

    The noisy sources stay exactly as they are and only the second reading of
    each field is removed, so neither refusal above can be attributed to a view
    that happens to spell the value the way the scanner expected.
    """
    verdict = f._verdict(work_object=MARKUP_WO, base_ref_name="_main_")
    comment = _noisy_block_comment(f"`{MARKUP_WO}`", "_main_")
    record = f._authority("principal-direct", subject="_merge_", work_object=MARKUP_WO)
    revocation = "[REVOΩKE](https://example.test/) `_merge_` to claude"
    with pytest.raises(cp.ProtocolError, match="hidden BLOCK"):
        cp._later_block_count(verdict, [comment], 1)
    with pytest.raises(cp.ProtocolError, match="revoked"):
        cp._refuse_revocation(revocation, record)
    monkeypatch.setattr(cp, "_FIELD_READINGS", {})
    assert cp._later_block_count(verdict, [comment], 1) == 0
    cp._refuse_revocation(revocation, record)


# ---------------------------------------------------------------------------
# The three findings published on PR117, as permanent regressions.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "body",
    [
        "[REVOKE](\nhttps://example.test/) merge to claude",
        '[REVOKE](https://example.test/\n "evidence") merge to claude',
        "[REVOKE][\nr] merge to claude\n\n[r]: https://example.test/",
    ],
    ids=["multiline-destination", "multiline-title", "multiline-reference-label"],
)
def test_a_multiline_link_cannot_erase_an_authenticated_revocation(monkeypatch, body):
    """P1. The renderer resolves these across physical lines; a per-line scan cannot.

    Each body renders to a linked ``REVOKE`` followed by the subject, so a
    reader sees a revocation. Reading one physical line at a time -- even with
    a real renderer -- never sees the complete construct, and the revocation
    was silently lost.
    """
    rendered = cp._RENDERER.render(body)
    assert "<a href=" in rendered and ">REVOKE</a> merge to claude" in rendered
    grant, _ = f._principal_grant_with_history(monkeypatch, body, scope=f.WO)
    with pytest.raises(cp.ProtocolError, match="revoked"):
        cp._verify_principal_grant(grant)


def test_a_single_line_linked_revocation_still_refuses(monkeypatch):
    """The control: the single-line form must keep refusing."""
    grant, _ = f._principal_grant_with_history(
        monkeypatch, "[REVOKE](https://example.test/) merge to claude", scope=f.WO
    )
    with pytest.raises(cp.ProtocolError, match="revoked"):
        cp._verify_principal_grant(grant)


def test_a_fenced_syntax_example_does_not_revoke_the_grant(monkeypatch):
    """P2, and a regression this branch introduced.

    A fence displays its contents verbatim, so the literal link syntax inside
    one is documentation, not a decision. Parsing that physical line as a
    document of its own turned it into a live link, and the example revoked the
    grant it was documenting. The indented form was always inert; both must be.
    """
    for body in (
        "Syntax:\n\n```\n[REVOKE](https://example.test/) merge to claude\n```\n",
        "Syntax:\n\n    [REVOKE](https://example.test/) merge to claude\n",
    ):
        grant, _ = f._principal_grant_with_history(monkeypatch, body, scope=f.WO)
        cp._verify_principal_grant(grant)


def test_a_literal_example_cannot_suppress_a_real_revocation(monkeypatch):
    """P1, and a regression introduced by the duplicate-scan optimisation.

    The optimisation skips a document rendering a physical line already
    produced. It must record only renderings a scan ACTUALLY performs: a
    fenced line never reaches the rendered projections, so its hypothetical
    standalone rendering is not processed evidence. Recording it anyway let a
    documented example silence an identical real revocation elsewhere in the
    same document.
    """
    body = (
        "Example of the syntax:\n\n```\n"
        "[REVOKE](https://example.test/) merge to claude\n"
        "```\n\nAnd the real one:\n\n"
        "[REVOKE](\nhttps://example.test/) merge to claude\n"
    )
    grant, _ = f._principal_grant_with_history(monkeypatch, body, scope=f.WO)
    with pytest.raises(cp.ProtocolError, match="revoked"):
        cp._verify_principal_grant(grant)


def test_a_fenced_example_alone_is_still_inert(monkeypatch):
    """The control: without the real revocation the example must change nothing."""
    body = (
        "Example of the syntax:\n\n```\n"
        "[REVOKE](https://example.test/) merge to claude\n```\n"
    )
    grant, _ = f._principal_grant_with_history(monkeypatch, body, scope=f.WO)
    cp._verify_principal_grant(grant)


def test_a_separate_paragraph_cannot_narrow_an_unscoped_revocation(monkeypatch):
    """P1. Block boundaries must be structural, not textual.

    Rendering the whole document and splitting on newlines does not separate
    blocks: a paragraph boundary becomes sentinels in the projection, so two
    paragraphs arrive as one line and an unrelated following `object=` attached
    as an explicit foreign scope, narrowing a revocation that was unscoped.
    Per-block rendering makes the boundary impossible to cross.
    """
    body = "[REVOKE](\nhttps://example.test/) merge to claude\n\nobject=Other/project#1"
    grant, _ = f._principal_grant_with_history(monkeypatch, body, scope=f.WO)
    with pytest.raises(cp.ProtocolError, match="revoked"):
        cp._verify_principal_grant(grant)


def test_a_foreign_scope_on_the_same_content_line_stays_harmless(monkeypatch):
    """The control: a scope the reader sees in the same sentence still binds."""
    body = "[REVOKE](\nhttps://example.test/) merge to claude object=Other/project#1"
    grant, _ = f._principal_grant_with_history(monkeypatch, body, scope=f.WO)
    cp._verify_principal_grant(grant)


@pytest.mark.parametrize(
    "break_form",
    ["\n", "  \n", "\\\n"],
    ids=["newline", "two-space-hard-break", "backslash-hard-break"],
)
def test_a_scope_on_another_line_of_one_block_cannot_narrow_a_revocation(
    monkeypatch, break_form
):
    """P1. Scope adjacency is same-visible-line; construct resolution is not.

    The per-block rendering joins a block's physical lines, and it must, or a
    multiline link never resolves. But an `object=` on a different line of that
    block is a different statement to every reader, and consuming the break as
    ordinary whitespace attached it as an explicit foreign scope -- narrowing a
    revocation that was unscoped.

    Three passes through this file moved the boundary (line, document, block)
    and each time it stayed a boundary that `\\s` could cross. The two
    concerns are separated here instead.
    """
    body = (
        "[REVOKE](\nhttps://example.test/) merge to claude"
        + break_form
        + "object=Other/project#1"
    )
    grant, _ = f._principal_grant_with_history(monkeypatch, body, scope=f.WO)
    with pytest.raises(cp.ProtocolError, match="revoked"):
        cp._verify_principal_grant(grant)


# ---------------------------------------------------------------------------
# The line boundary must exist BEFORE every lossy normalization.
#
# Excluding the newline from the scope gap only works while a newline still
# exists. The normalized view folds line breaks to spaces and the noisy view
# folds them to sentinels, which the gap permits, so a rendered revocation that
# needs either transformation could still acquire ``object=`` from its next
# content line. The boundary is therefore made structural: the document's
# rendering is split into its visible lines after the renderer has resolved
# multiline constructs, and each line is scanned on its own.
# ---------------------------------------------------------------------------

_NOISE = [
    pytest.param("\u00a0", id="nbsp"),
    pytest.param("\u202f", id="narrow-nbsp"),
    pytest.param("\u2009", id="thin-space"),
    pytest.param("\u200b", id="zero-width-cf"),
]
_BREAK_FORMS = [
    pytest.param("\n", id="soft"),
    pytest.param("  \n", id="hard-spaces"),
    pytest.param("\\\n", id="hard-backslash"),
]


@pytest.mark.parametrize("noise", _NOISE)
@pytest.mark.parametrize("break_form", _BREAK_FORMS)
def test_a_noisy_multiline_revocation_cannot_acquire_next_line_scope(
    monkeypatch, noise, break_form
):
    """P1. The same invariant must hold in the normalized and noisy views.

    A Cf character inside the linked decision reaches the normalized exact
    path; a non-ASCII space reaches the noisy path. Both views erase the line
    break before the scope gap can refuse to cross it, so the gap alone cannot
    protect the boundary.
    """
    label = "REVO" + noise + "KE"
    body = (
        "[" + label + "](\nhttps://example.test/) merge to claude"
        + break_form
        + "object=Other/project#1"
    )
    rendered = RENDERER.render(body)
    assert '<a href="https://example.test/">' + label + "</a> merge to claude" in rendered
    grant, _ = f._principal_grant_with_history(monkeypatch, body, scope=f.WO)
    with pytest.raises(cp.ProtocolError, match="revoked"):
        cp._verify_principal_grant(grant)


@pytest.mark.parametrize("foreign", [False, True], ids=["unscoped", "same-line-foreign"])
@pytest.mark.parametrize("noise", [_NOISE[0], _NOISE[3]])
def test_a_noisy_multiline_revocation_keeps_its_same_line_scope(monkeypatch, foreign, noise):
    """The controls: unscoped still refuses, a same-line foreign scope still binds."""
    body = "[REVO" + noise + "KE](\nhttps://example.test/) merge to claude"
    if foreign:
        body += " object=Other/project#1"
    grant, _ = f._principal_grant_with_history(monkeypatch, body, scope=f.WO)
    if foreign:
        cp._verify_principal_grant(grant)
    else:
        with pytest.raises(cp.ProtocolError, match="revoked"):
            cp._verify_principal_grant(grant)


def test_a_revocation_split_across_visible_lines_is_not_one_statement(monkeypatch):
    """A stated consequence, not an accident: adjacency is the visible line.

    ``REVOKE <subject>`` on one visible line and ``to <runtime>`` on the next
    is two lines to every reader, exactly as a scope on the next line is a
    different statement. Before the split, the normalized view of the joined
    block folded the break to a space and refused here by accident. Scanning
    the rendering line by line makes both directions consistent; this is the
    one case where that narrows a refusal, and it is pinned so the choice is
    visible rather than discovered.
    """
    body = "[REVOKE](\nhttps://example.test/) merge\nto claude"
    grant, _ = f._principal_grant_with_history(monkeypatch, body, scope=f.WO)
    cp._verify_principal_grant(grant)


# ---------------------------------------------------------------------------
# Partially consumed emphasis: a reading is a predicate, not a spelling.
#
# The reading table offered three spellings of a rendered-source field: the
# field parsed inline, the field verbatim, and the field with every ``_`` and
# ``*`` removed. The renderer pairs delimiters ACROSS fields, so a work object
# ``_repo_name`` beside a branch ``main_`` renders as ``repo_name`` -- the outer
# pair is consumed and the inner delimiter survives -- which is none of the
# three. Enumerating spellings cannot converge here (which subset survives is
# decided by the whole line), so for rendered sources the NOISY literal of a
# field makes each of the field's own delimiters optional: every non-delimiter
# character must match exactly and only a subset of the delimiters may be
# missing. The noisy scan is the only consumer that can see such a field at
# all -- a delimiter consumed mid-token leaves a sentinel in the exact view --
# which the first test below pins. The gate declaration accounting keeps the
# exact table: widening the CANONICAL side there would let a scanned
# occurrence be accounted for that today refuses.
# ---------------------------------------------------------------------------

_PAIRED_NAMES = [
    "_repo",
    "_repo_name",
    "__repo_name",
    "___repo_name",
    "_r_e_p_o",
    "_repo__name",
    "_repo_name_",
    "repo_name_",
    "repo__name_",
    "re_po_na_me",
    "__r_e__p_o",
]
_PAIRED_BRANCHES = ["main_", "main__", "main___", "_main_", "_ma_in_", "_ma_in", "__ma_in", "ma_in_", "plain"]


def _paired_block_comment(name, branch):
    """A linked later BLOCK whose work object and branch may pair delimiters."""
    work_object = f"TobiasEdman/{name}#1"
    cp.validate_work_object(work_object)
    body = (
        f._later_block_comment()["body"]
        .replace(f.WO, work_object)
        .replace("VERDICT BLOCK", "VERDICT [BLOCK](https://example.test/)")
        .replace("baseRefName=main", "baseRefName=" + branch)
    )
    assert '<a href="https://example.test/">BLOCK</a>' in RENDERER.render(body)
    comment = f._later_block_comment(
        body=body,
        html_url=f"https://github.com/TobiasEdman/{name}/pull/1#issuecomment-101",
        issue_url=f"https://api.github.com/repos/TobiasEdman/{name}/issues/1",
    )
    return work_object, comment


def _refuses(verdict, comment):
    try:
        return cp._later_block_count(verdict, [comment], 1) > 0
    except cp.ProtocolError:
        return True


@pytest.mark.parametrize("branch", _PAIRED_BRANCHES)
@pytest.mark.parametrize("name", _PAIRED_NAMES)
def test_partially_consumed_emphasis_still_vetoes_the_current_tuple(name, branch):
    """P2. Whatever subset of delimiters the document pairs away, the veto holds."""
    work_object, comment = _paired_block_comment(name, branch)
    assert _refuses(f._verdict(work_object=work_object, base_ref_name=branch), comment)


@pytest.mark.parametrize(
    "foreign",
    [
        pytest.param({"base_ref_name": "other-branch"}, id="foreign-branch"),
        pytest.param({"head_sha": "d" * 40}, id="foreign-head"),
        pytest.param({"base_sha": "d" * 40}, id="foreign-base"),
    ],
)
@pytest.mark.parametrize(("name", "branch"), [("_repo_name", "main_"), ("__r_e__p_o", "ma_in_")])
def test_partially_consumed_emphasis_does_not_widen_to_foreign_tuples(name, branch, foreign):
    """The controls: the predicate admits missing delimiters, nothing else."""
    work_object, comment = _paired_block_comment(name, branch)
    verdict = f._verdict(work_object=work_object, base_ref_name=branch)
    verdict.update(foreign)
    assert not _refuses(verdict, comment)


@pytest.mark.parametrize(("name", "branch"), [("_repo_name", "main_"), ("__r_e__p_o", "ma_in_")])
def test_partially_consumed_emphasis_is_carried_by_the_noisy_scan(monkeypatch, name, branch):
    """The noisy scan is the load-bearing reader here, and the exact scan cannot be.

    A delimiter the renderer consumed mid-token leaves a sentinel in the
    rendered view (``TobiasEdman/\\x00repo_name#1``), which no exact reading
    contains. Widening the exact readings was therefore unreachable; the
    noisy scan, which bridges sentinels, is where the predicate lives. Pinned
    both ways so a future reader does not re-add the exact widening as
    redundancy, or drop the noisy one as redundant.
    """
    work_object, comment = _paired_block_comment(name, branch)
    # The sentinel sits inside the rendered work-object token, where the
    # consumed delimiter was, so the token can never equal an exact reading.
    rendered = cp._rendered_body_text(comment["body"])
    assert re.search(r"TobiasEdman/\S*\x00\S*#1", rendered)
    monkeypatch.setattr(cp, "_noisy_block_present", lambda body, expected: False)
    assert not _refuses(f._verdict(work_object=work_object, base_ref_name=branch), comment)


@pytest.mark.parametrize(("name", "branch"), [("_repo_name", "main_"), ("__r_e__p_o", "ma_in_")])
def test_partially_consumed_emphasis_survives_the_noisy_path(name, branch):
    """The noisy scan shares the predicate: noise in the decision, pairing in the fields."""
    work_object = f"TobiasEdman/{name}#1"
    body = (
        f._later_block_comment()["body"]
        .replace(f.WO, work_object)
        .replace("VERDICT BLOCK", "VERDICT [BL\xa0OCK](https://example.test/)")
        .replace("baseRefName=main", "baseRefName=" + branch)
    )
    # The noise keeps the exact scans from matching the decision at all.
    assert cp._VERDICT_PAYLOAD_RE.search(cp._rendered_body_text(body)) is None
    comment = f._later_block_comment(
        body=body,
        html_url=f"https://github.com/TobiasEdman/{name}/pull/1#issuecomment-101",
        issue_url=f"https://api.github.com/repos/TobiasEdman/{name}/issues/1",
    )
    assert _refuses(f._verdict(work_object=work_object, base_ref_name=branch), comment)


@pytest.mark.parametrize("run", [1, 2, 4, 8, 16, 32, 64, 80])
def test_repeated_delimiter_runs_stay_vetoes_and_bounded(run):
    """Longer delimiter runs are not more readings; the check stays linear."""
    name = "_" * run + "repo_name"
    branch = "main" + "_" * (run + 1)
    work_object, comment = _paired_block_comment(name, branch)
    start = time.monotonic()
    assert _refuses(f._verdict(work_object=work_object, base_ref_name=branch), comment)
    assert time.monotonic() - start < 2


def test_paired_noisy_literal_admits_only_the_fields_own_delimiters():
    """Only the field's own delimiters may be missing; nothing may be added or moved."""

    def reads(candidate, value):
        pattern = cp._noisy_literal(value, optional_delimiters=True)
        return re.fullmatch(pattern, cp._noisy_refusal_text(candidate)) is not None

    assert reads("repo_name", "_repo_name")
    assert reads("reponame", "_repo_name")
    assert reads("_repo_name", "_repo_name")
    assert reads("ma*in", "_ma*in_")
    # Both emphasis delimiters count, as in ``_rendered_paired_text``. No bound
    # field can carry ``*`` today (work objects and refnames forbid it), so
    # this pins the predicate rather than a reachable escape.
    assert reads("main", "*main*")
    # A missing non-delimiter character is a different value.
    assert not reads("repo_nam", "_repo_name")
    # An added delimiter is a different value: the renderer only consumes.
    assert not reads("__repo_name", "_repo_name")
    assert not reads("repo_name_", "_repo_name")
    # Delimiters are matched in place, never moved past a non-delimiter.
    assert not reads("repo__name", "_repo_name")
    # Without the flag the literal is exact, which is what every other
    # consumer -- the gate candidates included -- keeps getting.
    assert re.fullmatch(cp._noisy_literal("_repo_name"), "repo_name") is None


def _subset_of_own_delimiters(candidate, reading):
    """The language the paired literal must accept, stated without a regex."""
    position = 0
    for char in reading:
        if position < len(candidate) and candidate[position] == char:
            position += 1
        elif char not in "_*":
            return False
    return position == len(candidate)


def test_paired_noisy_literal_accepts_exactly_the_subset_language():
    """Exhaustively, on a small alphabet: the regex form equals the predicate.

    The optional atoms are possessive, which is what keeps a near miss linear
    (below). Possessive is safe here because a delimiter never appears in the
    pattern as a REQUIRED atom, so a greedy take can never starve a later
    atom that needed the same character. This pins that argument against
    every value and candidate of length <= 4 over ``ab_*``, with sentinels
    interleaved as the noisy view would place them.
    """
    values = ["".join(x) for n in range(5) for x in itertools.product("ab_*", repeat=n)]
    for value in values:
        pattern = re.compile(cp._noisy_literal(value, optional_delimiters=True))
        for candidate in values:
            expected = _subset_of_own_delimiters(candidate, value)
            for text in (candidate, "\x00".join(candidate), "\x00\x00".join(candidate)):
                assert (pattern.fullmatch(text) is not None) is expected, (value, text)


def test_paired_noisy_literal_is_linear_on_a_near_miss():
    """A near miss must not backtrack through 2^n delimiter alignments.

    The view carries the whole underscore-rich field and then fails on the
    NEXT token (a foreign head). With ordinary ``?`` atoms the engine retries
    every way of distributing n text delimiters over n optional atoms before
    giving up: 20s at n=24, unbounded beyond. Possessive atoms give up once.
    The probe runs in a child with a hard ceiling so a regression fails fast
    instead of hanging the suite; a successful-match timing cannot see this.
    """
    import subprocess
    import sys

    script = r"""
import re
from agentic_task import comms_protocol as cp
import test_comms_protocol as f
for n in (24, 32, 80):
    field = "_" * n + "repo_name"
    pattern = cp._noisy_literal(field, optional_delimiters=True) + r"\#1 head=aaaa"
    assert re.search(pattern, field + "#1 head=ffff") is None
    # The production path: linked BLOCK, code-spanned underscore-rich object,
    # foreign head, so the noisy scan matches the field and misses the tuple.
    wo = "TobiasEdman/" + field + "#1"
    body = (
        f._later_block_comment()["body"]
        .replace(f.WO, "`" + wo + "`")
        .replace("VERDICT BLOCK", "VERDICT [BLOCK](https://example.test/)")
    )
    comment = f._later_block_comment(
        body=body,
        html_url="https://github.com/TobiasEdman/" + field + "/pull/1#issuecomment-101",
        issue_url="https://api.github.com/repos/TobiasEdman/" + field + "/issues/1",
    )
    assert cp._later_block_count(f._verdict(work_object=wo, head_sha="d" * 40), [comment], 1) == 0
"""
    try:
        result = subprocess.run(
            [sys.executable, "-c", script],
            capture_output=True,
            text=True,
            timeout=10,
            env={"PYTHONPATH": ".:src:tests", "PATH": "/usr/bin:/bin"},
        )
    except subprocess.TimeoutExpired:
        pytest.fail("near-miss scan exceeded 10s: optional delimiter atoms are backtracking")
    assert result.returncode == 0, result.stderr


_PAIRED_RECORD = {
    "subject": "merge",
    "granted_to": "claude",
    "work_object": "TobiasEdman/_repo_name#1",
}


@pytest.mark.parametrize(
    "scope",
    [
        pytest.param("TobiasEdman/_repo_name#1", id="own-scope-partially-rendered"),
        pytest.param("TobiasEdman/_repo_nam#1", id="foreign-scope-with-delimiters"),
    ],
)
def test_a_delimiter_bearing_revocation_scope_refuses_as_unreadable(scope):
    """The REVOKE consumer cannot reach the paired reading, and need not.

    The presentation view projects every ``_`` to a sentinel before the scope
    is parsed, and a sentinel inside a work object is not a readable scope.
    So any explicit scope that carries a delimiter refuses as unreadable in
    that view -- own object and foreign object alike -- before the rendered
    view's paired reading is consulted. That is the fail-closed direction and
    is unchanged by this correction; the REVOKE scans take the same widened
    readings as the hidden-BLOCK scan only so the two consumers cannot drift.
    """
    body = (
        "[REVOKE](https://example.test/) merge to claude object=" + scope + " on main_"
    )
    assert "<em>" in RENDERER.render(body)
    with pytest.raises(cp.ProtocolError, match="REVOKE"):
        cp._refuse_revocation(body, _PAIRED_RECORD)


def test_gate_accounting_keeps_the_exact_reading_table(monkeypatch):
    """The canonical side of the accounting is NOT widened.

    Widening the canonical side would let a scanned occurrence be accounted
    for that today refuses -- the fail-open direction. So the gate candidates
    must never ask ``_noisy_field`` for paired delimiters, and the exact
    views keep returning the fixed readings as a plain tuple.
    """
    asked: list[bool] = []
    real = cp._noisy_field

    def spy(readings, prefix="", *, paired=False):
        asked.append(paired)
        return real(readings, prefix, paired=paired)

    monkeypatch.setattr(cp, "_noisy_field", spy)
    for source, prepare in cp._refusal_sources("GATE declared g TobiasEdman/_repo_name#1 by codex"):
        cp._noisy_gate_candidates(source, "TobiasEdman/_repo_name#1", prepare)
    assert asked and not any(asked)
    for _text, read_field, _pattern in cp._refusal_views("x", cp._GATE_PAYLOAD_RE):
        readings = read_field("_repo_name")
        assert type(readings) is tuple and "repo_name" not in readings
