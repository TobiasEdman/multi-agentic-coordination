from __future__ import annotations

from dataclasses import replace
import json
import hashlib
import os
from pathlib import Path
import select
import signal
import subprocess
import sys
import threading
import time
from typing import Any, Mapping

import pytest

from agentic_task import worker_runtime as runtime
from agentic_task.model_provider import (
    ModelProviderResult,
    ModelProviderUsage,
    ProviderCostRates,
    ProviderUsageBudget,
)
from agentic_task.worker import (
    MonitorDecision,
    ReviewDecision,
    RollbackProposalDecision,
    WorkerContext,
    WorkerError,
    WorkerRunResult,
)
from agentic_task.worker_runtime import (
    DirectModelJSONAdapter,
    FreshProcessJSONAdapter,
    GitReviewMaterial,
    ProviderUsageEvent,
    RuntimeEvent,
    WorkerBinding,
    WorkerDaemon,
    WorkerRuntimeError,
)


def _git(repository: Path, *arguments: str) -> str:
    environment = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Worker Runtime Test",
        "GIT_AUTHOR_EMAIL": "worker@example.invalid",
        "GIT_COMMITTER_NAME": "Worker Runtime Test",
        "GIT_COMMITTER_EMAIL": "worker@example.invalid",
    }
    completed = subprocess.run(
        ["git", "-C", str(repository), *arguments],
        capture_output=True,
        text=True,
        check=True,
        env=environment,
    )
    return completed.stdout.strip()


def _repository(tmp_path: Path, *, content: str = "new line\n") -> tuple[Path, str, str]:
    repository = tmp_path / "repository"
    repository.mkdir(parents=True)
    _git(repository, "init", "--quiet")
    tracked = repository / "review.txt"
    tracked.write_text("old line\n")
    _git(repository, "add", "review.txt")
    _git(repository, "commit", "--quiet", "-m", "base")
    base_sha = _git(repository, "rev-parse", "HEAD")
    tracked.write_text(content)
    _git(repository, "add", "review.txt")
    _git(repository, "commit", "--quiet", "-m", "head")
    return repository, base_sha, _git(repository, "rev-parse", "HEAD")


def _bundle(base_sha: str, head_sha: str) -> dict[str, Any]:
    return {
        "assignment": {
            "assignment_id": "assignment-1",
            "submission_id": "submission-1",
            "review_round": 1,
            "role": "correctness",
            "purpose": "primary_review",
        },
        "checkout": {"base_sha": base_sha, "head_sha": head_sha},
        "diff": {"changed_paths": ["review.txt"], "risk_tier": "ordinary"},
    }


def _prospective_merge(
    repository: Path, base_sha: str, submission_head_sha: str
) -> tuple[dict[str, Any], str]:
    _git(repository, "checkout", "--quiet", "-b", "target", base_sha)
    (repository / "target.txt").write_text("target change\n")
    _git(repository, "add", "target.txt")
    _git(repository, "commit", "--quiet", "-m", "target")
    target_sha = _git(repository, "rev-parse", "HEAD")
    _git(repository, "merge", "--quiet", "--no-ff", submission_head_sha, "-m", "candidate")
    prospective_sha = _git(repository, "rev-parse", "HEAD")
    prospective_tree_sha = _git(repository, "show", "--no-patch", "--format=%T", prospective_sha)
    return (
        {
            "candidate_id": "assignment-1",
            "target_sha": target_sha,
            "head_sha": submission_head_sha,
            "prospective_merge_sha": prospective_sha,
            "prospective_tree_sha": prospective_tree_sha,
        },
        target_sha,
    )


def _context(base_sha: str, head_sha: str) -> WorkerContext:
    return WorkerContext(
        assignment={
            "assignment_id": "assignment-1",
            "purpose": "primary_review",
            "role": "correctness",
        },
        input_bundle=_bundle(base_sha, head_sha),
        isolated_verification=None,
    )


_TEST_COST_RATES = ProviderCostRates(
    input_microusd_per_million_tokens=1_000_000,
    output_microusd_per_million_tokens=1_000_000,
)
_TEST_CALL_BUDGET = ProviderUsageBudget(
    max_input_tokens=100,
    max_output_tokens=10,
    max_total_tokens=110,
    max_cost_microusd=110,
)
_TEST_ASSIGNMENT_BUDGET = ProviderUsageBudget(
    max_input_tokens=200,
    max_output_tokens=20,
    max_total_tokens=220,
    max_cost_microusd=220,
)
_STRICT_REVIEW_OUTPUT = json.dumps(
    {
        "type": "review",
        "verdict": "approve",
        "findings": [],
        "checks": ["semantic-review"],
        "evidence": ["model-output-secret-marker"],
                        "limitations": [],
                        "escalation_reasons": [],
    },
    separators=(",", ":"),
).encode()


def _usage(
    *,
    input_tokens: int = 10,
    output_tokens: int = 5,
    response_id: str = "resp_test-1",
) -> ModelProviderUsage:
    return ModelProviderUsage(
        provider="openai",
        model="gpt-test-2026-01-01",
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        total_tokens=input_tokens + output_tokens,
        cost_upper_bound_microusd=input_tokens + output_tokens,
        cost_rates=_TEST_COST_RATES,
        provider_response_id=response_id,
        request_id="request_test-1",
    )


class _StrictProvider:
    provider_name = "openai"
    model = "gpt-test-2026-01-01"
    call_budget = _TEST_CALL_BUDGET
    cost_rates = _TEST_COST_RATES

    def __init__(self, *results: object) -> None:
        self.results = list(results)
        self.calls: list[tuple[Mapping[str, Any], Mapping[str, Any]]] = []

    def generate_json_result(
        self, *, context: Mapping[str, Any], schema: Mapping[str, Any]
    ) -> object:
        self.calls.append((context, schema))
        result = self.results.pop(0)
        if isinstance(result, BaseException):
            raise result
        return result


