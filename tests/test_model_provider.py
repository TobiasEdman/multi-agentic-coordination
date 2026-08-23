from __future__ import annotations

from collections import deque
import json
from types import MappingProxyType
from typing import Any, Mapping

import pytest

from agentic_task.model_provider import (
    ANTHROPIC_MESSAGES_ENDPOINT,
    ANTHROPIC_VERSION,
    OPENAI_RESPONSES_ENDPOINT,
    TRUSTED_REVIEW_INSTRUCTION,
    AnthropicMessagesClient,
    ModelProviderResult,
    ModelProviderError,
    ModelProviderUsage,
    OpenAIResponsesClient,
    ProviderCostRates,
    ProviderHTTPRequest,
    ProviderHTTPResponse,
    ProviderUsageBudget,
    StdlibHTTPSProviderTransport,
)


API_KEY = "provider-secret-key"
CONTEXT = MappingProxyType({"count": 2, "assignment": "review"})
SCHEMA = MappingProxyType(
    {
        "type": "object",
        "properties": {
            "decision": {"type": "string", "enum": ["approve", "reject"]},
            "reason": {"type": ["string", "null"]},
        },
        "required": ["decision", "reason"],
        "additionalProperties": False,
    }
)
OUTPUT_TEXT = '{ "reason": null, "decision": "approve" }'
CANONICAL_OUTPUT = b'{"decision":"approve","reason":null}'
COST_RATES = ProviderCostRates(
    input_microusd_per_million_tokens=2_000_000,
    output_microusd_per_million_tokens=8_000_000,
)
CALL_BUDGET = ProviderUsageBudget(
    max_input_tokens=8192,
    max_output_tokens=4096,
    max_total_tokens=12_288,
    max_cost_microusd=60_000,
)


class RecordingTransport:
    def __init__(self, *responses: ProviderHTTPResponse) -> None:
        self.responses = deque(responses)
        self.requests: list[ProviderHTTPRequest] = []

    def send(self, request: ProviderHTTPRequest) -> ProviderHTTPResponse:
        self.requests.append(request)
        return self.responses.popleft()


class RotatingKeyProvider:
    def __init__(self, keys: list[str]) -> None:
        self.keys = deque(keys)
        self.calls = 0

    def get_api_key(self) -> str:
        self.calls += 1
        return self.keys.popleft()

    def __repr__(self) -> str:
        return f"RotatingKeyProvider(secret={API_KEY!r})"


def json_response(
    body: Mapping[str, Any] | list[Any],
    *,
    url: str,
    status: int = 200,
    content_type: str = "application/json",
) -> ProviderHTTPResponse:
    return ProviderHTTPResponse(
        status=status,
        headers={"Content-Type": content_type},
        body=json.dumps(body, separators=(",", ":")).encode(),
        url=url,
    )


def openai_envelope(
    output_text: str = OUTPUT_TEXT,
    *,
    status: str = "completed",
    message_status: str = "completed",
) -> dict[str, Any]:
    return {
        "id": "resp_test",
        "object": "response",
        "status": status,
        "incomplete_details": None,
        "usage": {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15},
        "output": [
            {"type": "reasoning", "summary": []},
            {
                "type": "message",
                "role": "assistant",
                "status": message_status,
                "content": [{"type": "output_text", "text": output_text, "annotations": []}],
            },
        ],
    }


def anthropic_envelope(
    output_text: str = OUTPUT_TEXT,
    *,
    stop_reason: str | None = "end_turn",
) -> dict[str, Any]:
    return {
        "id": "msg_test",
        "type": "message",
        "role": "assistant",
        "model": "claude-test",
        "stop_reason": stop_reason,
        "stop_sequence": None,
        "content": [{"type": "text", "text": output_text}],
        "usage": {"input_tokens": 10, "output_tokens": 5},
    }


