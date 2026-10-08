"""Synthetic experiment claims, exact payload transfer and independent review state."""
from __future__ import annotations

import ast
import copy
import hashlib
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
from agentic_task.experiment import experiment_digest, experiment_review_digest
from agentic_task.schema import HANDOFF_SCHEMA, validate_handoff as validate_schema

ROOT = Path(__file__).resolve().parents[1]


def digest(data):
    return "sha256:" + hashlib.sha256(data).hexdigest()


@pytest.fixture
def repo(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / "fixture").mkdir()
    (tmp_path / "fixture/input.txt").write_bytes(b"2\n")
    (tmp_path / "fixture/result.txt").write_bytes(b"4\n")
    return tmp_path


@pytest.fixture
def draft():
    return {
        "task_id": "0002", "source_runtime": "codex", "source_session": "writer",
        "active_goal": "Exercise a synthetic record", "current_state": "Draft ready",
        "changed_paths": ["fixture/input.txt", "fixture/result.txt"], "off_limits": [],
        "next_steps": ["Independently review the fixture claim"],
        "blockers": [], "active_rules": [],
        "verification": "Synthetic fixture; not a real POC or full acceptance result",
        "experiment": {
            "author_runtime": "codex",
            "hypothesis": {"id": "h1", "text": "Doubling the input yields four."},
            "data": [{"id": "d1", "reference": "fixture/input.txt", "sha256": digest(b"2\n"),
                      "provenance": "Synthetic test input, created by this fixture."}],
            "method": {"id": "m1", "description": "Multiply input by two.", "data_ids": ["d1"],
                       "reference": "Synthetic fixture method, revision 1"},
            "result": {"id": "r1", "method_id": "m1", "summary": "The output is four.",
                       "artifact": {"reference": "fixture/result.txt", "sha256": digest(b"4\n")}},
            "verdict": {"hypothesis_id": "h1", "result_id": "r1", "outcome": "supported",
                        "rationale": "The synthetic output equals the expected value."},
            "limitations": ["One synthetic input; no claim about other inputs."],
        },
    }


@pytest.fixture
def reviewed(draft):
    draft.update(source_runtime="claude", source_session="reviewer")
    draft["experiment"]["review"] = {
        "reviewer_runtime": "claude", "subject_sha256": experiment_digest(draft["experiment"]),
        "verdict": "BLOCK",
        "findings": [{"id": "f1", "subject_id": "d1", "severity": "blocking",
                      "detail": "Explain how the synthetic input was chosen."}],
    }
    return draft


@pytest.fixture
def responded(reviewed):
    reviewed.update(source_runtime="codex", source_session="author-response")
    reviewed["experiment"]["response"] = {
        "review_sha256": experiment_review_digest(reviewed["experiment"]["review"]),
        "dispositions": [{"finding_id": "f1", "action": "addressed",
                          "response": "It is a deliberately fixed test value, not sampled data."}],
    }
    return reviewed


def replace(value, path, replacement):
    for key in path[:-1]:
        value = value[key]
    value[path[-1]] = replacement


def rebind(experiment):
    if isinstance(experiment.get("review"), dict):
        experiment["review"]["subject_sha256"] = experiment_digest(experiment)
        if isinstance(experiment.get("response"), dict):
            experiment["response"]["review_sha256"] = experiment_review_digest(experiment["review"])


def assert_refused(repo, draft, record, match=None):
    record["experiment"] = draft["experiment"]
    with pytest.raises(ContinuityError, match=match):
        validate_handoff(draft, repo)
    with pytest.raises(ContinuityError, match=match):
        validate_received_handoff(record, repo)
    with pytest.raises(ValidationError, match=match):
        validate_schema(record)


def test_draft_review_response_roundtrip_preserves_exact_payload(repo, draft, reviewed, responded):
    # Each stage uses a distinct source session; later stages never overwrite the earlier bytes.
    response = copy.deepcopy(responded)
    review = copy.deepcopy(reviewed)
    del review["experiment"]["response"]
    review.update(source_runtime="claude", source_session="reviewer")
    initial = copy.deepcopy(draft)
    initial["experiment"].pop("review", None)
    initial["experiment"].pop("response", None)
    initial.update(source_runtime="codex", source_session="writer")
    snapshots = {}
    for stage in (initial, review, response):
        result = write_handoff(repo, stage)
        path = Path(result["path"])
        record = json.loads(path.read_bytes())
        assert record["experiment"] == stage["experiment"]
        assert result["handoff"] == record
        assert validate_received_handoff(record, repo) == record
        validate_schema(record)
        for old_path, original in snapshots.items():
            assert old_path.read_bytes() == original
        snapshots[path] = path.read_bytes()
    assert len(snapshots) == 3
    assert record["experiment"]["review"]["verdict"] == "BLOCK"  # A response is not a new PASS.