def test_fresh_process_gets_exact_patch_and_no_inherited_controller_secrets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository, base_sha, head_sha = _repository(tmp_path)
    monkeypatch.setenv("AGENTIC_GOVERNANCE_TOKEN", "host-governance-secret")
    monkeypatch.setenv("AGENTIC_RUNNER_ATTESTATION_KEY", "host-attestation-secret")
    script = """
import json, os, sys
context = json.load(sys.stdin)
assert context["review_material"]["base_sha"] == context["input_bundle"]["checkout"]["base_sha"]
assert context["review_material"]["head_sha"] == context["input_bundle"]["checkout"]["head_sha"]
assert "-old line" in context["review_material"]["patch"]
assert "+new line" in context["review_material"]["patch"]
result = {
    "type": "review",
    "verdict": "approve",
    "checks": ["exact-patch"],
    "evidence": [
        "pid:" + str(os.getpid()),
        "governance:" + str(os.getenv("AGENTIC_GOVERNANCE_TOKEN") is None),
        "attestation:" + str(os.getenv("AGENTIC_RUNNER_ATTESTATION_KEY") is None),
        "model-key-present:" + str(os.getenv("MODEL_API_KEY") is not None),
    ],
}
sys.stdout.write(json.dumps(result))
"""
    adapter = FreshProcessJSONAdapter(
        (sys.executable, "-c", script),
        repository=repository,
        environment={"MODEL_API_KEY": "explicit-model-key-123"},
    )

    first = adapter.evaluate(_context(base_sha, head_sha))
    second = adapter.evaluate(_context(base_sha, head_sha))

    assert isinstance(first, ReviewDecision)
    assert first.checks == ("exact-patch",)
    assert "governance:True" in first.evidence
    assert "attestation:True" in first.evidence
    assert "model-key-present:True" in first.evidence
    assert first.evidence[0] != second.evidence[0]


def test_direct_provider_adapter_treats_output_as_data_and_uses_exact_schema(
    tmp_path: Path,
) -> None:
    repository, base_sha, head_sha = _repository(tmp_path)

    class Provider:
        def __init__(self) -> None:
            self.calls: list[tuple[Mapping[str, Any], Mapping[str, Any]]] = []

        def generate_json(self, *, context: Mapping[str, Any], schema: Mapping[str, Any]) -> bytes:
            self.calls.append((context, schema))
            return json.dumps(
                {
                    "type": "review",
                    "verdict": "approve",
                    "findings": [],
                    "checks": ["semantic-review"],
                    "evidence": ["exact-patch"],
                    "limitations": [],
                }
            ).encode()

    provider = Provider()
    decision = DirectModelJSONAdapter(
        provider,
        repository=repository,
        strict_usage=False,
        allow_legacy_without_usage_for_tests=True,
    ).evaluate(_context(base_sha, head_sha))

    assert isinstance(decision, ReviewDecision)
    assert decision.verdict == "approve"
    supplied_context, schema = provider.calls[0]
    assert supplied_context["review_material"]["material_kind"] == "submission"
    assert supplied_context["review_material"]["head_sha"] == head_sha
    assert set(schema["required"]) == {
        "type",
        "verdict",
        "findings",
        "checks",
        "evidence",
            "limitations",
            "escalation_reasons",
    }
    assert schema["additionalProperties"] is False


def test_goal_review_routes_approve_with_escalation_before_attestation_validation(
    tmp_path: Path,
) -> None:
    repository, base_sha, head_sha = _repository(tmp_path)
    bundle = _bundle(base_sha, head_sha)
    bundle["goal_contract"] = {
        "sha256": "sha256:" + "1" * 64,
        "value": {
            "schema_version": "1",
            "objective": "Review the exact candidate.",
            "scope": ["review.txt"],
            "acceptance_criteria": ["No security or legal ambiguity."],
            "non_goals": [],
            "constraints": [],
        },
    }

    class Provider:
        def generate_json(
            self, *, context: Mapping[str, Any], schema: Mapping[str, Any]
        ) -> bytes:
            assert schema["oneOf"][0]["properties"]["escalation_reasons"] == {
                "minItems": 1
            }
            return json.dumps(
                {
                    "type": "review",
                    "verdict": "approve",
                    "findings": [],
                    "checks": [],
                    "evidence": ["ambiguous external obligation"],
                    "limitations": [],
                    "escalation_reasons": ["security_or_legal"],
                }
            ).encode()

    decision = DirectModelJSONAdapter(
        Provider(),
        repository=repository,
        strict_usage=False,
        allow_legacy_without_usage_for_tests=True,
    ).evaluate(
        WorkerContext(
            assignment=bundle["assignment"],
            input_bundle=bundle,
            isolated_verification=None,
        )
    )

    assert isinstance(decision, ReviewDecision)
    assert decision.verdict == "approve"
    assert decision.escalation_reasons == ("security_or_legal",)
    assert decision.goal_attestation is None


