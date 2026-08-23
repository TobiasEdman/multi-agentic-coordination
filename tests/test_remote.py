from __future__ import annotations

import json
from typing import Any, Callable

import pytest

from agentic_task.backend import CoordinationBackend, PROTOCOL_VERSION
from agentic_task.remote import (
    BearerCredential,
    CAPABILITIES_PATH,
    CredentialUnavailableError,
    HTTPRequest,
    HTTPResponse,
    OPERATION_PATHS,
    ProtocolNegotiationError,
    RemoteAPIError,
    RemoteConfigurationError,
    RemoteCoordinationBackend,
    RemoteMutationUnavailable,
    RemoteProtocolError,
    RemoteTransportUnavailable,
)


NOW = 1_800_000_000.0


class StaticCredentialProvider:
    def __init__(self, credential: BearerCredential) -> None:
        self.credential = credential
        self.calls = 0

    def get_credential(self) -> BearerCredential:
        self.calls += 1
        return self.credential


class FakeTransport:
    def __init__(self, handler: Callable[[HTTPRequest], HTTPResponse]) -> None:
        self.handler = handler
        self.requests: list[HTTPRequest] = []

    def send(self, request: HTTPRequest) -> HTTPResponse:
        self.requests.append(request)
        return self.handler(request)


def response_for(
    request: HTTPRequest,
    data: dict[str, Any],
    *,
    protocol_version: str = PROTOCOL_VERSION,
    status: int = 200,
) -> HTTPResponse:
    return HTTPResponse(
        status=status,
        headers={"Content-Type": "application/json"},
        body=json.dumps(
            {
                "ok": True,
                "data": data,
                "request_id": request.headers["X-Request-ID"],
                "protocol_version": protocol_version,
            }
        ).encode(),
    )


def successful_handler(request: HTTPRequest) -> HTTPResponse:
    if request.url.endswith(CAPABILITIES_PATH):
        return response_for(
            request,
            {
                "backend": "remote",
                "operations": sorted(OPERATION_PATHS),
                "supported_protocol_versions": [PROTOCOL_VERSION],
            },
        )
    return response_for(request, {"path": request.url.rsplit("/", 1)[-1]})


def make_backend(
    transport: FakeTransport,
    *,
    provider: StaticCredentialProvider | None = None,
    request_ids: list[str] | None = None,
) -> RemoteCoordinationBackend:
    credentials = provider or StaticCredentialProvider(BearerCredential("short-token", NOW + 300))
    ids = iter(request_ids or [f"request-{index}" for index in range(100)])
    return RemoteCoordinationBackend(
        "https://coordination.internal.example/api",
        credentials,
        transport=transport,
        clock=lambda: NOW,
        request_id_factory=lambda: next(ids),
    )


@pytest.mark.parametrize(
    "url",
    [
        "http://coordination.example",
        "coordination.example",
        "https:///missing-host",
        "https://user:secret@coordination.example",
        "https://coordination.example?token=secret",
        "https://coordination.example#fragment",
    ],
)
def test_remote_backend_requires_clean_tls_url(url: str) -> None:
    with pytest.raises(RemoteConfigurationError):
        RemoteCoordinationBackend(
            url,
            lambda: BearerCredential("token", NOW + 60),
            transport=FakeTransport(successful_handler),
            clock=lambda: NOW,
        )


def test_capabilities_are_authenticated_and_negotiate_version_lazily() -> None:
    provider = StaticCredentialProvider(BearerCredential("rotated-token", NOW + 60))
    transport = FakeTransport(successful_handler)
    backend = make_backend(transport, provider=provider, request_ids=["capability-request"])

    assert transport.requests == []
    assert backend.capabilities() == {
        "backend": "remote",
        "operations": sorted(OPERATION_PATHS),
        "protocol_version": PROTOCOL_VERSION,
        "supported_protocol_versions": [PROTOCOL_VERSION],
    }
    assert isinstance(backend, CoordinationBackend)

    request = transport.requests[0]
    assert request.method == "GET"
    assert request.url == "https://coordination.internal.example/api/v1/capabilities"
    assert request.body is None
    assert request.headers["Authorization"] == "Bearer rotated-token"
    assert request.headers["X-Agentic-Protocol-Version"] == PROTOCOL_VERSION
    assert request.headers["X-Request-ID"] == "capability-request"
    assert "Idempotency-Key" not in request.headers
    assert provider.calls == 1

    # Negotiation is immutable for the backend instance and does not add a call.
    backend.capabilities()
    assert len(transport.requests) == 1


