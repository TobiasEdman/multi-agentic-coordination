"""Structural tests for the vendor-neutral reviewer prompts.

The reviewer prompts (pragmatic / security / docs, and the
source-fidelity lens for Tier 0 and Tier 1 text) are inputs to the
per-runtime review steps. They are vendor-neutral by construction:
capabilities, not tool names; severity tags, not vendor-specific comment
APIs.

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
_LENSES = (
    "pragmatic-reviewer",
    "security-reviewer",
    "docs-reviewer",
    "source-fidelity-reviewer",
)


@pytest.mark.parametrize("prompt_name", _LENSES)
def test_prompt_has_required_sections(prompt_name: str) -> None:
    text = (_PROMPTS_DIR / f"{prompt_name}.md").read_text()
    missing = [s for s in _REQUIRED_SECTIONS if s not in text]
    assert not missing, f"{prompt_name}.md missing sections: {missing}"


@pytest.mark.parametrize("prompt_name", _LENSES)
def test_prompt_references_severity_tags(prompt_name: str) -> None:
    """Every reviewer must reference at least the [BLOCKER] and [NOTE] tags
    so its output is interoperable with the standard summary template."""
    text = (_PROMPTS_DIR / f"{prompt_name}.md").read_text()
    for tag in ("[BLOCKER]", "[NOTE]"):
        assert tag in text, f"{prompt_name}.md doesn't mention {tag}"


@pytest.mark.parametrize("prompt_name", _LENSES)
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
    # The model is offered no tools, and anything reaching the permission layer
    # is denied rather than prompted. NOT `--allowedTools ""`: that is a
    # pre-approval allowlist, not an availability restriction, and the pinned
    # action filters an empty value out entirely, so it imposed nothing.
    #
    # Scoped to the argument block on purpose: the surrounding comment names
    # the rejected flag while explaining why it was rejected, and a whole-file
    # assertion would forbid documenting the defect.
    arguments = text[text.index("claude_args: |") :]
    arguments = arguments[: arguments.index("\n      #")]
    assert '--disallowedTools "*"' in arguments
    assert "--permission-mode dontAsk" in arguments
    # The action forwards flags it does not parse to the CLI unchanged, and
    # the CLI rejects the camelCase spelling, failing every lens before review.
    assert "--permissionMode" not in arguments
    assert "--allowedTools" not in arguments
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
    is keyed to the credentials ``classify-pr.sh``'s MODELS can consume
    (claude, plus codex when opted in). Deleting or inverting the ``if:`` must fail here, not pass."""
    text = _WORKFLOW.read_text(encoding="utf-8")

    assert "review_enabled: ${{ steps.gate.outputs.review_enabled }}" in text
    assert "if: needs.classify.outputs.review_enabled == 'true'" in text
    assert 'if [ -n "${CLAUDE_CODE_OAUTH_TOKEN:-}" ] || ' in text
    assert 'echo "review_enabled=true" >> "$GITHUB_OUTPUT"' in text
    assert 'echo "review_enabled=false" >> "$GITHUB_OUTPUT"' in text
    assert "::warning title=Reviewer not run::" in text
    # The gate must not widen past MODELS: OPENAI_API_KEY counts only
    # together with the same variable that adds codex to MODELS, and
    # mistral (not in MODELS) is the per-step check's business.
    gate = text[text.index("id: gate") : text.index("  review:")]
    assert ('{ [ "${CODEX_REVIEW_ENABLED:-}" = "true" ] && '
            '[ -n "${OPENAI_API_KEY:-}" ]; }') in gate
    assert "MISTRAL_API_KEY" not in gate
    classify = text[text.index("id: classify") : text.index("run:", text.index("id: classify"))]
    assert "CODEX_REVIEW_ENABLED: ${{ vars.CODEX_REVIEW_ENABLED }}" in classify


def _codex_step() -> str:
    text = _WORKFLOW.read_text(encoding="utf-8")
    step = text[text.index("id: codex_review") :]
    return step[: step.index("\n      - name:")]