def test_direct_integration_adapter_reviews_target_to_prospective_merge(tmp_path: Path) -> None:
    repository, base_sha, submission_head_sha = _repository(tmp_path)
    candidate, target_sha = _prospective_merge(repository, base_sha, submission_head_sha)
    bundle = _bundle(base_sha, submission_head_sha)
    bundle["assignment"].update({"purpose": "integration", "role": "integration"})
    bundle["checkout"]["target_sha"] = target_sha
    assignment = {
        "assignment_id": "assignment-1",
        "purpose": "integration",
        "role": "integration",
    }

    class Provider:
        def __init__(self) -> None:
            self.context: Mapping[str, Any] | None = None

        def generate_json(self, *, context: Mapping[str, Any], schema: Mapping[str, Any]) -> bytes:
            self.context = context
            assert schema["properties"]["type"]["enum"] == ["integration"]
            return b'{"approved":true,"type":"integration"}'

    provider = Provider()
    decision = DirectModelJSONAdapter(
        provider,
        repository=repository,
        strict_usage=False,
        allow_legacy_without_usage_for_tests=True,
    ).evaluate(
        WorkerContext(
            assignment=assignment,
            input_bundle=bundle,
            isolated_verification=None,
            merge_candidate=candidate,
        )
    )

    assert decision.approved is True
    assert provider.context is not None
    material = provider.context["review_material"]
    assert material["material_kind"] == "prospective_merge"
    assert material["base_sha"] == target_sha
    assert material["head_sha"] == candidate["prospective_merge_sha"]


def test_strict_direct_adapter_records_bound_usage_before_decoding(tmp_path: Path) -> None:
    repository, base_sha, head_sha = _repository(tmp_path)
    provider = _StrictProvider(
        ModelProviderResult(json_bytes=_STRICT_REVIEW_OUTPUT, usage=_usage())
    )
    events: list[ProviderUsageEvent] = []
    adapter = DirectModelJSONAdapter(
        provider,
        repository=repository,
        assignment_budget=_TEST_ASSIGNMENT_BUDGET,
        usage_event_sink=events.append,
        allow_non_durable_test_usage_sink=True,
    )

    decision = adapter.evaluate(_context(base_sha, head_sha))

    assert isinstance(decision, ReviewDecision)
    assert len(events) == 1
    event = events[0]
    assert event.as_dict() == {
        "event": "model_provider_usage",
        "assignment_id": "assignment-1",
        "submission_id": "submission-1",
        "purpose": "primary_review",
        "call_id": event.call_id,
        "provider": "openai",
        "model": "gpt-test-2026-01-01",
        "outcome": "completed",
        "input_tokens": 10,
        "output_tokens": 5,
        "total_tokens": 15,
        "cost_upper_bound_microusd": 15,
        "accounted_input_tokens": 100,
        "accounted_output_tokens": 10,
        "accounted_total_tokens": 110,
        "accounted_cost_microusd": 110,
        "assignment_accounted_input_tokens": 100,
        "assignment_accounted_output_tokens": 10,
        "assignment_accounted_total_tokens": 110,
        "assignment_accounted_cost_microusd": 110,
        "assignment_budget_input_tokens": 200,
        "assignment_budget_output_tokens": 20,
        "assignment_budget_total_tokens": 220,
        "assignment_budget_cost_microusd": 220,
        "input_rate_microusd_per_million_tokens": 1_000_000,
        "output_rate_microusd_per_million_tokens": 1_000_000,
        "provider_response_id": "resp_test-1",
        "request_id": "request_test-1",
    }
    rendered = repr(event) + json.dumps(event.as_dict())
    assert "model-output-secret-marker" not in rendered
    assert "review_material" not in rendered


def test_strict_usage_requires_complete_config_and_durable_sink(tmp_path: Path) -> None:
    repository, _, _ = _repository(tmp_path)
    provider = _StrictProvider(
        ModelProviderResult(json_bytes=_STRICT_REVIEW_OUTPUT, usage=_usage())
    )

    with pytest.raises(ValueError):
        DirectModelJSONAdapter(provider, repository=repository)
    with pytest.raises(ValueError):
        DirectModelJSONAdapter(
            provider,
            repository=repository,
            assignment_budget=_TEST_ASSIGNMENT_BUDGET,
            usage_event_sink=lambda _event: None,
        )

    class LegacyProvider:
        def generate_json(self, **_kwargs: Any) -> bytes:
            return _STRICT_REVIEW_OUTPUT

    with pytest.raises(ValueError):
        DirectModelJSONAdapter(LegacyProvider(), repository=repository, strict_usage=False)

    class UndercostedProvider(_StrictProvider):
        call_budget = ProviderUsageBudget(
            max_input_tokens=100,
            max_output_tokens=10,
            max_total_tokens=110,
            max_cost_microusd=1,
        )

    undercosted = UndercostedProvider(
        ModelProviderResult(json_bytes=_STRICT_REVIEW_OUTPUT, usage=_usage())
    )
    with pytest.raises(ValueError):
        DirectModelJSONAdapter(
            undercosted,
            repository=repository,
            assignment_budget=_TEST_ASSIGNMENT_BUDGET,
            usage_event_sink=runtime.FsyncJSONLUsageSink(tmp_path / "undercosted.jsonl"),
        )
    assert undercosted.calls == []


def test_fsync_jsonl_usage_sink_writes_owner_only_content_addressed_record(
    tmp_path: Path,
) -> None:
    ledger = tmp_path / "model-usage.jsonl"
    sink = runtime.FsyncJSONLUsageSink(ledger)
    reservation = sink.reserve_call(
        call_id="call:test-1",
        assignment_id="assignment-1",
        submission_id="submission-1",
        purpose="primary_review",
        provider="openai",
        model="gpt-test-2026-01-01",
        call_budget=_TEST_CALL_BUDGET,
        assignment_budget=_TEST_ASSIGNMENT_BUDGET,
        cost_rates=_TEST_COST_RATES,
    )
    event = replace(
        reservation,
        outcome="completed",
        input_tokens=10,
        output_tokens=5,
        total_tokens=15,
        cost_upper_bound_microusd=15,
        provider_response_id="resp_test-1",
        request_id="request_test-1",
    )

    sink(event)

    assert ledger.stat().st_mode & 0o077 == 0
    assert ledger.stat().st_nlink == 1
    records = [json.loads(line) for line in ledger.read_text().splitlines()]
    assert len(records) == 2
    for record in records:
        event_id = record.pop("event_id")
        canonical = json.dumps(
            record,
            allow_nan=False,
            ensure_ascii=True,
            separators=(",", ":"),
            sort_keys=True,
        ).encode()
        assert event_id == f"sha256:{hashlib.sha256(canonical).hexdigest()}"
    assert records[0] == reservation.as_dict()
    assert records[1] == event.as_dict()
    assert str(ledger) not in repr(sink)
    assert "model-output-secret-marker" not in ledger.read_text()
    replayed = sink.replay_assignment_totals()
    assert replayed[("assignment-1", "submission-1")].total_tokens == 110
    assert replayed[("assignment-1", "submission-1")].cost_microusd == 110


