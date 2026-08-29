"""Schema-validation tests for agentic_task.schema.

Source spec: docs/specs/tier2_multi_agent.md §A.2.
"""

from __future__ import annotations

from typing import Any

import pytest
from jsonschema import ValidationError

from agentic_task.schema import TASK_SCHEMA, validate_handoff, validate_task


def _sample(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "id": "0001",
        "subject": "smoke",
        "status": "pending",
        "claimed_by": None,
        "runtime": None,
        "claimed_at": None,
        "completed_at": None,
        "created_at": "2026-04-27T13:00:00Z",
        "updated_at": "2026-04-27T13:00:00Z",
    }
    base.update(overrides)
    return base


def test_pending_task_with_explicit_empty_lifecycle_is_valid() -> None:
    validate_task(_sample())


def test_claimed_task_is_valid() -> None:
    validate_task(
        _sample(
            status="claimed",
            claimed_by="te-claude",
            runtime="claude",
            claimed_at="2026-04-27T13:01:00Z",
        )
    )


def test_completed_task_is_valid() -> None:
    validate_task(
        _sample(
            status="completed",
            claimed_by="te-claude",
            runtime="claude",
            claimed_at="2026-04-27T13:01:00Z",
            completed_at="2026-04-27T13:02:00Z",
        )
    )


def test_unknown_status_fails() -> None:
    with pytest.raises(ValidationError):
        validate_task(_sample(status="explosion"))


def test_unknown_runtime_fails() -> None:
    with pytest.raises(ValidationError):
        validate_task(_sample(runtime="bard"))


def test_short_id_fails() -> None:
    with pytest.raises(ValidationError):
        validate_task(_sample(id="1"))


def test_missing_required_field_fails() -> None:
    bad = _sample()
    del bad["created_at"]
    with pytest.raises(ValidationError):
        validate_task(bad)


def test_top_level_required_fields() -> None:
    assert TASK_SCHEMA["required"] == ["id", "subject", "status", "created_at"]


def test_task_schema_rejects_unknown_or_state_inconsistent_fields() -> None:
    with pytest.raises(ValidationError):
        validate_task(_sample(unreviewed_secret="value"))
    with pytest.raises(ValidationError):
        validate_task(_sample(status="claimed"))
    with pytest.raises(ValidationError):
        validate_task(
            _sample(
                status="completed",
                claimed_by="te-codex",
                runtime="codex",
                claimed_at="2026-04-27T13:01:00Z",
                completed_at=None,
            )
        )
    with pytest.raises(ValidationError):
        validate_task(_sample(claimed_by="te-codex"))


@pytest.mark.parametrize(
    "status,missing",
    [
        ("claimed", "claimed_by"),
        ("claimed", "runtime"),
        ("claimed", "claimed_at"),
        ("in_progress", "claimed_by"),
        ("in_progress", "runtime"),
        ("in_progress", "claimed_at"),
        ("completed", "claimed_by"),
        ("completed", "runtime"),
        ("completed", "claimed_at"),
        ("completed", "completed_at"),
    ],
)
def test_active_and_completed_states_require_identity_fields(status: str, missing: str) -> None:
    values: dict[str, Any] = {
        "status": status,
        "claimed_by": None if status == "pending" else "te-codex",
        "runtime": None if status == "pending" else "codex",
        "claimed_at": None if status == "pending" else "2026-04-27T13:01:00Z",
        "completed_at": "2026-04-27T13:02:00Z" if status == "completed" else None,
    }
    task = _sample(**values)
    del task[missing]
    with pytest.raises(ValidationError):
        validate_task(task)


def test_real_v3_pending_shape_without_lifecycle_fields_remains_valid() -> None:
    task = _sample()
    for field in ("claimed_by", "runtime", "claimed_at", "completed_at"):
        del task[field]
    validate_task(task)


def test_real_v3_claimed_shape_without_completed_at_remains_valid() -> None:
    task = _sample(
        status="claimed",
        claimed_by="te-codex",
        runtime="codex",
        claimed_at="2026-04-27T13:01:00Z",
    )
    del task["completed_at"]
    validate_task(task)


@pytest.mark.parametrize("legacy_status", ["blocked", "abandoned"])
def test_legacy_terminal_state_without_claim_identity_remains_valid(
    legacy_status: str,
) -> None:
    task = _sample(status=legacy_status)
    for field in ("claimed_by", "runtime", "claimed_at", "completed_at"):
        del task[field]
    validate_task(task)


@pytest.mark.parametrize("legacy_status", ["blocked", "abandoned"])
def test_legacy_terminal_state_with_complete_claim_identity_remains_valid(
    legacy_status: str,
) -> None:
    task = _sample(
        status=legacy_status,
        claimed_by="te-claude",
        runtime="claude",
        claimed_at="2026-04-27T13:01:00Z",
    )
    del task["completed_at"]
    validate_task(task)


@pytest.mark.parametrize("legacy_status", ["blocked", "abandoned"])
def test_legacy_terminal_state_rejects_partial_or_completed_lifecycle(
    legacy_status: str,
) -> None:
    with pytest.raises(ValidationError):
        validate_task(_sample(status=legacy_status, claimed_by="te-codex"))
    with pytest.raises(ValidationError):
        validate_task(
            _sample(
                status=legacy_status,
                claimed_by="te-codex",
                runtime="codex",
                claimed_at="2026-04-27T13:01:00Z",
                completed_at="2026-04-27T13:02:00Z",
            )
        )


@pytest.mark.parametrize(
    "bad_path",
    ["/absolute", "../escape", "src/../escape", r"src\\escape", "./src", "src//x", "src/"],
)
def test_handoff_schema_rejects_noncanonical_changed_paths(bad_path: str) -> None:
    with pytest.raises(ValidationError):
        validate_handoff(
            {
                "schema_version": "1",
                "task_id": "0001",
                "created_at": "2026-04-27T13:00:00Z",
                "repository_key": "repo--abc",
                "source_runtime": "codex",
                "source_session": "codex-session",
                "target": "claude",
                "active_goal": "finish",
                "current_state": "ready",
                "changed_paths": [bad_path],
                "off_limits": [],
                "next_steps": ["review"],
                "blockers": [],
                "active_rules": [],
                "commit": None,
                "verification": "tests pass",
            }
        )
