"""A streaming multipart/form-data reader for /run, so each part is capped while it is read.

/run takes either a JSON body or a multipart body: the JSON request as a part named
`request`, then one part named `file` per input file. The standard library has no
streaming parser (cgi is gone in 3.13; email.parser wants the whole body in memory), and
the caps cannot be applied up front: they come from the manifest, which the request part
names, so the request part is read and authorized before any file is. This reads one
part at a time from the socket and refuses a part the moment it passes its cap.

Deliberately narrow: no preamble, no nested multipart, no transfer encodings. Our own
action and curl -F send none of those.
"""

from __future__ import annotations

import email.message
import time

READ_CHUNK_BYTES = 64 * 1024
# A part's headers: Content-Disposition and perhaps a Content-Type.
MAX_HEADER_BYTES = 8 * 1024


class MultipartError(ValueError):
    """The body is not the multipart this endpoint accepts."""


class TooLarge(MultipartError):
    """A part, or the parts together, passed the cap they were read under."""


def _param(message: email.message.Message, read):
    """A header parameter. The email package raises TypeError on some malformed RFC 2231
    parameters (`a*=…; a*0=…`); any such failure is a malformed body, not a crash."""
    try:
        return read(message)
    except Exception:
        raise MultipartError("a malformed header parameter") from None


def boundary_of(content_type: str) -> bytes | None:
    """The boundary of a multipart/form-data Content-Type, or None for any other type."""
    message = email.message.Message()
    message["content-type"] = content_type
    if _param(message, email.message.Message.get_content_type) != "multipart/form-data":
        return None
    boundary = _param(message, lambda m: m.get_param("boundary"))
    if not isinstance(boundary, str) or not 0 < len(boundary) <= 70:
        raise MultipartError("multipart/form-data needs a boundary of 1 to 70 characters")
    return boundary.encode("latin-1", errors="replace")


class Reader:
    """Parts of one body: next_part() for a part's headers, then read_body() for its bytes.

    Reads at most `length` bytes (the request's Content-Length) from `stream`, never more,
    so a keep-alive connection's next request is never consumed, and starts no read after
    `deadline` (monotonic): the socket timeout is per read, so a client trickling bytes
    could otherwise hold the handler thread for as long as it liked. A read started just
    before the deadline can still take up to one socket timeout.
    """

    def __init__(self, stream, length: int, boundary: bytes, deadline: float):
        self._stream = stream
        self._left = length
        self._deadline = deadline
        self._delimiter = b"\r\n--" + boundary
        # The first delimiter has no CRLF in front of it; supplying one lets every
        # delimiter be found the same way.
        self._buf = bytearray(b"\r\n")
        self._open = False
        self._done = False

    @property
    def remaining(self) -> int:
        """Bytes of the body not yet read from the socket."""
        return self._left

    def _fill(self) -> bool:
        """Read more of the body into the buffer. False once all of it has been read."""
        if self._left <= 0:
            return False
        if time.monotonic() > self._deadline:
            raise MultipartError("the body was not received in time")
        # read1: what has arrived, up to the chunk size. read() would wait for the whole
        # chunk, stalling on a body that is already complete in the socket buffer.
        chunk = self._stream.read1(min(READ_CHUNK_BYTES, self._left))
        if not chunk:
            raise MultipartError("the body ended before its Content-Length")
        self._left -= len(chunk)
        self._buf += chunk
        return True

    def _need(self, n: int) -> None:
        while len(self._buf) < n:
            if not self._fill():
                raise MultipartError("the body ended inside a multipart delimiter")

    def next_part(self) -> email.message.Message | None:
        """The next part's headers, or None after the closing delimiter."""
        if self._done:
            return None
        if self._open:
            raise MultipartError("the previous part was not read")
        self._need(len(self._delimiter) + 2)
        if not self._buf.startswith(self._delimiter):
            raise MultipartError("expected a multipart delimiter")
        del self._buf[: len(self._delimiter)]
        if self._buf.startswith(b"--"):
            self._done = True
            del self._buf[:2]
            return None
        if not self._buf.startswith(b"\r\n"):
            raise MultipartError("a multipart delimiter is not followed by a line break")
        del self._buf[:2]
        while (end := self._buf.find(b"\r\n\r\n")) < 0:
            # + 3: room for a terminator that has only partly arrived after a full block.
            if len(self._buf) > MAX_HEADER_BYTES + 3 or not self._fill():
                raise MultipartError("a part's headers are too long or never end")
        if end > MAX_HEADER_BYTES:
            raise MultipartError("a part's headers are too long")
        headers = email.message.Message()
        for line in bytes(self._buf[:end]).decode("utf-8", errors="replace").split("\r\n"):
            name, sep, value = line.partition(":")
            if not sep:
                raise MultipartError("a part's header line has no colon")
            headers[name.strip()] = value.strip()
        del self._buf[: end + 4]
        self._open = True
        return headers

    def read_body(self, limit: int) -> bytes:
        """The current part's bytes. Raises TooLarge as soon as more than `limit` arrive."""
        if not self._open:
            raise MultipartError("no part is open")
        out = bytearray()
        keep = len(self._delimiter) - 1  # a delimiter may straddle two reads
        while True:
            at = self._buf.find(self._delimiter)
            take = at if at >= 0 else max(0, len(self._buf) - keep)
            if len(out) + take > limit:
                raise TooLarge(f"a part is larger than {limit} bytes")
            out += self._buf[:take]
            del self._buf[:take]
            if at >= 0:
                self._open = False
                return bytes(out)
            if not self._fill():
                raise MultipartError("the body ended inside a part")

    def finish(self) -> None:
        """After the closing delimiter: the body must end there, or with one CRLF. A body
        that is cut short of its Content-Length, or carries anything more, is refused."""
        if not self._done:
            raise MultipartError("the body has no closing delimiter")
        if self._left > 2:
            raise MultipartError("unexpected bytes after the closing delimiter")
        self._need(len(self._buf) + self._left)
        if bytes(self._buf) not in (b"", b"\r\n"):
            raise MultipartError("unexpected bytes after the closing delimiter")

    def discard(self) -> bool:
        """Read and drop what is left of the body, so an early answer still reaches a
        client that sends its whole body before reading the response. False when it
        could not (the client stopped sending, or the deadline passed): the connection
        then has unread bytes on it and must be closed after the answer."""
        self._buf.clear()
        try:
            while self._left > 0:
                if time.monotonic() > self._deadline:
                    return False
                chunk = self._stream.read1(min(READ_CHUNK_BYTES, self._left))
                if not chunk:
                    return False
                self._left -= len(chunk)
        except OSError:
            return False
        return True


def form_field(headers: email.message.Message) -> tuple[str, str | None]:
    """(name, filename) from a part's Content-Disposition. Raises MultipartError."""
    if _param(headers, email.message.Message.get_content_disposition) != "form-data":
        raise MultipartError("each part needs Content-Disposition: form-data")
    name = _param(headers, lambda m: m.get_param("name", header="content-disposition"))
    filename = _param(headers, email.message.Message.get_filename)
    if not isinstance(name, str) or not name:
        raise MultipartError("each part needs a name")
    return name, filename
