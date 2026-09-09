"""The harness defines pass/fail for the whole comms project — so its own
definitions are pinned. Each test encodes one measured incident shape, and
the adversarial half pins the fail-closed behaviour the first version
lacked (cross-review finding 6 on TobiasEdman/multi-agentic#46)."""

import hashlib
import importlib.machinery
import importlib.util
import json
import sys
from pathlib import Path

_SPEC = importlib.util.spec_from_loader(
    "comms_baseline",
    importlib.machinery.SourceFileLoader(
        "comms_baseline", str(Path(__file__).parents[1] / "tools" / "comms-baseline")
    ),
)
cb = importlib.util.module_from_spec(_SPEC)
sys.modules["comms_baseline"] = cb
_SPEC.loader.exec_module(cb)


def _msg(ts, rt, text="x", expires=None, mid="m1"):
    record = {"schema_version": "1", "ts": ts, "from_runtime": rt, "message": text, "id": mid}
    if expires:
        record["expires_at"] = expires
    return record


def _write_corpus(path, records, extra_lines=()):
    lines = [json.dumps(r, ensure_ascii=False) for r in records]
    lines.extend(extra_lines)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


# --------------------------------------------------------- incident shapes


def test_expiry_before_reply_is_a_loss():
    records = [
        _msg("2026-09-06T22:48:00Z", "codex", expires="2026-09-06T23:48:00Z", mid="a"),
        _msg("2026-09-07T04:46:00Z", "claude", mid="b"),
    ]
    assert len(cb.expired_before_reply(records)) == 1


def test_reply_within_ttl_is_not_a_loss():
    records = [
        _msg("2026-09-07T10:00:00Z", "codex", expires="2026-09-07T11:00:00Z"),
        _msg("2026-09-07T10:05:00Z", "claude"),
    ]
    assert cb.expired_before_reply(records) == []


def test_no_reply_ever_counts_as_loss():
    records = [_msg("2026-09-07T10:00:00Z", "codex", expires="2026-09-07T11:00:00Z")]
    assert len(cb.expired_before_reply(records)) == 1


def test_unstamped_negative_is_flagged():
    """The 04:46 incident shape: a negative claim with no stamp."""
    records = [_msg("t1", "codex", "exact SHA review unanswered")]
    assert len(cb.unstamped_negatives(records)) == 1


def test_stamped_negative_passes_lint():
    records = [_msg("t1", "claude", "ingen PASS finns per sista-id 17887, 04:46:33Z")]
    assert cb.unstamped_negatives(records) == []


def test_positive_claim_is_not_flagged():
    records = [_msg("t1", "claude", "PASS pa exakt head b72438b0")]
    assert cb.unstamped_negatives(records) == []


def test_latency_measures_cross_runtime_only():
    records = [
        _msg("2026-09-07T10:00:00Z", "codex"),
        _msg("2026-09-07T10:01:00Z", "codex"),
        _msg("2026-09-07T10:10:00Z", "claude"),
    ]
    values = cb.latencies(records)
    assert len(values) == 2 and values[0] == 600.0


# ------------------------------------------------- stamp parsing (fynd 6)


def test_bare_per_is_not_a_stamp():
    """The first version accepted 'per' alone as a complete stamp."""
    records = [_msg("t1", "codex", "ingen PASS finns per")]
    assert len(cb.unstamped_negatives(records)) == 1


def test_marker_without_watermark_is_not_a_stamp():
    records = [_msg("t1", "codex", "review unanswered, källa okänd tyvärr")]
    assert len(cb.unstamped_negatives(records)) == 1


def test_unrelated_distant_source_text_is_not_a_stamp():
    """A stamp far from the negation stamps something else."""
    filler = "ord " * 60  # pushes the marker well past the negation window
    records = [_msg("t1", "codex", "review unanswered. " + filler + " per 04:46:33Z")]
    assert len(cb.unstamped_negatives(records)) == 1


