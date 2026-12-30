"""Requests to the upstream Git host, observed.

git reports an HTTP failure only as text, without the headers that tell a throttled repository
from a withdrawn one. So git fetches through a loopback listener that forwards to the one fixed
origin and records the status, the retry deadline and the exact body bytes of each exchange.
"""

from __future__ import annotations

import http.client
import http.server
import logging
import re
import secrets
import socket
import ssl
import threading
import time
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from datetime import UTC
from email.utils import parsedate_to_datetime
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator
    from email.message import Message
    from pathlib import Path

    from goc_metrics import Metrics

log = logging.getLogger("git-object-cache")

OK = "ok"
WITHDRAWN = "withdrawn"
THROTTLED = "throttled"
TRANSIENT = "transient"
# Upstream did its part, and what it sent cannot be used here.
INVALID = "invalid"
OP_DISCOVERY = "discovery"
OP_FETCH = "fetch"

CONNECT_TIMEOUT_S = 10
READ_TIMEOUT_S = 60
SETTLE_S = 1.0
CHUNK = 64 * 1024
ROUTES = {("GET", "info/refs?service=git-upload-pack"): OP_DISCOVERY, ("POST", "git-upload-pack"): OP_FETCH}
GONE_STATUSES = frozenset({401, 404, 410, 451})
REQUEST_HEADERS = ("Accept", "Accept-Encoding", "Content-Type", "Content-Encoding", "Git-Protocol", "User-Agent")
RESPONSE_HEADERS = ("Content-Type", "Content-Encoding", "Cache-Control")


@dataclass
class Exchange:
    sent: int = 0
    received: int = 0
    status: int | None = None
    outcome: str = TRANSIENT
    retry_at: float | None = None


@dataclass
class Call:
    """One ls_refs or fetch: its bounds, its exchanges, and the upstream sockets it has open."""

    name: str
    repo: str
    max_bytes: int
    deadline: float
    has_room: Callable[[], bool]
    exchanges: list[Exchange] = field(default_factory=list)
    sockets: set[socket.socket] = field(default_factory=set)
    running: int = 0
    closed: bool = False
    changed: threading.Condition = field(default_factory=threading.Condition)

    def adopt(self, sock: socket.socket) -> None:
        with self.changed:
            if self.closed:
                raise ConnectionAbortedError("the call ended")
            self.sockets.add(sock)

    def cut(self) -> None:
        """End every exchange still open, and refuse new ones."""
        with self.changed:
            self.closed = True
            for sock in self.sockets:
                with suppress(OSError):
                    # SSLSocket.shutdown would drop its TLS state under the thread that reads it.
                    socket.socket.shutdown(sock, socket.SHUT_RDWR)

    def settle(self) -> None:
        """Wait for the relays, which end just after git does, and cut those that do not."""
        with self.changed:
            self.changed.wait_for(lambda: not self.running, SETTLE_S)
        self.cut()
        with self.changed:
            self.changed.wait_for(lambda: not self.running, CONNECT_TIMEOUT_S)


def _retry_at(headers: Message, now: float) -> float | None:
    after = headers.get("Retry-After", "").strip()
    if re.fullmatch(r"[0-9]{1,10}", after):
        return now + int(after)
    if after:
        try:
            when = parsedate_to_datetime(after)
            return (when if when.tzinfo else when.replace(tzinfo=UTC)).timestamp()
        except (ValueError, OverflowError) as exc:
            log.warning("upstream sent an unusable Retry-After %r: %s", after[:64], exc)
    reset = headers.get("X-RateLimit-Reset", "").strip()
    return float(reset) if re.fullmatch(r"[0-9]{1,11}", reset) else None


def classify(op: str, status: int, headers: Message, now: float) -> tuple[str, float | None]:
    limited = "Retry-After" in headers or headers.get("X-RateLimit-Remaining", "").strip() == "0"
    if status == 429 or (limited and (status == 403 or status in GONE_STATUSES)):
        return THROTTLED, _retry_at(headers, now)
    if status in GONE_STATUSES and op == OP_DISCOVERY:
        return WITHDRAWN, None
    return (OK if status == 200 else TRANSIENT), None


