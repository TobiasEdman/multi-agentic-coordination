"""Real socket regressions for total HTTP deadlines and helper lifecycle."""

from __future__ import annotations

from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import socket
import ssl
import subprocess
import sys
import threading
import time
from typing import Any

import pytest

from agentic_task import github_app, remote
from agentic_task.github_integration import GitHubError
from agentic_task.remote import (
    BearerCredential,
    HTTPRequest,
    RemoteCoordinationBackend,
    RemoteMutationUnavailable,
    UrllibHTTPTransport,
)


@pytest.fixture(autouse=True)
def direct_loopback(monkeypatch: Any) -> None:
    monkeypatch.setenv("NO_PROXY", "*")
    monkeypatch.setenv("no_proxy", "*")


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_: Any) -> None:
        pass

    def do_POST(self) -> None:
        self.rfile.read(int(self.headers.get("Content-Length", "0")))
        self.do_GET()

    def do_DELETE(self) -> None:
        self.server.requests.append(self.path)
        self.server.deletions.append((self.path, self.headers.get("Authorization"),
                                      int(self.headers.get("Content-Length", "0"))))
        if self.server.disconnect_delete:
            self.connection.shutdown(socket.SHUT_RDWR)
            self.connection.close()
            return
        self.send_response(204)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self) -> None:
        self.server.requests.append(self.path)
        if self.path.startswith("/repeated-links/"):
            self.send_response(int(self.path.rsplit("/", 1)[1]))
            for name, value in self.server.repeated_headers:
                self.send_header(name, value)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"[]")
        elif self.path.startswith("/truncated/"):
            body = json.dumps(
                {
                    "ok": True,
                    "request_id": "truncated",
                    "protocol_version": "1",
                    "data": {"renewed": True},
                }
            ).encode()
            self.send_response(int(self.path.rsplit("/", 1)[1]))
            self.send_header("Content-Length", str(len(body) + 100))
            self.end_headers()
            self.wfile.write(body)
            self.wfile.flush()
            self.close_connection = True
        elif self.path.startswith("/bodyless/"):
            self.send_response(int(self.path.rsplit("/", 1)[1]))
            self.send_header("Content-Length", "100")
            self.end_headers()
        elif self.path == "/headers":
            try:
                self.wfile.write(b"HTTP/1.1 200 OK\r\nX-Slow: ")
                for _ in range(8):
                    self.wfile.write(b"x")
                    self.wfile.flush()
                    time.sleep(0.06)
            except (BrokenPipeError, ConnectionResetError):
                pass
        elif self.path.startswith("/large/"):
            self.send_response(int(self.path.rsplit("/", 1)[1]))
            self.send_header("Content-Length", "4096")
            self.end_headers()
            self.wfile.write(b"x" * 4096)
        elif self.path == "/redirect":
            self.send_response(302)
            self.send_header("Location", "/redirected")
            self.send_header("Content-Length", "0")
            self.end_headers()
        elif self.path == "/disconnect":
            self.connection.shutdown(socket.SHUT_RDWR)
            self.connection.close()
        elif self.path.startswith("/trickle/"):
            self.send_response(int(self.path.rsplit("/", 1)[1]))
            self.send_header("Content-Length", "8")
            self.end_headers()
            for _ in range(8):
                try:
                    self.wfile.write(b"x")
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    break
                time.sleep(0.06)
        else:
            if self.path == "/pause":
                time.sleep(0.25)
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")


@contextmanager
def server(tls: ssl.SSLContext | None = None) -> Any:
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    httpd.requests = []
    httpd.deletions = []
    httpd.disconnect_delete = False
    httpd.repeated_headers = []
    if tls is not None:
        httpd.socket = tls.wrap_socket(httpd.socket, server_side=True)
    thread = threading.Thread(target=lambda: httpd.serve_forever(poll_interval=0.01))
    thread.start()
    try:
        yield httpd, f"{'https' if tls else 'http'}://127.0.0.1:{httpd.server_port}"
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=2)
        assert not thread.is_alive()


@pytest.mark.parametrize("status", [200, 401])
@pytest.mark.parametrize("second_name", ["Link", "link", "LiNk"])
def test_restricted_helper_refuses_repeated_link_fields_before_header_collapse(status, second_name):
    with server() as (httpd, url):
        httpd.repeated_headers = [
            ("Link", '<https://api.github.com/repos/fixture/repository/issues/7/comments?per_page=100&page=2>; rel="next"'),
            (second_name, '<https://api.github.com/repos/fixture/repository/issues/7/comments?per_page=100&page=1>; rel="last"'),
        ]
        for restricted in (False, True, False):
            with UrllibHTTPTransport(inherit_network_environment=not restricted) as transport:
                request = HTTPRequest("GET", f"{url}/repeated-links/{status}", {}, None, 2)
                if restricted:
                    with pytest.raises(OSError, match="HTTP exchange failed"):
                        transport.send(request)
                    assert transport._state.process is None
                else:
                    response = transport.send(request)
                    assert response.status == status and response.body == b"[]"
                    # Default callers retain their original dict conversion.
                    assert response.headers[second_name] == httpd.repeated_headers[1][1]
                    if second_name == "Link":
                        assert response.headers["Link"].endswith('rel="last"')
        assert httpd.requests == [f"/repeated-links/{status}"] * 3


