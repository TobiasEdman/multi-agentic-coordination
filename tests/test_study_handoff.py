"""Draft -> independent review -> author response, including hostile records."""
from __future__ import annotations

import copy
import io
import json
import subprocess
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator, ValidationError

from agentic_task.continuity import (
    ContinuityError,
    main,
    validate_handoff,
    validate_received_handoff,
    write_handoff,
)
from agentic_task.schema import HANDOFF_SCHEMA, validate_handoff as validate_schema
from agentic_task.study import study_digest

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def repo(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    return tmp_path


@pytest.fixture
def draft():
    return {
        "task_id": "0002", "source_runtime": "codex", "source_session": "writer",
        "active_goal": "Study the fixture", "current_state": "Draft ready",
        "changed_paths": ["fixture-study/README.md"], "off_limits": [],
        "next_steps": ["Review the cited claim"], "blockers": [], "active_rules": [],
        "verification": "Synthetic test fixture; no literature acceptance claim",
        "study": {
            "author_runtime": "codex", "question": "What does the fixture say?",
            "sources": [{"id": "s1", "reference": "Local fixture, revision 1"}],
            "claims": [{"id": "c1", "text": "The fixture contains a sentence.",
                        "citation": {"source_id": "s1", "locator": "paragraph 1"}}],
            "open_questions": ["Does another source support this?"],
        },
    }


@pytest.fixture
def reviewed(draft):
    draft["source_runtime"] = "claude"
    draft["source_session"] = "reviewer"
    draft["study"]["review"] = {
        "reviewer_runtime": "claude", "subject_sha256": study_digest(draft["study"]),
        "findings": [{"id": "f1", "claim_id": "c1", "severity": "nonblocking",
                      "detail": "Clarify that this is a synthetic source."}],
        "dispositions": [],
    }
    return draft


def test_draft_review_and_response_are_distinct_immutable_handoffs(repo, draft):
    first = write_handoff(repo, draft)
    first_bytes = Path(first["path"]).read_bytes()
    review = copy.deepcopy(draft)
    review.update(source_runtime="claude", source_session="reviewer")
    review["study"]["review"] = {
        "reviewer_runtime": "claude", "subject_sha256": study_digest(draft["study"]),
        "findings": [{"id": "f1", "claim_id": None, "severity": "nonblocking",
                      "detail": "Explain the scope in the response."}], "dispositions": [],
    }
    second = write_handoff(repo, review)
    second_bytes = Path(second["path"]).read_bytes()
    response = copy.deepcopy(review)
    response.update(source_runtime="codex", source_session="author-response")
    response["study"]["review"]["dispositions"] = [
        {"finding_id": "f1", "action": "declined", "response": "Scope is fixture-only."}
    ]
    third = write_handoff(repo, response)
    assert len({first["path"], second["path"], third["path"]}) == 3
    assert Path(first["path"]).read_bytes() == first_bytes
    assert Path(second["path"]).read_bytes() == second_bytes
    for result, expected in ((first, draft), (second, review), (third, response)):
        record = json.loads(Path(result["path"]).read_text())
        assert record["study"] == expected["study"]
        validate_schema(record)
        assert validate_received_handoff(record, repo) == record


def test_old_handoff_still_round_trips_without_study(repo, draft):
    del draft["study"]
    record = write_handoff(repo, draft)["handoff"]
    assert "study" not in record
    validate_schema(record)
    assert validate_received_handoff(record, repo) == record


def change(value, path, replacement):
    for key in path[:-1]:
        value = value[key]
    value[path[-1]] = replacement


@pytest.mark.parametrize(("path", "bad"), [
    (("question",), "  "),
    (("sources",), []),
    (("sources", 0, "reference"), "\n"),
    (("claims",), []),
    (("claims", 0, "citation"), {}),
    (("claims", 0, "citation", "locator"), " "),
    (("claims", 0, "citation", "source_id"), "absent"),
    (("open_questions",), [" "]),
    (("review",), None),
    (("review", "reviewer_runtime"), "codex"),
    (("review", "findings", 0, "claim_id"), "absent"),
    (("review", "findings", 0, "detail"), " "),
    (("review", "dispositions"), [{"finding_id": "missing", "action": "deferred",
                                    "response": "Later"}]),
    (("review", "verdict"), "PASS"),
    (("transcript",), "unwanted"),
])
def test_invalid_record_rejected_at_all_entrypoints(repo, reviewed, path, bad):
    record = validate_handoff(reviewed, repo)
    change(reviewed["study"], path, bad)
    if isinstance(reviewed["study"].get("review"), dict):
        reviewed["study"]["review"]["subject_sha256"] = study_digest(reviewed["study"])
    record["study"] = reviewed["study"]
    with pytest.raises(ContinuityError):
        validate_handoff(reviewed, repo)
    with pytest.raises(ContinuityError):
        validate_received_handoff(record, repo)
    with pytest.raises(ValidationError):
        validate_schema(record)


@pytest.mark.parametrize("collection", ["sources", "claims", "findings", "dispositions"])
def test_duplicate_identifiers_are_rejected(repo, reviewed, collection):
    review = reviewed["study"]["review"]
    review["dispositions"] = [{"finding_id": "f1", "action": "deferred", "response": "Later"}]
    target = reviewed["study"] if collection in {"sources", "claims"} else review
    target[collection].append(copy.deepcopy(target[collection][0]))
    review["subject_sha256"] = study_digest(reviewed["study"])
    with pytest.raises(ContinuityError, match="unique"):
        validate_handoff(reviewed, repo)


@pytest.mark.parametrize("field", ["question", "sources", "claims", "open_questions",
                                    "author_runtime"])
def test_changes_to_reviewed_subject_invalidate_review(repo, reviewed, field):
    record = validate_handoff(reviewed, repo)
    if field == "sources":
        record["study"][field][0]["reference"] = "A different source"
    elif field == "claims":
        record["study"][field][0]["text"] = "A different claim"
    elif field == "open_questions":
        record["study"][field].append("Another question")
    elif field == "author_runtime":
        record["study"][field] = "mistral"
    else:
        record["study"][field] = "A different question"
    with pytest.raises(ContinuityError, match="subject_sha256"):
        validate_received_handoff(record, repo)
    with pytest.raises(ValidationError, match="subject_sha256"):
        validate_schema(record)


def test_empty_review_is_recordable_but_never_synthesizes_pass(repo, reviewed):
    reviewed["study"]["review"]["findings"] = []
    record = validate_handoff(reviewed, repo)
    assert "verdict" not in record["study"]["review"]
    assert record["study"]["review"]["dispositions"] == []


def test_schema_copies_match_and_reject_missing_citation(repo, draft):
    Draft202012Validator.check_schema(HANDOFF_SCHEMA)
    record = validate_handoff(draft, repo)
    del record["study"]["claims"][0]["citation"]
    for relative in (".agents/handoff-schema.json", "src/agentic_task/resources/handoff-schema.json"):
        schema = json.loads((ROOT / relative).read_text())
        assert schema == HANDOFF_SCHEMA
        with pytest.raises(ValidationError):
            Draft202012Validator(schema).validate(record)


def test_cli_writes_and_validates_study_without_remote(repo, reviewed, monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(reviewed)))
    assert main(["handoff", "--repo", str(repo)]) == 0
    result = json.loads(capsys.readouterr().out)
    record = json.loads(Path(result["path"]).read_text())
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(record)))
    assert main(["validate-handoff", "--repo", str(repo)]) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True
    record["study"]["review"]["reviewer_runtime"] = "codex"
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(record)))
    assert main(["validate-handoff", "--repo", str(repo)]) == 1
    assert "runtimes must differ" in json.loads(capsys.readouterr().out)["message"]


@pytest.mark.parametrize("reviewed_text", [False, True])
def test_invalid_unicode_is_a_validation_error(repo, reviewed, reviewed_text):
    if reviewed_text:
        reviewed["study"]["review"]["findings"][0]["detail"] = "Invalid \ud800"
    else:
        del reviewed["study"]["review"]
        reviewed["study"]["question"] = "Invalid \ud800"
    with pytest.raises(ContinuityError, match="valid Unicode"):
        validate_handoff(reviewed, repo)


def test_digest_preserves_unicode_and_ignores_mapping_order(draft):
    draft["study"]["question"] = "Vad är källan? 🔬"
    reversed_keys = dict(reversed(list(draft["study"].items())))
    assert study_digest(draft["study"]) == study_digest(reversed_keys)
    assert study_digest(draft["study"]) != study_digest({**reversed_keys, "question": "Other"})