@pytest.mark.parametrize(("path", "bad"), [
    pytest.param(("hypothesis", "text"), "  ", id="blank-hypothesis"),
    pytest.param(("hypothesis", "id"), "h1\n", id="newline-id"),
    pytest.param(("data",), [], id="missing-data"),
    pytest.param(("data", 0, "provenance"), "\n", id="blank-provenance"),
    pytest.param(("data", 0, "sha256"), digest(b"x") + "\n", id="newline-digest"),
    pytest.param(("method", "data_ids"), ["missing"], id="missing-data-reference"),
    pytest.param(("method", "data_ids"), ["d1", "d1"], id="duplicate-data-reference"),
    pytest.param(("method", "data_ids"), [], id="no-method-data"),
    pytest.param(("result", "method_id"), "missing", id="wrong-result-method"),
    pytest.param(("result", "artifact", "sha256"), "not-a-hash", id="invalid-artifact-hash"),
    pytest.param(("result", "artifact", "reference"), False, id="invalid-artifact-reference"),
    pytest.param(("verdict", "hypothesis_id"), "missing", id="wrong-verdict-hypothesis"),
    pytest.param(("verdict", "result_id"), "missing", id="wrong-verdict-result"),
    pytest.param(("verdict", "outcome"), "PASS", id="invalid-hypothesis-verdict"),
    pytest.param(("verdict", "rationale"), "", id="missing-rationale"),
    pytest.param(("limitations",), [" "], id="blank-limitation"),
    pytest.param(("review", "reviewer_runtime"), "codex", id="same-runtime"),
    pytest.param(("review", "findings", 0, "subject_id"), "missing", id="unknown-finding-subject"),
    pytest.param(("review", "verdict"), "PASS", id="pass-with-blocking-finding"),
    pytest.param(("review", "findings"), [], id="block-without-blocking-finding"),
    pytest.param(("response", "dispositions", 0, "finding_id"), "missing", id="unknown-disposition"),
    pytest.param(("response", "dispositions", 0, "response"), " ", id="empty-disposition"),
    pytest.param(("response", "dispositions", 0, "action"), "resolved", id="invalid-disposition"),
    pytest.param(("review",), None, id="null-review"),
    pytest.param(("transcript",), "prohibited", id="extra-field"),
])
def test_invalid_record_rejected_at_all_entrypoints(repo, responded, path, bad):
    record = validate_handoff(responded, repo)
    replace(responded["experiment"], path, bad)
    rebind(responded["experiment"])
    assert_refused(repo, responded, record)


@pytest.mark.parametrize("collection", ["data", "subjects", "findings", "dispositions"])
def test_duplicate_identifiers_are_rejected(repo, responded, collection):
    record = validate_handoff(responded, repo)
    experiment = responded["experiment"]
    if collection == "subjects":
        experiment["result"]["id"] = experiment["hypothesis"]["id"]
        experiment["verdict"]["result_id"] = experiment["result"]["id"]
    else:
        items = (experiment["data"] if collection == "data" else
                 experiment["review"]["findings"] if collection == "findings" else
                 experiment["response"]["dispositions"])
        items.append(copy.deepcopy(items[0]))
    rebind(experiment)
    assert_refused(repo, responded, record, "unique")


@pytest.mark.parametrize(("path", "value"), [
    (("author_runtime",), "mistral"),
    (("hypothesis", "text"), "A different hypothesis"),
    (("data", 0, "provenance"), "A different source"),
    (("data", 0, "sha256"), digest(b"different data")),
    (("method", "description"), "Another method"),
    (("result", "artifact", "sha256"), digest(b"different result")),
    (("result", "summary"), "Another summary"),
    (("verdict", "outcome"), "inconclusive"),
    (("limitations",), []),
])
def test_changed_experiment_invalidates_review(repo, reviewed, path, value):
    record = validate_handoff(reviewed, repo)
    replace(reviewed["experiment"], path, value)
    assert_refused(repo, reviewed, record, "subject_sha256")


@pytest.mark.parametrize("field", ["reviewer_runtime", "detail", "subject_id", "verdict"])
def test_changed_review_invalidates_author_response(repo, responded, field):
    record = validate_handoff(responded, repo)
    review = responded["experiment"]["review"]
    if field == "reviewer_runtime":
        review[field] = "mistral"
    elif field == "verdict":
        review["verdict"] = "PASS"
        review["findings"][0]["severity"] = "nonblocking"
    else:
        review["findings"][0][field] = "Changed finding" if field == "detail" else "r1"
    assert_refused(repo, responded, record, "review_sha256")


def test_response_without_review_is_rejected(repo, responded):
    record = validate_handoff(responded, repo)
    del responded["experiment"]["review"]
    assert_refused(repo, responded, record, "requires a review")


