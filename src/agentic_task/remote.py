"""Typed HTTPS transport for the remote coordination backend.

The remote backend is deliberately a thin protocol adapter.  Coordination,
authorization, and approval semantics remain server-side.  In particular, a
transport failure on a mutation is terminal for that call: this module never
falls back to the local backend or reuses cached write authority.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
import socket
import subprocess
import sys
import threading
import time
import weakref
from typing import Any, Callable, Mapping, Protocol
from urllib.parse import urlsplit
from uuid import uuid4

from agentic_task.backend import PROTOCOL_VERSION
from agentic_task.http_worker import (
    MAX_METADATA_BYTES, MAX_REQUEST_BYTES, MAX_RESPONSE_BYTES,
    metadata_bytes, read_frame, remaining, send_frame,
)


CAPABILITIES_PATH = "/v1/capabilities"

OPERATION_PATHS: Mapping[str, str] = {
    "start_session": "/v1/start_session",
    "heartbeat": "/v1/heartbeat",
    "record_host_evidence": "/v1/evidence/host",
    "acceptance_snapshot": "/v1/acceptance/snapshot",
    "stop_session": "/v1/stop_session",
    "claim": "/v1/claim",
    "authorize_write": "/v1/authorize_write",
    "register_active_binding": "/v1/register_active_binding",
    "revoke_active_binding": "/v1/revoke_active_binding",
    "renew": "/v1/renew",
    "release": "/v1/release",
    "takeover": "/v1/takeover",
    "send_message": "/v1/send_message",
    "read_messages": "/v1/read_messages",
    "create_handoff": "/v1/create_handoff",
    "request_delivery": "/v1/deliveries/request",
    "submit_delivery": "/v1/deliveries/submit",
    "observe_delivery": "/v1/deliveries/observe",
    "acknowledge_delivery": "/v1/deliveries/acknowledge",
    "retry_delivery": "/v1/deliveries/retry",
    "read_deliveries": "/v1/deliveries/read",
    "submit_change": "/v1/submit_change",
    "record_review": "/v1/record_review",
    "adjudicate": "/v1/adjudicate",
    "authorize_merge": "/v1/authorize_merge",
    "record_merge": "/v1/record_merge",
    "authorize_revert": "/v1/authorize_revert",
    "audit_query": "/v1/audit_query",
    "assignment_next": "/v1/assignment/next",
    "assignment_accept": "/v1/assignment/accept",
    "approval_status": "/v1/approval/status",
}

READ_ONLY_OPERATIONS = frozenset(
    {
        "read_messages",
        "read_deliveries",
        "audit_query",
        "acceptance_snapshot",
        "assignment_next",
        "approval_status",
    }
)


@dataclass(frozen=True, slots=True)
class BearerCredential:
    """A bearer token with an absolute Unix expiry supplied at request time."""

    token: str
    expires_at: float


class CredentialProvider(Protocol):
    """Returns a freshly checked, repository- and role-scoped credential."""

    def get_credential(self) -> BearerCredential: ...


CredentialSource = CredentialProvider | Callable[[], BearerCredential]


@dataclass(frozen=True, slots=True)
class HTTPRequest:
    method: str
    url: str
    headers: Mapping[str, str]
    body: bytes | None
    timeout: float


@dataclass(frozen=True, slots=True)
class HTTPResponse:
    status: int
    headers: Mapping[str, str]
    body: bytes


class HTTPTransport(Protocol):
    """Injectable byte transport; tests can implement this without a socket."""

    def send(self, request: HTTPRequest) -> HTTPResponse: ...


_HTTP_WORKER_PATH = Path(__file__).with_name("http_worker.py")


class _HTTPWorkerState:
    def __init__(self) -> None:
        self.process: subprocess.Popen[bytes] | None = None
        self.channel: socket.socket | None = None

    def retire(self) -> None:
        if self.channel is not None:
            try:
                self.channel.close()
            except OSError:
                pass
            self.channel = None
        process = self.process
        if process is not None:
            try:
                if process.poll() is None:
                    process.kill()
            except OSError:
                pass
            try:
                process.wait(timeout=1)
            except (OSError, subprocess.TimeoutExpired):
                # Retain an unreaped process: never silently accumulate replacements.
                return
            self.process = None


class UrllibHTTPTransport:
    """Stdlib HTTP in one reusable, killable helper with bounded private IPC.

    A single deadline covers queueing, startup elapsed time and all network/IPC
    stages. OS process creation and scheduling are not hard real-time operations;
    retirement allows at most one additional second to reap a killed helper.
    """

    def __init__(self, *, max_response_bytes: int = MAX_RESPONSE_BYTES,
                 inherit_network_environment: bool = True) -> None:
        if type(inherit_network_environment) is not bool:
            raise ValueError("network environment option must be a boolean")
        self._inherit_network_environment = inherit_network_environment
        if type(max_response_bytes) is not int or not 1 <= max_response_bytes <= MAX_RESPONSE_BYTES:
            raise ValueError("invalid HTTP response byte limit")
        self._max_response_bytes = max_response_bytes
        self._lock = threading.Lock()
        self._state = _HTTPWorkerState()
        self._closed = False
        self._finalizer = weakref.finalize(self, self._state.retire)

    @property
    def inherit_network_environment(self) -> bool:
        return self._inherit_network_environment

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._state.retire()

    def __enter__(self) -> UrllibHTTPTransport:
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()

    def _start(self) -> socket.socket:
        state = self._state
        if state.process is not None and state.channel is None:
            # send() owns the one bounded retirement attempt for this call.
            # Do not wait here and then repeat that wait in its error handler.
            raise OSError("HTTP helper cleanup is incomplete")
        if state.process is not None and state.process.poll() is not None:
            state.retire()
            if state.process is not None:
                raise OSError("HTTP helper cleanup is incomplete")
        if state.channel is None:
            if os.name != "posix":
                raise OSError("HTTP helper requires a POSIX runtime")
            parent, child = socket.socketpair()
            try:
                # Preserve system proxy/CA behavior, not unrelated runtime secrets.
                names = {"LANG", "LC_CTYPE", "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUEST_METHOD"}
                environment = {k: v for k, v in os.environ.items()
                               if k in names or k.lower() in {"http_proxy", "https_proxy", "all_proxy", "no_proxy"}}
                arguments = [sys.executable, "-I", "-S", "-B", str(_HTTP_WORKER_PATH),
                             str(child.fileno()), str(os.getpid())]
                if not self.inherit_network_environment:
                    environment = {k: v for k, v in environment.items()
                                   if not k.lower().endswith("_proxy")
                                   and k.lower() not in {"ssl_cert_file", "ssl_cert_dir"}}
                    arguments.append("--no-network-environment")
                state.process = subprocess.Popen(
                    arguments,
                    pass_fds=(child.fileno(),), stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    env=environment, close_fds=True,
                )
                state.channel = parent
            except BaseException:
                parent.close()
                raise
            finally:
                child.close()
        return state.channel

    def send(self, request: HTTPRequest) -> HTTPResponse:
        if isinstance(request.timeout, bool) or not math.isfinite(request.timeout) or request.timeout <= 0:
            raise ValueError("HTTP timeout must be finite and positive")
        deadline = time.monotonic() + request.timeout
        body = request.body if request.body is not None else b""
        if not isinstance(body, bytes) or len(body) > MAX_REQUEST_BYTES:
            raise ValueError("HTTP request exceeds its byte limit")
        nonce = uuid4().hex
        encoded = metadata_bytes({
            "nonce": nonce, "method": request.method, "url": request.url,
            "headers": dict(request.headers), "has_body": request.body is not None,
            "deadline": deadline, "max_response_bytes": self._max_response_bytes,
        })
        # A queued timeout does not own the helper and must not kill its caller.
        if not self._lock.acquire(timeout=remaining(deadline)):
            raise TimeoutError("HTTP exchange deadline expired while queued")
        try:
            if self._closed:
                raise OSError("HTTP transport is closed")
            remaining(deadline)
            channel = self._start()
            send_frame(channel, encoded, MAX_METADATA_BYTES, deadline)
            send_frame(channel, body, MAX_REQUEST_BYTES, deadline)
            header = json.loads(read_frame(channel, MAX_METADATA_BYTES, deadline))
            if not isinstance(header, dict) or header.get("nonce") != nonce:
                raise OSError("HTTP helper reply is invalid")
            response = read_frame(channel, self._max_response_bytes, deadline)
            if "error" in header:
                raise OSError("HTTP exchange failed")
            if set(header) != {"nonce", "status", "headers"} or type(header["status"]) is not int or not 100 <= header["status"] <= 599:
                raise OSError("HTTP helper reply is invalid")
            headers = header["headers"]
            if not isinstance(headers, dict) or any(not isinstance(k, str) or not isinstance(v, str) for k, v in headers.items()):
                raise OSError("HTTP helper headers are invalid")
            remaining(deadline)
            return HTTPResponse(header["status"], headers, response)
        except BaseException:
            self._state.retire()
            raise
        finally:
            self._lock.release()


class RemoteCoordinationError(RuntimeError):
    """Base error with a stable machine-readable representation."""

    code = "remote_coordination_error"

    def __init__(
        self,
        message: str,
        *,
        request_id: str | None = None,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.request_id = request_id
        self.details = dict(details or {})

    def as_dict(self) -> Mapping[str, Any]:
        result: dict[str, Any] = {
            "ok": False,
            "error": {
                "code": self.code,
                "message": self.message,
                "details": dict(self.details),
            },
            "protocol_version": PROTOCOL_VERSION,
        }
        if self.request_id is not None:
            result["request_id"] = self.request_id
        return result


class RemoteConfigurationError(RemoteCoordinationError, ValueError):
    code = "remote_configuration_error"


class CredentialUnavailableError(RemoteCoordinationError):
    code = "credential_unavailable"


class RemoteTransportUnavailable(RemoteCoordinationError):
    code = "remote_transport_unavailable"


class RemoteMutationUnavailable(RemoteTransportUnavailable):
    """A mutation was denied because authoritative remote state was unavailable."""

    code = "remote_mutation_unavailable"


class ProtocolNegotiationError(RemoteCoordinationError):
    code = "incompatible_protocol_version"


class RemoteProtocolError(RemoteCoordinationError):
    code = "invalid_remote_response"


class RemoteAPIError(RemoteCoordinationError):
    """A structured error returned by the coordination service."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        request_id: str | None,
        status: int,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(message, request_id=request_id, details=details)
        self.code = code
        self.status = status