def make_openai(
    transport: RecordingTransport | Any,
    *,
    provider: Any = lambda: API_KEY,
    **kwargs: Any,
) -> OpenAIResponsesClient:
    call_budget = kwargs.pop("call_budget", CALL_BUDGET)
    cost_rates = kwargs.pop("cost_rates", COST_RATES)
    return OpenAIResponsesClient(
        model="gpt-5.2-2026-01-01",
        api_key_provider=provider,
        call_budget=call_budget,
        cost_rates=cost_rates,
        transport=transport,
        **kwargs,
    )


def make_anthropic(
    transport: RecordingTransport | Any,
    *,
    provider: Any = lambda: API_KEY,
    **kwargs: Any,
) -> AnthropicMessagesClient:
    call_budget = kwargs.pop("call_budget", CALL_BUDGET)
    cost_rates = kwargs.pop("cost_rates", COST_RATES)
    return AnthropicMessagesClient(
        model="claude-opus-4-6-20260205",
        api_key_provider=provider,
        call_budget=call_budget,
        cost_rates=cost_rates,
        transport=transport,
        **kwargs,
    )


def assert_redacted(error: BaseException, *secret_values: str) -> None:
    rendered = f"{error!s}\n{error!r}"
    if isinstance(error, ModelProviderError):
        rendered += "\n" + json.dumps(error.as_dict())
    for secret in secret_values:
        assert secret not in rendered
    assert error.__cause__ is None
    assert error.__context__ is None


def test_openai_request_matches_responses_structured_output_contract() -> None:
    transport = RecordingTransport(json_response(openai_envelope(), url=OPENAI_RESPONSES_ENDPOINT))
    client = make_openai(transport)

    result = client.generate_json(context=CONTEXT, schema=SCHEMA)

    assert result == CANONICAL_OUTPUT
    request = transport.requests[0]
    assert request.method == "POST"
    assert request.url == OPENAI_RESPONSES_ENDPOINT
    assert request.headers == {
        "Accept": "application/json",
        "Authorization": f"Bearer {API_KEY}",
        "Content-Type": "application/json",
    }
    body = json.loads(request.body)
    assert body == {
        "input": [
            {
                "content": [
                    {
                        "text": TRUSTED_REVIEW_INSTRUCTION,
                        "type": "input_text",
                    }
                ],
                "role": "developer",
            },
            {
                "content": [
                    {
                        "text": '{"assignment":"review","count":2}',
                        "type": "input_text",
                    }
                ],
                "role": "user",
            },
        ],
        "max_output_tokens": 4096,
        "model": "gpt-5.2-2026-01-01",
        "store": False,
        "text": {
            "format": {
                "name": "worker_decision",
                "schema": dict(SCHEMA),
                "strict": True,
                "type": "json_schema",
            }
        },
    }
    assert "tools" not in body
    assert "tool_choice" not in body
    assert API_KEY.encode() not in request.body


def test_anthropic_request_matches_messages_structured_output_contract() -> None:
    transport = RecordingTransport(
        json_response(anthropic_envelope(), url=ANTHROPIC_MESSAGES_ENDPOINT)
    )
    client = make_anthropic(transport)

    result = client.generate_json(context=CONTEXT, schema=SCHEMA)

    assert result == CANONICAL_OUTPUT
    request = transport.requests[0]
    assert request.method == "POST"
    assert request.url == ANTHROPIC_MESSAGES_ENDPOINT
    assert request.headers == {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "anthropic-version": ANTHROPIC_VERSION,
        "x-api-key": API_KEY,
    }
    body = json.loads(request.body)
    assert body == {
        "max_tokens": 4096,
        "messages": [{"content": '{"assignment":"review","count":2}', "role": "user"}],
        "model": "claude-opus-4-6-20260205",
        "output_config": {
            "format": {
                "schema": dict(SCHEMA),
                "type": "json_schema",
            }
        },
        "system": TRUSTED_REVIEW_INSTRUCTION,
    }
    assert "tools" not in body
    assert "tool_choice" not in body
    assert API_KEY.encode() not in request.body


