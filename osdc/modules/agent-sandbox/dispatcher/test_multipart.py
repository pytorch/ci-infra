"""Tests for the streaming multipart reader (multipart.py)."""

import io
import time

import multipart
import pytest

LATER = time.monotonic() + 3600

BOUNDARY = b"XyZ"


def body(*parts: tuple[str, bytes], filename: str | None = None, epilogue: bytes = b"\r\n") -> bytes:
    out = b""
    for name, data in parts:
        disposition = f'form-data; name="{name}"'
        if name == "file":
            disposition += f'; filename="{filename or "a.txt"}"'
        out += b"--" + BOUNDARY + b"\r\nContent-Disposition: " + disposition.encode() + b"\r\n\r\n" + data + b"\r\n"
    return out + b"--" + BOUNDARY + b"--" + epilogue


class Trickle(io.BytesIO):
    """A socket that hands over at most `step` bytes per read, so a delimiter straddles
    reads at every possible offset."""

    def __init__(self, data, step):
        super().__init__(data)
        self.step = step

    def read1(self, n=-1):
        return super().read1(min(n, self.step))


def reader(data: bytes, step: int = 1 << 20, length: int | None = None) -> multipart.Reader:
    return multipart.Reader(Trickle(data, step), len(data) if length is None else length, BOUNDARY, LATER)


@pytest.mark.parametrize("step", [1, 2, 3, 5, 7, 64])
def test_parts_read_back_whatever_the_read_size(step):
    data = body(("request", b'{"task": "x"}'), ("file", b"line\r\n--Xy\r\n--X\r\n-"))
    r = reader(data, step)
    assert multipart.form_field(r.next_part()) == ("request", None)
    assert r.read_body(100) == b'{"task": "x"}'
    assert multipart.form_field(r.next_part()) == ("file", "a.txt")
    assert r.read_body(100) == b"line\r\n--Xy\r\n--X\r\n-"
    assert r.next_part() is None
    assert r.next_part() is None


def test_a_part_at_its_limit_passes_and_one_byte_over_is_refused():
    data = body(("file", b"x" * 10))
    r = reader(data)
    r.next_part()
    assert r.read_body(10) == b"x" * 10
    r = reader(data)
    r.next_part()
    with pytest.raises(multipart.TooLarge, match="larger than 9 bytes"):
        r.read_body(9)


def test_an_oversized_part_is_refused_before_the_rest_of_it_is_read():
    data = body(("file", b"x" * 1000))
    stream = Trickle(data, 16)
    r = multipart.Reader(stream, len(data), BOUNDARY, LATER)
    r.next_part()
    with pytest.raises(multipart.TooLarge):
        r.read_body(10)
    assert stream.tell() < 100


def test_nothing_past_the_content_length_is_read():
    """The next request on a keep-alive connection must stay unread."""
    data = body(("request", b"{}"))
    stream = io.BytesIO(data + b"GET /healthz HTTP/1.1\r\n\r\n")
    r = multipart.Reader(stream, len(data), BOUNDARY, LATER)
    r.next_part()
    r.read_body(10)
    assert r.next_part() is None
    r.finish()
    assert stream.read() == b"GET /healthz HTTP/1.1\r\n\r\n"


def test_discard_drops_the_rest_and_survives_a_dead_client():
    data = body(("file", b"x" * 1000))
    stream = Trickle(data + b"NEXT REQUEST", 100)
    r = multipart.Reader(stream, len(data), BOUNDARY, LATER)
    r.next_part()
    assert r.remaining > 0, "something is left to drain"
    assert r.discard() is True
    assert r.remaining == 0
    assert r._buf == b"", "what was buffered is dropped too"
    assert stream.read() == b"NEXT REQUEST", "and nothing past the Content-Length is taken"
    with pytest.raises(multipart.MultipartError):
        r.read_body(10)  # the buffer was dropped with the rest of the part

    class Dead(io.BytesIO):
        def read1(self, n=-1):
            raise TimeoutError

    assert multipart.Reader(Dead(), 10, BOUNDARY, LATER).discard() is False
    short = multipart.Reader(io.BytesIO(b"ab"), 10, BOUNDARY, LATER)
    assert short.discard() is False, "a client that hangs up early ends the discard"
    assert short.remaining == 8
    late = multipart.Reader(io.BytesIO(b"x" * 10), 10, BOUNDARY, time.monotonic() - 1)
    assert late.discard() is False, "nor does draining outlive the deadline"
    assert late.remaining == 10


def test_a_body_not_received_by_the_deadline_is_refused():
    r = multipart.Reader(io.BytesIO(body(("request", b"{}"))), 200, BOUNDARY, time.monotonic() - 1)
    with pytest.raises(multipart.MultipartError, match="not received in time"):
        r.next_part()


@pytest.mark.parametrize("epilogue", [b"", b"\r\n"])
def test_the_body_may_end_at_the_closing_delimiter_or_one_crlf_after_it(epilogue):
    r = reader(body(("request", b"{}"), epilogue=epilogue))
    r.next_part()
    r.read_body(10)
    assert r.next_part() is None
    r.finish()


