"""Tier 0 study records: structure and references, never review authority."""

from __future__ import annotations

import hashlib
import json
from typing import Any, Mapping

from jsonschema import ValidationError

_TEXT = {"type": "string", "minLength": 1, "pattern": r"\S"}
_ID = {"type": "string", "pattern": r"^[a-zA-Z0-9][a-zA-Z0-9_.-]*$"}
_RUNTIME = {"enum": ["claude", "codex", "mistral", "human"]}


def _object(properties: dict[str, Any], required: list[str] | None = None) -> dict[str, Any]:
    return {
        "type": "object",
        "additionalProperties": False,
        "required": list(properties) if required is None else required,
        "properties": properties,
    }


STUDY_SCHEMA = _object(
    {
        "author_runtime": _RUNTIME,
        "question": _TEXT,
        "sources": {
            "type": "array",
            "minItems": 1,
            "items": _object({"id": _ID, "reference": _TEXT}),
        },
        "claims": {
            "type": "array",
            "minItems": 1,
            "items": _object({
                "id": _ID,
                "text": _TEXT,
                "citation": _object({"source_id": _ID, "locator": _TEXT}),
            }),
        },
        "open_questions": {"type": "array", "uniqueItems": True, "items": _TEXT},
        "review": _object({
            "reviewer_runtime": _RUNTIME,
            "subject_sha256": {"type": "string", "pattern": "^sha256:[0-9a-f]{64}$"},
            "findings": {
                "type": "array",
                "items": _object({
                    "id": _ID,
                    "claim_id": {"anyOf": [_ID, {"type": "null"}]},
                    "severity": {"enum": ["blocking", "nonblocking"]},
                    "detail": _TEXT,
                }),
            },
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
    required=["author_runtime", "question", "sources", "claims", "open_questions"],
)


def _canonical_bytes(value: Mapping[str, Any]) -> bytes:
    try:
        return json.dumps(
            value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValidationError("study text must contain valid Unicode") from exc


def study_digest(study: Mapping[str, Any]) -> str:
    """Bind a review to the cited study content; review responses are excluded."""
    subject = {key: value for key, value in study.items() if key != "review"}
    return "sha256:" + hashlib.sha256(_canonical_bytes(subject)).hexdigest()


def validate_study_references(study: Mapping[str, Any]) -> None:
    """Check semantic links after JSON Schema has checked the record's shape."""
    def unique_ids(items: list[dict[str, Any]], field: str, label: str) -> set[str]:
        values = [item[field] for item in items]
        if len(values) != len(set(values)):
            raise ValidationError(f"study {label} must have unique {field} values")
        return set(values)

    _canonical_bytes(study)  # Reject malformed text in drafts and review responses too.
    sources = unique_ids(study["sources"], "id", "sources")
    claims = unique_ids(study["claims"], "id", "claims")
    for claim in study["claims"]:
        if claim["citation"]["source_id"] not in sources:
            raise ValidationError("study citation must reference a listed source")
    if "review" not in study:
        return
    review = study["review"]
    if review["reviewer_runtime"] == study["author_runtime"]:
        raise ValidationError("study author and reviewer runtimes must differ")
    if review["subject_sha256"] != study_digest(study):
        raise ValidationError("study review subject_sha256 does not match the study content")
    findings = unique_ids(review["findings"], "id", "findings")
    for finding in review["findings"]:
        if finding["claim_id"] is not None and finding["claim_id"] not in claims:
            raise ValidationError("study finding must reference a listed claim or null")
    answered = unique_ids(review["dispositions"], "finding_id", "dispositions")
    if not answered <= findings:
        raise ValidationError("study disposition must reference a listed finding")
