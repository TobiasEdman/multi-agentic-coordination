"""Private, stdlib-only HTTP helper, also launched directly with -I -S -B.

The owning transport can terminate this entire process, including a blocked
system resolver. Frames are private IPC, never an externally exposed protocol.
"""

from __future__ import annotations

import json
from http.client import HTTPResponse
import math
import os
import socket
import struct
import sys
import threading
import time
from typing import Any
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, HTTPRedirectHandler, Request, build_opener

MAX_METADATA_BYTES = 65_536
MAX_REQUEST_BYTES = 1_048_576
MAX_RESPONSE_BYTES = 8_388_608
PARTIAL_FRAME_SECONDS = 10.0


def remaining(deadline: float) -> float:
    value = deadline - time.monotonic()
    if value <= 0:
        raise TimeoutError("HTTP exchange deadline expired")
    return value


def read_exact(channel: socket.socket, size: int, deadline: float) -> bytes:
    result = bytearray()
    while len(result) < size:
        channel.settimeout(remaining(deadline))
        chunk = channel.recv(size - len(result))
        if not chunk:
            raise OSError("HTTP helper channel closed")
        result.extend(chunk)
    return bytes(result)


def read_frame(
    channel: socket.socket,
    limit: int,
    deadline: float,
    *,
    prefix: bytes = b"",
) -> bytes:
    size = struct.unpack("!I", prefix + read_exact(channel, 4 - len(prefix), deadline))[0]
    if size > limit:
        raise OSError("HTTP helper frame exceeds its byte limit")
    return read_exact(channel, size, deadline)


def send_frame(channel: socket.socket, data: bytes, limit: int, deadline: float) -> None:
    if len(data) > limit:
        raise OSError("HTTP helper frame exceeds its byte limit")
    for chunk in (struct.pack("!I", len(data)), data):
        channel.settimeout(remaining(deadline))
        channel.sendall(chunk)


def metadata_bytes(value: dict[str, Any]) -> bytes:
    encoded = json.dumps(value, ensure_ascii=True, separators=(",", ":"), allow_nan=False).encode()
    if len(encoded) > MAX_METADATA_BYTES:
        raise OSError("HTTP metadata exceeds its byte limit")
    return encoded


class _NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, *_: Any, **__: Any) -> None:
        return None


class _Watchdog:
    """One persistent monitor; changing its deadline cannot leave an old timer."""

    def __init__(self, owner_pid: int) -> None:
        self.owner_pid = owner_pid
        self.condition = threading.Condition()
        self.deadline: float | None = None
        self.stopped = False
        self.thread = threading.Thread(target=self._run, daemon=True, name="http-helper-owner")
        self.thread.start()

    def arm(self, deadline: float | None) -> None:
        with self.condition:
            self.deadline = deadline
            self.condition.notify_all()

    def _run(self) -> None:
        with self.condition:
            while not self.stopped:
                if os.getppid() != self.owner_pid:
                    os._exit(0)
                delay = 0.2
                if self.deadline is not None:
                    delay = min(delay, self.deadline - time.monotonic())
                    if delay <= 0:
                        os._exit(124)
                self.condition.wait(delay)

    def close(self) -> None:
        with self.condition:
            self.stopped = True
            self.condition.notify_all()
        self.thread.join(timeout=1)


def _validate_request(value: Any) -> dict[str, Any]:
    required = {"nonce", "method", "url", "headers", "has_body", "deadline", "max_response_bytes"}
    if not isinstance(value, dict) or set(value) != required:
        raise ValueError("invalid HTTP helper request")
    nonce = value["nonce"]
    if (
        not isinstance(nonce, str)
        or len(nonce) != 32
        or any(c not in "0123456789abcdef" for c in nonce)
    ):
        raise ValueError("invalid HTTP helper nonce")
    # PUT is admitted only because integrating a pull request has no other
    # endpoint: GitHub records merged_by on PUT /pulls/{n}/merge and nowhere
    # else, and POST /merges joins refs without touching the pull request. A
    # bodyless PUT is refused, so the verb cannot be used as a bare trigger.
    # PATCH supports base-only retargeting; the calling transport pins its
    # endpoint and body, and the helper requires a body for this verb too.
    if value["method"] not in {"GET", "POST", "PUT", "PATCH", "DELETE"} or not isinstance(
        value["url"], str
    ):
        raise ValueError("invalid HTTP helper method or URL")
    parsed = urlsplit(value["url"])
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
    ):
        raise ValueError("invalid HTTP helper URL")
    headers = value["headers"]
    if not isinstance(headers, dict) or any(
        not isinstance(k, str) or not isinstance(v, str) for k, v in headers.items()
    ):
        raise ValueError("invalid HTTP helper headers")
    if not isinstance(value["has_body"], bool):
        raise ValueError("invalid HTTP helper body flag")
    if value["method"] == "DELETE" and value["has_body"]:
        raise ValueError("HTTP helper DELETE must be bodyless")
    if value["method"] in {"PUT", "PATCH"} and not value["has_body"]:
        raise ValueError(f"HTTP helper {value['method']} must carry a body")
    deadline = value["deadline"]
    if (
        isinstance(deadline, bool)
        or not isinstance(deadline, (int, float))
        or not math.isfinite(deadline)
    ):
        raise ValueError("invalid HTTP helper deadline")
    limit = value["max_response_bytes"]
    if type(limit) is not int or not 1 <= limit <= MAX_RESPONSE_BYTES:
        raise ValueError("invalid HTTP helper response limit")
    remaining(deadline)
    return value


