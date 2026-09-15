"""Canonical durable approval state and its legacy upgrade boundary."""

from __future__ import annotations

import copy
from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from agentic_task import approval
from agentic_task.approval import ApprovalEngine, ApprovalError, Role, _decode_state, _encode_state
from tests.test_approval import worker


SECRET = b"canonical-approval-state-test-secret"


def _engine() -> ApprovalEngine:
    reviewer = replace(
        worker("reviewer", Role.CORRECTNESS),
        roles=frozenset((Role.SECURITY, Role.CORRECTNESS)),
    )
    return ApprovalEngine((reviewer,), selection_secret=SECRET)


def _digest(state: object) -> str:
    return hashlib.sha256(json.dumps(state, sort_keys=True).encode()).hexdigest()


@pytest.mark.parametrize("seed", [9, 13])
def test_unordered_state_is_canonical_across_construction_and_restore(seed: int) -> None:
    script = """
from agentic_task.approval import Role, _encode_state, _decode_state
items = [Role.CORRECTNESS, Role.SECURITY, b'bytes', 7, 'unicode:é', (3, 'tuple')]
for factory in (set, frozenset):
    for members in (items[:2], items):
        first = _encode_state(factory(members))
        assert first == _encode_state(factory(reversed(members)))
        current = first
        for _ in range(20):
            decoded = _decode_state(current)
            assert type(decoded) is factory
            assert decoded == factory(members)
            current = _encode_state(decoded)
            assert current == first
"""
    source_root = Path(approval.__file__).resolve().parents[1]
    result = subprocess.run(
        [sys.executable, "-c", script],
        env={**os.environ, "PYTHONHASHSEED": str(seed), "PYTHONPATH": str(source_root)},
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("reverse", [False, True])
def test_legacy_orders_upgrade_once_without_reusing_historical_hashes(reverse: bool) -> None:
    canonical = _engine().export_state()
    legacy = copy.deepcopy(canonical)
    legacy["state_version"] = "1"
    roles = legacy["workers"]["__tuple__"][0]["fields"]["roles"]["__frozenset__"]
    roles.sort(key=lambda item: item["value"], reverse=reverse)
    other_legacy = copy.deepcopy(legacy)
    other_legacy["workers"]["__tuple__"][0]["fields"]["roles"]["__frozenset__"].reverse()
    historical_hashes = {_digest(legacy), _digest(other_legacy)}
    assert len(historical_hashes) == 2

    restored = ApprovalEngine.from_state(legacy, selection_secret=SECRET).export_state()
    assert restored["state_version"] == "2"
    assert restored == canonical
    assert _digest(restored) not in historical_hashes
    decoded_worker = _decode_state(restored["workers"])[0]
    assert type(decoded_worker.roles) is frozenset
    assert decoded_worker.roles == frozenset((Role.CORRECTNESS, Role.SECURITY))
    for _ in range(5):
        restored = ApprovalEngine.from_state(restored, selection_secret=SECRET).export_state()
        assert restored == canonical


def test_canonicalization_preserves_ordered_containers_and_domain_types() -> None:
    forward = [Role.SECURITY, Role.CORRECTNESS]
    for factory in (list, tuple):
        value = factory(forward)
        assert _encode_state(value) != _encode_state(factory(reversed(forward)))
        restored = _decode_state(_encode_state(value))
        assert type(restored) is factory
        assert restored == value
    first = {"second": 2, "first": 1}
    reverse = dict(reversed(list(first.items())))
    assert _encode_state(first) != _encode_state(reverse)
    assert list(_decode_state(_encode_state(first))) == list(first)
    assert _encode_state(set(forward)) != _encode_state(frozenset(forward))


@pytest.mark.parametrize("version", [None, "0", "3", 2, [], {}])
def test_unsupported_versions_still_fail_closed(version: object) -> None:
    state = _engine().export_state()
    state["state_version"] = version
    with pytest.raises(ApprovalError) as failure:
        ApprovalEngine.from_state(state, selection_secret=SECRET)
    assert failure.value.code == "state_version_mismatch"


@pytest.mark.parametrize("version", ["1", "2"])
def test_both_versions_retain_worker_validation(version: str) -> None:
    state = _engine().export_state()
    state["state_version"] = version
    state["workers"] = {"__tuple__": ["forged-worker"]}
    with pytest.raises(ApprovalError) as failure:
        ApprovalEngine.from_state(state, selection_secret=SECRET)
    assert failure.value.code == "invalid_state"