def test_marker_needs_watermark_within_reach():
    filler = "x" * 100  # marker found near negation, watermark out of reach
    records = [_msg("t1", "codex", f"review unanswered per {filler} 04:46:33Z")]
    assert len(cb.unstamped_negatives(records)) == 1


def test_marker_with_nearby_watermark_is_a_stamp():
    records = [_msg("t1", "codex", "review unanswered per inbox-id 1788872028178-d29fb916")]
    assert cb.unstamped_negatives(records) == []


# --------------------------------------------- strict loading (fynd 6)


def test_malformed_json_is_corrupt_and_exits_2(tmp_path, capsys):
    corpus = tmp_path / "inbox.jsonl"
    _write_corpus(corpus, [_msg("2026-09-07T10:00:00Z", "codex")], ["{not json"])
    assert cb.main([str(corpus), "--json"]) == 2
    report = json.loads(capsys.readouterr().out)
    assert report["corrupt_records"] == 1
    assert report["corrupt_detail"][0]["line"] == 2
    assert "JSON" in report["corrupt_detail"][0]["reason"]


def test_invalid_timestamp_is_corrupt_not_dropped(tmp_path):
    corpus = tmp_path / "inbox.jsonl"
    _write_corpus(
        corpus,
        [_msg("2026-09-07T10:00:00Z", "codex"), _msg("igår nångång", "claude", mid="m2")],
    )
    records, corrupt, _ = cb.load(corpus)
    assert len(records) == 1
    assert corrupt == [{"line": 2, "reason": "invalid ts (RFC 3339 required): 'igår nångång'"}]


def test_missing_required_field_is_corrupt(tmp_path):
    corpus = tmp_path / "inbox.jsonl"
    record = _msg("2026-09-07T10:00:00Z", "codex")
    del record["id"]
    _write_corpus(corpus, [record])
    records, corrupt, _ = cb.load(corpus)
    assert records == [] and corrupt[0]["reason"] == "missing required field(s): id"


def test_non_utf8_line_is_corrupt(tmp_path):
    corpus = tmp_path / "inbox.jsonl"
    valid = json.dumps(_msg("2026-09-07T10:00:00Z", "codex")).encode()
    corpus.write_bytes(valid + b"\n\xff\xfe broken\n")
    records, corrupt, _ = cb.load(corpus)
    assert len(records) == 1 and corrupt[0]["reason"] == "not valid UTF-8"


def test_corrupt_input_cannot_improve_metrics(tmp_path, capsys):
    """A corrupt line must add to corrupt_records, never subtract findings."""
    corpus = tmp_path / "inbox.jsonl"
    _write_corpus(
        corpus,
        [_msg("2026-09-07T10:00:00Z", "codex", "review unanswered")],
        ["\x00garbage"],
    )
    assert cb.main([str(corpus), "--json"]) == 2
    report = json.loads(capsys.readouterr().out)
    assert report["unstamped_negatives"] == 1  # the finding survives
    assert report["corrupt_records"] == 1


def test_clean_corpus_exits_0(tmp_path, capsys):
    corpus = tmp_path / "inbox.jsonl"
    _write_corpus(corpus, [_msg("2026-09-07T10:00:00Z", "codex")])
    assert cb.main([str(corpus), "--json"]) == 0


def test_empty_corpus_exits_1(tmp_path):
    corpus = tmp_path / "inbox.jsonl"
    corpus.write_text("")
    assert cb.main([str(corpus)]) == 1


# ------------------------------------------------- corpus binding (fynd 6)


def test_report_binds_corpus_by_sha256(tmp_path, capsys):
    corpus = tmp_path / "inbox.jsonl"
    _write_corpus(corpus, [_msg("2026-09-07T10:00:00Z", "codex")])
    cb.main([str(corpus), "--json"])
    report = json.loads(capsys.readouterr().out)
    assert report["corpus_sha256"] == hashlib.sha256(corpus.read_bytes()).hexdigest()


# ------------------------------------------- rule-0 ref lint (fynd 2)