def test_every_canonical_operation_maps_to_its_remote_endpoint() -> None:
    transport = FakeTransport(successful_handler)
    backend = make_backend(transport)

    for operation, path in OPERATION_PATHS.items():
        result = getattr(backend, operation)({"value": operation})
        assert result == {"path": path.rsplit("/", 1)[-1]}

    operation_requests = transport.requests[1:]
    assert len(operation_requests) == len(OPERATION_PATHS)
    assert {request.url.rsplit("/", 1)[-1] for request in operation_requests} == {
        path.rsplit("/", 1)[-1] for path in OPERATION_PATHS.values()
    }
    assert all(request.method == "POST" for request in operation_requests)


def test_operation_missing_from_capabilities_fails_before_authority_request() -> None:
    def handler(request: HTTPRequest) -> HTTPResponse:
        if request.url.endswith(CAPABILITIES_PATH):
            return response_for(
                request,
                {
                    "backend": "remote",
                    "operations": ["audit_query"],
                    "supported_protocol_versions": [PROTOCOL_VERSION],
                },
            )
        raise AssertionError("authority operation must not be sent")

    transport = FakeTransport(handler)
    backend = make_backend(transport)

    with pytest.raises(ProtocolNegotiationError, match="does not advertise") as error:
        backend.claim({"request_id": "claim-not-advertised"})

    assert error.value.details == {"operation": "claim"}
    assert len(transport.requests) == 1


def test_mutation_propagates_request_id_and_idempotency_key() -> None:
    transport = FakeTransport(successful_handler)
    backend = make_backend(transport, request_ids=["negotiate", "generated-mutation"])

    backend.claim({"task_id": "task-1"})

    request = transport.requests[-1]
    body = json.loads((request.body or b"").decode())
    assert body == {
        "idempotency_key": "generated-mutation",
        "protocol_version": PROTOCOL_VERSION,
        "request_id": "generated-mutation",
        "task_id": "task-1",
    }
    assert request.headers["X-Request-ID"] == "generated-mutation"
    assert request.headers["Idempotency-Key"] == "generated-mutation"


def test_caller_request_and_idempotency_ids_are_preserved() -> None:
    transport = FakeTransport(successful_handler)
    backend = make_backend(transport)

    backend.submit_change(
        {
            "request_id": "caller-request",
            "idempotency_key": "caller-idempotency",
            "commit": "abc123",
        }
    )

    request = transport.requests[-1]
    body = json.loads((request.body or b"").decode())
    assert body["request_id"] == "caller-request"
    assert body["idempotency_key"] == "caller-idempotency"
    assert request.headers["X-Request-ID"] == "caller-request"
    assert request.headers["Idempotency-Key"] == "caller-idempotency"


@pytest.mark.parametrize("operation", ["read_messages", "audit_query"])
def test_read_operations_have_request_ids_but_no_idempotency_key(operation: str) -> None:
    transport = FakeTransport(successful_handler)
    backend = make_backend(transport)

    getattr(backend, operation)({})

    request = transport.requests[-1]
    body = json.loads((request.body or b"").decode())
    assert body["request_id"] == request.headers["X-Request-ID"]
    assert "idempotency_key" not in body
    assert "Idempotency-Key" not in request.headers


