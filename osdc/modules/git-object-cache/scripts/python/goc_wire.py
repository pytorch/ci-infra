"""HTTP/1.1 as the service speaks it: strict requests, bounded in time and size, over TLS or not.

The request target and headers are matched as they came, never decoded or normalised, and
anything ambiguous is refused with its connection closed. http.server repairs such input.
"""

from __future__ import annotations

import email.utils
import http
import io
import logging
import re
import socket
import socketserver
import sys
import threading
import time
import zlib
from contextlib import contextmanager
from typing import TYPE_CHECKING, BinaryIO

if TYPE_CHECKING:
    import ssl
    from collections.abc import Callable, Iterator

log = logging.getLogger("git-object-cache")

CHUNK = 64 * 1024
MAX_LINE = 16 * 1024
MAX_HEADERS = 100
HANDSHAKE_TIMEOUT_S = 10.0
IDLE_TIMEOUT_S = 60.0
# For all of one request: its line, headers and body.
REQUEST_TIMEOUT_S = 30.0
WRITE_TIMEOUT_S = 60.0
LINGER_S = 1.0

REQUEST_LINE_RE = re.compile(rb"([A-Za-z]{1,20}) ([\x21-\x7e]+) HTTP/([0-9]\.[0-9])\r\n")
HEADER_RE = re.compile(rb"([!#$%&'*+.^_`|~0-9A-Za-z-]+):[ \t]*([\t\x20-\x7e\x80-\xff]*?)[ \t]*\r\n")
LENGTH_RE = re.compile(r"[0-9]{1,15}")
CHUNK_SIZE_RE = re.compile(rb"([0-9A-Fa-f]{1,8})[ \t]*(?:;[^\r\n]*)?\r\n")


class Rejection(Exception):
    """A request that gets an error status. `outcome` is what metrics call it."""

    def __init__(self, status: int, reason: str, outcome: str = "bad_request"):
        super().__init__(reason)
        self.status = status
        self.outcome = outcome


class DisconnectedError(Exception):
    """The client left, or stopped reading its answer."""

    outcome = "client_gone"


class _TimedReader(io.RawIOBase):
    """A socket's input up to a deadline, so that trickling bytes does not prolong a request."""

    def __init__(self, connection: socket.socket):
        self._connection = connection
        self._deadline = 0.0

    def expire_in(self, seconds: float) -> None:
        self._deadline = time.monotonic() + seconds

    def readable(self) -> bool:
        return True

    def readinto(self, buffer) -> int:
        left = self._deadline - time.monotonic()
        try:
            if left <= 0:
                raise TimeoutError
            self._connection.settimeout(left)
            return self._connection.recv_into(buffer)
        except TimeoutError:
            raise Rejection(408, "the request took too long", "timeout") from None
        except OSError as exc:
            raise DisconnectedError(str(exc)) from exc


class Server(socketserver.ThreadingMixIn, socketserver.TCPServer):
    """A thread for each of at most `limit` connections; one past that is closed at once.
    `tls` gives the context of each new one; None: plain HTTP."""

    allow_reuse_address = True
    daemon_threads = True
    block_on_close = False
    request_queue_size = 1024

    def __init__(
        self, host: str, port: int, handler: type[Handler], app, tls: Callable[[], ssl.SSLContext] | None, limit: int
    ):
        self.address_family = socket.AF_INET6 if ":" in host else socket.AF_INET
        self.app = app
        self.draining = False
        self._tls = tls
        self._slots = threading.BoundedSemaphore(limit)
        self._changed = threading.Condition()
        self._connections: set[socket.socket] = set()
        self._serving = 0
        self.thread = threading.Thread(target=self.serve_forever, args=(0.1,), name=handler.__name__, daemon=True)
        super().__init__((host, port), handler)

    @property
    def port(self) -> int:
        return self.server_address[1]

    def server_bind(self) -> None:
        if self.address_family == socket.AF_INET6:
            self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        super().server_bind()

    def start(self) -> None:
        self.thread.start()

    def drain(self, timeout_s: float) -> bool:
        """Accept nothing more, and wait for the requests being served. False: some still are."""
        self.draining = True
        self.shutdown()
        self.server_close()
        with self._changed:
            return self._changed.wait_for(lambda: self._serving == 0, timeout_s)

    def disconnect(self) -> None:
        with self._changed:
            for connection in self._connections:
                cut(connection)

    @contextmanager
    def serving(self) -> Iterator[None]:
        with self._changed:
            self._serving += 1
        try:
            yield
        finally:
            with self._changed:
                self._serving -= 1
                self._changed.notify_all()

    def process_request(self, request: socket.socket, client_address) -> None:
        if not self._slots.acquire(blocking=False):
            log.debug("%s: too many connections, one was refused", self.thread.name)
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._slots.release()
            raise

    def process_request_thread(self, request: socket.socket, client_address) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()

    def finish_request(self, request: socket.socket, client_address) -> None:
        # In the connection's own thread: a client that stalls its handshake holds up nobody else.
        request.settimeout(HANDSHAKE_TIMEOUT_S)
        connection = self._tls().wrap_socket(request, server_side=True) if self._tls else request
        with connection:
            with self._changed:
                self._connections.add(connection)
            try:
                self.RequestHandlerClass(connection, client_address, self)
            finally:
                with self._changed:
                    self._connections.discard(connection)

    def handle_error(self, *_connection) -> None:
        expected = isinstance(sys.exc_info()[1], OSError)
        log.log(logging.DEBUG if expected else logging.ERROR, "connection failed", exc_info=True)