@pytest.mark.parametrize("factory", [make_openai, make_anthropic])
def test_api_key_provider_is_reread_for_every_call(factory: Any) -> None:
    endpoint = OPENAI_RESPONSES_ENDPOINT if factory is make_openai else ANTHROPIC_MESSAGES_ENDPOINT
    envelope = openai_envelope() if factory is make_openai else anthropic_envelope()
    transport = RecordingTransport(
        json_response(envelope, url=endpoint),
        json_response(envelope, url=endpoint),
    )
    keys = RotatingKeyProvider(["first-key", "second-key"])
    client = factory(transport, provider=keys)

    client.generate_json(context=CONTEXT, schema=SCHEMA)
    client.generate_json(context=CONTEXT, schema=SCHEMA)

    assert keys.calls == 2
    first_headers = transport.requests[0].headers
    second_headers = transport.requests[1].headers
    header = "Authorization" if factory is make_openai else "x-api-key"
    expected_prefix = "Bearer " if factory is make_openai else ""
    assert first_headers[header] == f"{expected_prefix}first-key"
    assert second_headers[header] == f"{expected_prefix}second-key"


@pytest.mark.parametrize("factory", [make_openai, make_anthropic])
def test_schema_is_validated_independently_of_provider_claim(factory: Any) -> None:
    endpoint = OPENAI_RESPONSES_ENDPOINT if factory is make_openai else ANTHROPIC_MESSAGES_ENDPOINT
    envelope = (
        openai_envelope('{"decision":"approve","reason":null,"extra":true}')
        if factory is make_openai
        else anthropic_envelope('{"decision":"approve","reason":null,"extra":true}')
    )
    client = factory(RecordingTransport(json_response(envelope, url=endpoint)))

    with pytest.raises(ModelProviderError) as raised:
        client.generate_json(context=CONTEXT, schema=SCHEMA)

    assert raised.value.code == "provider_schema_violation"
    assert_redacted(raised.value, "extra", OUTPUT_TEXT, API_KEY)


@pytest.mark.parametrize(
    "schema",
    [
        {"type": "string"},
        {
            "type": "object",
            "properties": {"value": {"type": "string"}},
            "required": [],
            "additionalProperties": False,
        },
        {
            "type": "object",
            "properties": {"value": {"type": "string"}},
            "required": ["value"],
            "additionalProperties": True,
        },
        {
            "type": "object",
            "properties": {"value": {"type": "string", "minLength": 1}},
            "required": ["value"],
            "additionalProperties": False,
        },
        {"$ref": "https://example.invalid/schema.json"},
        {
            "type": "object",
            "properties": {"value": {"$ref": "#/$defs/missing"}},
            "required": ["value"],
            "additionalProperties": False,
            "$defs": {"present": {"type": "string"}},
        },
    ],
)
def test_nonportable_or_nonstrict_schemas_are_rejected_before_transport(
    schema: Mapping[str, Any],
) -> None:
    transport = RecordingTransport()
    client = make_openai(transport)

    with pytest.raises(ModelProviderError) as raised:
        client.generate_json(context=CONTEXT, schema=schema)

    assert raised.value.code == "incompatible_output_schema"
    assert transport.requests == []


def test_local_definitions_and_nested_anyof_remain_exact_and_are_validated() -> None:
    schema = {
        "type": "object",
        "properties": {"value": {"$ref": "#/$defs/value"}},
        "required": ["value"],
        "additionalProperties": False,
        "$defs": {
            "value": {
                "anyOf": [
                    {"type": "string", "enum": ["ready"]},
                    {"type": "null"},
                ]
            }
        },
    }
    response = json_response(
        openai_envelope('{"value":"ready"}'),
        url=OPENAI_RESPONSES_ENDPOINT,
    )
    transport = RecordingTransport(response)
    client = make_openai(transport)

    assert client.generate_json(context=CONTEXT, schema=schema) == b'{"value":"ready"}'
    sent_schema = json.loads(transport.requests[0].body)["text"]["format"]["schema"]
    assert sent_schema == schema