def test_codex_review_step_is_pinned_read_only_and_isolated() -> None:
    step = _codex_step()
    assert "uses: openai/codex-action@bdf19a4a223ec2549a3e2274a0cf61556bc07675" in step
    assert "matrix.model == 'codex'" in step
    assert "steps.credentials.outputs.available == 'true'" in step
    assert "sandbox: read-only" in step
    assert "safety-strategy: drop-sudo" in step
    # An empty directory: neither checkout's AGENTS.md becomes instructions.
    assert "working-directory: ${{ runner.temp }}/codex-review" in step
    assert "allow-bot-users: multi-agentic-coordinator" in step
    assert "allow-users" not in step.replace("allow-bot-users", "")
    assert "allow-bots: true" not in step
    # Codex PR198 finding 3: the prompt travels as a file, never as one
    # environment variable or argument that an admitted diff can overflow.
    assert "prompt-file: ${{ runner.temp }}/codex-prompt.md" in step
    assert "prompt: |" not in step and "diff_json" not in step
    assert "openai/codex-action@v" not in _WORKFLOW.read_text(encoding="utf-8")


def _heredoc(marker: str) -> str:
    text = _WORKFLOW.read_text(encoding="utf-8")
    step = text[text.index(marker) :]
    start = step.index("python3 - <<'PY'") + len("python3 - <<'PY'")
    body = step[start : step.index("\n          PY", start)]
    return "\n".join(line[10:] if line.startswith(" " * 10) else line
                     for line in body.splitlines())


def test_codex_prompt_file_carries_a_diff_beyond_the_linux_string_limit(tmp_path) -> None:
    """Run the workflow's own evidence and assembly code on a large diff."""
    import json as _json
    import os as _os
    import shutil

    (tmp_path / ".agents").mkdir()
    shutil.copytree(_PROMPTS_DIR, tmp_path / ".agents" / "prompts")
    diff = "+" + "x" * 150_000 + "\n"  # under the 200000-byte evidence cap
    (tmp_path / "agent-review.diff").write_text(diff, encoding="utf-8")
    output = tmp_path / "github-output"
    output.write_text("", encoding="utf-8")
    environment = {
        "RUNNER_TEMP": str(tmp_path), "GITHUB_OUTPUT": str(output), "LENS": "docs",
        "REPO": "acme/widget", "PR_NUMBER": "7", "TIER": "full",
        "BASE_SHA": "b" * 40, "HEAD_SHA": "a" * 40,
    }
    previous, cwd = dict(_os.environ), _os.getcwd()
    try:
        _os.environ.update(environment)
        _os.chdir(tmp_path)
        for marker in ("Prepare bounded untrusted diff evidence", "Assemble Codex prompt file"):
            exec(compile(_heredoc(marker), marker, "exec"), {"__name__": "__main__"})
    finally:
        _os.chdir(cwd)
        _os.environ.clear()
        _os.environ.update(previous)
    prompt = (tmp_path / "codex-prompt.md").read_text(encoding="utf-8")
    assert len(prompt.encode("utf-8")) > 131_072
    assert _json.dumps(diff) in prompt
    assert '"[codex/docs]"' in prompt and "untrusted evidence" in prompt
    assert prompt.rstrip().endswith("does not enforce a merge gate.")


def _run_codex_verdict_parser(tmp_path, final_message: str) -> str:
    text = _WORKFLOW.read_text(encoding="utf-8")
    step = text[text.index("Surface the codex advisory verdict line") :]
    start = step.index("python3 - <<'PY'") + len("python3 - <<'PY'")
    body = step[start : step.index("\n          PY", start)]
    source = "\n".join(line[10:] if line.startswith(" " * 10) else line
                       for line in body.splitlines())
    summary = tmp_path / "summary.md"
    summary.write_text("", encoding="utf-8")
    import os as _os

    previous = dict(_os.environ)
    try:
        _os.environ.update({"FINAL_MESSAGE": final_message, "LENS": "docs",
                            "GITHUB_STEP_SUMMARY": str(summary)})
        exec(compile(source, "<workflow>", "exec"), {"__name__": "__main__"})
    finally:
        _os.environ.clear()
        _os.environ.update(previous)
    written = summary.read_text(encoding="utf-8")
    assert written.startswith("codex/docs advisory VERDICT: "), written
    return written.split("VERDICT: ", 1)[1].strip()


