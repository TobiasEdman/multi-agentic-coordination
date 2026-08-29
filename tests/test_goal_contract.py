from __future__ import annotations

import hashlib
import json
import unicodedata

import pytest

from agentic_task.goal_contract import (
    MAX_GOAL_CANONICAL_BYTES,
    MAX_GOAL_LIST_ITEMS,
    MAX_GOAL_STRING_CHARS,
    GoalContractError,
    canonical_goal,
    canonical_json,
    goal_digest,
)


def _goal() -> dict[str, object]:
    return {
        "schema_version": "1",
        "objective": "Färdigställ samma granskade mål.",
        "scope": ["src/agent.py"],
        "acceptance_criteria": ["Alla tester är gröna."],
        "non_goals": ["Ingen publik publicering."],
        "constraints": ["Ingen destruktiv åtgärd."],
    }


def test_goal_digest_uses_sorted_compact_utf8_canonical_json() -> None:
    goal = _goal()
    reordered = {key: goal[key] for key in reversed(tuple(goal))}
    encoded = json.dumps(
        goal, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    assert canonical_json(goal).encode("utf-8") == encoded
    assert goal_digest(reordered) == "sha256:" + hashlib.sha256(encoded).hexdigest()


@pytest.mark.parametrize(
    "mutation",
    [
        {"objective": "x" * (MAX_GOAL_STRING_CHARS + 1)},
        {"objective": "line\nbreak"},
        {"scope": [f"path-{index}" for index in range(MAX_GOAL_LIST_ITEMS + 1)]},
        {"acceptance_criteria": ["duplicate", "duplicate"]},
    ],
)
def test_goal_contract_rejects_oversize_or_noncanonical_fields(
    mutation: dict[str, object],
) -> None:
    goal = {**_goal(), **mutation}
    with pytest.raises(GoalContractError):
        canonical_goal(goal)


def test_goal_contract_enforces_total_canonical_byte_limit() -> None:
    goal = _goal()
    goal["constraints"] = [
        f"{index:02d}-" + ("ö" * (MAX_GOAL_STRING_CHARS - 3))
        for index in range(MAX_GOAL_LIST_ITEMS)
    ]
    assert len(canonical_json(goal).encode("utf-8")) > MAX_GOAL_CANONICAL_BYTES
    with pytest.raises(GoalContractError, match="byte limit"):
        canonical_goal(goal)


@pytest.mark.parametrize(
    "spoof",
    [
        "hidden\u007fcontrol",
        "right-to-left\u202ereordered",
        "zero\u200bwidth",
        unicodedata.normalize("NFD", "Färdigställ"),
        "private-use\ue000",
    ],
)
def test_goal_contract_rejects_non_nfc_or_nonprinting_spoofs(spoof: str) -> None:
    goal = _goal()
    goal["objective"] = spoof

    with pytest.raises(GoalContractError, match="normalized"):
        canonical_goal(goal)


def test_goal_digest_is_stable_for_canonical_nfc_text() -> None:
    goal = _goal()
    assert unicodedata.normalize("NFC", str(goal["objective"])) == goal["objective"]
    assert goal_digest(goal) == goal_digest(dict(reversed(tuple(goal.items()))))