def _exchange(
    opener: Any, metadata: dict[str, Any], body: bytes, *, reject_duplicate_links: bool = False,
) -> tuple[dict[str, Any], bytes]:
    request = Request(
        metadata["url"],
        data=body if metadata["has_body"] else None,
        headers=metadata["headers"],
        method=metadata["method"],
    )
    try:
        response = opener.open(request, timeout=remaining(metadata["deadline"]))
    except HTTPError as exc:
        response = exc
    # HTTPError also owns a response stream and must be closed on every path.
    with response:
        # Preserve the legacy mapping envelope, but never let the restricted
        # reader lose a pagination field in dict's last-value normalization.
        if reject_duplicate_links and len(response.headers.get_all("Link", [])) > 1:
            raise OSError("duplicate Link header")
        headers = dict(response.headers.items())
        header = {"nonce": metadata["nonce"], "status": response.code, "headers": headers}
        metadata_bytes(header)
        data = response.read(metadata["max_response_bytes"] + 1)
        if len(data) > metadata["max_response_bytes"]:
            raise OSError("HTTP response exceeds its byte limit")
        parsed = response.fp if isinstance(response, HTTPError) else response
        # read(amt) silently returns a short fixed-length body on early EOF.
        # Trust the parser's remaining length (zero for 204/304), not the raw
        # Content-Length header, which may describe a bodyless response.
        if not isinstance(parsed, HTTPResponse) or parsed.length not in (None, 0):
            raise OSError("HTTP response is incomplete")
        remaining(metadata["deadline"])
        return header, data


def serve(channel: socket.socket, owner_pid: int, *,
          inherit_network_environment: bool = True) -> None:
    watchdog = _Watchdog(owner_pid)
    opener = (build_opener(_NoRedirects()) if inherit_network_environment
              else build_opener(ProxyHandler({}), _NoRedirects()))
    try:
        while True:
            # Idle EOF retires the helper without a cadence-dependent timeout.
            # Once a frame begins, both partial IPC and network work are bounded.
            channel.settimeout(None)
            first = channel.recv(1)
            if not first:
                return
            partial_deadline = time.monotonic() + PARTIAL_FRAME_SECONDS
            watchdog.arm(partial_deadline)
            raw = read_frame(channel, MAX_METADATA_BYTES, partial_deadline, prefix=first)
            request = _validate_request(json.loads(raw))
            deadline = request["deadline"]
            watchdog.arm(deadline)
            body = read_frame(channel, MAX_REQUEST_BYTES, deadline)
            if body and not request["has_body"]:
                raise ValueError("invalid HTTP helper body")
            try:
                header, response = _exchange(
                    opener, request, body,
                    **({"reject_duplicate_links": True} if not inherit_network_environment else {}),
                )
            except Exception:
                # No URL, bearer, body or raw exception leaves the helper on failure.
                header, response = {"nonce": request["nonce"], "error": "transport_failed"}, b""
            send_frame(channel, metadata_bytes(header), MAX_METADATA_BYTES, deadline)
            send_frame(channel, response, request["max_response_bytes"], deadline)
            watchdog.arm(None)
            del raw, request, body, header, response
    finally:
        watchdog.close()


def main() -> int:
    try:
        if len(sys.argv) not in (3, 4) or (len(sys.argv) == 4 and sys.argv[3] != "--no-network-environment"):
            return 2
        with socket.socket(fileno=int(sys.argv[1])) as channel:
            serve(channel, int(sys.argv[2]), inherit_network_environment=len(sys.argv) == 3)
        return 0
    except Exception:
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