@pytest.mark.parametrize(
    "context",
    [
        {"value": float("nan")},
        {"value": b"not-json"},
        {1: "non-string-key"},
    ],
)
def test_invalid_context_is_rejected_before_key_or_transport(context: Any) -> None:
    provider = RotatingKeyProvider([API_KEY])
    transport = RecordingTransport()
    client = make_openai(transport, provider=provider)

    with pytest.raises(ModelProviderError) as raised:
        client.generate_json(context=context, schema=SCHEMA)

    assert raised.value.code == "invalid_model_context"
    assert provider.calls == 0
    assert transport.requests == []


def test_request_byte_limit_fails_before_reading_api_key() -> None:
    provider = RotatingKeyProvider([API_KEY])
    transport = RecordingTransport()
    client = make_openai(transport, provider=provider, max_request_bytes=1024)

    with pytest.raises(ModelProviderError) as raised:
        client.generate_json(context={"payload": "x" * 2000}, schema=SCHEMA)

    assert raised.value.code == "provider_request_too_large"
    assert provider.calls == 0
    assert transport.requests == []


@pytest.mark.parametrize("factory", [make_openai, make_anthropic])
@pytest.mark.parametrize(
    ("max_input_tokens", "max_total_tokens"),
    [(6000, 6001), (10_000, 6001)],
)
def test_exact_payload_token_bound_fails_before_reading_api_key(
    factory: Any,
    max_input_tokens: int,
    max_total_tokens: int,
) -> None:
    provider = RotatingKeyProvider([API_KEY])
    transport = RecordingTransport()
    budget = ProviderUsageBudget(
        max_input_tokens=max_input_tokens,
        max_output_tokens=1,
        max_total_tokens=max_total_tokens,
        max_cost_microusd=30_000,
    )
    client = factory(
        transport,
        provider=provider,
        call_budget=budget,
        max_output_tokens=1,
    )

    with pytest.raises(ModelProviderError) as raised:
        client.generate_json(context={"payload": "x" * 3000}, schema=SCHEMA)

    assert raised.value.code == "provider_budget_exceeded"
    assert raised.value.usage is None
    assert provider.calls == 0
    assert transport.requests == []
    assert_redacted(raised.value, API_KEY, "x" * 100)


@pytest.mark.parametrize("bad_key", ["", "contains space", "line\nbreak", "non-ascii-🔑", 42])
def test_invalid_api_key_fails_closed_and_is_redacted(bad_key: Any) -> None:
    client = make_openai(RecordingTransport(), provider=lambda: bad_key)

    with pytest.raises(ModelProviderError) as raised:
        client.generate_json(context=CONTEXT, schema=SCHEMA)

    assert raised.value.code == "api_key_unavailable"
    assert_redacted(raised.value, repr(bad_key), API_KEY)


def test_key_provider_exception_is_replaced_with_stable_redacted_error() -> None:
    provider_secret = "key-provider-internal-secret"

    def broken_provider() -> str:
        raise RuntimeError(provider_secret)

    client = make_openai(RecordingTransport(), provider=broken_provider)
    with pytest.raises(ModelProviderError) as raised:
        client.generate_json(context=CONTEXT, schema=SCHEMA)

    assert raised.value.code == "api_key_unavailable"
    assert_redacted(raised.value, provider_secret)


def test_transport_exception_is_replaced_with_stable_redacted_error() -> None:
    class BrokenTransport:
        def send(self, request: ProviderHTTPRequest) -> ProviderHTTPResponse:
            raise RuntimeError(f"{API_KEY}: {request.body.decode()}")

    client = make_openai(BrokenTransport())
    with pytest.raises(ModelProviderError) as raised:
        client.generate_json(context=CONTEXT, schema=SCHEMA)

    assert raised.value.code == "provider_transport_error"
    assert_redacted(raised.value, API_KEY, "assignment", "review")


def test_client_request_and_response_repr_redact_secrets_and_model_content() -> None:
    provider = RotatingKeyProvider([API_KEY])
    response = json_response(openai_envelope(), url=OPENAI_RESPONSES_ENDPOINT)
    transport = RecordingTransport(response)
    client = make_openai(transport, provider=provider)

    client.generate_json(context=CONTEXT, schema=SCHEMA)

    rendered = "\n".join([repr(client), repr(transport.requests[0]), repr(response)])
    assert API_KEY not in rendered
    assert "assignment" not in rendered
    assert OUTPUT_TEXT not in rendered


