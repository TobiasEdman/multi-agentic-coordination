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
        if self.path.startswith("/truncated/"):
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