def test_unqualified_ref_is_counted():
    records = [_msg("t1", "claude", "granska PR #46 mellan byggena")]
    hits = cb.unqualified_refs(records)
    assert len(hits) == 1 and hits[0]["refs"] == ["PR #46"]


def test_qualified_ref_is_not_counted():
    records = [_msg("t1", "claude", "granska TobiasEdman/multi-agentic#46 nu")]
    assert cb.unqualified_refs(records) == []


# --------------------------------------- round 3: stricter parsing (fynd 6)


def test_missing_schema_version_is_corrupt(tmp_path):
    corpus = tmp_path / "inbox.jsonl"
    record = _msg("2026-09-07T10:00:00Z", "codex")
    del record["schema_version"]
    _write_corpus(corpus, [record])
    records, corrupt, _ = cb.load(corpus)
    assert records == [] and "schema_version" in corrupt[0]["reason"]


def test_unknown_field_is_corrupt(tmp_path):
    corpus = tmp_path / "inbox.jsonl"
    _write_corpus(corpus, [{**_msg("2026-09-07T10:00:00Z", "codex"), "decoration": 1}])
    records, corrupt, _ = cb.load(corpus)
    assert records == [] and corrupt[0]["reason"] == "unknown field(s): decoration"


def test_non_rfc3339_timestamp_is_corrupt(tmp_path):
    corpus = tmp_path / "inbox.jsonl"
    for bad in ("2026-09-07T10:00Z", "2026-09-07 10:00:00", "2026-09-07T10:00:00"):
        _write_corpus(corpus, [_msg(bad, "codex")])
        records, corrupt, _ = cb.load(corpus)
        assert records == [] and "RFC 3339" in corrupt[0]["reason"], bad


def test_stamp_in_next_sentence_does_not_stamp_this_negation():
    text = "review unanswered. Bygget klart per 04:46:33Z"
    records = [_msg("t1", "codex", text)]
    assert len(cb.unstamped_negatives(records)) == 1


def test_stamp_in_same_sentence_counts():
    records = [_msg("t1", "codex", "review unanswered per 04:46:33Z, fortsatter")]
    assert cb.unstamped_negatives(records) == []


# ------------------------- round 4: the baseline reproductions, dead


def test_repro6_offset_timestamps_order_by_instant(tmp_path):
    corpus = tmp_path / "inbox.jsonl"
    _write_corpus(
        corpus,
        [
            _msg(
                "2026-09-08T10:00:00+14:00", "claude", mid="1"
            ),  # 20:00Z prev day... = 08-07T20:00Z
            _msg("2026-09-08T01:00:00Z", "codex", mid="2"),
        ],
    )
    records, corrupt, _ = cb.load(corpus)
    assert corrupt == []
    values = cb.latencies(records)
    assert values and values[0] == 18000.0  # positive: instant order, not lexical


def test_repro7_non_string_message_is_corrupt_not_a_crash(tmp_path, capsys):
    corpus = tmp_path / "inbox.jsonl"
    record = _msg("2026-09-08T12:00:00Z", "codex")
    record["message"] = ["No PASS"]
    _write_corpus(corpus, [record])
    assert cb.main([str(corpus), "--json"]) == 2
    report = json.loads(capsys.readouterr().out)
    assert report["corrupt_records"] == 1
    assert "non-string" in report["corrupt_detail"][0]["reason"]


def test_repro8_cost_number_is_not_a_watermark():
    records = [_msg("t1", "codex", "No PASS per estimated cost 123456 kronor")]
    assert len(cb.unstamped_negatives(records)) == 1


def test_repro8_numeric_id_after_id_marker_still_counts():
    records = [_msg("t1", "codex", "no PASS finns, sista-id 1788872028178 checked")]
    assert cb.unstamped_negatives(records) == []


def test_repro9_compact_pr_ref_is_flagged():
    records = [_msg("t1", "codex", "PR36 is still blocked")]
    hits = cb.unqualified_refs(records)
    assert len(hits) == 1 and hits[0]["refs"] == ["PR36"]
