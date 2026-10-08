"""Experiment claims and content-bound reviews; never execution authority."""

from __future__ import annotations

import hashlib
import json
from typing import Any, Mapping

from jsonschema import ValidationError

_TEXT = {"type": "string", "minLength": 1, "pattern": r"\S"}
# The final lookahead requires the actual end (including after a trailing LF).
_ID = {"type": "string", "pattern": r"^[a-zA-Z0-9][a-zA-Z0-9_.-]*(?![\s\S])"}
_SHA = {"type": "string", "pattern": r"^sha256:[0-9a-f]{64}(?![\s\S])"}
_RUNTIME = {"enum": ["claude", "codex", "mistral", "human"]}


def _object(properties: dict[str, Any], required: list[str] | None = None) -> dict[str, Any]:
    return {
        "type": "object",
        "additionalProperties": False,
        "required": list(properties) if required is None else required,
        "properties": properties,
    }


EXPERIMENT_SCHEMA = _object(
    {
        "author_runtime": _RUNTIME,
        "hypothesis": _object({"id": _ID, "text": _TEXT}),
        "data": {
            "type": "array",
            "minItems": 1,
            "items": _object({
                "id": _ID, "reference": _TEXT, "sha256": _SHA, "provenance": _TEXT,
            }),
        },
        "method": _object({
            "id": _ID, "description": _TEXT, "reference": _TEXT,
            "data_ids": {"type": "array", "minItems": 1, "uniqueItems": True, "items": _ID},
        }),
        "result": _object({
            "id": _ID, "method_id": _ID,
            "artifact": _object({"reference": _TEXT, "sha256": _SHA}),
            "summary": _TEXT,
        }),
        "verdict": _object({
            "hypothesis_id": _ID, "result_id": _ID,
            "outcome": {"enum": ["supported", "not_supported", "inconclusive"]},
            "rationale": _TEXT,
        }),
        "limitations": {"type": "array", "uniqueItems": True, "items": _TEXT},
        "review": _object({
            "reviewer_runtime": _RUNTIME,
            "subject_sha256": _SHA,
            "verdict": {"enum": ["PASS", "BLOCK"]},
            "findings": {
                "type": "array",
                "items": _object({
                    "id": _ID,
                    "subject_id": {"anyOf": [_ID, {"type": "null"}]},
                    "severity": {"enum": ["blocking", "nonblocking"]},
                    "detail": _TEXT,
                }),
            },
        }),
        "response": _object({
            "review_sha256": _SHA,
            "dispositions": {
                "type": "array",
                "items": _object({
                    "finding_id": _ID,
                    "action": {"enum": ["addressed", "declined", "deferred"]},
                    "response": _TEXT,
                }),
            },
        }),
    },
    required=["author_runtime", "hypothesis", "data", "method", "result", "verdict",
              "limitations"],
)


def _canonical_bytes(value: Mapping[str, Any]) -> bytes:
    try:
        return json.dumps(
            value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
        ).encode("utf-8")
    except (UnicodeEncodeError, TypeError, ValueError) as exc:
        raise ValidationError("experiment must contain valid Unicode and JSON values") from exc


def experiment_digest(experiment: Mapping[str, Any]) -> str:
    """Bind a review to every claim field, excluding the review and response."""
    subject = {key: value for key, value in experiment.items() if key not in {"review", "response"}}
    return "sha256:" + hashlib.sha256(_canonical_bytes(subject)).hexdigest()


def experiment_review_digest(review: Mapping[str, Any]) -> str:
    """Bind author dispositions to the exact reviewer, subject, verdict and findings."""
    return "sha256:" + hashlib.sha256(_canonical_bytes(review)).hexdigest()


def _unique_ids(items: list[Mapping[str, Any]], field: str, label: str) -> set[str]:
    values = [item[field] for item in items]
    if len(values) != len(set(values)):
        raise ValidationError(f"experiment {label} must have unique {field} values")
    return set(values)


def validate_experiment_references(experiment: Mapping[str, Any]) -> None:
    """Validate semantic links after JSON Schema has checked the complete shape."""
    _canonical_bytes(experiment)
    hypothesis = experiment["hypothesis"]
    method = experiment["method"]
    result = experiment["result"]
    verdict = experiment["verdict"]
    data_ids = _unique_ids(experiment["data"], "id", "data")
    subjects = _unique_ids(
        [hypothesis, *experiment["data"], method, result], "id", "subjects"
    )
    if not set(method["data_ids"]) <= data_ids:
        raise ValidationError("experiment method must reference listed data")
    if result["method_id"] != method["id"]:
        raise ValidationError("experiment result must reference its method")
    if verdict["hypothesis_id"] != hypothesis["id"]:
        raise ValidationError("experiment verdict must reference its hypothesis")
    if verdict["result_id"] != result["id"]:
        raise ValidationError("experiment verdict must reference its result")
    if "review" not in experiment:
        if "response" in experiment:
            raise ValidationError("experiment response requires a review")
        return
    review = experiment["review"]
    if review["reviewer_runtime"] == experiment["author_runtime"]:
        raise ValidationError("experiment author and reviewer runtimes must differ")
    if review["subject_sha256"] != experiment_digest(experiment):
        raise ValidationError("experiment review subject_sha256 does not match experiment content")
    findings = _unique_ids(review["findings"], "id", "findings")
    for finding in review["findings"]:
        if finding["subject_id"] is not None and finding["subject_id"] not in subjects:
            raise ValidationError("experiment finding must reference a listed subject or null")
    blocking = any(finding["severity"] == "blocking" for finding in review["findings"])
    if (review["verdict"] == "BLOCK") != blocking:
        raise ValidationError("experiment review BLOCK requires blocking findings; PASS forbids them")
    if "response" in experiment:
        response = experiment["response"]
        if response["review_sha256"] != experiment_review_digest(review):
            raise ValidationError("experiment response review_sha256 does not match review content")
        answered = _unique_ids(response["dispositions"], "finding_id", "dispositions")
        if not answered <= findings:
            raise ValidationError("experiment disposition must reference a listed finding")