def test_operator_cleanup_uses_real_bounded_sender_and_delete_helper(monkeypatch) -> None:
    from tests.test_coordinator_comment import BODY, KEY, TOKEN, target

    # Only the API destination and previously minted test credential are
    # substituted. Sender selection, framing, helper validation, HTTP exchange,
    # response validation and helper cleanup are the production implementations.
    with server() as (httpd, url):
        client = github_app.OperatorCommentTransport(target(), BODY, private_key_pem=KEY)
        assert isinstance(client._sender, github_app.BoundedGitHubSender)
        monkeypatch.setattr(github_app, "GITHUB_API_ORIGIN", url)
        client._operator_token = TOKEN
        try:
            client.close_publisher()
        finally:
            client.close()
        assert client.cleanup_state == "completed"
        assert httpd.deletions == [("/installation/token", f"Bearer {TOKEN}", 0)]
        assert httpd.requests == ["/installation/token"]
        assert client._sender._transport._state.process is None


def test_operator_lost_delete_response_is_uncertain_without_retry(monkeypatch) -> None:
    from tests.test_coordinator_comment import BODY, KEY, TOKEN, target

    with server() as (httpd, url):
        client = github_app.OperatorCommentTransport(target(), BODY, private_key_pem=KEY)
        monkeypatch.setattr(github_app, "GITHUB_API_ORIGIN", url)
        client._operator_token = TOKEN
        httpd.disconnect_delete = True
        with pytest.raises(GitHubError, match="github_transport_failed"):
            client.close_publisher()
        assert client.cleanup_state == "uncertain"
        assert httpd.deletions == [("/installation/token", f"Bearer {TOKEN}", 0)]
        assert client._sender._transport._state.process is None


@pytest.mark.parametrize("method,body", [("DELETE", b"{}"), ("PUT", None), ("PATCH", None)])
def test_http_helper_refuses_unsupported_mutations_before_network(method, body) -> None:
    with server() as (httpd, url), UrllibHTTPTransport() as transport:
        with pytest.raises(OSError):
            transport.send(HTTPRequest(method, url + "/installation/token", {}, body, 2))
        assert httpd.requests == []


@pytest.mark.parametrize("status", [200, 401])
def test_trickling_success_and_error_bodies_obey_total_deadline(status: int) -> None:
    transport = UrllibHTTPTransport()
    try:
        with server() as (httpd, url):
            assert transport.send(HTTPRequest("GET", url + "/warmup", {}, None, 3)).body == b"ok"
            started = time.monotonic()
            with pytest.raises(OSError):
                transport.send(HTTPRequest("GET", f"{url}/trickle/{status}", {}, None, 0.2))
            assert time.monotonic() - started < 0.8
            assert httpd.requests == ["/warmup", f"/trickle/{status}"]
    finally:
        if hasattr(transport, "close"):
            transport.close()