def test_fsync_jsonl_usage_sink_rejects_insecure_or_linked_target(tmp_path: Path) -> None:
    insecure = tmp_path / "insecure.jsonl"
    insecure.write_text("")
    insecure.chmod(0o644)
    with pytest.raises(ValueError):
        runtime.FsyncJSONLUsageSink(insecure)

    target = tmp_path / "target.jsonl"
    target.write_text("")
    target.chmod(0o600)
    linked = tmp_path / "linked.jsonl"
    linked.symlink_to(target)
    with pytest.raises(OSError):
        runtime.FsyncJSONLUsageSink(linked)


def test_usage_ledger_replay_rejects_tampered_content_address(tmp_path: Path) -> None:
    ledger = tmp_path / "tampered.jsonl"
    sink = runtime.FsyncJSONLUsageSink(ledger)
    reservation = sink.reserve_call(
        call_id="call:tamper-1",
        assignment_id="assignment-1",
        submission_id="submission-1",
        purpose="primary_review",
        provider="openai",
        model="gpt-test-2026-01-01",
        call_budget=_TEST_CALL_BUDGET,
        assignment_budget=_TEST_ASSIGNMENT_BUDGET,
        cost_rates=_TEST_COST_RATES,
    )
    event = replace(
        reservation,
        outcome="completed",
        input_tokens=1,
        output_tokens=1,
        total_tokens=2,
        cost_upper_bound_microusd=2,
        provider_response_id="resp-1",
    )
    sink(event)
    records = [json.loads(line) for line in ledger.read_text().splitlines()]
    records[-1]["assignment_accounted_total_tokens"] = 1
    ledger.write_text(
        "".join(json.dumps(record, separators=(",", ":")) + "\n" for record in records)
    )

    with pytest.raises(ValueError):
        sink.replay_assignment_totals()


@pytest.mark.parametrize(
    ("result", "expected_code", "expected_outcome"),
    [
        (_STRICT_REVIEW_OUTPUT, "model_provider_usage_missing", "provider_usage_missing"),
        (
            type(
                "MalformedResult",
                (),
                {"json_bytes": _STRICT_REVIEW_OUTPUT, "usage": {"input_tokens": -1}},
            )(),
            "model_provider_usage_invalid",
            "provider_usage_invalid",
        ),
    ],
)
def test_strict_adapter_rejects_missing_or_malformed_usage_and_reserves_budget(
    tmp_path: Path,
    result: object,
    expected_code: str,
    expected_outcome: str,
) -> None:
    repository, base_sha, head_sha = _repository(tmp_path)
    provider = _StrictProvider(result)
    events: list[ProviderUsageEvent] = []
    adapter = DirectModelJSONAdapter(
        provider,
        repository=repository,
        assignment_budget=_TEST_ASSIGNMENT_BUDGET,
        usage_event_sink=events.append,
        allow_non_durable_test_usage_sink=True,
    )

    with pytest.raises(WorkerRuntimeError) as raised:
        adapter.evaluate(_context(base_sha, head_sha))

    assert raised.value.code == expected_code
    assert len(events) == 1
    event = events[0]
    assert event.outcome == expected_outcome
    assert event.input_tokens is None
    assert event.accounted_input_tokens == _TEST_CALL_BUDGET.max_input_tokens
    assert event.assignment_accounted_total_tokens == _TEST_CALL_BUDGET.max_total_tokens
    assert "model-output-secret-marker" not in repr(event)


def test_strict_adapter_fails_closed_when_usage_sink_is_not_durable(tmp_path: Path) -> None:
    repository, base_sha, head_sha = _repository(tmp_path)
    provider = _StrictProvider(
        ModelProviderResult(json_bytes=_STRICT_REVIEW_OUTPUT, usage=_usage()),
        ModelProviderResult(
            json_bytes=_STRICT_REVIEW_OUTPUT,
            usage=_usage(response_id="resp_test-2"),
        ),
    )
    sink_secret = "sink-internal-secret"

    def broken_sink(_event: ProviderUsageEvent) -> None:
        raise RuntimeError(sink_secret)

    adapter = DirectModelJSONAdapter(
        provider,
        repository=repository,
        assignment_budget=_TEST_ASSIGNMENT_BUDGET,
        usage_event_sink=broken_sink,
        allow_non_durable_test_usage_sink=True,
    )

    with pytest.raises(WorkerRuntimeError) as raised:
        adapter.evaluate(_context(base_sha, head_sha))

    assert raised.value.code == "model_usage_record_failed"
    assert sink_secret not in repr(raised.value)
    assert raised.value.__cause__ is None
    with pytest.raises(WorkerRuntimeError) as retry:
        adapter.evaluate(_context(base_sha, head_sha))
    assert retry.value.code == "model_assignment_budget_exceeded"
    assert len(provider.calls) == 1