@pytest.mark.parametrize(
    ("response", "expected_code"),
    [
        (
            ProviderHTTPResponse(
                302,
                {"Content-Type": "application/json"},
                b"{}",
                OPENAI_RESPONSES_ENDPOINT,
            ),
            "provider_redirect_denied",
        ),
        (
            ProviderHTTPResponse(
                200,
                {"Content-Type": "application/json"},
                b"{}",
                "https://example.invalid/redirected",
            ),
            "provider_redirect_denied",
        ),
        (
            ProviderHTTPResponse(
                429,
                {"Content-Type": "application/json"},
                f'{{"error":"{API_KEY}"}}'.encode(),
                OPENAI_RESPONSES_ENDPOINT,
            ),
            "provider_http_status",
        ),
        (
            ProviderHTTPResponse(
                200,
                {"Content-Type": "text/plain"},
                b"{}",
                OPENAI_RESPONSES_ENDPOINT,
            ),
            "provider_invalid_content_type",
        ),
        (
            ProviderHTTPResponse(
                200,
                {
                    "Content-Type": "application/json",
                    "content-type": "application/json",
                },
                b"{}",
                OPENAI_RESPONSES_ENDPOINT,
            ),
            "provider_invalid_content_type",
        ),
        (
            ProviderHTTPResponse(
                200,
                {"Content-Type": "application/json; charset=latin-1"},
                b"{}",
                OPENAI_RESPONSES_ENDPOINT,
            ),
            "provider_invalid_content_type",
        ),
        (
            ProviderHTTPResponse(
                200,
                {"Content-Type": "application/json"},
                b"not-json",
                OPENAI_RESPONSES_ENDPOINT,
            ),
            "provider_invalid_response",
        ),
        (
            ProviderHTTPResponse(
                200,
                {"Content-Type": "application/json"},
                b'{"object":"response","object":"duplicate","status":"completed"}',
                OPENAI_RESPONSES_ENDPOINT,
            ),
            "provider_invalid_response",
        ),
    ],
)
def test_redirect_status_content_type_and_envelope_errors_fail_closed(
    response: ProviderHTTPResponse,
    expected_code: str,
) -> None:
    client = make_openai(RecordingTransport(response))

    with pytest.raises(ModelProviderError) as raised:
        client.generate_json(context=CONTEXT, schema=SCHEMA)

    assert raised.value.code == expected_code
    assert_redacted(raised.value, API_KEY, "duplicate", "not-json")


def test_response_byte_limit_is_enforced_before_json_parsing() -> None:
    response = ProviderHTTPResponse(
        status=200,
        headers={"Content-Type": "application/json"},
        body=b"x" * 1025,
        url=OPENAI_RESPONSES_ENDPOINT,
    )
    client = make_openai(
        RecordingTransport(response),
        max_response_bytes=1024,
        max_output_json_bytes=128,
    )

    with pytest.raises(ModelProviderError) as raised:
        client.generate_json(context=CONTEXT, schema=SCHEMA)

    assert raised.value.code == "provider_response_too_large"


@pytest.mark.parametrize("factory", [make_openai, make_anthropic])
def test_output_json_byte_limit_is_enforced(factory: Any) -> None:
    endpoint = OPENAI_RESPONSES_ENDPOINT if factory is make_openai else ANTHROPIC_MESSAGES_ENDPOINT
    long_output = json.dumps({"decision": "approve", "reason": "x" * 200})
    envelope = (
        openai_envelope(long_output) if factory is make_openai else anthropic_envelope(long_output)
    )
    client = factory(
        RecordingTransport(json_response(envelope, url=endpoint)),
        max_output_json_bytes=128,
    )

    with pytest.raises(ModelProviderError) as raised:
        client.generate_json(context=CONTEXT, schema=SCHEMA)

    assert raised.value.code == "provider_response_too_large"