@pytest.mark.parametrize(
    ("data", "length"),
    [
        (body(("request", b"{}"), epilogue=b"garbage"), None),
        (body(("request", b"{}"), epilogue=b"\r\n\r\n"), None),
        (body(("request", b"{}"), epilogue=b""), 200),  # declared more than was sent
        (body(("request", b"{}"), epilogue=b""), len(body(("request", b"{}"), epilogue=b"")) + 1),
        (body(("request", b"{}"), epilogue=b""), len(body(("request", b"{}"), epilogue=b"")) + 2),
    ],
)
def test_anything_but_a_clean_end_after_the_closing_delimiter_is_refused(data, length):
    r = reader(data, length=length)
    r.next_part()
    r.read_body(10)
    assert r.next_part() is None
    with pytest.raises(multipart.MultipartError):
        r.finish()


def test_finish_needs_the_closing_delimiter():
    r = reader(body(("request", b"{}")))
    with pytest.raises(multipart.MultipartError, match="no closing delimiter"):
        r.finish()


@pytest.mark.parametrize(
    ("data", "length", "match"),
    [
        (b"preamble\r\n" + body(("request", b"{}")), None, "expected a multipart delimiter"),
        (b"--XyZ", None, "ended inside a multipart delimiter"),
        (b"--XyZ!!", None, "not followed by a line break"),
        (b"--XyZ\r\nContent-Disposition: form-data", None, "headers are too long or never end"),
        (b"--XyZ\r\nNo colon here\r\n\r\n", None, "has no colon"),
        (b"--XyZ\r\nX: " + b"a" * 9000 + b"\r\n\r\n", None, "headers are too long"),
        (body(("request", b"{}"))[:40], 1000, "ended before its Content-Length"),
    ],
)
def test_a_malformed_body_is_a_multipart_error(data, length, match):
    def read_all(r):
        while r.next_part() is not None:
            r.read_body(100)

    with pytest.raises(multipart.MultipartError, match=match):
        read_all(reader(data, length=length))


def test_an_unterminated_header_block_is_refused_without_reading_the_rest():
    data = b"--XyZ\r\nX: " + b"a" * 100_000
    stream = Trickle(data, 512)
    r = multipart.Reader(stream, len(data), BOUNDARY, LATER)
    with pytest.raises(multipart.MultipartError, match="too long"):
        r.next_part()
    assert stream.tell() < multipart.MAX_HEADER_BYTES + 1024


def test_headers_that_end_just_past_the_cap_are_refused():
    """The header block arrives in one read, so the in-loop length check never runs."""
    data = b"--XyZ\r\nX: " + b"a" * 8200 + b"\r\n\r\nbody\r\n--XyZ--"
    with pytest.raises(multipart.MultipartError, match="headers are too long"):
        reader(data).next_part()


@pytest.mark.parametrize("step", [1, 1 << 20])
def test_a_header_block_of_exactly_the_cap_passes_however_it_arrives(step):
    """The terminator arriving a byte at a time must not push a full block over the cap."""
    prefix = b'Content-Disposition: form-data; name="file"; filename="a"\r\nX: '
    block = prefix + b"a" * (multipart.MAX_HEADER_BYTES - len(prefix))
    assert len(block) == multipart.MAX_HEADER_BYTES
    data = b"--XyZ\r\n" + block + b"\r\n\r\nbody\r\n--XyZ--"
    r = reader(data, step)
    assert multipart.form_field(r.next_part()) == ("file", "a")
    assert r.read_body(10) == b"body"
    with pytest.raises(multipart.MultipartError, match="too long"):
        reader(data.replace(b"X: ", b"X: a"), step).next_part()


def test_a_part_cut_off_by_the_end_of_the_body_is_an_error():
    data = b'--XyZ\r\nContent-Disposition: form-data; name="file"; filename="a"\r\n\r\nabc'
    r = reader(data)
    r.next_part()
    with pytest.raises(multipart.MultipartError, match="ended inside a part"):
        r.read_body(100)


def test_parts_must_be_read_in_order():
    r = reader(body(("request", b"{}"), ("file", b"x")))
    with pytest.raises(multipart.MultipartError, match="no part is open"):
        r.read_body(10)
    r.next_part()
    with pytest.raises(multipart.MultipartError, match="previous part was not read"):
        r.next_part()


@pytest.mark.parametrize(
    ("content_type", "expected"),
    [
        ("application/json", None),
        ("", None),
        ("multipart/form-data; boundary=XyZ", b"XyZ"),
        ('multipart/form-data; boundary="a b"', b"a b"),
    ],
)
def test_the_boundary_comes_from_a_multipart_content_type_only(content_type, expected):
    assert multipart.boundary_of(content_type) == expected


@pytest.mark.parametrize(
    "content_type",
    [
        "multipart/form-data",
        "multipart/form-data; boundary=" + "b" * 71,
        "multipart/form-data; boundary*=utf-8''a; boundary*0=b",  # TypeError in the email package
    ],
)
def test_a_multipart_type_without_a_usable_boundary_is_refused(content_type):
    with pytest.raises(multipart.MultipartError, match=r"boundary|malformed header parameter"):
        multipart.boundary_of(content_type)


@pytest.mark.parametrize(
    ("disposition", "match"),
    [
        ("attachment; name=x", "form-data"),
        ("form-data", "needs a name"),
        ('form-data; name=""', "needs a name"),
        ("form-data; name=file; filename*=utf-8''a; filename*0=b", "malformed header parameter"),
    ],
)
def test_a_part_needs_a_form_data_name(disposition, match):
    data = b"--XyZ\r\nContent-Disposition: " + disposition.encode() + b"\r\n\r\nx\r\n--XyZ--"
    with pytest.raises(multipart.MultipartError, match=match):
        multipart.form_field(reader(data).next_part())