@pytest.mark.parametrize("findings", [[], [{"id": "f1", "subject_id": None,
                                          "severity": "nonblocking", "detail": "Scope is narrow."}]])
def test_explicit_pass_allows_empty_or_nonblocking_findings(repo, reviewed, findings):
    reviewed["experiment"]["review"].update(verdict="PASS", findings=findings)
    record = validate_handoff(reviewed, repo)
    assert "response" not in record["experiment"]
    validate_schema(record)


@pytest.mark.parametrize("outcome", ["supported", "not_supported", "inconclusive"])
def test_hypothesis_verdict_does_not_invent_review(repo, draft, outcome):
    draft["experiment"]["verdict"]["outcome"] = outcome
    record = validate_handoff(draft, repo)
    assert record["experiment"]["verdict"]["outcome"] == outcome
    assert "review" not in record["experiment"]


@pytest.mark.parametrize("with_study", [False, True])
def test_ordinary_and_study_handoffs_remain_compatible(repo, draft, with_study):
    del draft["experiment"]
    if with_study:
        draft["study"] = {
            "author_runtime": "codex", "question": "What is in the synthetic input?",
            "sources": [{"id": "s1", "reference": "fixture/input.txt"}],
            "claims": [{"id": "c1", "text": "It contains two.",
                        "citation": {"source_id": "s1", "locator": "line 1"}}],
            "open_questions": [],
        }
    result = write_handoff(repo, draft)
    record = result["handoff"]
    assert "experiment" not in record
    assert record.get("study") == draft.get("study")
    assert validate_received_handoff(record, repo) == record
    validate_schema(record)


def test_cli_roundtrip_preserves_complete_experiment_and_rejects_bad_reference(
    repo, responded, monkeypatch, capsys
):
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(responded)))
    assert main(["handoff", "--repo", str(repo)]) == 0
    result = json.loads(capsys.readouterr().out)
    record = json.loads(Path(result["path"]).read_bytes())
    assert record["experiment"] == responded["experiment"]
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(record)))
    assert main(["validate-handoff", "--repo", str(repo)]) == 0
    assert json.loads(capsys.readouterr().out)["handoff"]["experiment"] == responded["experiment"]
    record["experiment"]["method"]["data_ids"] = ["unknown"]
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(record)))
    assert main(["validate-handoff", "--repo", str(repo)]) == 1
    assert "reference listed data" in json.loads(capsys.readouterr().out)["message"]


def test_schema_mirrors_and_derived_pin_match(repo, draft):
    Draft202012Validator.check_schema(HANDOFF_SCHEMA)
    record = validate_handoff(draft, repo)
    del record["experiment"]["result"]["artifact"]["sha256"]
    for name in [".agents/handoff-schema.json", "src/agentic_task/resources/handoff-schema.json"]:
        schema = json.loads((ROOT / name).read_bytes())
        assert schema == HANDOFF_SCHEMA
        with pytest.raises(ValidationError):
            Draft202012Validator(schema).validate(record)
    tree = ast.parse((ROOT / "scripts/upgrade_multimodel_continuity.py").read_text())
    pins = next(ast.literal_eval(node.value) for node in tree.body if isinstance(node, ast.Assign)
                and any(isinstance(t, ast.Name) and t.id == "V4_INSTALLER_FILES" for t in node.targets))
    resource = ROOT / "src/agentic_task/resources/handoff-schema.json"
    assert pins["agentic_task/resources/handoff-schema.json"] == hashlib.sha256(resource.read_bytes()).hexdigest()


@pytest.mark.parametrize("section", ["hypothesis", "review", "response"])
def test_invalid_unicode_is_rejected(repo, responded, section):
    record = validate_handoff(responded, repo)
    experiment = responded["experiment"]
    target = (experiment["hypothesis"] if section == "hypothesis" else
              experiment["review"]["findings"][0] if section == "review" else
              experiment["response"]["dispositions"][0])
    target[{"hypothesis": "text", "review": "detail", "response": "response"}[section]] = "\ud800"
    assert_refused(repo, responded, record, "valid Unicode")


def test_digest_preserves_unicode_ignores_key_order_and_excludes_review_response(responded):
    experiment = responded["experiment"]
    experiment["hypothesis"]["text"] = "Försök 🔬"
    expected = experiment_digest(experiment)
    assert experiment_digest(dict(reversed(list(experiment.items())))) == expected
    experiment["review"]["findings"][0]["detail"] = "Another finding"
    experiment["response"]["dispositions"] = []
    assert experiment_digest(experiment) == expected
    del experiment["review"], experiment["response"]
    assert experiment_digest(experiment) == expected
    experiment["hypothesis"]["text"] += "!"
    assert experiment_digest(experiment) != expected