def cut(connection: socket.socket) -> None:
    """End a connection from any thread, waking the one that uses it.

    Not SSLSocket.shutdown: it drops the TLS state first, and a concurrent write would then go out
    in clear text.
    """
    try:
        socket.socket.shutdown(connection, socket.SHUT_RDWR)
    except OSError:
        log.debug("the client was already gone", exc_info=True)


class Handler(socketserver.StreamRequestHandler):
    """Reads requests and writes answers. Subclasses implement respond()."""

    disable_nagle_algorithm = True
    log_level = logging.INFO
    server: Server

    def setup(self) -> None:
        super().setup()
        self.rfile.close()
        self._input = _TimedReader(self.connection)
        self.rfile = io.BufferedReader(self._input, CHUNK)
        self._keep_alive = True
        self._unread = False

    def respond(self) -> None:
        raise NotImplementedError

    def handle(self) -> None:
        while self._keep_alive:
            self._input.expire_in(IDLE_TIMEOUT_S)
            try:
                if not self.rfile.peek(1):
                    return
            except (DisconnectedError, Rejection):
                return
            with self.server.serving():
                self._exchange()

    def finish(self) -> None:
        # Closing with unread input resets the connection, and the client may lose the answer.
        if self._unread:
            try:
                socket.socket.shutdown(self.connection, socket.SHUT_WR)
                self._input.expire_in(LINGER_S)
                while self.rfile.read1(CHUNK):
                    pass
            except (OSError, DisconnectedError, Rejection):
                log.debug("the client did not close", exc_info=True)
        super().finish()

    def _exchange(self) -> None:
        started = time.monotonic()
        self._input.expire_in(REQUEST_TIMEOUT_S)
        self.method, self.target, self.route, self.repo_id = "-", "", "other", "-"
        self.status = self.sent = 0
        self._unread = True
        try:
            self._parse()
            self.respond()
        except Rejection as exc:
            self._fail(exc.status, str(exc))
        except DisconnectedError as exc:
            self._keep_alive = False
            log.debug("%s %s: %s", self.method, self.route, exc)
        except Exception:
            log.exception("%s %s %s failed", self.method, self.route, self.repo_id)
            self._fail(500, "internal error")
        self._keep_alive = self._keep_alive and not self._unread and not self.server.draining
        seconds = time.monotonic() - started
        log.log(
            self.log_level,
            *("%s %s %s %d %dB %.3fs", self.method, self.route, self.repo_id, self.status, self.sent, seconds),
        )

    def _fail(self, status: int, reason: str) -> None:
        if self.status:
            self._keep_alive = False
            return
        try:
            self.answer(status, f"{reason}\n".encode(), "text/plain")
        except DisconnectedError as exc:
            log.debug("no answer sent: %s", exc)

    def _parse(self) -> None:
        line = self._line()
        match = REQUEST_LINE_RE.fullmatch(line)
        if not match:
            raise Rejection(400, "malformed request line")
        self.method, self.target = match[1].decode(), match[2].decode()
        if match[3] != b"1.1":
            raise Rejection(505, "want HTTP/1.1")
        self.headers: dict[str, list[str]] = {}
        for _ in range(MAX_HEADERS):
            line = self._line()
            if line == b"\r\n":
                break
            match = HEADER_RE.fullmatch(line)
            if not match:
                raise Rejection(400, "malformed header")
            self.headers.setdefault(match[1].decode().lower(), []).append(match[2].decode("latin-1"))
        else:
            raise Rejection(431, "too many headers")
        self._frame()
        if any("close" in value.lower() for value in self.headers.get("connection", ())):
            self._keep_alive = False

    def _frame(self) -> None:
        lengths = self.headers.get("content-length", [])
        codings = self.headers.get("transfer-encoding", [])
        if codings and (lengths or [coding.lower() for coding in codings] != ["chunked"]):
            raise Rejection(400, "unsupported Transfer-Encoding")
        if lengths and (len(lengths) > 1 or not LENGTH_RE.fullmatch(lengths[0])):
            raise Rejection(400, "malformed Content-Length")
        self._chunked = bool(codings)
        self._length = int(lengths[0]) if lengths else 0
        self._unread = self._chunked or self._length > 0

    def _line(self) -> bytes:
        line = self.rfile.readline(MAX_LINE + 1)
        if len(line) > MAX_LINE:
            raise Rejection(431, "request line or header too long")
        return line

    def header(self, name: str) -> str | None:
        """The value of a header sent exactly once."""
        values = self.headers.get(name.lower(), [])
        return values[0] if len(values) == 1 else None

    def read_body(self, sink: BinaryIO, limit: int) -> int:
        """Write the decoded body to `sink`, and return its size. Never expands it past `limit`."""
        encoding = ",".join(self.headers.get("content-encoding", ["identity"])).lower()
        if encoding not in ("identity", "gzip"):
            raise Rejection(415, "unsupported Content-Encoding")
        if (self.header("expect") or "").lower() == "100-continue":
            self._write(b"HTTP/1.1 100 Continue\r\n\r\n")
        size = 0
        for data in _gunzip(self._body(), limit) if encoding == "gzip" else self._body():
            size += len(data)
            if size > limit:
                raise Rejection(413, f"the body is over {limit} bytes")
            sink.write(data)
        self._unread = False
        return size

    def _body(self) -> Iterator[bytes]:
        if not self._chunked:
            yield from self._exactly(self._length)
            return
        while True:
            match = CHUNK_SIZE_RE.fullmatch(self._line())
            if not match:
                raise Rejection(400, "malformed chunk")
            size = int(match[1], 16)
            yield from self._exactly(size)
            if self._line() != b"\r\n":
                raise Rejection(400, "malformed chunk")
            if not size:
                return

    def _exactly(self, size: int) -> Iterator[bytes]:
        while size:
            data = self.rfile.read1(min(size, CHUNK))
            if not data:
                raise Rejection(400, "truncated body")
            size -= len(data)
            yield data

    def answer(self, status: int, body: bytes, content_type: str) -> None:
        self.start(
            status, {"Content-Type": content_type, "Content-Length": str(len(body)), "Cache-Control": "no-store"}
        )
        if self.method != "HEAD":
            self.send(body)

    def start(self, status: int, headers: dict[str, str]) -> None:
        if self._unread or self.server.draining:
            self._keep_alive = False
        fields = {"Date": email.utils.formatdate(usegmt=True), **headers}
        if not self._keep_alive:
            fields["Connection"] = "close"
        lines = [f"HTTP/1.1 {status} {http.HTTPStatus(status).phrase}", *(f"{k}: {v}" for k, v in fields.items())]
        self.status = status
        self._write(("\r\n".join(lines) + "\r\n\r\n").encode("latin-1"))

    def send(self, data: bytes) -> None:
        self._write(data)
        self.sent += len(data)

    def send_chunk(self, data: bytes, timeout_s: float) -> None:
        self._write(b"%x\r\n%b\r\n" % (len(data), data), min(timeout_s, WRITE_TIMEOUT_S))
        self.sent += len(data)

    def end_chunks(self) -> None:
        self._write(b"0\r\n\r\n")

    def _write(self, data: bytes, timeout_s: float = WRITE_TIMEOUT_S) -> None:
        try:
            self.connection.settimeout(timeout_s)
            self.connection.sendall(data)
        except OSError as exc:
            raise DisconnectedError(f"{type(exc).__name__}: {exc}") from exc


def _gunzip(chunks: Iterator[bytes], limit: int) -> Iterator[bytes]:
    stream = zlib.decompressobj(wbits=31)
    try:
        for data in chunks:
            if stream.eof:
                raise Rejection(400, "data after the gzip body")
            while data:
                yield stream.decompress(data, limit + 1)
                data = stream.unconsumed_tail
    except zlib.error as exc:
        raise Rejection(400, "malformed gzip body") from exc
    if not stream.eof or stream.unused_data:
        raise Rejection(400, "malformed gzip body")
