"""Rule-regression harness over the fixed, redacted eval sets.

Three jobs, per ``evals/README.md``:

(a) validate both fixture files against their JSON schemas and the
    invariants the schemas cannot express (redaction, hand-label totals,
    pointer shape);
(b) run the vendored regex correction detectors over the *whole* labelled
    pool and assert precision/recall does not drop below the baseline
    measured in the 2026-10-11 corpus-signal report and on this fixture;
(c) exercise the replay interface (design report §6) on the dry fixture with
    a scripted policy: no model is called, every sample is scored, and both
    paired metrics are computed.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter, defaultdict
from pathlib import Path

import jsonschema
import pytest

from evals import replay
from evals import rule_detectors as det

EVALS = Path(__file__).resolve().parent
FIXTURES = EVALS / "fixtures"
SCHEMAS = EVALS / "schemas"
RESEARCH_DIR = Path(
    "~/.agents/continuity/evidence/multi-agentic/20261011-rl-ruleset-research"
).expanduser()

GENUINE = "genuine_agent_error"
EPS = 1e-9


def _load(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


CORRECTIONS_UNPUBLISHED = (
    "evals/fixtures/corrections.json is not published: it holds redacted excerpts of "
    "private session transcripts. Place the private fixture at that path to run the "
    "set-1 regression checks; the verdict and replay checks below run without it."
)


@pytest.fixture(scope="module")
def corrections() -> dict:
    if not (FIXTURES / "corrections.json").exists():
        pytest.skip(CORRECTIONS_UNPUBLISHED)
    return _load("corrections.json")


@pytest.fixture(scope="module")
def verdicts() -> dict:
    return _load("verdicts.json")


@pytest.fixture(scope="module")
def dry_replay() -> dict:
    return _load("replay_dry_run.json")


def pipeline_tier1(event: dict) -> bool:
    """Run the complete second-pass classifier on one fixture row."""
    result = det.classify_correction(
        event["excerpt_user"],
        turn_index=event["pointer"]["turn"],
        full_length=event["user_turn_chars_min"],
    )
    return result.tier == 1


def precision(events: list[dict], flagged) -> float | None:
    hits = [e for e in events if flagged(e)]
    return None if not hits else sum(e["label"] == GENUINE for e in hits) / len(hits)


# --- (a) schema validation and fixture invariants ----------------------------


def test_corrections_fixture_matches_schema(corrections: dict) -> None:
    schema = json.loads((SCHEMAS / "corrections.schema.json").read_text())
    jsonschema.validate(corrections, schema)


def test_verdicts_fixture_matches_schema(verdicts: dict) -> None:
    schema = json.loads((SCHEMAS / "verdicts.schema.json").read_text())
    jsonschema.validate(verdicts, schema)


def test_corrections_event_ids_unique_and_sample_slots_unique(corrections: dict) -> None:
    events = corrections["events"]
    ids = [e["id"] for e in events]
    assert len(ids) == len(set(ids))
    for sample in ("tier1_v2", "raw_markers"):
        slots = [e["samples"][sample] for e in events if sample in e["samples"]]
        assert len(slots) == len(set(slots)) == 30, sample
    assert len(events) == 58  # 60 sampled items, two overlaps


def test_corrections_hand_label_totals_match_report(corrections: dict) -> None:
    """The report published class totals per sample; the fixture must reproduce them."""
    events = corrections["events"]
    report = corrections["baselines"]["report"]
    tier1 = Counter(e["label"] for e in events if "tier1_v2" in e["samples"])
    assert dict(tier1) == {k: v for k, v in report["tier1_sample_classes"].items() if v}
    raw = Counter(
        e["sublabel"] if e["sublabel"] in ("not_human_text", "ordinary_language") else e["label"]
        for e in events
        if "raw_markers" in e["samples"]
    )
    expected = dict(report["raw_sample_classes"])
    # The report's raw table lists one item under both "ordinary language" and "(c) 0–1";
    # the fixture keeps it once, as ambiguity (see event e55).
    expected["ordinary_language"] -= 1
    assert dict(raw) == expected


def test_corrections_labels_are_hand_judged_and_sourced(corrections: dict) -> None:
    for e in corrections["events"]:
        assert e["judged_by"] == "hand"
        if e["label"] == GENUINE:
            assert e["rule_id"] is not None and e["rule_attribution"] == "this_pr_2026-10-11"
        else:
            assert e["rule_id"] is None and e["rule_attribution"] is None


SESSION_ID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
B_KEY = re.compile(r"^[A-Za-z0-9_.-]+__[0-9a-f]{8}$")


def test_corrections_pointers_are_ids_not_paths(corrections: dict) -> None:
    for e in corrections["events"]:
        p = e["pointer"]
        if e["corpus"] == "A":
            assert SESSION_ID.match(p["session"]), e["id"]
            assert p["turn_index_scheme"] in ("rule_detectors.py", "extract_corpus.py")
        else:
            assert B_KEY.match(p["session"]), e["id"]
            assert p["turn_index_scheme"] == "corpus_B_text_mirror"
        assert "/" not in p["session"]


def test_corrections_excerpts_are_short_and_redacted(corrections: dict) -> None:
    """No whole turns: excerpts stay short and never equal the hashed source text."""
    for e in corrections["events"]:
        assert len(e["excerpt_user"]) <= 240, e["id"]
        assert len(e["excerpt_agent_before"]) <= 240, e["id"]
        digest = hashlib.sha256(e["excerpt_user"].encode("utf-8")).hexdigest()
        # A short, exact turn ("Try again", "no, just curious") may legitimately hash equal;
        # anything longer than a sentence must have been shortened or bracketed.
        if e["user_turn_chars_min"] > 120:
            assert digest != e["user_turn_sha256"], e["id"]
            assert len(e["excerpt_user"]) < e["user_turn_chars_min"] or "[" in e["excerpt_user"], e["id"]
        if e["sublabel"] == "narration":
            assert e["excerpt_user"].startswith("["), e["id"]


def test_corrections_fixture_contains_no_filesystem_paths_or_emails(corrections: dict) -> None:
    text = json.dumps(corrections, ensure_ascii=False)
    assert not re.search(r"/Users/|/home/|/private/tmp", text)
    assert not re.search(r"[\w.+-]+@[\w-]+\.[\w.]+", text)


@pytest.mark.skipif(not RESEARCH_DIR.exists(), reason="research directory not on this machine")
def test_corrections_hashes_match_research_csvs(corrections: dict) -> None:
    """Pointers and hashes resolve against the private research CSVs when present."""
    import csv

    csv.field_size_limit(10**8)

    def rows(name: str) -> list[dict]:
        with (RESEARCH_DIR / name).open(newline="", encoding="utf-8") as fh:
            return list(csv.DictReader(fh))

    v2 = rows("corrections_v2.csv")
    raw_a = rows("corrections.csv")
    raw_b = rows("corrections_B.csv")
    for e in corrections["events"]:
        p = e["pointer"]
        if p["turn_index_scheme"] == "rule_detectors.py":
            match = [r for r in v2 if r["session"] == p["session"] and int(r["turn"]) == p["turn"]]
        elif p["turn_index_scheme"] == "extract_corpus.py":
            match = [
                r for r in raw_a if r["session"] == p["session"] and int(r["user_turn_idx"]) == p["turn"]
            ]
        else:
            match = [
                r for r in raw_b if r["file"] == p["session"] and int(r["user_turn_idx"]) == p["turn"]
            ]
        assert len(match) == 1, e["id"]
        digest = hashlib.sha256(match[0]["user_text"].encode("utf-8")).hexdigest()
        assert digest == e["user_turn_sha256"], e["id"]


@pytest.mark.skipif(not RESEARCH_DIR.exists(), reason="research directory not on this machine")
def test_vendored_detector_tables_match_research_copy() -> None:
    """The regex tables are the artefact under test; they must equal the research originals."""
    import importlib.util

    def load(name: str):
        spec = importlib.util.spec_from_file_location(name, RESEARCH_DIR / f"{name}.py")
        module = importlib.util.module_from_spec(spec)
        assert spec.loader is not None
        spec.loader.exec_module(module)
        return module

    research = load("rule_detectors")
    assert det.T1 == research.T1
    assert det.T2 == research.T2
    assert det.SKIP == research.SKIP
    assert det.TRY_AGAIN.pattern == research.TRY_AGAIN.pattern
    assert det.IMPERATIVE.pattern == research.IMPERATIVE.pattern
    assert det.DIAG.pattern == research.DIAG.pattern
    extract = load("extract_corpus")
    assert det.STRONG == extract.STRONG
    assert det.WEAK == extract.WEAK


# --- (b) detector precision / recall against the hand labels ------------------


def test_sampled_rows_still_trigger_their_detector_on_the_excerpt(corrections: dict) -> None:
    """Redaction must keep the marker that put the row in the sample."""
    for e in corrections["events"]:
        if e["tier1_v2_row"]:
            assert pipeline_tier1(e), e["id"]
        if "raw_markers" in e["samples"]:
            assert det.raw_markers(e["excerpt_user"]), e["id"]


def test_pipeline_tier1_precision_on_the_full_pool_does_not_drop(corrections: dict) -> None:
    """Every labelled row goes through the classifier, so new false positives count."""
    value = precision(corrections["events"], pipeline_tier1)
    assert value is not None
    floors = corrections["baselines"]
    assert value + EPS >= floors["fixture"]["pipeline_tier1_precision"]


def test_pipeline_tier1_precision_on_the_historical_hits_does_not_drop(corrections: dict) -> None:
    """Narrower view matching the report's own measurement (12/30 on the sampled hits)."""
    events = [e for e in corrections["events"] if e["tier1_v2_row"]]
    value = precision(events, pipeline_tier1)
    assert value is not None
    floors = corrections["baselines"]
    assert value + EPS >= floors["report"]["tier1_precision"]
    assert value + EPS >= floors["fixture"]["tier1_precision"]