def test_assignment_budget_is_reserved_before_repeated_provider_call(tmp_path: Path) -> None:
    repository, base_sha, head_sha = _repository(tmp_path)
    provider = _StrictProvider(
        ModelProviderResult(json_bytes=_STRICT_REVIEW_OUTPUT, usage=_usage(response_id="resp-1")),
        ModelProviderResult(json_bytes=_STRICT_REVIEW_OUTPUT, usage=_usage(response_id="resp-2")),
    )
    assignment_budget = ProviderUsageBudget(
        max_input_tokens=100,
        max_output_tokens=15,
        max_total_tokens=115,
        max_cost_microusd=115,
    )
    events: list[ProviderUsageEvent] = []
    adapter = DirectModelJSONAdapter(
        provider,
        repository=repository,
        assignment_budget=assignment_budget,
        usage_event_sink=events.append,
        allow_non_durable_test_usage_sink=True,
    )

    adapter.evaluate(_context(base_sha, head_sha))
    with pytest.raises(WorkerRuntimeError) as raised:
        adapter.evaluate(_context(base_sha, head_sha))

    assert raised.value.code == "model_assignment_budget_exceeded"
    assert len(provider.calls) == 1
    assert len(events) == 1


def test_durable_usage_replay_preserves_assignment_budget_across_restart(
    tmp_path: Path,
) -> None:
    repository, base_sha, head_sha = _repository(tmp_path)
    ledger = tmp_path / "durable-model-usage.jsonl"
    assignment_budget = ProviderUsageBudget(
        max_input_tokens=100,
        max_output_tokens=15,
        max_total_tokens=115,
        max_cost_microusd=115,
    )
    first_provider = _StrictProvider(
        ModelProviderResult(json_bytes=_STRICT_REVIEW_OUTPUT, usage=_usage())
    )
    first_adapter = DirectModelJSONAdapter(
        first_provider,
        repository=repository,
        assignment_budget=assignment_budget,
        usage_event_sink=runtime.FsyncJSONLUsageSink(ledger),
    )
    first_adapter.evaluate(_context(base_sha, head_sha))

    restarted_provider = _StrictProvider(
        ModelProviderResult(
            json_bytes=_STRICT_REVIEW_OUTPUT,
            usage=_usage(response_id="resp-after-restart"),
        )
    )
    restarted_adapter = DirectModelJSONAdapter(
        restarted_provider,
        repository=repository,
        assignment_budget=assignment_budget,
        usage_event_sink=runtime.FsyncJSONLUsageSink(ledger),
    )

    with pytest.raises(WorkerRuntimeError) as raised:
        restarted_adapter.evaluate(_context(base_sha, head_sha))

    assert raised.value.code == "model_assignment_budget_exceeded"
    assert restarted_provider.calls == []


def test_crash_after_provider_send_keeps_write_ahead_reservation(
    tmp_path: Path,
) -> None:
    repository, base_sha, head_sha = _repository(tmp_path)
    ledger = tmp_path / "crash-safe-model-usage.jsonl"

    class CrashAfterSendProvider(_StrictProvider):
        def generate_json_result(
            self, *, context: Mapping[str, Any], schema: Mapping[str, Any]
        ) -> object:
            self.calls.append((context, schema))
            records = [json.loads(line) for line in ledger.read_text().splitlines()]
            assert len(records) == 1
            assert records[0]["outcome"] == "reserved"
            assert "review_material" not in records[0]
            raise SystemExit(91)

    crashing_provider = CrashAfterSendProvider()
    adapter = DirectModelJSONAdapter(
        crashing_provider,
        repository=repository,
        assignment_budget=_TEST_CALL_BUDGET,
        usage_event_sink=runtime.FsyncJSONLUsageSink(ledger),
    )

    with pytest.raises(SystemExit) as crashed:
        adapter.evaluate(_context(base_sha, head_sha))

    assert crashed.value.code == 91
    assert len(crashing_provider.calls) == 1
    records = [json.loads(line) for line in ledger.read_text().splitlines()]
    assert len(records) == 1
    assert records[0]["outcome"] == "reserved"
    assert records[0]["accounted_total_tokens"] == _TEST_CALL_BUDGET.max_total_tokens
    assert "model-output-secret-marker" not in ledger.read_text()

    restarted_provider = _StrictProvider(
        ModelProviderResult(json_bytes=_STRICT_REVIEW_OUTPUT, usage=_usage())
    )
    restarted = DirectModelJSONAdapter(
        restarted_provider,
        repository=repository,
        assignment_budget=_TEST_CALL_BUDGET,
        usage_event_sink=runtime.FsyncJSONLUsageSink(ledger),
    )
    with pytest.raises(WorkerRuntimeError) as raised:
        restarted.evaluate(_context(base_sha, head_sha))

    assert raised.value.code == "model_assignment_budget_exceeded"
    assert restarted_provider.calls == []


@pytest.mark.skipif(os.name != "posix", reason="usage ledger requires POSIX flock")
def test_usage_reservation_admission_is_atomic_across_processes(tmp_path: Path) -> None:
    ledger = tmp_path / "cross-process-model-usage.jsonl"
    gate = tmp_path / "reservation-gate"
    runtime.FsyncJSONLUsageSink(ledger)
    script = """
import sys, time
from pathlib import Path
from agentic_task import worker_runtime as runtime
from agentic_task.model_provider import ProviderCostRates, ProviderUsageBudget

ledger, gate, call_id = map(Path, sys.argv[1:])
deadline = time.monotonic() + 10
while not gate.exists():
    if time.monotonic() >= deadline:
        raise SystemExit(4)
    time.sleep(0.005)
budget = ProviderUsageBudget(100, 10, 110, 110)
try:
    runtime.FsyncJSONLUsageSink(ledger).reserve_call(
        call_id=call_id.name,
        assignment_id="assignment-1",
        submission_id="submission-1",
        purpose="primary_review",
        provider="openai",
        model="gpt-test-2026-01-01",
        call_budget=budget,
        assignment_budget=budget,
        cost_rates=ProviderCostRates(1_000_000, 1_000_000),
    )
except runtime._UsageLedgerBudgetExceeded:
    print("denied", flush=True)
else:
    print("reserved", flush=True)
"""
    processes = [
        subprocess.Popen(
            (sys.executable, "-c", script, str(ledger), str(gate), f"call:process-{index}"),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for index in range(2)
    ]
    try:
        gate.write_text("go")
        results = [process.communicate(timeout=15) for process in processes]
    finally:
        for process in processes:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=5)

    assert [process.returncode for process in processes] == [0, 0]
    assert sorted(stdout.strip() for stdout, _stderr in results) == ["denied", "reserved"]
    assert all(stderr == "" for _stdout, stderr in results)
    records = [json.loads(line) for line in ledger.read_text().splitlines()]
    assert len(records) == 1
    assert records[0]["outcome"] == "reserved"
    replayed = runtime.FsyncJSONLUsageSink(ledger).replay_assignment_totals()
    assert replayed[("assignment-1", "submission-1")].total_tokens == 110