@pytest.mark.parametrize(
    ("output_text", "expected_code"),
    [
        (
            '{"decision":"approve","decision":"reject","reason":null}',
            "provider_invalid_output_json",
        ),
        ('{"decision":"approve","reason":NaN}', "provider_invalid_output_json"),
        ("not-json", "provider_invalid_output_json"),
    ],
)
def test_malformed_or_ambiguous_model_json_is_rejected(
    output_text: str,
    expected_code: str,
) -> None:
    response = json_response(openai_envelope(output_text), url=OPENAI_RESPONSES_ENDPOINT)
    client = make_openai(RecordingTransport(response))

    with pytest.raises(ModelProviderError) as raised:
        client.generate_json(context=CONTEXT, schema=SCHEMA)

    assert raised.value.code == expected_code
    assert_redacted(raised.value, output_text)


def test_openai_refusal_is_explicit_and_redacted() -> None:
    envelope = openai_envelope()
    envelope["output"][1]["content"] = [{"type": "refusal", "refusal": f"cannot process {API_KEY}"}]
    client = make_openai(RecordingTransport(json_response(envelope, url=OPENAI_RESPONSES_ENDPOINT)))

    with pytest.raises(ModelProviderError) as raised:
        client.generate_json(context=CONTEXT, schema=SCHEMA)

    assert raised.value.code == "provider_refusal"
    assert_redacted(raised.value, API_KEY, "cannot process")


@pytest.mark.parametrize(
    ("status", "details", "expected_code"),
    [
        ("incomplete", {"reason": "max_output_tokens"}, "provider_max_tokens"),
        ("incomplete", {"reason": "content_filter"}, "provider_incomplete"),
        ("failed", None, "provider_incomplete"),
    ],
)
def test_openai_incomplete_and_max_token_statuses_have_stable_codes(
    status: str,
    details: Mapping[str, Any] | None,
    expected_code: str,
) -> None:
    envelope = openai_envelope(status=status)
    envelope["incomplete_details"] = details
    client = make_openai(RecordingTransport(json_response(envelope, url=OPENAI_RESPONSES_ENDPOINT)))

    with pytest.raises(ModelProviderError) as raised:
        client.generate_json(context=CONTEXT, schema=SCHEMA)

    assert raised.value.code == expected_code


def test_openai_rejects_duplicate_text_and_unrequested_tool_output() -> None:
    duplicate = openai_envelope()
    duplicate["output"][1]["content"].append(
        {"type": "output_text", "text": OUTPUT_TEXT, "annotations": []}
    )
    tool_output = openai_envelope()
    tool_output["output"].append({"type": "function_call", "name": "unsafe"})

    for envelope in (duplicate, tool_output):
        client = make_openai(
            RecordingTransport(json_response(envelope, url=OPENAI_RESPONSES_ENDPOINT))
        )
        with pytest.raises(ModelProviderError) as raised:
            client.generate_json(context=CONTEXT, schema=SCHEMA)
        assert raised.value.code == "provider_invalid_response"


@pytest.mark.parametrize(
    ("stop_reason", "expected_code"),
    [
        ("refusal", "provider_refusal"),
        ("max_tokens", "provider_max_tokens"),
        ("tool_use", "provider_incomplete"),
        (None, "provider_incomplete"),
    ],
)
def test_anthropic_non_end_turn_stop_reasons_fail_closed(
    stop_reason: str | None,
    expected_code: str,
) -> None:
    response = json_response(
        anthropic_envelope(stop_reason=stop_reason), url=ANTHROPIC_MESSAGES_ENDPOINT
    )
    client = make_anthropic(RecordingTransport(response))

    with pytest.raises(ModelProviderError) as raised:
        client.generate_json(context=CONTEXT, schema=SCHEMA)

    assert raised.value.code == expected_code


