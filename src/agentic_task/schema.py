"""JSON Schema for vendor-neutral agentic tasks.

Source: docs/specs/tier2_multi_agent.md §A.2.

The schema is the canonical source of truth — it gets serialised into
``.agents/schema.json`` per repo (Track 1 #1), and the CLI inline-validates
every write against ``TASK_SCHEMA`` here. Plan §A.3 verifies via the
``jsonschema`` CLI against the on-disk file; this module mirrors that.
"""

from __future__ import annotations

from typing import Any

from jsonschema import validate as _jsonschema_validate

TASK_SCHEMA: dict[str, Any] = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "title": "agentic-task",
    "type": "object",
    "required": ["id", "subject", "status", "created_at"],
    "properties": {
        "id": {"type": "string", "pattern": "^[0-9]{4}$"},
        "subject": {"type": "string", "maxLength": 120},
        "description": {"type": "string"},
        "status": {
            "enum": [
                "pending",
                "claimed",
                "in_progress",
                "completed",
                "blocked",
                "abandoned",
            ]
        },
        "claimed_by": {
            "type": ["string", "null"],
            "description": "agent identity, e.g. 'te-claude' or 'te-codex'",
        },
        "runtime": {"enum": ["claude", "codex", "mistral", None]},
        "coordination_authority": {
            "type": ["string", "null"],
            "pattern": "^sha256:[0-9a-f]{64}$",
            "description": "credential-free canonical remote identity from agentic-task authority",
        },
        "claimed_at": {"type": ["string", "null"], "format": "date-time"},
        "completed_at": {"type": ["string", "null"], "format": "date-time"},
        "blocked_by": {"type": "array", "items": {"type": "string"}},
        "blocks": {"type": "array", "items": {"type": "string"}},
        "branch": {
            "type": ["string", "null"],
            "description": "branch where work happened",
        },
        "pr": {
            "type": ["string", "null"],
            "description": "PR URL when ready",
        },
        "created_at": {"type": "string", "format": "date-time"},
        "updated_at": {"type": "string", "format": "date-time"},
    },
}

HANDOFF_SCHEMA: dict[str, Any] = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "title": "agentic-handoff",
    "type": "object",
    "additionalProperties": False,
    "required": [
        "schema_version",
        "task_id",
        "created_at",
        "repository_key",
        "source_runtime",
        "source_session",
        "target",
        "active_goal",
        "current_state",
        "changed_paths",
        "off_limits",
        "next_steps",
        "blockers",
        "active_rules",
        "commit",
        "verification",
    ],
    "properties": {
        "schema_version": {"const": "1"},
        "task_id": {"type": "string", "pattern": "^[0-9]{4}$"},
        "created_at": {"type": "string", "format": "date-time"},
        "repository_key": {"type": "string", "minLength": 1},
        "source_runtime": {"enum": ["claude", "codex", "mistral", "human"]},
        "source_session": {"type": "string", "minLength": 1},
        "target": {"type": ["string", "null"]},
        "active_goal": {"type": "string", "minLength": 1},
        "current_state": {"type": "string", "minLength": 1},
        "changed_paths": {
            "type": "array",
            "items": {"type": "string", "minLength": 1},
        },
        "off_limits": {"type": "array", "items": {"type": "string"}},
        "next_steps": {
            "type": "array",
            "minItems": 1,
            "items": {"type": "string", "minLength": 1},
        },
        "blockers": {"type": "array", "items": {"type": "string"}},
        "active_rules": {"type": "array", "items": {"type": "string"}},
        "commit": {"type": ["string", "null"], "pattern": "^[0-9a-f]{40}$"},
        "verification": {"type": "string", "minLength": 1},
    },
}


def validate_task(task: dict[str, Any]) -> None:
    """Validate ``task`` against ``TASK_SCHEMA``. Raises ``ValidationError`` on failure."""
    _jsonschema_validate(instance=task, schema=TASK_SCHEMA)


def validate_handoff(handoff: dict[str, Any]) -> None:
    """Validate a committable task-scoped handoff record."""
    _jsonschema_validate(instance=handoff, schema=HANDOFF_SCHEMA)