@dataclass(frozen=True, slots=True)
class _DecodedResponse:
    data: Mapping[str, Any]
    request_id: str
    protocol_version: str


class RemoteCoordinationBackend:
    """Coordination backend that maps the canonical contract to JSON over HTTPS."""

    def __init__(
        self,
        base_url: str,
        credential_provider: CredentialSource,
        *,
        transport: HTTPTransport | None = None,
        protocol_version: str = PROTOCOL_VERSION,
        timeout: float = 10.0,
        max_credential_ttl: float = 3600.0,
        clock: Callable[[], float] = time.time,
        request_id_factory: Callable[[], str] = lambda: str(uuid4()),
    ) -> None:
        self._base_url = self._validate_base_url(base_url)
        if not protocol_version:
            raise RemoteConfigurationError("protocol_version must not be empty")
        if isinstance(timeout, bool) or not math.isfinite(timeout) or timeout <= 0:
            raise RemoteConfigurationError("timeout must be finite and positive")
        if max_credential_ttl <= 0:
            raise RemoteConfigurationError("max_credential_ttl must be positive")

        self._credential_provider = credential_provider
        self._transport = transport or UrllibHTTPTransport()
        self._protocol_version = protocol_version
        self._timeout = timeout
        self._max_credential_ttl = max_credential_ttl
        self._clock = clock
        self._request_id_factory = request_id_factory
        self._capabilities: dict[str, Any] | None = None
        self._capabilities_lock = threading.Lock()

    def close(self) -> None:
        close = getattr(self._transport, "close", None)
        if close is not None:
            close()

    def __enter__(self) -> RemoteCoordinationBackend:
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()

    @staticmethod
    def _validate_base_url(base_url: str) -> str:
        parsed = urlsplit(base_url)
        if parsed.scheme.lower() != "https":
            raise RemoteConfigurationError("remote coordination requires an https:// URL")
        if not parsed.hostname:
            raise RemoteConfigurationError("remote coordination URL must include a host")
        if parsed.username is not None or parsed.password is not None:
            raise RemoteConfigurationError("credentials must not be embedded in the URL")
        if parsed.query or parsed.fragment:
            raise RemoteConfigurationError(
                "remote coordination URL must not include query or fragment"
            )
        return base_url.rstrip("/")

    def _credential(self, request_id: str) -> BearerCredential:
        try:
            source = self._credential_provider
            if hasattr(source, "get_credential"):
                credential = source.get_credential()  # type: ignore[union-attr]
            else:
                credential = source()  # type: ignore[operator]
        except Exception as exc:
            raise CredentialUnavailableError(
                "credential provider did not return a usable credential",
                request_id=request_id,
                details={"reason": type(exc).__name__},
            ) from exc

        if not isinstance(credential, BearerCredential):
            raise CredentialUnavailableError(
                "credential provider must return BearerCredential",
                request_id=request_id,
            )
        now = self._clock()
        if not credential.token or "\n" in credential.token or "\r" in credential.token:
            raise CredentialUnavailableError(
                "bearer token is empty or malformed", request_id=request_id
            )
        if credential.expires_at <= now:
            raise CredentialUnavailableError("bearer credential has expired", request_id=request_id)
        if credential.expires_at - now > self._max_credential_ttl:
            raise CredentialUnavailableError(
                "bearer credential is not short-lived",
                request_id=request_id,
                details={"max_ttl_seconds": self._max_credential_ttl},
            )
        return credential

    def _new_request_id(self) -> str:
        request_id = self._request_id_factory()
        if not isinstance(request_id, str) or not request_id.strip():
            raise RemoteConfigurationError("request_id_factory returned an invalid identifier")
        return request_id

    def _send(
        self,
        *,
        method: str,
        path: str,
        body: Mapping[str, Any] | None,
        request_id: str,
        idempotency_key: str | None,
        mutation_context: bool,
    ) -> _DecodedResponse:
        credential = self._credential(request_id)
        headers = {
            "Accept": "application/json",
            "Authorization": f"Bearer {credential.token}",
            "X-Agentic-Protocol-Version": self._protocol_version,
            "X-Request-ID": request_id,
        }
        raw_body: bytes | None = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            try:
                raw_body = json.dumps(
                    body,
                    allow_nan=False,
                    separators=(",", ":"),
                    sort_keys=True,
                ).encode("utf-8")
            except (TypeError, ValueError) as exc:
                raise RemoteProtocolError(
                    "request is not valid JSON",
                    request_id=request_id,
                    details={"reason": type(exc).__name__},
                ) from exc
        if idempotency_key is not None:
            headers["Idempotency-Key"] = idempotency_key

        outgoing = HTTPRequest(
            method=method,
            url=f"{self._base_url}{path}",
            headers=headers,
            body=raw_body,
            timeout=self._timeout,
        )
        try:
            response = self._transport.send(outgoing)
        except Exception as exc:
            error_type = (
                RemoteMutationUnavailable if mutation_context else RemoteTransportUnavailable
            )
            raise error_type(
                "authoritative coordination service is unavailable",
                request_id=request_id,
                details={"reason": type(exc).__name__},
            ) from exc
        return self._decode_response(response, expected_request_id=request_id)

    def _decode_response(
        self,
        response: HTTPResponse,
        *,
        expected_request_id: str,
    ) -> _DecodedResponse:
        try:
            decoded = json.loads(response.body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise RemoteProtocolError(
                "coordination service returned invalid JSON",
                request_id=expected_request_id,
                details={"http_status": response.status},
            ) from exc
        if not isinstance(decoded, dict):
            raise RemoteProtocolError(
                "coordination service response must be a JSON object",
                request_id=expected_request_id,
            )

        response_request_id = decoded.get("request_id")
        if response_request_id != expected_request_id:
            raise RemoteProtocolError(
                "coordination service returned a mismatched request ID",
                request_id=expected_request_id,
                details={"http_status": response.status},
            )
        response_version = decoded.get("protocol_version")
        if not isinstance(response_version, str) or not response_version:
            raise RemoteProtocolError(
                "coordination service response lacks protocol_version",
                request_id=expected_request_id,
            )

        ok = decoded.get("ok")
        if ok is False:
            error = decoded.get("error")
            if not isinstance(error, dict):
                raise RemoteProtocolError(
                    "coordination service error response lacks an error object",
                    request_id=expected_request_id,
                )
            code = error.get("code")
            message = error.get("message")
            details = error.get("details", {})
            if not isinstance(code, str) or not code or not isinstance(message, str):
                raise RemoteProtocolError(
                    "coordination service returned an invalid structured error",
                    request_id=expected_request_id,
                )
            if not isinstance(details, dict):
                raise RemoteProtocolError(
                    "coordination service error details must be an object",
                    request_id=expected_request_id,
                )
            raise RemoteAPIError(
                code,
                message,
                request_id=expected_request_id,
                status=response.status,
                details=details,
            )
        if ok is not True or not (200 <= response.status < 300):
            raise RemoteProtocolError(
                "coordination service returned an invalid success response",
                request_id=expected_request_id,
                details={"http_status": response.status},
            )
        data = decoded.get("data")
        if not isinstance(data, dict):
            raise RemoteProtocolError(
                "coordination service success data must be an object",
                request_id=expected_request_id,
            )
        return _DecodedResponse(data, response_request_id, response_version)

    def _fetch_capabilities(self, *, mutation_context: bool) -> Mapping[str, Any]:
        if self._capabilities is not None:
            return dict(self._capabilities)
        with self._capabilities_lock:
            if self._capabilities is not None:
                return dict(self._capabilities)
            request_id = self._new_request_id()
            response = self._send(
                method="GET",
                path=CAPABILITIES_PATH,
                body=None,
                request_id=request_id,
                idempotency_key=None,
                mutation_context=mutation_context,
            )
            offered = response.data.get("supported_protocol_versions")
            if (
                not isinstance(offered, list)
                or not offered
                or not all(isinstance(version, str) for version in offered)
                or self._protocol_version not in offered
                or response.protocol_version != self._protocol_version
            ):
                raise ProtocolNegotiationError(
                    "coordination service does not support this client protocol",
                    request_id=response.request_id,
                    details={
                        "client_protocol_version": self._protocol_version,
                        "server_protocol_versions": offered if isinstance(offered, list) else [],
                    },
                )
            capabilities = dict(response.data)
            capabilities.setdefault("protocol_version", self._protocol_version)
            self._capabilities = capabilities
            return dict(capabilities)

    def capabilities(self) -> Mapping[str, Any]:
        return self._fetch_capabilities(mutation_context=False)

    def _invoke(self, operation: str, request: Mapping[str, Any]) -> Mapping[str, Any]:
        if not isinstance(request, Mapping):
            raise RemoteProtocolError("backend request must be a mapping")
        mutation = operation not in READ_ONLY_OPERATIONS
        capabilities = self._fetch_capabilities(mutation_context=mutation)
        advertised = capabilities.get("operations")
        if (
            not isinstance(advertised, list)
            or not all(isinstance(item, str) for item in advertised)
            or operation not in advertised
        ):
            raise ProtocolNegotiationError(
                "coordination service does not advertise the requested operation",
                details={"operation": operation},
            )

        payload = dict(request)
        supplied_version = payload.get("protocol_version")
        if supplied_version is not None and supplied_version != self._protocol_version:
            raise ProtocolNegotiationError(
                "request protocol_version differs from the configured client version",
                details={
                    "client_protocol_version": self._protocol_version,
                    "request_protocol_version": supplied_version,
                },
            )
        payload["protocol_version"] = self._protocol_version

        supplied_request_id = payload.get("request_id")
        if supplied_request_id is None:
            request_id = self._new_request_id()
            payload["request_id"] = request_id
        elif isinstance(supplied_request_id, str) and supplied_request_id.strip():
            request_id = supplied_request_id
        else:
            raise RemoteProtocolError("request_id must be a non-empty string")

        idempotency_key: str | None = None
        if mutation:
            supplied_key = payload.get("idempotency_key")
            if supplied_key is None:
                idempotency_key = request_id
                payload["idempotency_key"] = idempotency_key
            elif isinstance(supplied_key, str) and supplied_key.strip():
                idempotency_key = supplied_key
            else:
                raise RemoteProtocolError("idempotency_key must be a non-empty string")

        response = self._send(
            method="POST",
            path=OPERATION_PATHS[operation],
            body=payload,
            request_id=request_id,
            idempotency_key=idempotency_key,
            mutation_context=mutation,
        )
        if response.protocol_version != self._protocol_version:
            raise ProtocolNegotiationError(
                "coordination service changed protocol version during the request",
                request_id=response.request_id,
                details={
                    "client_protocol_version": self._protocol_version,
                    "server_protocol_version": response.protocol_version,
                },
            )
        return dict(response.data)

    def start_session(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        return self._invoke("start_session", request)

    def heartbeat(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        return self._invoke("heartbeat", request)

    def record_host_evidence(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        return self._invoke("record_host_evidence", request)

    def acceptance_snapshot(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        return self._invoke("acceptance_snapshot", request)

    def stop_session(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        return self._invoke("stop_session", request)

    def claim(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        return self._invoke("claim", request)

    def authorize_write(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        return self._invoke("authorize_write", request)

    def register_active_binding(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        return self._invoke("register_active_binding", request)

    def revoke_active_binding(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        return self._invoke("revoke_active_binding", request)

    def renew(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        return self._invoke("renew", request)

    def release(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        return self._invoke("release", request)

    def takeover(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        return self._invoke("takeover", request)

    def send_message(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        return self._invoke("send_message", request)

    def read_messages(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        return self._invoke("read_messages", request)

    def create_handoff(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        return self._invoke("create_handoff", request)

    def request_delivery(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        return self._invoke("request_delivery", request)

    def submit_delivery(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        return self._invoke("submit_delivery", request)

    def observe_delivery(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        return self._invoke("observe_delivery", request)

    def acknowledge_delivery(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        return self._invoke("acknowledge_delivery", request)

    def retry_delivery(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        return self._invoke("retry_delivery", request)

    def read_deliveries(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        return self._invoke("read_deliveries", request)

    def submit_change(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        return self._invoke("submit_change", request)

    def record_review(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        return self._invoke("record_review", request)

    def adjudicate(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        return self._invoke("adjudicate", request)

    def authorize_merge(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        return self._invoke("authorize_merge", request)

    def record_merge(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        return self._invoke("record_merge", request)

    def authorize_revert(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        return self._invoke("authorize_revert", request)

    def audit_query(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        return self._invoke("audit_query", request)

    def assignment_next(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        return self._invoke("assignment_next", request)

    def assignment_accept(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        return self._invoke("assignment_accept", request)

    def approval_status(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        return self._invoke("approval_status", request)


__all__ = [
    "BearerCredential",
    "CAPABILITIES_PATH",
    "CredentialProvider",
    "CredentialUnavailableError",
    "HTTPRequest",
    "HTTPResponse",
    "HTTPTransport",
    "OPERATION_PATHS",
    "ProtocolNegotiationError",
    "READ_ONLY_OPERATIONS",
    "RemoteAPIError",
    "RemoteConfigurationError",
    "RemoteCoordinationBackend",
    "RemoteCoordinationError",
    "RemoteMutationUnavailable",
    "RemoteProtocolError",
    "RemoteTransportUnavailable",
    "UrllibHTTPTransport",
]