def test_anthropic_requires_exactly_one_text_block() -> None:
    duplicate = anthropic_envelope()
    duplicate["content"].append({"type": "text", "text": OUTPUT_TEXT})
    tool = anthropic_envelope()
    tool["content"] = [{"type": "tool_use", "name": "unsafe", "input": {}}]

    for envelope in (duplicate, tool):
        client = make_anthropic(
            RecordingTransport(json_response(envelope, url=ANTHROPIC_MESSAGES_ENDPOINT))
        )
        with pytest.raises(ModelProviderError) as raised:
            client.generate_json(context=CONTEXT, schema=SCHEMA)
        assert raised.value.code == "provider_invalid_response"


def test_json_content_type_allows_only_optional_utf8_parameter() -> None:
    response = json_response(
        openai_envelope(),
        url=OPENAI_RESPONSES_ENDPOINT,
        content_type="Application/JSON; Charset = UTF-8",
    )
    client = make_openai(RecordingTransport(response))

    assert client.generate_json(context=CONTEXT, schema=SCHEMA) == CANONICAL_OUTPUT


def test_stdlib_transport_rejects_nonofficial_target_without_network() -> None:
    transport = StdlibHTTPSProviderTransport()
    request = ProviderHTTPRequest(
        method="POST",
        url="https://example.invalid/v1/responses",
        headers={"Authorization": f"Bearer {API_KEY}"},
        body=b"{}",
        timeout=1.0,
        max_response_bytes=1024,
    )

    with pytest.raises(ValueError):
        transport.send(request)

    assert API_KEY not in repr(request)


@pytest.mark.parametrize(
    ("factory", "endpoint", "request_header"),
    [
        (make_openai, OPENAI_RESPONSES_ENDPOINT, "X-Request-Id"),
        (make_anthropic, ANTHROPIC_MESSAGES_ENDPOINT, "Request-Id"),
    ],
)
def test_typed_result_carries_only_canonical_json_and_allowlisted_usage(
    factory: Any,
    endpoint: str,
    request_header: str,
) -> None:
    envelope = openai_envelope() if factory is make_openai else anthropic_envelope()
    response = ProviderHTTPResponse(
        status=200,
        headers={"Content-Type": "application/json", request_header: "request_test-1"},
        body=json.dumps(envelope, separators=(",", ":")).encode(),
        url=endpoint,
    )
    client = factory(RecordingTransport(response))

    result = client.generate_json_result(context=CONTEXT, schema=SCHEMA)

    assert isinstance(result, ModelProviderResult)
    assert result.json_bytes == CANONICAL_OUTPUT
    assert isinstance(result.usage, ModelProviderUsage)
    assert result.usage.provider == ("openai" if factory is make_openai else "anthropic")
    assert result.usage.model == client.model
    assert result.usage.input_tokens == 10
    assert result.usage.output_tokens == 5
    assert result.usage.total_tokens == 15
    assert result.usage.cost_upper_bound_microusd == 60
    assert result.usage.cost_rates == COST_RATES
    assert result.usage.provider_response_id in {"resp_test", "msg_test"}
    assert result.usage.request_id == "request_test-1"
    rendered = repr(result)
    assert OUTPUT_TEXT not in rendered
    assert CANONICAL_OUTPUT.decode() not in rendered
    assert API_KEY not in rendered


def test_anthropic_cache_usage_is_conservatively_counted_as_input() -> None:
    envelope = anthropic_envelope()
    envelope["usage"] = {
        "input_tokens": 10,
        "cache_creation_input_tokens": 7,
        "cache_read_input_tokens": 3,
        "output_tokens": 5,
    }
    client = make_anthropic(
        RecordingTransport(json_response(envelope, url=ANTHROPIC_MESSAGES_ENDPOINT))
    )

    usage = client.generate_json_result(context=CONTEXT, schema=SCHEMA).usage

    assert usage.input_tokens == 20
    assert usage.output_tokens == 5
    assert usage.total_tokens == 25
    assert usage.cost_upper_bound_microusd == 80