def test_adapter_enforces_call_budget_against_typed_provider_result(tmp_path: Path) -> None:
    repository, base_sha, head_sha = _repository(tmp_path)
    provider = _StrictProvider(
        ModelProviderResult(
            json_bytes=_STRICT_REVIEW_OUTPUT,
            usage=_usage(input_tokens=101, output_tokens=5),
        )
    )
    events: list[ProviderUsageEvent] = []
    adapter = DirectModelJSONAdapter(
        provider,
        repository=repository,
        assignment_budget=_TEST_ASSIGNMENT_BUDGET,
        usage_event_sink=events.append,
        allow_non_durable_test_usage_sink=True,
    )

    with pytest.raises(WorkerRuntimeError) as raised:
        adapter.evaluate(_context(base_sha, head_sha))

    assert raised.value.code == "model_provider_budget_exceeded"
    assert events[0].outcome == "provider_budget_exceeded"
    assert events[0].input_tokens == 101
    assert events[0].assignment_accounted_input_tokens == 101


def test_monitor_and_rollback_outputs_have_no_service_owned_authority() -> None:
    monitor_schema = runtime._decision_schema({"purpose": "monitor"}, {})
    assert monitor_schema == {
        "type": "object",
        "properties": {
            "type": {"type": "string", "enum": ["monitor"]},
            "signal": {
                "type": "string",
                "enum": [
                    "healthy",
                    "required_ci_failure",
                    "protected_branch_integrity_failure",
                    "deployment_health_threshold",
                ],
            },
        },
        "required": ["type", "signal"],
        "additionalProperties": False,
    }
    monitor = runtime._decode_decision(
        b'{"type":"monitor","signal":"healthy"}', {"purpose": "monitor"}
    )
    assert isinstance(monitor, MonitorDecision)
    assert monitor.signal == "healthy"
    with pytest.raises(WorkerRuntimeError):
        runtime._decode_decision(
            b'{"type":"monitor","signal":"healthy","evidence":["model-claim"]}',
            {"purpose": "monitor"},
        )

    rollback_schema = runtime._decision_schema({"purpose": "rollback"}, {})
    assert rollback_schema == {
        "type": "object",
        "properties": {
            "type": {"type": "string", "enum": ["rollback_proposal"]},
            "reason": {"type": "string"},
        },
        "required": ["type", "reason"],
        "additionalProperties": False,
    }
    rollback = runtime._decode_decision(
        b'{"type":"rollback_proposal","reason":"Required CI failed"}',
        {"purpose": "rollback"},
    )
    assert isinstance(rollback, RollbackProposalDecision)
    assert rollback.reason == "Required CI failed"
    unicode_limit = "å" * 500
    bounded = runtime._decode_decision(
        json.dumps({"type": "rollback_proposal", "reason": unicode_limit}).encode(),
        {"purpose": "rollback"},
    )
    assert isinstance(bounded, RollbackProposalDecision)
    assert bounded.reason == unicode_limit
    with pytest.raises(WorkerRuntimeError):
        runtime._decode_decision(
            b'{"type":"rollback_proposal","reason":"valid","request":{"ref":"main"}}',
            {"purpose": "rollback"},
        )


@pytest.mark.parametrize("reason", ["", " padded", "line\nbreak", "x" * 501])
def test_rollback_reason_is_trimmed_printable_and_bounded(reason: str) -> None:
    output = json.dumps({"type": "rollback_proposal", "reason": reason}).encode()

    with pytest.raises(WorkerRuntimeError) as raised:
        runtime._decode_decision(output, {"purpose": "rollback"})

    assert raised.value.code == "adapter_decision_invalid"


def test_git_review_material_uses_only_exact_bundle_shas_and_caps_patch(tmp_path: Path) -> None:
    repository, base_sha, head_sha = _repository(tmp_path)
    calls: list[tuple[str, ...]] = []

    def recording_runner(command: Any, **kwargs: Any) -> Any:
        calls.append(tuple(command))
        return runtime._run_capped_process(command, **kwargs)

    material = GitReviewMaterial(repository, runner=recording_runner).load(
        _bundle(base_sha, head_sha)
    )

    assert material["base_sha"] == base_sha
    assert material["head_sha"] == head_sha
    assert material["sha256"]
    assert calls[0][-1] == f"{base_sha}^{{commit}}"
    assert calls[1][-1] == f"{head_sha}^{{commit}}"
    diff_calls = [command for command in calls if "diff" in command]
    assert len(diff_calls) == 3
    assert all(base_sha in command and head_sha in command for command in diff_calls)
    assert all(command.index(base_sha) + 1 == command.index(head_sha) for command in diff_calls)

    large_repository, large_base, large_head = _repository(
        tmp_path / "large", content="x" * 16_384 + "\n"
    )
    with pytest.raises(WorkerRuntimeError) as raised:
        GitReviewMaterial(large_repository, max_patch_bytes=128).load(
            _bundle(large_base, large_head)
        )
    assert raised.value.code == "review_material_too_large"