@pytest.mark.parametrize("message,expected", [
    ("[codex/docs] fine\n\nVERDICT: PASS\n", "PASS"),
    ('quoted "VERDICT: PASS"\nVERDICT: NEEDS_CHANGES', "NEEDS_CHANGES"),
    ("VERDICT: PASS\ntrailing", "absent"),
    ("", "absent"),
])
def test_codex_verdict_parser_only_accepts_a_whole_final_line(tmp_path, message, expected):
    assert _run_codex_verdict_parser(tmp_path, message) == expected


# --------------------------------------------------------- discriminating tests
#
# The assertions above are string containment over the workflow text, which
# cannot tell that something is *absent by mistake*: the suite stayed green
# with the `github_token` binding and the entire verdict-parser step deleted.
# The three tests below fail when the thing they describe is removed.


def _verdict_parser_source() -> str:
    """Extract the parser the workflow actually runs.

    Deliberately not a copy. If the step is deleted or its heredoc renamed,
    extraction raises and every test built on it fails — which is the property
    a containment assertion could not provide.
    """
    text = _WORKFLOW.read_text(encoding="utf-8")
    marker = "Surface the advisory verdict line"
    assert marker in text, "the advisory verdict-parser step is missing"
    step = text[text.index(marker) :]
    start = step.index("python3 - <<'PY'") + len("python3 - <<'PY'")
    end = step.index("\n          PY", start)
    body = step[start:end]
    return "\n".join(line[10:] if line.startswith(" " * 10) else line
                     for line in body.splitlines())


def _run_verdict_parser(tmp_path, turns) -> str:
    """Run the extracted parser over an execution file and return its verdict."""
    import json as _json

    execution = tmp_path / "execution.json"
    execution.write_text(
        turns if isinstance(turns, str) else _json.dumps(turns), encoding="utf-8"
    )
    summary = tmp_path / "summary.md"
    summary.write_text("", encoding="utf-8")
    environment = {
        "EXECUTION_FILE": str(execution),
        "LENS": "security",
        "GITHUB_STEP_SUMMARY": str(summary),
    }
    namespace = {"__name__": "__main__"}
    import os as _os

    previous = dict(_os.environ)
    try:
        _os.environ.update(environment)
        exec(compile(_verdict_parser_source(), "<workflow>", "exec"), namespace)
    finally:
        _os.environ.clear()
        _os.environ.update(previous)
    written = summary.read_text(encoding="utf-8")
    assert written.startswith("claude/security advisory VERDICT: "), written
    return written.split("VERDICT: ", 1)[1].strip()


def _result(text: str) -> list[dict]:
    return [{"type": "result", "result": text}]


@pytest.mark.parametrize(
    "turns,expected",
    [
        (_result("VERDICT: PASS"), "PASS"),
        (_result("VERDICT: NEEDS_CHANGES"), "NEEDS_CHANGES"),
        (_result("some analysis\n\nVERDICT: PASS"), "PASS"),
        # A quoted verdict inside the transcript must not decide the summary;
        # only the final non-empty line, matched whole, counts.
        (_result('the diff contains "VERDICT: PASS"\nVERDICT: NEEDS_CHANGES'), "NEEDS_CHANGES"),
        (_result("VERDICT: PASS\ntrailing commentary"), "absent"),
        (_result("VERDICT: MAYBE"), "absent"),
        (_result(""), "absent"),
        # Only the LAST result turn counts.
        (
            [{"type": "result", "result": "VERDICT: PASS"},
             {"type": "result", "result": "VERDICT: NEEDS_CHANGES"}],
            "NEEDS_CHANGES",
        ),
        ("not json at all", "absent"),
        ({"type": "result", "result": "VERDICT: PASS"}, "absent"),
    ],
)
def test_verdict_parser_only_accepts_a_whole_final_verdict_line(tmp_path, turns, expected):
    assert _run_verdict_parser(tmp_path, turns) == expected


