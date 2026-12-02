"""Move files into and out of a task pod through its sandboxd's file API.

sandboxd serves files over plain HTTP on :8080, beside the process API on :9090 that
sandboxd.py calls (spec/filesystem/v1/filesystem.yaml at the pinned release, v1.0.10).
Paths are relative to sandboxd's --root-dir, /workspace in the template, so `inputs/a.txt`
is /workspace/inputs/a.txt in the pod. The dispatcher uses three calls: write a file,
list a directory, read a file.

Same boundary as the process API: every request carries the sandboxd bearer token, and
only the dispatcher can reach :8080 (networkpolicy.yaml, sandbox-task-ingress). The pod
never connects to the dispatcher.

Task code runs as the same user as sandboxd and can replace it, so the far end is
untrusted. Hence a small HTTP/1.1 client of our own rather than urllib or http.client:
nothing follows a redirect; a timer cuts the connection when a request's time is up (a
socket timeout is per read, and a trickling peer resets it); the status line, headers and
body framing are parsed here with every line, count and size bounded, where http.client
would parse headers as a MIME message and trust the peer's chunk sizes; and error bodies
are never read.
"""

from __future__ import annotations

import contextlib
import json
import re
import socket
import string
import threading
import time
import urllib.parse
from dataclasses import dataclass

import sandboxd

PORT = 8080
# One request, start to finish: connect, upload, headers and body. Inputs and outputs are
# a few MiB on the pod network, so this is generous.
TIMEOUT_S = 60
# A listing is JSON sandboxd builds in memory; this bounds what we read of it.
MAX_LISTING_BYTES = 1024 * 1024
# The status line, each header line, each chunk-size line and each trailer line.
MAX_LINE_BYTES = 8 * 1024
# Header lines, and trailer lines after the last chunk, the closing blank line included.
MAX_HEADER_LINES = 64
_HEX = frozenset(string.hexdigits.encode())
_STATUS_RE = re.compile(rb"HTTP/1\.[01] ([0-9]{3})(?: [^\r\n]*)?")


class _Malformed(Exception):
    """The pod's reply is not HTTP this client accepts."""


@dataclass(frozen=True)
class Entry:
    """One row of a listing: a path relative to the listed directory, with `/` separators."""

    name: str
    size: int
    is_dir: bool


class SandboxdFileError(sandboxd.SandboxdError):
    """A file call failed. `status` is the HTTP status when there was one."""

    def __init__(self, message: str, status: int = 0):
        super().__init__(f"sandboxd files: {message}")
        self.status = status


class TooLarge(SandboxdFileError):
    """A file or listing is larger than the caller allowed."""


def check_path(path: str) -> str:
    """The path, if it is a plain relative path. Raises ValueError otherwise.

    sandboxd confines every path to its root anyway; this keeps the dispatcher from ever
    asking for an absolute path, an empty component or a `..`.
    """
    parts = path.split("/")
    if not path or any(p in ("", ".", "..") for p in parts) or "\0" in path or "\\" in path:
        raise ValueError(f"not a plain relative path: {path!r}")
    try:
        path.encode()
    except UnicodeEncodeError:
        raise ValueError(f"not valid UTF-8: {path!r}") from None
    return path


def _target(path: str, query: dict[str, str] | None) -> str:
    target = f"/v1/files/{urllib.parse.quote(check_path(path), safe='/')}"
    return f"{target}?{urllib.parse.urlencode(query)}" if query else target


def _readline(fp) -> bytes:
    """One CRLF-terminated line, without its CRLF."""
    line = fp.readline(MAX_LINE_BYTES + 1)
    if len(line) > MAX_LINE_BYTES or not line.endswith(b"\r\n"):
        raise _Malformed("a line that is too long or never ends")
    return line[:-2]


def _status(fp) -> int:
    match = _STATUS_RE.fullmatch(_readline(fp))
    if not match:
        raise _Malformed("not an HTTP/1.x status line")
    return int(match.group(1))


def _headers(fp) -> dict[str, list[str]]:
    """Header fields up to the blank line, by lowercased name. Folded lines are refused."""
    fields: dict[str, list[str]] = {}
    for _ in range(MAX_HEADER_LINES):
        line = _readline(fp)
        if not line:
            return fields
        name, sep, value = line.partition(b":")
        if not sep or not name or name != name.strip():
            raise _Malformed("a malformed header line")  # a folded line starts with whitespace
        fields.setdefault(name.decode("latin-1").lower(), []).append(value.strip().decode("latin-1"))
    raise _Malformed("too many header lines")


def _exactly(fp, n: int) -> bytes:
    data = fp.read(n)
    if len(data) < n:
        raise _Malformed(f"connection closed {n - len(data)} bytes early")
    return data


def _framing(headers: dict[str, list[str]]) -> tuple[bool, int | None]:
    """(chunked, length): one Transfer-Encoding of exactly `chunked`, or one plain-digit
    Content-Length, or neither (the body runs to the end of the connection)."""
    encodings = headers.get("transfer-encoding", [])
    lengths = headers.get("content-length", [])
    if encodings:
        if [e.lower() for e in encodings] != ["chunked"] or lengths:
            raise _Malformed("an unsupported Transfer-Encoding")
        return True, None
    if not lengths:
        return False, None
    if len(set(lengths)) != 1 or not lengths[0].isdigit() or not lengths[0].isascii():
        raise _Malformed("a malformed Content-Length")
    return False, int(lengths[0])