@pytest.mark.parametrize("factory", [make_openai, make_anthropic])
def test_missing_usage_fails_closed(factory: Any) -> None:
    endpoint = OPENAI_RESPONSES_ENDPOINT if factory is make_openai else ANTHROPIC_MESSAGES_ENDPOINT
    envelope = openai_envelope() if factory is make_openai else anthropic_envelope()
    del envelope["usage"]
    client = factory(RecordingTransport(json_response(envelope, url=endpoint)))

    with pytest.raises(ModelProviderError) as raised:
        client.generate_json_result(context=CONTEXT, schema=SCHEMA)

    assert raised.value.code == "provider_usage_missing"
    assert raised.value.usage is None
    assert_redacted(raised.value, API_KEY, OUTPUT_TEXT)


@pytest.mark.parametrize(
    "usage",
    [
        {"input_tokens": -1, "output_tokens": 5, "total_tokens": 4},
        {"input_tokens": True, "output_tokens": 5, "total_tokens": 6},
        {"input_tokens": 10, "output_tokens": 5, "total_tokens": 14},
        {"input_tokens": API_KEY, "output_tokens": 5, "total_tokens": 5},
    ],
)
def test_openai_malformed_usage_is_rejected_and_redacted(usage: Mapping[str, Any]) -> None:
    envelope = openai_envelope()
    envelope["usage"] = dict(usage)
    client = make_openai(RecordingTransport(json_response(envelope, url=OPENAI_RESPONSES_ENDPOINT)))

    with pytest.raises(ModelProviderError) as raised:
        client.generate_json_result(context=CONTEXT, schema=SCHEMA)

    assert raised.value.code == "provider_usage_invalid"
    assert raised.value.usage is None
    assert_redacted(raised.value, API_KEY, OUTPUT_TEXT)


def test_response_usage_over_call_budget_is_returned_only_as_safe_error_evidence() -> None:
    envelope = openai_envelope()
    envelope["usage"] = {
        "input_tokens": CALL_BUDGET.max_input_tokens + 1,
        "output_tokens": 5,
        "total_tokens": CALL_BUDGET.max_input_tokens + 6,
    }
    client = make_openai(RecordingTransport(json_response(envelope, url=OPENAI_RESPONSES_ENDPOINT)))

    with pytest.raises(ModelProviderError) as raised:
        client.generate_json_result(context=CONTEXT, schema=SCHEMA)

    assert raised.value.code == "provider_budget_exceeded"
    assert isinstance(raised.value.usage, ModelProviderUsage)
    assert raised.value.usage.input_tokens == CALL_BUDGET.max_input_tokens + 1
    assert_redacted(raised.value, API_KEY, OUTPUT_TEXT)


def test_call_budget_and_pinned_rates_are_enforced_before_transport() -> None:
    transport = RecordingTransport()
    unaffordable = ProviderUsageBudget(
        max_input_tokens=8192,
        max_output_tokens=4096,
        max_total_tokens=12_288,
        max_cost_microusd=1,
    )

    with pytest.raises(ModelProviderError) as raised:
        make_openai(transport, call_budget=unaffordable)

    assert raised.value.code == "model_provider_configuration_error"
    assert transport.requests == []

    with pytest.raises(ModelProviderError) as mismatched:
        make_openai(transport, max_output_tokens=2048)
    assert mismatched.value.code == "model_provider_configuration_error"
    assert transport.requests == []


def test_ambiguous_request_id_headers_fail_closed_without_disclosure() -> None:
    response = ProviderHTTPResponse(
        status=200,
        headers={
            "Content-Type": "application/json",
            "X-Request-Id": "request-1",
            "x-request-id": API_KEY,
        },
        body=json.dumps(openai_envelope(), separators=(",", ":")).encode(),
        url=OPENAI_RESPONSES_ENDPOINT,
    )
    client = make_openai(RecordingTransport(response))

    with pytest.raises(ModelProviderError) as raised:
        client.generate_json_result(context=CONTEXT, schema=SCHEMA)

    assert raised.value.code == "provider_invalid_response"
    assert_redacted(raised.value, API_KEY, OUTPUT_TEXT)