def wait_for(predicate: Any, timeout: float = 2.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert predicate()


@pytest.mark.parametrize("status", [200, 401])
def test_success_and_error_body_limits_retire_the_helper(status: int) -> None:
    with server() as (httpd, url), UrllibHTTPTransport(max_response_bytes=128) as transport:
        with pytest.raises(OSError):
            transport.send(HTTPRequest("GET", f"{url}/large/{status}", {}, None, 2))
        assert transport._state.process is None
        assert transport._state.channel is None
        assert httpd.requests == [f"/large/{status}"]
        assert transport.send(HTTPRequest("GET", url, {}, None, 2)).body == b"ok"


@pytest.mark.parametrize("path", ["/headers", "/disconnect"])
def test_header_trickle_and_disconnect_do_not_retry(path: str) -> None:
    with server() as (httpd, url), UrllibHTTPTransport() as transport:
        assert transport.send(HTTPRequest("GET", url + "/warmup", {}, None, 3)).body == b"ok"
        started = time.monotonic()
        with pytest.raises(OSError):
            transport.send(HTTPRequest("GET", url + path, {}, None, 0.2))
        assert time.monotonic() - started < 0.8
        assert httpd.requests == ["/warmup", path]
        assert transport._state.process is None


def test_redirect_does_not_forward_bearer() -> None:
    with server() as (httpd, url), UrllibHTTPTransport() as transport:
        result = transport.send(
            HTTPRequest("GET", url + "/redirect", {"Authorization": "Bearer test-only"}, None, 2)
        )
        assert result.status == 302
        assert httpd.requests == ["/redirect"]


def test_success_reuses_helper_and_clears_previous_deadline() -> None:
    with server() as (_, url), UrllibHTTPTransport() as transport:
        assert transport.send(HTTPRequest("GET", url, {}, None, 3)).body == b"ok"
        assert transport.send(HTTPRequest("GET", url, {}, None, 0.3)).body == b"ok"
        process = transport._state.process
        time.sleep(0.35)  # The completed request's deadline must not kill this worker.
        for _ in range(10):
            assert transport.send(HTTPRequest("GET", url, {}, None, 1)).body == b"ok"
            assert transport._state.process is process
        assert process.poll() is None
    assert process.poll() is not None
    with pytest.raises(OSError, match="closed"):
        transport.send(HTTPRequest("GET", url, {}, None, 1))


def test_queued_timeout_does_not_kill_another_callers_exchange() -> None:
    with server() as (httpd, url), UrllibHTTPTransport() as transport:
        results = []
        thread = threading.Thread(
            target=lambda: results.append(
                transport.send(HTTPRequest("GET", url + "/pause", {}, None, 2))
            )
        )
        thread.start()
        try:
            wait_for(lambda: bool(httpd.requests))
            process = transport._state.process
            with pytest.raises(TimeoutError, match="queued"):
                transport.send(HTTPRequest("GET", url + "/not-sent", {}, None, 0.05))
            assert transport._state.process is process and process.poll() is None
        finally:
            thread.join(timeout=3)
        assert not thread.is_alive()
        assert results[0].body == b"ok"
        assert httpd.requests == ["/pause"]


def fault_worker(tmp_path: Path, monkeypatch: Any, setup: str) -> Path:
    path = tmp_path / "fault_worker.py"
    path.write_text(
        "import os,runpy,socket,sys,time\nfrom pathlib import Path\n"
        + f"worker = runpy.run_path({str(remote._HTTP_WORKER_PATH)!r})\n"
        + setup
        + "\nraise SystemExit(worker['main']())\n"
    )
    monkeypatch.setattr(remote, "_HTTP_WORKER_PATH", path)
    return path


@pytest.mark.parametrize("phase", ["dns", "connect"])
def test_blocked_system_call_is_killed_and_reaped(
    tmp_path: Path, monkeypatch: Any, phase: str
) -> None:
    entered = tmp_path / "entered"
    if phase == "dns":
        setup = f"original=socket.getaddrinfo\ndef blocked(*args, **kwargs):\n if args[0] == 'stall.invalid':\n  Path({str(entered)!r}).write_text(str(os.getpid()))\n  time.sleep(30)\n return original(*args, **kwargs)\nsocket.getaddrinfo = blocked\n"
    else:
        setup = f"original=socket.socket.connect\ndef blocked(self, address):\n if address[1] == 9:\n  Path({str(entered)!r}).write_text(str(os.getpid()))\n  time.sleep(30)\n return original(self,address)\nsocket.socket.connect = blocked\n"
    fault_worker(tmp_path, monkeypatch, setup)
    with server() as (_, url), UrllibHTTPTransport() as transport:
        assert transport.send(HTTPRequest("GET", url, {}, None, 3)).body == b"ok"
        target = "http://stall.invalid:9/" if phase == "dns" else "http://127.0.0.1:9/"
        started = time.monotonic()
        with pytest.raises(OSError):
            transport.send(HTTPRequest("GET", target, {}, None, 0.3))
        assert time.monotonic() - started < 1
        assert entered.exists(), "the blocking phase was not reached"
        with pytest.raises(ProcessLookupError):
            os.kill(int(entered.read_text()), 0)
        assert transport._state.process is None


def test_tls_handshake_that_never_finishes_is_bounded() -> None:
    stopped = threading.Event()
    entered = threading.Event()
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    listener.settimeout(2)

    def peer() -> None:
        try:
            connection, _ = listener.accept()
        except OSError:
            return
        with connection:
            entered.set()
            stopped.wait(2)

    thread = threading.Thread(target=peer)
    thread.start()
    try:
        with server() as (_, url), UrllibHTTPTransport() as transport:
            assert transport.send(HTTPRequest("GET", url, {}, None, 3)).body == b"ok"
            started = time.monotonic()
            with pytest.raises(OSError):
                transport.send(
                    HTTPRequest(
                        "GET", f"https://127.0.0.1:{listener.getsockname()[1]}/", {}, None, 0.3
                    )
                )
            assert time.monotonic() - started < 1
            assert entered.is_set()
            assert transport._state.process is None
    finally:
        stopped.set()
        listener.close()
        thread.join(timeout=3)
        assert not thread.is_alive()


@pytest.mark.parametrize("fault", ["nonce", "oversize", "partial"])
def test_invalid_helper_reply_is_retired(tmp_path: Path, monkeypatch: Any, fault: str) -> None:
    setup = (
        "def bad_exchange(opener, metadata, body):\n"
        " return {'nonce': '0'*32, 'status': 200, 'headers': {}}, b'ok'\n"
        "worker['serve'].__globals__['_exchange'] = bad_exchange\n"
    )
    if fault != "nonce":
        setup = (
            "def bad_send(channel, data, limit, deadline):\n"
            + (
                " channel.sendall(b'\\xff\\xff\\xff\\xff')\n"
                if fault == "oversize"
                else " channel.sendall(b'\\x00')\n"
            )
            + " time.sleep(30)\n"
            "worker['serve'].__globals__['send_frame'] = bad_send\n"
        )
    fault_worker(tmp_path, monkeypatch, setup)
    with UrllibHTTPTransport() as transport:
        started = time.monotonic()
        with pytest.raises(OSError):
            transport.send(HTTPRequest("GET", "http://127.0.0.1:9/", {}, None, 0.3))
        assert time.monotonic() - started < 1
        assert transport._state.process is None


def test_timeout_replacements_are_reaped_and_secrets_stay_in_ipc(monkeypatch: Any) -> None:
    processes = []
    popen = subprocess.Popen
    secret = "test-only-bearer-do-not-log"
    monkeypatch.setenv("AGENTIC_UNRELATED_SECRET", secret)

    def capture(*args: Any, **kwargs: Any) -> Any:
        assert secret not in repr(args) + repr(kwargs.get("env"))
        assert args[0][1:4] == ["-I", "-S", "-B"]
        assert kwargs["stdout"] == subprocess.DEVNULL
        assert kwargs["stderr"] == subprocess.DEVNULL
        result = popen(*args, **kwargs)
        processes.append(result)
        return result

    monkeypatch.setattr(remote.subprocess, "Popen", capture)
    with server() as (_, url), UrllibHTTPTransport() as transport:
        for _ in range(5):
            assert transport.send(HTTPRequest("GET", url, {}, None, 3)).body == b"ok"
            with pytest.raises(OSError) as error:
                transport.send(
                    HTTPRequest(
                        "GET",
                        url + "/trickle/200",
                        {"Authorization": "Bearer " + secret},
                        None,
                        0.2,
                    )
                )
            assert secret not in str(error.value)
            assert all(process.poll() is not None for process in processes)
        assert transport.send(HTTPRequest("GET", url, {}, None, 2)).body == b"ok"
    assert len(processes) == 6
    assert all(process.poll() is not None for process in processes)


@pytest.fixture
def tls_context(tmp_path: Path) -> Any:
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = datetime.now(timezone.utc)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost")]), critical=False)
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    certificate_path = tmp_path / "local-test-cert.pem"
    key_path = tmp_path / "local-test-key.pem"
    certificate_path.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    key_path.chmod(0o600)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(certificate_path, key_path)
    return context, certificate_path


def test_tls_certificate_and_hostname_validation_are_preserved(
    tls_context: Any, monkeypatch: Any
) -> None:
    context, certificate = tls_context
    with server(context) as (httpd, url):
        trusted_url = url.replace("127.0.0.1", "localhost")
        with UrllibHTTPTransport() as transport:
            with pytest.raises(OSError):
                transport.send(HTTPRequest("GET", trusted_url, {}, None, 3))
            assert httpd.requests == []
        monkeypatch.setenv("SSL_CERT_FILE", str(certificate))
        with UrllibHTTPTransport() as transport:
            assert transport.send(HTTPRequest("GET", trusted_url, {}, None, 3)).body == b"ok"
            with pytest.raises(OSError):
                transport.send(HTTPRequest("GET", url, {}, None, 3))
            assert httpd.requests == ["/"]


@pytest.mark.parametrize("status", [200, 401])
def test_truncated_valid_json_is_not_a_complete_response(status: int) -> None:
    with server() as (_, url), UrllibHTTPTransport() as transport:
        with pytest.raises(OSError):
            transport.send(HTTPRequest("GET", url + f"/truncated/{status}", {}, None, 3))
        assert transport._state.process is None


@pytest.mark.parametrize("status", [204, 304])
def test_bodyless_status_uses_parsed_http_length(status: int) -> None:
    with server() as (_, url), UrllibHTTPTransport() as transport:
        result = transport.send(HTTPRequest("GET", url + f"/bodyless/{status}", {}, None, 3))
        assert result.status == status
        assert result.body == b""


def test_truncated_mutation_cannot_become_success(tls_context: Any, monkeypatch: Any) -> None:
    context, certificate = tls_context
    monkeypatch.setenv("SSL_CERT_FILE", str(certificate))
    with server(context) as (httpd, url):
        with RemoteCoordinationBackend(
            url.replace("127.0.0.1", "localhost"),
            lambda: BearerCredential("test-only", time.time() + 300),
            timeout=3,
        ) as backend:
            with pytest.raises(RemoteMutationUnavailable):
                backend._send(
                    method="POST",
                    path="/truncated/200",
                    body={"request_id": "truncated"},
                    request_id="truncated",
                    idempotency_key="truncated",
                    mutation_context=True,
                )
            assert httpd.requests == ["/truncated/200"]


def test_timed_out_mutation_stays_uncertain_without_retry(
    tls_context: Any, monkeypatch: Any
) -> None:
    context, certificate = tls_context
    monkeypatch.setenv("SSL_CERT_FILE", str(certificate))
    with server(context) as (httpd, url), UrllibHTTPTransport() as transport:
        url = url.replace("127.0.0.1", "localhost")
        assert transport.send(HTTPRequest("GET", url + "/warmup", {}, None, 3)).body == b"ok"
        with RemoteCoordinationBackend(
            url,
            lambda: BearerCredential("test-only", time.time() + 300),
            transport=transport,
            timeout=0.2,
        ) as backend:
            with pytest.raises(RemoteMutationUnavailable) as error:
                backend._send(
                    method="POST",
                    path="/trickle/200",
                    body={"request_id": "same-attempt"},
                    request_id="same-attempt",
                    idempotency_key="same-attempt",
                    mutation_context=True,
                )
            assert error.value.request_id == "same-attempt"
            assert httpd.requests == ["/warmup", "/trickle/200"]
            assert "test-only" not in json.dumps(error.value.as_dict())


def test_startup_uses_the_same_deadline(tmp_path: Path, monkeypatch: Any) -> None:
    path = tmp_path / "slow_start.py"
    path.write_text("import time\ntime.sleep(30)\n")
    monkeypatch.setattr(remote, "_HTTP_WORKER_PATH", path)
    with UrllibHTTPTransport() as transport:
        started = time.monotonic()
        with pytest.raises(OSError):
            transport.send(HTTPRequest("GET", "http://127.0.0.1:9/", {}, None, 0.2))
        assert time.monotonic() - started < 0.8
        assert transport._state.process is None


def test_partial_request_frame_expires_inside_helper(tmp_path: Path, monkeypatch: Any) -> None:
    fault_worker(
        tmp_path, monkeypatch, "worker['serve'].__globals__['PARTIAL_FRAME_SECONDS'] = 0.1\n"
    )
    with server() as (_, url), UrllibHTTPTransport() as transport:
        assert transport.send(HTTPRequest("GET", url, {}, None, 3)).body == b"ok"
        channel = transport._state.channel
        process = transport._state.process
        started = time.monotonic()
        channel.sendall(b"\x00")
        # The socket timeout and watchdog enforce the same deadline; either wins.
        assert process.wait(timeout=3) in {2, 124}
        assert 0.05 <= time.monotonic() - started < 1


def test_signal_error_still_reaps_exited_worker() -> None:
    calls = []

    class ExitedWorker:
        def poll(self) -> None:
            return None

        def kill(self) -> None:
            calls.append("kill")
            raise ProcessLookupError()

        def wait(self, timeout: float) -> int:
            assert timeout <= 1
            calls.append("wait")
            return 0

    state = remote._HTTPWorkerState()
    state.process = ExitedWorker()
    state.retire()
    assert calls == ["kill", "wait"]
    assert state.process is None


def test_transport_finalizer_closes_idle_worker() -> None:
    import gc

    with server() as (_, url):
        transport = UrllibHTTPTransport()
        transport.send(HTTPRequest("GET", url, {}, None, 3))
        process = transport._state.process
        del transport
        gc.collect()
        assert process.poll() is not None


def test_retained_helper_gets_one_cleanup_attempt_per_call() -> None:
    waits = []

    class UnreapedWorker:
        def poll(self) -> None:
            return None

        def kill(self) -> None:
            raise OSError("signal failed")

        def wait(self, timeout: float) -> None:
            waits.append(timeout)
            raise subprocess.TimeoutExpired("test-worker", timeout)

    transport = UrllibHTTPTransport()
    process = UnreapedWorker()
    transport._state.process = process
    try:
        with pytest.raises(OSError, match="cleanup is incomplete"):
            transport.send(HTTPRequest("GET", "http://127.0.0.1:9/", {}, None, 0.01))
        assert waits == [1]
        assert transport._state.process is process
    finally:
        transport._state.process = None  # Fake process only; no real child to reap.
        transport.close()


def test_request_method_indicator_is_kept_for_urllib_proxy_guard(monkeypatch: Any) -> None:
    popen = subprocess.Popen
    monkeypatch.setenv("REQUEST_METHOD", "GET")
    observed = []

    def capture(*args: Any, **kwargs: Any) -> Any:
        observed.append(kwargs["env"].get("REQUEST_METHOD"))
        return popen(*args, **kwargs)

    monkeypatch.setattr(remote.subprocess, "Popen", capture)
    with server() as (_, url), UrllibHTTPTransport() as transport:
        transport.send(HTTPRequest("GET", url, {}, None, 3))
    assert observed == ["GET"]


@pytest.mark.parametrize("active", [False, True])
def test_helper_exits_if_owner_is_killed(tmp_path: Path, monkeypatch: Any, active: bool) -> None:
    marker = tmp_path / "helper.pid"
    # Publish only a complete PID: existence must not race write_text's open.
    pending_marker = marker.with_name(marker.name + ".pending")
    publish_pid = (
        "def publish_pid(pid):\n"
        + f" pending=Path({str(pending_marker)!r})\n"
        " pending.write_text(str(pid))\n"
        + f" pending.replace({str(marker)!r})\n"
    )
    setup = publish_pid
    if active:
        setup += "def blocked(*args, **kwargs):\n publish_pid(os.getpid())\n time.sleep(30)\nsocket.getaddrinfo = blocked\n"
    wrapper = fault_worker(tmp_path, monkeypatch, setup)
    with server() as (_, url):
        script = (
            "import time\nfrom pathlib import Path\nfrom agentic_task import remote\n"
            + publish_pid
            + f"remote._HTTP_WORKER_PATH=Path({str(wrapper)!r})\n"
            "t=remote.UrllibHTTPTransport()\n"
            + f"t.send(remote.HTTPRequest('GET',{url!r},{{}},None,30))\n"
            "publish_pid(t._state.process.pid)\n"
            "time.sleep(30)\n"
        )
        owner = subprocess.Popen(
            [sys.executable, "-c", script], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        )
        try:
            wait_for(marker.exists, timeout=5)
            pid = int(marker.read_text())
            owner.kill()
            owner.wait(timeout=2)

            def dead() -> bool:
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    return True
                return False

            wait_for(dead, timeout=3)
        finally:
            if owner.poll() is None:
                owner.kill()
                owner.wait(timeout=2)


@pytest.mark.parametrize("factory", [UrllibHTTPTransport, github_app.BoundedGitHubSender])
@pytest.mark.parametrize("invalid", [None, 0, 1, "false", [], {}])
def test_network_environment_policy_requires_a_strict_boolean(factory: Any, invalid: Any) -> None:
    with pytest.raises(ValueError):
        factory(inherit_network_environment=invalid)


@pytest.mark.parametrize("factory", [UrllibHTTPTransport, github_app.BoundedGitHubSender])
@pytest.mark.parametrize("options,expected", [({}, True), ({"inherit_network_environment": True}, True),
                                              ({"inherit_network_environment": False}, False)])
def test_network_environment_policy_is_read_only_for_each_instance(
    factory: Any, options: dict[str, bool], expected: bool
) -> None:
    instance = factory(**options)
    try:
        assert instance.inherit_network_environment is expected
        with pytest.raises(AttributeError):
            instance.inherit_network_environment = not expected
        with pytest.raises(AttributeError):
            del instance.inherit_network_environment
        assert instance.inherit_network_environment is expected
    finally:
        instance.close()


def _network_policy_send(instance: Any, url: str) -> Any:
    if isinstance(instance, UrllibHTTPTransport):
        return instance.send(HTTPRequest("GET", url, {}, None, 3))
    return instance("GET", url, {}, None, 3, 1024)


@pytest.mark.parametrize("factory", [UrllibHTTPTransport, github_app.BoundedGitHubSender])
def test_interleaved_network_policies_use_proxy_only_for_default_instances(
    factory: Any, monkeypatch: Any
) -> None:
    # Both wildcards from direct_loopback must be removed: otherwise a broken
    # restricted transport could inherit the proxy and this test still pass.
    for name in tuple(os.environ):
        if name.lower().endswith("_proxy") or name == "REQUEST_METHOD":
            monkeypatch.delenv(name)
    monkeypatch.setenv("NO_PROXY", "")
    monkeypatch.setenv("no_proxy", "")
    with server() as (proxy, proxy_url), server() as (target, target_url):
        monkeypatch.setenv("http_proxy", proxy_url)
        default = factory()
        restricted = factory(inherit_network_environment=False)
        explicit_default = factory(inherit_network_environment=True)
        try:
            for cycle in range(2):
                for label, instance in (("default", default), ("restricted", restricted),
                                        ("explicit", explicit_default)):
                    path = f"/{label}-{cycle}"
                    proxy_before, target_before = len(proxy.requests), len(target.requests)
                    assert _network_policy_send(instance, target_url + path).body == b"ok"
                    if instance is restricted:
                        assert proxy.requests[proxy_before:] == []
                        assert target.requests[target_before:] == [path]
                    else:
                        assert proxy.requests[proxy_before:] == [target_url + path]
                        assert target.requests[target_before:] == []
            assert len(proxy.requests) == 4
            assert target.requests == ["/restricted-0", "/restricted-1"]
        finally:
            default.close()
            restricted.close()
            explicit_default.close()


@pytest.mark.parametrize("factory", [UrllibHTTPTransport, github_app.BoundedGitHubSender])
def test_restricted_helper_scrubs_network_environment_and_uses_only_private_flag(
    factory: Any, monkeypatch: Any
) -> None:
    from urllib import request as urllib_request

    values = {
        "HTTP_PROXY": "http://127.0.0.1:9", "hTtPs_PrOxY": "http://127.0.0.1:9",
        "ALL_PROXY": "http://127.0.0.1:9", "CuStOm_PrOxY": "http://127.0.0.1:9",
        "SSL_CERT_FILE": "/synthetic/ca.pem", "ssl_Cert_File": "/synthetic/mixed.pem",
        "SSL_CERT_DIR": "/synthetic/certs", "sSl_CeRt_DiR": "/synthetic/mixed-certs",
        "LANG": "C", "REQUEST_METHOD": "GET",
    }
    for name, value in values.items():
        monkeypatch.setenv(name, value)
    parent_environment = dict(os.environ)
    parent_opener = urllib_request._opener
    launches = []
    real_popen = subprocess.Popen

    def capture(*args: Any, **kwargs: Any) -> Any:
        launches.append((list(args[0]), dict(kwargs["env"])))
        return real_popen(*args, **kwargs)

    monkeypatch.setattr(remote.subprocess, "Popen", capture)
    with server() as (_, url):
        for options in ({"inherit_network_environment": False}, {},
                        {"inherit_network_environment": False}):
            instance = factory(**options)
            try:
                assert _network_policy_send(instance, url).body == b"ok"
            finally:
                instance.close()
    assert len(launches) == 3
    for index, (argv, environment) in enumerate(launches):
        assert argv[1:5] == ["-I", "-S", "-B", str(remote._HTTP_WORKER_PATH)]
        assert argv[5].isdigit() and argv[6] == str(os.getpid())
        assert environment["LANG"] == "C"
        assert environment["REQUEST_METHOD"] == "GET"
        if index == 1:
            assert argv[7:] == []
            for name in ("HTTP_PROXY", "hTtPs_PrOxY", "ALL_PROXY", "NO_PROXY", "no_proxy",
                         "SSL_CERT_FILE", "SSL_CERT_DIR"):
                assert environment[name] == parent_environment[name]
        else:
            assert argv[7:] == ["--no-network-environment"]
            assert not any(name.lower().endswith("_proxy") or
                           name.lower() in {"ssl_cert_file", "ssl_cert_dir"}
                           for name in environment)
    assert dict(os.environ) == parent_environment
    assert urllib_request._opener is parent_opener


def test_restricted_helper_installs_an_explicit_empty_proxy_handler(
    tmp_path: Path, monkeypatch: Any
) -> None:
    marker = tmp_path / "opener-handlers.json"
    fault_worker(
        tmp_path, monkeypatch,
        "from urllib.request import ProxyHandler\nimport json\n"
        "original_build = worker['serve'].__globals__['build_opener']\n"
        "def record_build(*handlers):\n"
        " observed = {'proxies': [h.proxies for h in handlers if isinstance(h, ProxyHandler)],\n"
        "             'redirect_refused': any(isinstance(h, worker['_NoRedirects']) "
        "for h in handlers)}\n"
        f" Path({str(marker)!r}).write_text(json.dumps(observed))\n"
        " return original_build(*handlers)\n"
        "worker['serve'].__globals__['build_opener'] = record_build\n",
    )
    with server() as (_, url), UrllibHTTPTransport(inherit_network_environment=False) as transport:
        assert transport.send(HTTPRequest("GET", url, {}, None, 3)).body == b"ok"
    assert json.loads(marker.read_text()) == {"proxies": [{}], "redirect_refused": True}


@pytest.mark.parametrize("factory", [UrllibHTTPTransport, github_app.BoundedGitHubSender])
@pytest.mark.parametrize("ca_override", ["SSL_CERT_FILE", "SSL_CERT_DIR"])
def test_private_ca_environment_affects_default_but_not_interleaved_restricted_instances(
    factory: Any, ca_override: str, tls_context: Any, monkeypatch: Any
) -> None:
    context, certificate = tls_context
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    monkeypatch.delenv("SSL_CERT_DIR", raising=False)
    if ca_override == "SSL_CERT_FILE":
        monkeypatch.setenv(ca_override, str(certificate))
    else:
        # OpenSSL's subject hash for the fixture's fixed CN=localhost name.
        # A hashed directory is necessary: an ordinary PEM folder is ignored.
        (certificate.parent / "ce275665.0").write_bytes(certificate.read_bytes())
        monkeypatch.setenv(ca_override, str(certificate.parent))
    with server(context) as (target, url):
        trusted_url = url.replace("127.0.0.1", "localhost")
        default = factory()
        restricted = factory(inherit_network_environment=False)
        try:
            for cycle in range(2):
                assert _network_policy_send(default, trusted_url + f"/trusted-{cycle}").body == b"ok"
                before = list(target.requests)
                with pytest.raises(OSError):
                    _network_policy_send(restricted, trusted_url + f"/untrusted-{cycle}")
                assert target.requests == before
            with pytest.raises(OSError):
                _network_policy_send(default, url + "/wrong-host")
            assert target.requests == ["/trusted-0", "/trusted-1"]
        finally:
            default.close()
            restricted.close()


def test_restricted_tls_keeps_hostname_validation_with_fixture_platform_trust(
    tmp_path: Path, tls_context: Any, monkeypatch: Any
) -> None:
    context, certificate = tls_context
    # Add only the generated fixture certificate to this helper's default
    # trust loading. TLS handshakes and hostname checks remain real. This
    # provides a trusted endpoint without an external network or OS CA edit.
    fault_worker(
        tmp_path, monkeypatch,
        "import ssl\noriginal_load = ssl.SSLContext.load_default_certs\n"
        "def fixture_roots(self, purpose=ssl.Purpose.SERVER_AUTH):\n"
        " original_load(self, purpose)\n"
        f" self.load_verify_locations(cafile={str(certificate)!r})\n"
        "ssl.SSLContext.load_default_certs = fixture_roots\n",
    )
    with server(context) as (target, url):
        with UrllibHTTPTransport(inherit_network_environment=False) as transport:
            assert transport.send(HTTPRequest(
                "GET", url.replace("127.0.0.1", "localhost") + "/trusted", {}, None, 3
            )).body == b"ok"
            with pytest.raises(OSError):
                transport.send(HTTPRequest("GET", url + "/wrong-host", {}, None, 3))
        assert target.requests == ["/trusted"]


@pytest.mark.parametrize("arguments,accepted", [
    (["fd", "owner"], True),
    (["fd", "owner", "--no-network-environment"], True),
    ([], False), (["fd"], False),
    (["fd", "owner", "--unknown"], False),
    (["fd", "owner", "--no-network-environment", "--no-network-environment"], False),
    (["fd", "owner", "--no-network-environment", "extra"], False),
    (["fd", "owner", "extra", "--no-network-environment"], False),
    (["fd", "owner", "--no-network-environment=false"], False),
    (["fd", "owner", "False"], False),
])
def test_helper_accepts_only_the_two_private_argument_forms(
    arguments: list[str], accepted: bool
) -> None:
    from agentic_task import http_worker

    with server() as (target, url):
        parent, child = socket.socketpair()
        substitutions = {"fd": str(child.fileno()), "owner": str(os.getpid())}
        argv = [sys.executable, "-I", "-S", "-B", str(remote._HTTP_WORKER_PATH)]
        argv.extend(substitutions.get(value, value) for value in arguments)
        deadline = time.monotonic() + 3
        metadata = {"nonce": "0" * 32, "method": "GET", "url": url + "/argv",
                    "headers": {}, "has_body": False, "deadline": deadline,
                    "max_response_bytes": 1024}
        # Queue a valid exchange before startup: accepting bad argv would
        # produce a real target request, not merely leave an idle child alive.
        http_worker.send_frame(parent, http_worker.metadata_bytes(metadata),
                               http_worker.MAX_METADATA_BYTES, deadline)
        http_worker.send_frame(parent, b"", http_worker.MAX_REQUEST_BYTES, deadline)
        process = subprocess.Popen(
            argv, pass_fds=(child.fileno(),), stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            env={"NO_PROXY": "*", "no_proxy": "*"}, close_fds=True,
        )
        child.close()
        try:
            if accepted:
                response = json.loads(http_worker.read_frame(
                    parent, http_worker.MAX_METADATA_BYTES, deadline
                ))
                body = http_worker.read_frame(parent, 1024, deadline)
                assert response["nonce"] == metadata["nonce"]
                assert response["status"] == 200 and body == b"ok"
                parent.close()
                assert process.wait(timeout=3) == 0
                assert target.requests == ["/argv"]
            else:
                assert process.wait(timeout=3) == 2
                assert target.requests == []
        finally:
            parent.close()
            if process.poll() is None:
                process.kill()
            process.wait(timeout=3)


def test_restricted_transport_still_refuses_redirects() -> None:
    with server() as (target, url), UrllibHTTPTransport(inherit_network_environment=False) as transport:
        response = transport.send(HTTPRequest(
            "GET", url + "/redirect", {"Authorization": "Bearer synthetic-only"}, None, 3
        ))
        assert response.status == 302
        assert target.requests == ["/redirect"]


@pytest.mark.parametrize("path", ["/headers", "/trickle/200", "/large/200"])
def test_restricted_transport_preserves_deadlines_byte_limits_and_helper_retirement(path: str) -> None:
    with server() as (target, url):
        with UrllibHTTPTransport(
            inherit_network_environment=False, max_response_bytes=128
        ) as transport:
            assert transport.send(HTTPRequest("GET", url + "/warmup", {}, None, 3)).body == b"ok"
            process = transport._state.process
            started = time.monotonic()
            with pytest.raises(OSError):
                transport.send(HTTPRequest("GET", url + path, {}, None, 0.2))
            assert time.monotonic() - started < 1
            assert process.poll() is not None
            assert transport._state.process is None
            assert transport._state.channel is None
            assert transport.send(HTTPRequest("GET", url + "/restarted", {}, None, 3)).body == b"ok"
            assert target.requests == ["/warmup", path, "/restarted"]