def test_git_review_material_ignores_hostile_replace_refs(tmp_path: Path) -> None:
    repository, base_sha, head_sha = _repository(tmp_path)
    _git(repository, "checkout", "--quiet", "--detach", base_sha)
    (repository / "review.txt").write_text("replacement payload\n")
    _git(repository, "add", "review.txt")
    _git(repository, "commit", "--quiet", "-m", "replacement")
    replacement_sha = _git(repository, "rev-parse", "HEAD")
    _git(repository, "replace", head_sha, replacement_sha)

    material = GitReviewMaterial(repository).load(_bundle(base_sha, head_sha))

    assert "+new line" in material["patch"]
    assert "replacement payload" not in material["patch"]


def test_integration_material_is_exact_prospective_merge_not_submission_head(
    tmp_path: Path,
) -> None:
    repository, base_sha, submission_head_sha = _repository(tmp_path)
    candidate, target_sha = _prospective_merge(repository, base_sha, submission_head_sha)
    bundle = _bundle(base_sha, submission_head_sha)
    bundle["checkout"]["target_sha"] = target_sha

    material = GitReviewMaterial(repository).load(bundle, merge_candidate=candidate)

    assert material["material_kind"] == "prospective_merge"
    assert material["base_sha"] == target_sha
    assert material["head_sha"] == candidate["prospective_merge_sha"]
    assert "target change" not in material["patch"]
    assert "+new line" in material["patch"]

    tampered = {**candidate, "prospective_tree_sha": "f" * 40}
    with pytest.raises(WorkerRuntimeError) as raised:
        GitReviewMaterial(repository).load(bundle, merge_candidate=tampered)
    assert raised.value.code == "review_material_sha_mismatch"


def test_git_review_material_rejects_binary_change(tmp_path: Path) -> None:
    repository, base_sha, _ = _repository(tmp_path)
    (repository / "review.txt").write_bytes(b"\x00\x01\x02\x03")
    _git(repository, "add", "review.txt")
    _git(repository, "commit", "--quiet", "-m", "binary")
    head_sha = _git(repository, "rev-parse", "HEAD")

    with pytest.raises(WorkerRuntimeError) as raised:
        GitReviewMaterial(repository).load(_bundle(base_sha, head_sha))

    assert raised.value.code == "review_material_binary_unsupported"


@pytest.mark.parametrize("stream", ["stdout", "stderr"])
def test_process_output_is_bounded_on_both_streams(tmp_path: Path, stream: str) -> None:
    repository, base_sha, head_sha = _repository(tmp_path)
    if stream == "stdout":
        script = "import sys; sys.stdin.read(); sys.stdout.write('x' * 100000)"
    else:
        script = """
import json, sys
sys.stdin.read()
sys.stderr.write("x" * 100000)
sys.stdout.write(json.dumps({"type": "review", "verdict": "approve"}))
"""
    adapter = FreshProcessJSONAdapter(
        (sys.executable, "-c", script),
        repository=repository,
        max_stdout_bytes=256,
        max_stderr_bytes=256,
    )

    with pytest.raises(WorkerRuntimeError) as raised:
        adapter.evaluate(_context(base_sha, head_sha))

    assert raised.value.code == "adapter_output_too_large"