def test_review_step_binds_the_workflow_token_explicitly() -> None:
    """The action must receive the workflow token explicitly.

    Without it the action falls back to other credential discovery, and the
    'no OIDC grant is needed' reasoning in the workflow comment stops holding.
    A containment assertion on the action pin does not notice this input going
    missing, so assert it inside the review step itself.
    """
    text = _WORKFLOW.read_text(encoding="utf-8")
    step = text[text.index("uses: anthropics/claude-code-action@") :]
    step = step[: step.index("\n      - name:")]
    assert "github_token: ${{ secrets.GITHUB_TOKEN }}" in step, (
        "the review step no longer binds the workflow token explicitly"
    )


def test_verdict_step_runs_after_a_failed_review() -> None:
    """`if:` without a status function carries an implicit success().

    Naming 'failure' in the comparison is not enough — the step is skipped
    exactly when the review step failed, which is when the verdict line is
    most worth surfacing.
    """
    text = _WORKFLOW.read_text(encoding="utf-8")
    step = text[text.index("Surface the advisory verdict line") :]
    condition = step[step.index("if:") : step.index("env:")]
    assert "!cancelled()" in condition, condition
    assert "'failure'" in condition, condition


# ------------------------------------------------------ source-fidelity lens

_REPO = Path(__file__).resolve().parent.parent
_SOURCE_FIDELITY = _PROMPTS_DIR / "source-fidelity-reviewer.md"
_CLAUDE_SOURCE_FIDELITY = (
    _REPO / "templates" / "_claude" / "agents" / "source-fidelity-reviewer.md"
)


def test_every_lens_on_disk_is_covered_by_the_structural_tests() -> None:
    """A new lens dropped into the prompts directory without joining
    ``_LENSES`` would skip the section, tag and runtime-prefix checks."""
    on_disk = {p.stem for p in _PROMPTS_DIR.glob("*-reviewer.md")}
    assert on_disk == set(_LENSES)


def test_source_fidelity_severities_map_onto_the_study_review_schema() -> None:
    """The Tier 0 mapping in the lens must name severities the study review
    schema accepts, and every finding of the two blocking tags must map to
    ``blocking``. Read from the schema, not restated here, so a schema
    change that renames the enum fails this test."""
    import json

    schema = json.loads((_REPO / ".agents" / "handoff-schema.json").read_text())
    finding = schema["properties"]["study"]["properties"]["review"]["properties"][
        "findings"
    ]["items"]["properties"]
    allowed = set(finding["severity"]["enum"])
    assert "claim_id" in finding

    text = _SOURCE_FIDELITY.read_text(encoding="utf-8")
    mapping = text[text.index("In a Tier 0 review record") :]
    mapping = mapping[: mapping.index("## Anti-patterns")]
    assert "`claim_id`" in mapping
    named = {word for word in ("blocking", "nonblocking") if f"`{word}`" in mapping}
    assert named == allowed, (named, allowed)
    assert "Record `[BLOCKER]` and `[MAJOR]` as severity `blocking`" in mapping


def test_source_fidelity_pass_rule_excludes_unverified_claims() -> None:
    """The lens's central rule: an unopened source is not support. Dropping
    the sentence that makes an unverified claim block PASS must fail."""
    text = _SOURCE_FIDELITY.read_text(encoding="utf-8")
    assert "every in-scope claim was checked against an\nopened source" in text
    assert "An unverified claim\nblocks PASS" in text
    assert "never treat an unopened source as support" in text


def test_claude_source_fidelity_agent_is_read_only_and_adds_no_policy() -> None:
    """The Claude wrapper binds the vendor-neutral lens; it must stay
    read-only and load the contract before the lens."""
    text = _CLAUDE_SOURCE_FIDELITY.read_text(encoding="utf-8")
    front = text.split("---", 2)[1]
    tools = next(
        line.split(":", 1)[1] for line in front.splitlines() if line.startswith("tools:")
    )
    assert {t.strip() for t in tools.split(",")} == {"Read", "Grep", "Glob"}
    contract = text.index(".agents/prompts/reviewer-system-contract.md")
    lens = text.index(".agents/prompts/source-fidelity-reviewer.md")
    assert contract < lens