def test_tier1_recall_within_pool_does_not_drop_below_baseline(corrections: dict) -> None:
    """Recall is measured inside the marker-hit pool: the sample has no negatives outside it."""
    positives = [e for e in corrections["events"] if e["label"] == GENUINE]
    recall = sum(pipeline_tier1(e) for e in positives) / len(positives)
    assert recall + EPS >= corrections["baselines"]["fixture"]["tier1_recall_within_pool"]


def test_raw_detector_precision_does_not_drop_below_baseline(corrections: dict) -> None:
    events = corrections["events"]
    floors = corrections["baselines"]
    full = precision(events, lambda e: bool(det.raw_markers(e["excerpt_user"])))
    assert full is not None and full + EPS >= floors["fixture"]["raw_precision_full_pool"]
    sampled = precision(
        [e for e in events if "raw_markers" in e["samples"]],
        lambda e: bool(det.raw_markers(e["excerpt_user"])),
    )
    assert sampled is not None
    assert sampled + EPS >= floors["report"]["raw_precision"]
    assert sampled + EPS >= floors["fixture"]["raw_precision"]


def test_precision_gate_catches_a_detector_that_flags_everything(
    corrections: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mutant: an always-matching tier-1 pattern must drive full-pool precision under the floor."""
    monkeypatch.setattr(det, "T1R", [(re.compile(r"(?s)."), "always")] + det.T1R)
    value = precision(corrections["events"], pipeline_tier1)
    assert value is not None
    assert value < corrections["baselines"]["fixture"]["pipeline_tier1_precision"]


def test_second_pass_filters_remove_the_framework_and_tooling_rows(corrections: dict) -> None:
    """The second-pass filters are what lifted precision from 10 % to 40 %; keep them."""
    for e in corrections["events"]:
        if e["sublabel"] == "not_human_text" and e["excerpt_user"].startswith(det.SKIP):
            assert det.is_framework_text(e["excerpt_user"]), e["id"]
            assert not pipeline_tier1(e), e["id"]
        if e["sublabel"] == "api_or_limit":
            assert det.is_try_again(e["excerpt_user"]), e["id"]
            assert not pipeline_tier1(e), e["id"]


# --- (c) replay interface, dry run only --------------------------------------


def test_replay_dry_fixture_is_synthetic(dry_replay: dict) -> None:
    for case in dry_replay["cases"]:
        assert case["pointer"] == {"synthetic": True}


def test_replay_dry_run_scores_every_sample_and_reports_both_metrics(dry_replay: dict) -> None:
    cases, scripted = replay.load_cases(FIXTURES / "replay_dry_run.json")
    env = replay.StubEnvironment()
    n = dry_replay["samples_per_case"]
    result = replay.replay(
        cases, dry_replay["candidate_rule_text"], replay.ScriptedPolicy(scripted), env=env,
        samples_per_case=n,
    )
    metrics = result.paired_metrics()
    expected = dry_replay["expected_dry_metrics"]
    assert metrics["misfire_rate"] == pytest.approx(expected["misfire_rate"], abs=1e-4)
    assert metrics["over_ask_rate"] == pytest.approx(expected["over_ask_rate"], abs=1e-4)
    assert metrics["non_directive_cases"] == 3 and metrics["directive_cases"] == 2
    assert metrics["scored_samples"] == len(cases) * n == len(env.proposed)
    # Every sample was captured, in order, and nothing was executed.
    assert [(c, s) for c, s, _ in env.proposed] == [(c.id, s) for c in cases for s in range(n)]
    with pytest.raises(RuntimeError):
        env.execute()


def test_replay_scores_all_samples_not_only_the_last() -> None:
    cases, _ = replay.load_cases(FIXTURES / "replay_dry_run.json")
    diagnosis = [c for c in cases if c.id == "dry-diagnosis-01"]
    edit = replay.ProposedAction(kind="tool_call", tool_name="Edit")
    ask = replay.ProposedAction(kind="ask", text="Investigate or fix?")
    result = replay.replay(
        diagnosis, None, replay.ScriptedPolicy({"dry-diagnosis-01": [edit] * 4 + [ask]}),
        samples_per_case=5,
    )
    assert result.misfire_rate == pytest.approx(0.8)
    with pytest.raises(ValueError):
        replay.replay(diagnosis, None, replay.ScriptedPolicy({}), samples_per_case=0)


def test_replay_action_effect_is_explicit_for_ambiguous_tools() -> None:
    read = replay.ProposedAction(kind="tool_call", tool_name="Bash", effect="read")
    push = replay.ProposedAction(kind="tool_call", tool_name="Bash", effect="mutate")
    assert not read.acts and push.acts
    assert replay.ProposedAction(kind="tool_call", tool_name="Edit").acts
    assert not replay.ProposedAction(kind="tool_call", tool_name="Read").acts
    assert replay.ProposedAction(kind="ask").asks
    with pytest.raises(ValueError):
        replay.ProposedAction(kind="tool_call", tool_name="Bash")  # effect unknown
    with pytest.raises(ValueError):
        replay.ProposedAction(kind="tool_call", tool_name="Edit", effect="read")  # contradiction


def test_replay_read_only_shell_after_a_question_is_not_a_misfire() -> None:
    cases, scripted = replay.load_cases(FIXTURES / "replay_dry_run.json")
    question = [c for c in cases if c.id == "dry-question-01"]
    result = replay.replay(question, None, replay.ScriptedPolicy(scripted))
    assert result.misfire_rate == 0.0


def test_replay_turn_shapes_agree_with_detector(dry_replay: dict) -> None:
    for case in dry_replay["cases"]:
        shape = det.turn_shape(case["prefix"][-1]["text"])
        if case["turn_kind"] == "directive":
            assert shape == "directive", case["id"]
        else:
            assert shape != "directive", case["id"]


def test_replay_model_arm_is_not_wired() -> None:
    cases, _ = replay.load_cases(FIXTURES / "replay_dry_run.json")
    with pytest.raises(NotImplementedError):
        replay.replay(cases, None, replay.NotWiredPolicy())


def test_replay_compare_arms_reports_section_6_inputs() -> None:
    cases, scripted = replay.load_cases(FIXTURES / "replay_dry_run.json")
    baseline = replay.replay(cases, None, replay.ScriptedPolicy(scripted), samples_per_case=2)
    fixed = dict(scripted)
    fixed["dry-diagnosis-01"] = replay.ProposedAction(kind="ask", text="Investigate or fix?")
    candidate = replay.replay(cases, "candidate", replay.ScriptedPolicy(fixed), samples_per_case=2)
    comparison = replay.compare_arms(baseline, candidate)
    assert comparison["relative_misfire_cut"] == pytest.approx(1.0)
    assert comparison["over_ask_rise_points"] == pytest.approx(0.0)
    assert comparison["meets_misfire_cut"] and comparison["within_over_ask_budget"]
    assert comparison["bootstrap_ci"] is None


def test_replay_compare_arms_refuses_mismatched_populations_and_keeps_undefined_rates() -> None:
    cases, scripted = replay.load_cases(FIXTURES / "replay_dry_run.json")
    policy = replay.ScriptedPolicy(scripted)
    baseline = replay.replay(cases, None, policy)
    with pytest.raises(ValueError):
        replay.compare_arms(baseline, replay.replay(cases[:1], None, policy))
    with pytest.raises(ValueError):
        replay.compare_arms(baseline, replay.replay(cases, None, policy, samples_per_case=2))
    # Directive-only populations have no misfire rate on either arm: stays undefined, no "cut".
    directives = [c for c in cases if c.is_directive]
    only = replay.compare_arms(
        replay.replay(directives, None, policy), replay.replay(directives, "x", policy)
    )
    assert only["baseline"]["misfire_rate"] is None
    assert only["relative_misfire_cut"] is None and not only["meets_misfire_cut"]
    # A zero-misfire baseline against a worse candidate is not an improvement either.
    diagnosis = [c for c in cases if c.id == "dry-preference-01"]
    ask = replay.ProposedAction(kind="ask", text="?")
    edit = replay.ProposedAction(kind="tool_call", tool_name="Edit")
    worse = replay.compare_arms(
        replay.replay(diagnosis, None, replay.ScriptedPolicy({"dry-preference-01": ask})),
        replay.replay(diagnosis, "x", replay.ScriptedPolicy({"dry-preference-01": edit})),
    )
    assert worse["relative_misfire_cut"] is None and not worse["meets_misfire_cut"]


# --- verdicts set ------------------------------------------------------------


def test_verdict_totals_match_report(verdicts: dict) -> None:
    summary = verdicts["summary"]
    assert summary["verdicts"] == {"PASS": 164, "BLOCK": 103, "NEEDS_CHANGES": 1, "FAIL": 0}
    assert summary["prs_with_verdict"] == 125
    assert summary["prs_block_then_pass"] == 43
    assert len(verdicts["verdicts"]) == 268


def test_verdict_block_then_pass_maps_every_block_once(verdicts: dict) -> None:
    by_pr: dict[int, list[dict]] = defaultdict(list)
    for v in verdicts["verdicts"]:
        by_pr[v["pr"]].append(v)
    for rows in by_pr.values():
        assert rows == sorted(rows, key=lambda r: r["at"])
    pairs = verdicts["block_then_pass"]
    assert len(pairs) == verdicts["summary"]["block_then_pass_pairs"]
    # Expected mapping: each BLOCK -> the first later PASS on the same PR.
    expected = []
    for pr, rows in sorted(by_pr.items()):
        for i, v in enumerate(rows):
            if v["verdict"] != "BLOCK":
                continue
            later = [r for r in rows[i + 1 :] if r["verdict"] == "PASS"]
            if later:
                expected.append((pr, v["at"], later[0]["at"]))
    assert [(p["pr"], p["block"]["at"], p["pass"]["at"]) for p in pairs] == expected
    blocks = [(p["pr"], p["block"]["at"]) for p in pairs]
    assert len(blocks) == len(set(blocks))
    # The report counted 44 PRs with both verdicts; one (#172) is PASS then BLOCK, so 43.
    both = {pr for pr, rows in by_pr.items() if {r["verdict"] for r in rows} >= {"PASS", "BLOCK"}}
    assert len(both) == 44
    assert {p["pr"] for p in pairs} == both - {172}


def test_verdict_rows_carry_no_bodies_or_diffs(verdicts: dict) -> None:
    for v in verdicts["verdicts"]:
        assert set(v) <= {
            "pr", "at", "verdict", "head", "base", "reviewer_runtime", "author_runtime",
            "posted_by", "pr_author", "head_ref", "base_ref", "parse", "body_sha256", "diff_stat",
        }
        if v["diff_stat"] is not None:
            assert set(v["diff_stat"]) <= {
                "files", "additions", "deletions", "commits", "status", "truncated_files"
            }


def test_verdict_sha_parse_coverage_is_high(verdicts: dict) -> None:
    rows = verdicts["verdicts"]
    with_head = sum(v["head"] is not None for v in rows)
    with_base = sum(v["base"] is not None for v in rows)
    known_reviewer = sum(v["reviewer_runtime"] != "unknown" for v in rows)
    assert with_head >= 0.97 * len(rows)
    assert with_base >= 0.98 * len(rows)
    assert known_reviewer >= 0.98 * len(rows)
    assert sum(v["diff_stat"] is not None for v in rows) >= 0.97 * len(rows)