@pytest.mark.skipif(os.name != "posix", reason="process-group assertion requires POSIX")
def test_timeout_kills_the_complete_child_process_group(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository, base_sha, head_sha = _repository(tmp_path)
    cleanup_calls: list[int] = []
    terminate_process_group = runtime._terminate_process_group

    def record_cleanup(process: subprocess.Popen[bytes], *, grace_seconds: float) -> None:
        cleanup_calls.append(process.pid)
        terminate_process_group(process, grace_seconds=grace_seconds)

    monkeypatch.setattr(runtime, "_terminate_process_group", record_cleanup)
    adapter = FreshProcessJSONAdapter(
        (sys.executable, "-c", "import time; time.sleep(30)"),
        repository=repository,
        timeout_seconds=0.2,
    )

    with pytest.raises(WorkerRuntimeError) as raised:
        adapter.evaluate(_context(base_sha, head_sha))

    assert raised.value.code == "adapter_timeout"
    assert len(cleanup_calls) == 1

    child = "import signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(30)"
    script = """
import json, os, signal, subprocess, sys, time
descendant = subprocess.Popen([sys.executable, "-c", sys.argv[1]])
print(json.dumps({
    "parent": os.getpid(), "group": os.getpgrp(), "descendant": descendant.pid
}), flush=True)
signal.signal(signal.SIGTERM, signal.SIG_IGN)
time.sleep(30)
"""
    process = subprocess.Popen(
        (sys.executable, "-c", script, child),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    try:
        assert process.stdout is not None
        readable, _, _ = select.select((process.stdout,), (), (), 5)
        assert readable, "worker process group did not signal readiness"
        processes = json.loads(process.stdout.readline())

        terminate_process_group(process, grace_seconds=0.25)
        runtime._ensure_process_group_gone(process.pid, grace_seconds=0.1)

        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            try:
                os.killpg(processes["group"], 0)
            except ProcessLookupError:
                break
            time.sleep(0.05)
        else:
            pytest.fail("timed-out worker process group remained live")
    finally:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.wait(timeout=5)


def test_adapter_secret_exposure_and_invalid_output_errors_are_redacted(tmp_path: Path) -> None:
    repository, base_sha, head_sha = _repository(tmp_path)
    secret = "explicit-secret-value-123"
    leaking = FreshProcessJSONAdapter(
        (
            sys.executable,
            "-c",
            "import os,sys; sys.stdin.read(); sys.stdout.write(os.environ['MODEL_API_KEY'])",
        ),
        repository=repository,
        environment={"MODEL_API_KEY": secret},
    )

    with pytest.raises(WorkerRuntimeError) as raised:
        leaking.evaluate(_context(base_sha, head_sha))

    assert raised.value.code == "adapter_secret_exposure"
    assert secret not in repr(raised.value)
    assert raised.value.__cause__ is None

    malformed = FreshProcessJSONAdapter(
        (
            sys.executable,
            "-c",
            'import sys; sys.stdin.read(); sys.stdout.write(\'{\\"type\\":\\"integration\\"}\')',
        ),
        repository=repository,
    )
    with pytest.raises(WorkerRuntimeError) as mismatch:
        malformed.evaluate(_context(base_sha, head_sha))
    assert mismatch.value.code == "adapter_decision_mismatch"


def test_adapter_rejects_controller_secret_fields_without_mutating_bundle(tmp_path: Path) -> None:
    repository, base_sha, head_sha = _repository(tmp_path)
    bundle = _bundle(base_sha, head_sha)
    bundle["credential"] = "agv1.must-stay-in-parent"
    original = json.loads(json.dumps(bundle))
    adapter = FreshProcessJSONAdapter(
        (sys.executable, "-c", "raise SystemExit(99)"), repository=repository
    )

    with pytest.raises(WorkerRuntimeError) as raised:
        adapter.evaluate(
            WorkerContext(
                assignment={"purpose": "primary_review"},
                input_bundle=bundle,
                isolated_verification=None,
            )
        )

    assert raised.value.code == "adapter_input_sensitive"
    assert bundle == original


class _Clock:
    def __init__(self) -> None:
        self.value = 0.0

    def __call__(self) -> float:
        return self.value

    def wait(self, event: threading.Event, seconds: float) -> bool:
        self.value += seconds
        return event.is_set()


class _Backend:
    def __init__(self) -> None:
        self.heartbeats: list[Mapping[str, Any]] = []
        self.stops: list[Mapping[str, Any]] = []

    def heartbeat(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        self.heartbeats.append(dict(request))
        return {"ok": True}

    def stop_session(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        self.stops.append(dict(request))
        return {"ok": True}


class _Controller:
    def __init__(self, outcomes: list[WorkerRunResult | WorkerError], clock: _Clock) -> None:
        self.outcomes = list(outcomes)
        self.call_times: list[float] = []
        self.clock = clock

    def run_once(self) -> WorkerRunResult:
        self.call_times.append(self.clock())
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, WorkerError):
            raise outcome
        return outcome


def test_daemon_heartbeats_while_idle_and_stops_session_gracefully() -> None:
    clock = _Clock()
    backend = _Backend()
    controller = _Controller([WorkerRunResult("idle")] * 3, clock)
    events: list[RuntimeEvent] = []
    daemon: WorkerDaemon

    def event_sink(event: RuntimeEvent) -> None:
        events.append(event)
        if sum(item.event == "assignment_idle" for item in events) == 3:
            daemon.stop()

    daemon = WorkerDaemon(
        lambda: WorkerBinding(controller, backend, "session-1"),
        poll_interval_seconds=2,
        heartbeat_interval_seconds=3,
        event_sink=event_sink,
        clock=clock,
        waiter=clock.wait,
    )

    daemon.run()

    assert len(backend.heartbeats) == 2
    assert len(backend.stops) == 1
    assert backend.stops[0]["session_id"] == "session-1"
    assert [event.event for event in events][-2:] == ["session_stopped", "daemon_stopped"]


def test_daemon_recreates_binding_for_session_error_and_retries_assignment_error() -> None:
    clock = _Clock()
    backend = _Backend()
    first = _Controller([WorkerError("session_expired", "raw-secret-one")], clock)
    second = _Controller(
        [
            WorkerError("assignment_expired", "raw-secret-two"),
            WorkerRunResult("idle"),
        ],
        clock,
    )
    controllers = [first, second]
    factory_calls = 0
    events: list[RuntimeEvent] = []
    daemon: WorkerDaemon

    def factory() -> WorkerBinding:
        nonlocal factory_calls
        controller = controllers[factory_calls]
        factory_calls += 1
        return WorkerBinding(controller, backend, f"session-{factory_calls}")

    def event_sink(event: RuntimeEvent) -> None:
        events.append(event)
        if event.event == "assignment_idle":
            daemon.stop()

    daemon = WorkerDaemon(
        factory,
        heartbeat_interval_seconds=240,
        event_sink=event_sink,
        clock=clock,
        waiter=clock.wait,
    )
    daemon.run()

    assert factory_calls == 2
    assert len(second.call_times) == 2
    assert any(event.event == "session_recovery" for event in events)
    assert any(event.event == "assignment_retry" for event in events)
    serialized = json.dumps([event.as_dict() for event in events], sort_keys=True)
    assert "raw-secret" not in serialized


def test_daemon_uses_bounded_exponential_backoff() -> None:
    clock = _Clock()
    backend = _Backend()
    controller = _Controller(
        [
            WorkerError("adapter_failed", "one"),
            WorkerError("adapter_failed", "two"),
            WorkerError("adapter_failed", "three"),
            WorkerError("adapter_failed", "four"),
            WorkerRunResult("idle"),
        ],
        clock,
    )
    daemon: WorkerDaemon

    def sink(event: RuntimeEvent) -> None:
        if event.event == "assignment_idle":
            daemon.stop()

    daemon = WorkerDaemon(
        lambda: WorkerBinding(controller, backend, "session-backoff"),
        heartbeat_interval_seconds=240,
        initial_backoff_seconds=1,
        maximum_backoff_seconds=4,
        event_sink=sink,
        clock=clock,
        waiter=clock.wait,
    )
    daemon.run()

    assert controller.call_times == [0, 1, 3, 7, 11]