def test_version_negotiation_fails_with_stable_structured_error() -> None:
    def incompatible(request: HTTPRequest) -> HTTPResponse:
        return response_for(
            request,
            {"supported_protocol_versions": ["2.0"]},
            protocol_version="2.0",
        )

    backend = make_backend(FakeTransport(incompatible))

    with pytest.raises(ProtocolNegotiationError) as raised:
        backend.capabilities()

    assert raised.value.as_dict()["error"]["code"] == "incompatible_protocol_version"
    assert raised.value.details["client_protocol_version"] == PROTOCOL_VERSION


def test_structured_api_error_retains_service_code_status_and_request_id() -> None:
    def handler(request: HTTPRequest) -> HTTPResponse:
        if request.url.endswith(CAPABILITIES_PATH):
            return successful_handler(request)
        return HTTPResponse(
            status=409,
            headers={"Content-Type": "application/json"},
            body=json.dumps(
                {
                    "ok": False,
                    "error": {
                        "code": "claim_path_collision",
                        "message": "path already claimed",
                        "details": {"conflicting_claim_id": "claim-2"},
                    },
                    "request_id": request.headers["X-Request-ID"],
                    "protocol_version": PROTOCOL_VERSION,
                }
            ).encode(),
        )

    backend = make_backend(FakeTransport(handler), request_ids=["caps", "collision"])

    with pytest.raises(RemoteAPIError) as raised:
        backend.claim({"paths": ["src/**"]})

    assert raised.value.code == "claim_path_collision"
    assert raised.value.status == 409
    assert raised.value.request_id == "collision"
    assert raised.value.as_dict() == {
        "ok": False,
        "error": {
            "code": "claim_path_collision",
            "message": "path already claimed",
            "details": {"conflicting_claim_id": "claim-2"},
        },
        "protocol_version": PROTOCOL_VERSION,
        "request_id": "collision",
    }


def test_mutation_fails_closed_when_negotiation_transport_is_unavailable() -> None:
    class UnavailableTransport:
        def send(self, request: HTTPRequest) -> HTTPResponse:
            raise OSError("network partition")

    backend = RemoteCoordinationBackend(
        "https://coordination.example",
        lambda: BearerCredential("token", NOW + 60),
        transport=UnavailableTransport(),
        clock=lambda: NOW,
        request_id_factory=lambda: "partitioned",
    )

    with pytest.raises(RemoteMutationUnavailable) as raised:
        backend.authorize_write({"path": "src/control.py"})

    assert raised.value.code == "remote_mutation_unavailable"
    assert raised.value.request_id == "partitioned"
    assert raised.value.details == {"reason": "OSError"}


def test_read_transport_loss_is_reported_without_cached_write_authority() -> None:
    calls = 0

    def handler(request: HTTPRequest) -> HTTPResponse:
        nonlocal calls
        calls += 1
        if calls == 1:
            return successful_handler(request)
        raise TimeoutError("read timed out")

    backend = make_backend(FakeTransport(handler))

    with pytest.raises(RemoteTransportUnavailable) as raised:
        backend.audit_query({})

    assert not isinstance(raised.value, RemoteMutationUnavailable)
    assert raised.value.code == "remote_transport_unavailable"


@pytest.mark.parametrize(
    ("credential", "message"),
    [
        (BearerCredential("token", NOW), "expired"),
        (BearerCredential("token", NOW + 7200), "not short-lived"),
        (BearerCredential("bad\ntoken", NOW + 60), "malformed"),
    ],
)
def test_credentials_must_be_valid_and_short_lived(
    credential: BearerCredential, message: str
) -> None:
    backend = make_backend(
        FakeTransport(successful_handler),
        provider=StaticCredentialProvider(credential),
    )

    with pytest.raises(CredentialUnavailableError, match=message):
        backend.capabilities()


def test_mismatched_response_request_id_is_rejected() -> None:
    def handler(request: HTTPRequest) -> HTTPResponse:
        response = json.loads(response_for(request, {}).body)
        response["request_id"] = "some-other-request"
        return HTTPResponse(200, {}, json.dumps(response).encode())

    backend = make_backend(FakeTransport(handler))

    with pytest.raises(RemoteProtocolError, match="mismatched request ID"):
        backend.capabilities()