class Observer:
    def __init__(self, metrics: Metrics, origin: str, ca_file: Path | None, clock: Callable[[], float]):
        self._metrics = metrics
        self._origin = urlsplit(origin)
        self._tls = ssl.create_default_context(cafile=ca_file)
        # With this option, which Python 3.11 sets, or with suppress_ragged_eofs, a dropped connection
        # reads as the clean end of a body that has no length.
        self._tls.options &= ~ssl.OP_IGNORE_UNEXPECTED_EOF
        self._clock = clock
        self._lock = threading.Lock()
        self._calls: dict[str, Call] = {}

    def start(self) -> None:
        self._listener = _Listener(self)
        self._thread = threading.Thread(
            target=self._listener.serve_forever, args=(0.1,), name="upstream-observer", daemon=True
        )
        self._thread.start()

    def close(self) -> None:
        """Stop listening, and fail the calls in progress."""
        self._listener.shutdown()
        self._listener.server_close()
        self._thread.join()
        with self._lock:
            calls = list(self._calls.values())
        for call in calls:
            call.cut()

    def url(self, token: str, call: Call) -> str:
        """Where git finds the call's repository, for as long as the call lasts."""
        return f"http://127.0.0.1:{self._listener.server_port}/{token}/{call.name}.git"

    @contextmanager
    def call(
        self, repo: str, name: str, max_bytes: int, timeout_s: float, has_room: Callable[[], bool] = lambda: True
    ) -> Iterator[tuple[str, Call]]:
        call = Call(name, repo, max_bytes, time.monotonic() + timeout_s, has_room)
        token = secrets.token_urlsafe(24)
        with self._lock:
            self._calls[token] = call
        try:
            yield token, call
        finally:
            with self._lock:
                del self._calls[token]
            call.settle()

    @contextmanager
    def relaying(self, method: str, path: str) -> Iterator[tuple[Call, str, str] | None]:
        """The call, op and upstream path of a request git made; None when no running call allows it."""
        token, _, rest = path[1:].partition("/")
        with self._lock:
            call = self._calls.get(token)
            op = ROUTES.get((method, rest.removeprefix(f"{call.name}.git/"))) if call else None
            if op is None or not rest.startswith(f"{call.name}.git/"):
                call = None
            else:
                with call.changed:
                    call.running += 1
        if call is None:
            yield None
            return
        try:
            yield call, op, f"/{rest}"
        finally:
            with call.changed:
                call.running -= 1
                call.changed.notify_all()

    def exchange(
        self,
        call: Call,
        op: str,
        method: str,
        path: str,
        headers: dict[str, str],
        body: Iterable[bytes],
        accept: Callable[[http.client.HTTPResponse], Callable[[bytes], object]],
    ) -> None:
        """One request to the origin, recorded in the call and the metrics whatever becomes of it.

        `accept` gets a 200 response and returns what takes its body: every chunk, then b"" only if
        the body came whole. Any other body is counted and dropped.
        """
        result = Exchange()

        def counted() -> Iterator[bytes]:
            for chunk in body:
                yield chunk
                result.sent += len(chunk)

        conn = http.client.HTTPSConnection(
            self._origin.hostname, self._origin.port, timeout=CONNECT_TIMEOUT_S, context=self._tls
        )
        sock = None
        try:
            conn.connect()
            sock = conn.sock
            call.adopt(sock)
            sock.settimeout(max(1.0, min(READ_TIMEOUT_S, call.deadline - time.monotonic())))
            sock.suppress_ragged_eofs = False
            chunked = "Transfer-Encoding" in headers
            conn.request(method, path, counted() if method == "POST" else None, headers, encode_chunked=chunked)
            with conn.getresponse() as response:
                result.status = response.status
                outcome, result.retry_at = classify(op, response.status, response.headers, self._clock())
                if outcome != OK:
                    result.outcome = outcome
                write = accept(response) if outcome == OK else len
                while chunk := response.read1(CHUNK):
                    result.received += len(chunk)
                    if result.received > call.max_bytes:
                        result.outcome = INVALID
                        raise http.client.HTTPException(f"cut after {result.received} bytes: too large")
                    if time.monotonic() > call.deadline:
                        raise http.client.HTTPException(f"cut after {result.received} bytes: too slow")
                    if not call.has_room():
                        raise http.client.HTTPException(f"cut after {result.received} bytes: no room for the rest")
                    write(chunk)
                if response.length:
                    raise http.client.IncompleteRead(b"", response.length)
                write(b"")
                result.outcome = outcome
        except (OSError, http.client.HTTPException) as exc:
            log.warning("%s: %s from upstream failed: %s", call.name, op, exc, exc_info=True)
        finally:
            conn.close()
            with call.changed:
                call.sockets.discard(sock)
                call.exchanges.append(result)
            self._metrics.upstream_requests.labels(call.repo, op, result.outcome).inc()
            self._metrics.upstream_bytes.labels(call.repo, op, "sent").inc(result.sent)
            self._metrics.upstream_bytes.labels(call.repo, op, "received").inc(result.received)


class _Listener(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, observer: Observer):
        super().__init__(("127.0.0.1", 0), _Relay)
        self.observer = observer

    def handle_error(self, *_connection) -> None:
        log.warning("upstream observer: git hung up", exc_info=True)


class _Relay(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: _Listener

    def log_message(self, *_args) -> None:
        """Nothing: request lines hold the call's token."""

    def do_GET(self) -> None:
        self._forward()

    do_POST = do_GET

    def _forward(self) -> None:
        self.close_connection = True
        with self.server.observer.relaying(self.command, self.path) as allowed:
            if allowed is None:
                self.send_error(404)
                return
            call, op, path = allowed
            headers = {key: self.headers[key] for key in REQUEST_HEADERS if key in self.headers}
            framing = "Transfer-Encoding" if "Transfer-Encoding" in self.headers else "Content-Length"
            if framing in self.headers:
                headers[framing] = self.headers[framing]
            self._answered = False
            self.server.observer.exchange(call, op, self.command, path, headers, self._body(), self._accept)
            if not self._answered:
                # Not upstream's own status: some gits retry a 429 or ask for credentials on a 401.
                self.send_error(502)

    def _accept(self, response: http.client.HTTPResponse) -> Callable[[bytes], object]:
        self._answered = True
        self.send_response(200)
        for key in RESPONSE_HEADERS:
            if key in response.headers:
                self.send_header(key, response.headers[key])
        self.send_header("Transfer-Encoding", "chunked")
        self.send_header("Connection", "close")
        self.end_headers()
        return lambda chunk: self.wfile.write(b"%x\r\n%b\r\n" % (len(chunk), chunk))

    def _body(self) -> Iterator[bytes]:
        if "Transfer-Encoding" not in self.headers:
            yield from self._read(int(self.headers.get("Content-Length", 0)))
            return
        while size := int(self.rfile.readline(CHUNK), 16):
            yield from self._read(size)
            self.rfile.readline(CHUNK)
        self.rfile.readline(CHUNK)

    def _read(self, size: int) -> Iterator[bytes]:
        while size:
            chunk = self.rfile.read(min(size, CHUNK))
            if not chunk:
                raise ConnectionResetError("git hung up during its request")
            size -= len(chunk)
            yield chunk
