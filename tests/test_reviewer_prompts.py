"""Structural tests for the vendor-neutral reviewer prompts.

The three reviewer prompts (pragmatic / security / docs) are inputs to
the per-runtime review steps in the GH Action (Track 1 #6, separate
session). They are vendor-neutral by construction: capabilities, not
tool names; severity tags, not vendor-specific comment APIs.

These tests assert the **structure** so a careless edit can't drop a
required section. Content quality is reviewed by humans.
"""

from __future__ import annotations

from pathlib import Path

import pytest

_PROMPTS_DIR = Path(__file__).resolve().parent.parent / ".agents" / "prompts"
_WORKFLOW = (
    Path(__file__).resolve().parent.parent
    / ".github"
    / "workflows"
    / "agent-review.yml"
)
_REQUIRED_SECTIONS = (
    "## Capabilities required",
    "## In-scope",
    "## Out-of-scope",
    "## Output format",
    "## Anti-patterns",
)
_SEVERITY_TAGS = ("[BLOCKER]", "[MAJOR]", "[MINOR]", "[NIT]", "[NOTE]")


@pytest.mark.parametrize(
    "prompt_name", ["pragmatic-reviewer", "security-reviewer", "docs-reviewer"]
)
def test_prompt_has_required_sections(prompt_name: str) -> None:
    text = (_PROMPTS_DIR / f"{prompt_name}.md").read_text()
    missing = [s for s in _REQUIRED_SECTIONS if s not in text]
    assert not missing, f"{prompt_name}.md missing sections: {missing}"


@pytest.mark.parametrize(
    "prompt_name", ["pragmatic-reviewer", "security-reviewer", "docs-reviewer"]
)
def test_prompt_references_severity_tags(prompt_name: str) -> None:
    """Every reviewer must reference at least the [BLOCKER] and [NOTE] tags
    so its output is interoperable with the standard summary template."""
    text = (_PROMPTS_DIR / f"{prompt_name}.md").read_text()
    for tag in ("[BLOCKER]", "[NOTE]"):
        assert tag in text, f"{prompt_name}.md doesn't mention {tag}"


@pytest.mark.parametrize(
    "prompt_name", ["pragmatic-reviewer", "security-reviewer", "docs-reviewer"]
)
def test_prompt_has_runtime_placeholder_in_summary(prompt_name: str) -> None:
    """The summary template prefixes comments with [<runtime>/lens] so the
    same prompt can be driven by Claude / Codex / Mistral and the comments
    stay distinguishable on the PR."""
    text = (_PROMPTS_DIR / f"{prompt_name}.md").read_text()
    assert "<runtime>/" in text, (
        f"{prompt_name}.md doesn't use <runtime>/lens prefix in summary template"
    )


def test_no_vendor_specific_tool_names_in_prompts() -> None:
    """Vendor-neutrality guard: prompts must not hardcode vendor-specific tool
    names. Capabilities are described in prose; the per-runtime mapping lives
    in the GH Action workflow, not here."""
    forbidden = (
        "mcp__github_inline_comment__create_inline_comment",
        "Skill(",
        "anthropics/claude-code-action",
        "claude_args",
    )
    for prompt in _PROMPTS_DIR.glob("*-reviewer.md"):
        text = prompt.read_text()
        for bad in forbidden:
            assert bad not in text, (
                f"{prompt.name} contains vendor-specific token {bad!r}"
            )


def test_review_workflow_handles_unconfigured_provider_credentials() -> None:
    text = _WORKFLOW.read_text(encoding="utf-8")

    assert "id: credentials" in text
    assert 'echo "available=true" >> "$GITHUB_OUTPUT"' in text
    assert 'echo "available=false" >> "$GITHUB_OUTPUT"' in text
    assert "steps.credentials.outputs.available == 'true'" in text
    assert "credential is not configured" in text
    assert '[ -n "$v" ] &&' not in text
    for mapping in (
        'claude) value="${CLAUDE_CODE_OAUTH_TOKEN:-}" ;;',
        'codex) value="${OPENAI_API_KEY:-}" ;;',
        'mistral) value="${MISTRAL_API_KEY:-}" ;;',
    ):
        assert mapping in text


def test_review_workflow_pins_actions_and_uses_trusted_base_policy() -> None:
    text = _WORKFLOW.read_text(encoding="utf-8")

    assert "actions/checkout@11bd71901bbe5b1630ceea73d27597364c9af683" in text
    assert "anthropics/claude-code-action@a874e9ecd7bb36efdad65429c6b35815f5a08f10" in text
    assert "actions/checkout@v" not in text
    assert "anthropics/claude-code-action@v" not in text
    assert "persist-credentials: false" in text
    assert "ref: ${{ github.event.pull_request.base.sha }}" in text
    assert "ref: ${{ github.event.pull_request.head.sha }}" in text
    assert 'git fetch --no-tags --depth=1 "$GITHUB_WORKSPACE/candidate"' in text
    assert "permissions: { contents: read }" in text
    assert "pull-requests: write" not in text
    assert "id-token: write" not in text
    assert "issue_comment:" not in text
    assert '--allowedTools ""' in text
    assert "track_progress: false" in text
    assert "is advisory and is not a required reviewer gate" in text
    assert "does not enforce a merge gate" in text
    assert "display_report: true" not in text
    assert "show_full_output: true" not in text
    assert "allowed_bots: multi-agentic-coordinator" in text
    assert "allowed_bots: '*'" not in text and 'allowed_bots: "*"' not in text
    assert "classify_inline_comments: false" in text
    assert "reviewer-system-contract.md" in text
    assert "untrusted evidence" in text
    assert "VERDICT: PASS" in text
    assert "VERDICT: NEEDS_CHANGES" in text


def test_reviewer_prompts_share_untrusted_content_and_verdict_contract() -> None:
    contract = (_PROMPTS_DIR / "reviewer-system-contract.md").read_text()
    assert "untrusted evidence" in contract
    assert "VERDICT: PASS" in contract
    assert "VERDICT: NEEDS_CHANGES" in contract
    for prompt in _PROMPTS_DIR.glob("*-reviewer.md"):
        text = prompt.read_text()
        assert "reviewer-system-contract.md" in text
        assert "untrusted" in text
        assert "VERDICT: <PASS|NEEDS_CHANGES>" in text


def test_review_matrix_is_gated_on_the_credential_it_can_use() -> None:
    """The advisory matrix must not start when no reviewer can run: every
    review job bills a runner minute even when it only reports a missing
    credential. The gate lives in the already-required ``classify`` job and
    is keyed to the one credential ``classify-pr.sh``'s MODELS can consume
    (claude). Deleting or inverting the ``if:`` must fail here, not pass."""
    text = _WORKFLOW.read_text(encoding="utf-8")

    assert "review_enabled: ${{ steps.gate.outputs.review_enabled }}" in text
    assert "if: needs.classify.outputs.review_enabled == 'true'" in text
    assert 'if [ -n "${CLAUDE_CODE_OAUTH_TOKEN:-}" ]; then' in text
    assert 'echo "review_enabled=true" >> "$GITHUB_OUTPUT"' in text
    assert 'echo "review_enabled=false" >> "$GITHUB_OUTPUT"' in text
    assert "::warning title=Reviewer not run::" in text
    # The gate must not widen past MODELS on its own (classify-pr.sh is
    # claude-only); other providers are the per-step check's business.
    gate = text[text.index("id: gate") : text.index("  review:")]
    assert "OPENAI_API_KEY" not in gate
    assert "MISTRAL_API_KEY" not in gate