def _body(fp, headers: dict[str, list[str]], limit: int, what: str) -> bytes:
    """The body, refused past `limit` bytes."""
    chunked, length = _framing(headers)
    if not chunked:
        if length is not None:
            if length > limit:
                raise TooLarge(f"{what}: larger than {limit} bytes")
            return _exactly(fp, length)
        data = fp.read(limit + 1)  # no length: the body runs to the end of the connection
        if len(data) > limit:
            raise TooLarge(f"{what}: larger than {limit} bytes")
        return data
    out = bytearray()
    while True:
        size = _readline(fp).split(b";", 1)[0].strip()
        if not size or not set(size) <= _HEX:
            raise _Malformed("a malformed chunk size")
        n = int(size, 16)
        if n == 0:
            for _ in range(MAX_HEADER_LINES):
                if not _readline(fp):
                    return bytes(out)
            raise _Malformed("too many trailer lines")
        if len(out) + n > limit:
            raise TooLarge(f"{what}: larger than {limit} bytes")
        out += _exactly(fp, n)
        if _exactly(fp, 2) != b"\r\n":
            raise _Malformed("a chunk is not followed by a line break")


def _call(
    method: str, pod_ip: str, path: str, query=None, data: bytes | None = None, limit: int = 0
) -> tuple[int, bytes]:
    """(status, body) for one authenticated request. The body is read only for a 200, up
    to `limit` bytes. Raises SandboxdFileError for anything that goes wrong talking to
    the pod, and ValueError for a bad path or limit, which is the caller's bug."""
    what = f"{method} {path}"
    target = _target(path, query)
    if limit < 0:
        raise ValueError(f"a negative limit: {limit}")
    started = time.monotonic()
    timed_out = threading.Event()
    timer = sock = fp = None
    try:
        token = sandboxd.TOKEN_PATH.read_text().strip()
        if any(c in token for c in "\r\n"):
            raise _Malformed("the sandboxd token spans lines")
        host = f"[{pod_ip}]" if ":" in pod_ip else pod_ip
        body = data or b""
        request = (
            f"{method} {target} HTTP/1.1\r\nHost: {host}:{PORT}\r\nAuthorization: Bearer {token}\r\n"
            f"Content-Length: {len(body)}\r\nConnection: close\r\n"
            + ("Content-Type: application/octet-stream\r\n" if data is not None else "")
            + "\r\n"
        ).encode()
        sock = socket.create_connection((pod_ip, PORT), timeout=TIMEOUT_S)  # bounded on its own

        def cut() -> None:
            timed_out.set()
            with contextlib.suppress(OSError):  # already closed
                sock.shutdown(socket.SHUT_RDWR)

        timer = threading.Timer(max(0.0, started + TIMEOUT_S - time.monotonic()), cut)
        timer.daemon = True
        timer.start()
        sock.sendall(request + body)
        fp = sock.makefile("rb")
        status = _status(fp)
        headers = _headers(fp)
        payload = _body(fp, headers, limit, what) if status == 200 else b""
        if timed_out.is_set():  # a cut connection can read as a clean end of the body
            raise SandboxdFileError(f"{what}: did not finish within {TIMEOUT_S}s")
        return status, payload
    except SandboxdFileError:
        raise
    except Exception as exc:
        # Whatever the pod provokes stops here as a SandboxdFileError.
        if timed_out.is_set():
            raise SandboxdFileError(f"{what}: did not finish within {TIMEOUT_S}s") from None
        raise SandboxdFileError(f"{what}: {type(exc).__name__}: {exc}"[:500]) from None
    finally:
        if timer is not None:
            timer.cancel()
        for closable in (fp, sock):
            if closable is not None:
                with contextlib.suppress(OSError):
                    closable.close()


def _expect(status: int, wanted: int, what: str) -> None:
    """An unexpected status is an error carrying the status, never the pod's message."""
    if status != wanted:
        raise SandboxdFileError(f"{what}: HTTP {status}, expected {wanted}", status=status)


def write_file(pod_ip: str, path: str, data: bytes) -> None:
    """Create or replace the file at `path`. sandboxd writes it atomically (temporary file
    and rename) and creates missing parent directories."""
    status, _ = _call("PUT", pod_ip, path, data=data)
    _expect(status, 204, f"PUT {path}")


def list_files(pod_ip: str, path: str) -> list[Entry] | None:
    """Everything under the directory `path`, recursively, directories before their
    contents. None when `path` does not exist, so "wrote nothing" is not an error."""
    what = f"listing {path}"
    status, raw = _call("GET", pod_ip, path, {"type": "directory", "recursive": "true"}, limit=MAX_LISTING_BYTES)
    if status == 404:
        return None
    _expect(status, 200, what)
    try:
        listing = json.loads(raw)
    except (ValueError, RecursionError):
        raise SandboxdFileError(f"{what}: not JSON") from None
    rows = listing.get("entries") if isinstance(listing, dict) else None
    if not isinstance(rows, list):
        raise SandboxdFileError(f"{what}: no entries list")
    entries = []
    for row in rows:
        name, size, kind = (row.get(k) for k in ("name", "size", "type")) if isinstance(row, dict) else (0, 0, 0)
        try:
            check_path(name if isinstance(name, str) else "")
        except ValueError:
            raise SandboxdFileError(f"{what}: an entry is not a plain relative path") from None
        if isinstance(size, bool) or not isinstance(size, int) or size < 0 or kind not in ("file", "directory"):
            raise SandboxdFileError(f"{what}: a malformed entry")
        entries.append(Entry(name=name, size=size, is_dir=kind == "directory"))
    return entries


def read_file(pod_ip: str, path: str, max_bytes: int) -> bytes:
    """The bytes of the file at `path`. Raises TooLarge past `max_bytes`, whatever the
    listing said its size was: the pod can change a file between the two calls."""
    status, data = _call("GET", pod_ip, path, {"type": "file"}, limit=max_bytes)
    _expect(status, 200, f"GET {path}")
    return data
