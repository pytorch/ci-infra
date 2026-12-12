"""Tests for the dispatcher's sandboxd file client (sandboxd_files.py).

Driven against a fake of sandboxd's REST file API on loopback, shaped after
spec/filesystem/v1/filesystem.yaml at v1.0.10: PUT writes a file and answers 204, GET on a
directory answers a JSON listing, GET on a file answers its bytes, errors carry
{"code", "message"}.
"""

import io
import json
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
import sandboxd
import sandboxd_files
import yaml

NETWORK_POLICY = Path(__file__).resolve().parent.parent / "kubernetes" / "base" / "networkpolicy.yaml"


class _Server(ThreadingHTTPServer):
    address_family = __import__("socket").AF_INET6
    daemon_threads = True


@pytest.fixture
def fake(monkeypatch, tmp_path):
    """A sandboxd file API on [::1]. `state["files"]` maps a root-relative path to bytes;
    `state["override"]` replaces the next answer with (status, headers, body)."""
    state = {"files": {}, "requests": [], "override": None, "trickle": False}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _answer(self, code, body=b"", content_type="application/json", headers=None):
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            if state.get("chunked"):
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                for i in range(0, len(body), 7):
                    piece = body[i : i + 7]
                    self.wfile.write(f"{len(piece):x}\r\n".encode() + piece + b"\r\n")
                self.wfile.write(b"0\r\n\r\n")
                return
            self.send_header("Content-Length", str(len(body)))
            for key, value in (headers or {}).items():
                self.send_header(key, value)
            self.end_headers()
            if state["trickle"]:
                for byte in body:
                    self.wfile.write(bytes([byte]))
                    self.wfile.flush()
                    time.sleep(0.05)
            else:
                self.wfile.write(body)

        def _error(self, code, name):
            self._answer(code, json.dumps({"code": name, "message": "secret /path detail"}).encode())

        def _route(self):
            url = urllib.parse.urlsplit(self.path)
            state["requests"].append(
                {
                    "method": self.command,
                    "path": url.path,
                    "query": urllib.parse.parse_qs(url.query),
                    "auth": self.headers.get("Authorization"),
                }
            )
            if self.headers.get("Authorization") != "Bearer s3cret":
                self._error(401, "UNAUTHENTICATED")
                return None
            if state.get("raw"):
                self.wfile.write(state.pop("raw"))
                self.close_connection = True
                return None
            if state.get("raw_trickle"):
                fast, slow = state.pop("raw_trickle")
                self.wfile.write(fast)
                for byte in slow:
                    self.wfile.write(bytes([byte]))
                    self.wfile.flush()
                    time.sleep(0.05)
                self.close_connection = True
                return None
            if state["override"]:
                code, headers, body = state.pop("override")
                state["override"] = None
                self._answer(code, body, headers=headers)
                return None
            assert url.path.startswith("/v1/files/")
            return urllib.parse.unquote(url.path[len("/v1/files/") :]), urllib.parse.parse_qs(url.query)

        def do_PUT(self):
            routed = self._route()
            if routed:
                path, _ = routed
                state["files"][path] = self.rfile.read(int(self.headers["Content-Length"]))
                self._answer(204)

        def do_GET(self):
            routed = self._route()
            if not routed:
                return
            path, query = routed
            if path in state["files"]:
                self._answer(200, state["files"][path], "application/octet-stream")
                return
            below = sorted(p[len(path) + 1 :] for p in state["files"] if p.startswith(path + "/"))
            if not below:
                self._error(404, "NOT_FOUND")
                return
            entries, seen = [], set()
            for rel in below:
                parts = rel.split("/")
                for depth in range(1, len(parts)):
                    directory = "/".join(parts[:depth])
                    if directory not in seen:
                        seen.add(directory)
                        entries.append({"name": directory, "size": 4096, "type": "directory"})
                entries.append({"name": rel, "size": len(state["files"][f"{path}/{rel}"]), "type": "file"})
            assert query.get("recursive") == ["true"]
            assert query.get("type") == ["directory"]
            self._answer(200, json.dumps({"path": "/" + path, "entries": entries}).encode())

    server = _Server(("::1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    token = tmp_path / "token"
    token.write_text("s3cret\n")
    monkeypatch.setattr(sandboxd_files, "PORT", server.server_address[1])
    monkeypatch.setattr(sandboxd, "TOKEN_PATH", token)
    yield state
    server.shutdown()


def test_a_written_file_reads_back_and_the_token_is_sent(fake):
    sandboxd_files.write_file("::1", "inputs/pr-diff.txt", b"\x00binary\xff")
    assert fake["files"] == {"inputs/pr-diff.txt": b"\x00binary\xff"}
    assert sandboxd_files.read_file("::1", "inputs/pr-diff.txt", 100) == b"\x00binary\xff"
    assert {r["auth"] for r in fake["requests"]} == {"Bearer s3cret"}, "the token file's whitespace must be stripped"
    assert fake["requests"][-1]["query"] == {"type": ["file"]}, "a read must refuse a directory rather than list it"


def test_a_listing_is_recursive_with_directories_before_their_contents(fake):
    fake["files"] = {"outputs/a.json": b"{}", "outputs/sub/b.txt": b"bb"}
    assert sandboxd_files.list_files("::1", "outputs") == [
        sandboxd_files.Entry("a.json", 2, False),
        sandboxd_files.Entry("sub", 4096, True),
        sandboxd_files.Entry("sub/b.txt", 2, False),
    ]


def test_a_backslash_in_a_listed_name_is_kept_not_fatal(fake):
    """Linux allows a backslash in a name and sandboxd lists it unchanged; one such
    entry must not fail the whole listing, so callers can skip and report it."""
    fake["files"] = {"outputs/ok.txt": b"ok", "outputs/a\\b.txt": b"x"}
    assert sandboxd_files.list_files("::1", "outputs") == [
        sandboxd_files.Entry("a\\b.txt", 1, False),
        sandboxd_files.Entry("ok.txt", 2, False),
    ]


def test_a_missing_directory_lists_as_none_not_an_error(fake):
    """A task that wrote no outputs has no outputs directory; that is an answer."""
    assert sandboxd_files.list_files("::1", "outputs") is None


def test_a_file_past_the_cap_is_refused_whatever_its_listed_size(fake):
    fake["files"] = {"outputs/big": b"x" * 11}
    assert sandboxd_files.read_file("::1", "outputs/big", 11) == b"x" * 11
    with pytest.raises(sandboxd_files.TooLarge, match="larger than 10 bytes"):
        sandboxd_files.read_file("::1", "outputs/big", 10)


def test_an_oversized_listing_is_refused(fake, monkeypatch):
    monkeypatch.setattr(sandboxd_files, "MAX_LISTING_BYTES", 10)
    fake["files"] = {"outputs/a": b"a"}
    with pytest.raises(sandboxd_files.TooLarge):
        sandboxd_files.list_files("::1", "outputs")


def test_an_error_reports_the_status_but_never_reads_the_pods_message(fake):
    fake["override"] = (403, {}, json.dumps({"code": "PERMISSION_DENIED", "message": "/etc/x"}).encode())
    with pytest.raises(sandboxd.SandboxdError) as exc:
        sandboxd_files.write_file("::1", "inputs/a", b"a")
    assert exc.value.status == 403
    assert "HTTP 403, expected 204" in str(exc.value)
    assert "/etc/x" not in str(exc.value)


def test_an_error_body_is_not_read_so_its_framing_cannot_hurt(fake):
    """Error bodies are never read, so their framing cannot matter: a negative chunk size
    makes http.client read to EOF."""
    fake["raw"] = b"HTTP/1.1 500 X\r\nTransfer-Encoding: chunked\r\n\r\n-1\r\n" + b"x" * 1000
    with pytest.raises(sandboxd_files.SandboxdFileError, match="HTTP 500, expected 200"):
        sandboxd_files.read_file("::1", "outputs/a", 10)


def test_a_wrong_success_status_is_an_error(fake):
    fake["override"] = (200, {}, b"")
    with pytest.raises(sandboxd_files.SandboxdFileError, match="expected 204"):
        sandboxd_files.write_file("::1", "inputs/a", b"a")


@pytest.mark.parametrize("location", ["http://[::1]:1/v1/files/x", "http://["])
def test_a_redirect_is_refused_not_followed(fake, location):
    """A fake sandboxd must not be able to send the dispatcher, with the token, elsewhere,
    and a Location that does not even parse is the same refusal."""
    fake["override"] = (302, {"Location": location}, b"")
    with pytest.raises(sandboxd_files.SandboxdFileError, match="HTTP 302"):
        sandboxd_files.read_file("::1", "outputs/a", 10)
    assert len(fake["requests"]) == 1


@pytest.mark.parametrize("where", ["body", "headers", "unframed body"])
def test_a_trickling_pod_is_cut_off_at_the_deadline(fake, monkeypatch, where):
    """The socket timeout is per read and a trickle resets it; the deadline is wall clock.
    40 bytes at 50 ms each take 2 s, so finishing well under that proves the cut."""
    monkeypatch.setattr(sandboxd_files, "TIMEOUT_S", 0.3)
    if where == "body":
        fake["files"] = {"outputs/slow": b"x" * 40}
        fake["trickle"] = True
    elif where == "headers":
        fake["raw_trickle"] = (b"HTTP/1.1 200 OK\r\nX-Pad: ", b"y" * 40 + b"\r\n\r\n")
    else:  # no length: the cut reads as a clean end of the body, which must not pass
        fake["raw_trickle"] = (b"HTTP/1.0 200 OK\r\n\r\n", b"x" * 40)
    started = time.monotonic()
    with pytest.raises(sandboxd_files.SandboxdFileError, match=r"did not finish within 0\.3s"):
        sandboxd_files.read_file("::1", "outputs/slow", 100)
    assert time.monotonic() - started < 1.5


def test_a_chunked_listing_is_read(fake):
    """Go's net/http chunks any reply it has not buffered whole, so a long listing is."""
    fake["files"] = {"outputs/a": b"aa"}
    fake["chunked"] = True
    assert sandboxd_files.list_files("::1", "outputs") == [sandboxd_files.Entry("a", 2, False)]


def test_a_chunked_body_with_trailers_is_read(fake):
    fake["raw"] = b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n3;ext=1\r\nabc\r\n0\r\nX-T: 1\r\n\r\n"
    assert sandboxd_files.read_file("::1", "outputs/a", 3) == b"abc"


@pytest.mark.parametrize(
    "body",
    [
        b"-1\r\n" + b"x" * 100,  # negative size: http.client would read to EOF
        b"zz\r\nab\r\n0\r\n\r\n",  # not hex
        b"\r\n",  # empty size
        b"2\r\nabXX0\r\n\r\n",  # no CRLF after the chunk
        b"2\r\nab\r\n0\r\n" + b"X-T: 1\r\n" * 70 + b"\r\n",  # endless trailers
        b"5\r\nab",  # closed inside a chunk
        b"1" * 9000 + b"\r\n",  # a size line past the cap
    ],
)
def test_a_malformed_chunked_body_is_a_sandboxd_error(fake, body):
    fake["raw"] = b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n" + body
    with pytest.raises(sandboxd_files.SandboxdFileError) as exc:
        sandboxd_files.read_file("::1", "outputs/a", 1000)
    assert not isinstance(exc.value, sandboxd_files.TooLarge)


class _RecordingFile(io.BytesIO):
    def __init__(self, data):
        super().__init__(data)
        self.sizes = []
        self.line_sizes = []

    def read(self, n=-1):
        self.sizes.append(n)
        return super().read(n)

    def readline(self, n=-1):
        self.line_sizes.append(n)
        return super().readline(n)


CHUNKED = {"transfer-encoding": ["chunked"]}


def test_every_chunk_line_read_is_bounded():
    """An unbounded readline() on a line with no end would read until memory runs out."""
    fp = _RecordingFile(b"1" * 20000 + b"\r\n")
    with pytest.raises(sandboxd_files._Malformed):
        sandboxd_files._body(fp, CHUNKED, 1000, "GET outputs/a")
    assert fp.line_sizes
    assert all(0 < n <= sandboxd_files.MAX_LINE_BYTES + 1 for n in fp.line_sizes)


@pytest.mark.parametrize("size", [b"-1", b"+5", b"0x5", b" -0"])
def test_a_chunk_size_that_is_not_plain_hex_is_refused_before_any_read(size):
    """int(..., 16) accepts a sign and a 0x prefix; a negative size would become an
    unbounded read(-1), which no error afterwards could undo."""
    fp = _RecordingFile(size + b"\r\n" + b"x" * 100)
    with pytest.raises(sandboxd_files._Malformed, match="malformed chunk size"):
        sandboxd_files._body(fp, CHUNKED, 1000, "GET outputs/a")
    assert fp.sizes == []


def test_a_chunked_body_past_the_cap_is_refused_before_the_chunk_is_read(fake):
    fake["raw"] = b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n2\r\nab\r\n" + b"fffffff\r\n"
    with pytest.raises(sandboxd_files.TooLarge, match="larger than 10 bytes"):
        sandboxd_files.read_file("::1", "outputs/a", 10)


def test_a_declared_length_past_the_cap_is_refused_without_reading(fake):
    fake["raw"] = b"HTTP/1.1 200 OK\r\nContent-Length: 999999999\r\n\r\nabc"
    with pytest.raises(sandboxd_files.TooLarge, match="larger than 10 bytes"):
        sandboxd_files.read_file("::1", "outputs/a", 10)


@pytest.mark.parametrize(("size", "error"), [(10, None), (11, sandboxd_files.TooLarge)])
def test_a_body_without_a_length_runs_to_close_and_is_capped(fake, size, error):
    fake["raw"] = b"HTTP/1.0 200 OK\r\n\r\n" + b"z" * size
    if error is None:
        assert sandboxd_files.read_file("::1", "outputs/a", 10) == b"z" * size
    else:
        with pytest.raises(error):
            sandboxd_files.read_file("::1", "outputs/a", 10)


@pytest.mark.parametrize(
    "body",
    [
        b"not json",
        b"[]",
        b'{"entries": {}}',
        b'{"entries": ["a"]}',
        b'{"entries": [{"name": 1, "size": 1, "type": "file"}]}',
        b'{"entries": [{"name": "a", "size": true, "type": "file"}]}',
        b'{"entries": [{"name": "a", "size": -1, "type": "file"}]}',
        b'{"entries": [{"name": "a", "size": 1, "type": "symlink"}]}',
        b'{"entries": [{"name": "../x", "size": 1, "type": "file"}]}',
        b'{"entries": [{"name": "/x", "size": 1, "type": "file"}]}',
        b'{"entries": [{"name": "", "size": 1, "type": "file"}]}',
        b'{"entries": [{"name": "a\\u0000b", "size": 1, "type": "file"}]}',
        b'{"entries": [{"name": "\\ud800", "size": 1, "type": "file"}]}',
        b"[" * 100000 + b"]" * 100000,
    ],
)
def test_a_malformed_listing_is_an_error(fake, monkeypatch, body):
    """The pod can answer anything; garbage, including names a later read would refuse
    and nesting deep enough to overflow the parser, must be a clean SandboxdError."""
    monkeypatch.setattr(sandboxd_files, "MAX_LISTING_BYTES", 1024 * 1024)
    fake["override"] = (200, {}, body)
    with pytest.raises(sandboxd_files.SandboxdFileError, match="listing outputs"):
        sandboxd_files.list_files("::1", "outputs")


def test_a_listing_failure_other_than_404_propagates(fake):
    fake["override"] = (500, {}, b"{}")
    with pytest.raises(sandboxd_files.SandboxdFileError, match="HTTP 500"):
        sandboxd_files.list_files("::1", "outputs")


def test_an_unreachable_pod_is_a_sandboxd_error(fake, monkeypatch):
    monkeypatch.setattr(sandboxd_files, "PORT", 1)
    with pytest.raises(sandboxd.SandboxdError, match="PUT inputs/a"):
        sandboxd_files.write_file("::1", "inputs/a", b"a")


def test_a_connection_dropped_mid_body_is_a_sandboxd_error(fake):
    fake["raw"] = b"HTTP/1.1 200 OK\r\nContent-Length: 100\r\n\r\nshort"
    with pytest.raises(sandboxd_files.SandboxdFileError, match="closed 95 bytes early"):
        sandboxd_files.read_file("::1", "outputs/a", 1000)


@pytest.mark.parametrize(
    ("headers", "match"),
    [
        (b"Transfer-Encoding: gzip, chunked\r\n", "unsupported Transfer-Encoding"),
        (b"Transfer-Encoding: chunked\r\nTransfer-Encoding: chunked\r\n", "unsupported Transfer-Encoding"),
        (b"Transfer-Encoding: chunked\r\nContent-Length: 7\r\n", "unsupported Transfer-Encoding"),
        (b"Content-Length: 7\r\nContent-Length: 8\r\n", "malformed Content-Length"),
        (b"Content-Length: seven\r\n", "malformed Content-Length"),
        (b"Content-Length: -7\r\n", "malformed Content-Length"),
    ],
)
def test_framing_headers_are_read_strictly(fake, headers, match):
    """The body after them is complete and valid either way, so only the framing check
    can refuse it."""
    fake["raw"] = b"HTTP/1.1 200 OK\r\n" + headers + b"\r\n2\r\nab\r\n0\r\n\r\n"
    with pytest.raises(sandboxd_files.SandboxdFileError, match=match):
        sandboxd_files.read_file("::1", "outputs/a", 1000)


@pytest.mark.parametrize(
    ("reply", "match"),
    [
        (b"HTTP/2 200 OK\r\n\r\n", "status line"),
        (b"HTTP/1.1 2000 OK\r\n\r\n", "status line"),
        (b"HTTP/1.1 200 OK\r\nX-A: 1\r\n folded\r\n\r\n", "malformed header line"),
        (b"HTTP/1.1 200 OK\r\nNo colon\r\n\r\n", "malformed header line"),
        (b"HTTP/1.1 200 OK\r\nX-A : 1\r\n\r\n", "malformed header line"),
        (b"HTTP/1.1 200 OK\r\n: 1\r\n\r\n", "malformed header line"),
        (b"HTTP/1.1 200 OK\r\n" + b"X-A: 1\r\n" * 65 + b"\r\n", "too many header lines"),
        (b"HTTP/1.1 200 OK\r\nX-A: " + b"a" * 9000 + b"\r\n\r\n", "too long or never ends"),
        (b"HTTP/1.1 200 OK\nX-A: 1\n\n", "too long or never ends"),
        (b"HTTP/1.1 100 Continue\r\n\r\nHTTP/1.1 200 OK\r\n\r\n", "HTTP 100, expected 200"),
    ],
)
def test_a_malformed_status_line_or_header_block_is_refused(fake, reply, match):
    fake["raw"] = reply
    with pytest.raises(sandboxd_files.SandboxdFileError, match=match):
        sandboxd_files.read_file("::1", "outputs/a", 1000)


@pytest.mark.parametrize(("pad", "ok"), [(0, True), (1, False)])
def test_a_line_may_be_max_line_bytes_long_with_its_crlf_and_no_longer(pad, ok):
    line = b"x" * (sandboxd_files.MAX_LINE_BYTES - 2 + pad) + b"\r\n"
    fp = io.BytesIO(line + b"rest")
    if ok:
        assert sandboxd_files._readline(fp) == line[:-2]
    else:
        with pytest.raises(sandboxd_files._Malformed, match="too long"):
            sandboxd_files._readline(fp)


def test_a_token_spanning_lines_is_never_sent(fake, tmp_path, monkeypatch):
    """It would inject headers into the request."""
    bad = tmp_path / "token"
    bad.write_text("abc\r\nX-Evil: 1")
    monkeypatch.setattr(sandboxd, "TOKEN_PATH", bad)
    with pytest.raises(sandboxd_files.SandboxdFileError, match="spans lines"):
        sandboxd_files.write_file("::1", "inputs/a", b"a")
    assert fake["requests"] == []


def test_a_spaced_chunked_header_is_still_chunked(fake):
    """Coding names are case-insensitive and may carry spaces (RFC 9112)."""
    fake["raw"] = b"HTTP/1.1 200 OK\r\nTransfer-Encoding:  Chunked \r\n\r\n2\r\nab\r\n0\r\n\r\n"
    assert sandboxd_files.read_file("::1", "outputs/a", 1000) == b"ab"


def test_headers_the_email_package_chokes_on_are_plain_header_lines_here(fake):
    """The email package, which http.client parses headers with, raises TypeError on the
    first (RFC 2231 continuations) and RecursionError on the second (bare CRs). Here they
    are a header line and an over-long line."""
    fake["raw"] = b"HTTP/1.1 200 OK\r\nContent-Type: multipart/mixed; boundary*=utf-8''a; boundary*0=b\r\n"
    fake["raw"] += b"Content-Length: 0\r\n\r\n"
    assert sandboxd_files.read_file("::1", "outputs/a", 1000) == b""
    fake["raw"] = b"HTTP/1.1 200 OK\r\n" + b"Content-Type: message/rfc822\r\r" * 1200 + b"\r\n\r\n"
    with pytest.raises(sandboxd_files.SandboxdFileError, match="too long or never ends"):
        sandboxd_files.read_file("::1", "outputs/a", 1000)


def test_an_unreadable_token_is_a_sandboxd_error(fake, monkeypatch, tmp_path):
    bad = tmp_path / "bad-token"
    bad.write_bytes(b"\xff\xfe")
    monkeypatch.setattr(sandboxd, "TOKEN_PATH", bad)
    with pytest.raises(sandboxd_files.SandboxdFileError, match="UnicodeDecodeError"):
        sandboxd_files.write_file("::1", "inputs/a", b"a")


def test_a_negative_limit_is_refused_before_any_request(fake):
    with pytest.raises(ValueError, match="negative limit"):
        sandboxd_files.read_file("::1", "outputs/a", -2)
    assert fake["requests"] == []


def test_a_garbage_status_line_is_a_sandboxd_error(fake):
    fake["raw"] = b"NOT HTTP\r\n\r\n"
    with pytest.raises(sandboxd_files.SandboxdFileError, match="GET outputs/a"):
        sandboxd_files.read_file("::1", "outputs/a", 10)


@pytest.mark.parametrize("path", ["", "/etc/passwd", "a//b", "a/../b", "..", ".", "a/./b", "a\0b", "a/", "\ud800"])
def test_only_plain_relative_paths_are_requested(path):
    with pytest.raises(ValueError, match=r"not a plain relative path|not valid UTF-8"):
        sandboxd_files.check_path(path)


def test_paths_are_percent_encoded():
    assert sandboxd_files._target("inputs/a b#c", None) == "/v1/files/inputs/a%20b%23c"
    assert sandboxd_files._target("a", {"type": "file"}) == "/v1/files/a?type=file"


def _policy(name: str) -> dict:
    return next(d for d in yaml.safe_load_all(NETWORK_POLICY.read_text()) if d and d["metadata"]["name"] == name)


def _sandboxd_ports() -> list[dict]:
    return [{"protocol": "TCP", "port": sandboxd.PORT}, {"protocol": "TCP", "port": sandboxd_files.PORT}]


def test_task_pods_take_ingress_on_sandboxds_two_ports_from_the_dispatcher_alone():
    """The whole ingress side, compared exactly: :8080 missing makes every file call hang
    to its timeout, and any other rule or peer widens who can reach sandboxd."""
    spec = _policy("sandbox-task-ingress")["spec"]
    assert spec["podSelector"] == {"matchLabels": {"app": "sandbox-task"}}
    assert spec["policyTypes"] == ["Ingress"]
    assert spec["ingress"] == [
        {"from": [{"podSelector": {"matchLabels": {"app": "sandbox-dispatcher"}}}], "ports": _sandboxd_ports()}
    ]


def test_the_dispatcher_may_reach_dns_the_api_server_sandboxds_git_proxy_postrun_and_the_mcp_gateway_only():
    """The whole egress side: DNS, the API server, task pods on exactly sandboxd's two
    ports, git-proxy's contents server (:8081) for a pinned manifest (pinned.py), which
    serves only that, the post-run service (handoff.py), and the MCP gateway's admin port
    (mcp_gateway.py), where it registers MCP-granted tasks. Any other rule or peer is a
    new way out of the component that holds RBAC."""
    spec = _policy("sandbox-dispatcher-egress")["spec"]
    assert spec["podSelector"] == {"matchLabels": {"app": "sandbox-dispatcher"}}
    dns = [{"protocol": "UDP", "port": 53}, {"protocol": "TCP", "port": 53}]
    kube_system = {"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "kube-system"}}}
    assert spec["egress"] == [
        {"to": [kube_system], "ports": dns},
        {"to": [{"ipBlock": {"cidr": "__K8S_API_CIDR__"}}], "ports": [{"protocol": "TCP", "port": 443}]},
        {"to": [{"podSelector": {"matchLabels": {"app": "sandbox-task"}}}], "ports": _sandboxd_ports()},
        {"to": [{"podSelector": {"matchLabels": {"app": "git-proxy"}}}], "ports": [{"protocol": "TCP", "port": 8081}]},
        {
            "to": [{"podSelector": {"matchLabels": {"app": "sandbox-postrun"}}}],
            "ports": [{"protocol": "TCP", "port": 8080}],
        },
        {
            "to": [{"podSelector": {"matchLabels": {"app": "mcp-gateway"}}}],
            "ports": [{"protocol": "TCP", "port": 8081}],
        },
    ]


def test_only_the_dispatcher_may_reach_the_post_run_service():
    """It authenticates nothing, so this rule is what keeps anything else from writing
    under this cluster's prefix of the run-record bucket."""
    spec = _policy("postrun-ingress")["spec"]
    assert spec["podSelector"] == {"matchLabels": {"app": "sandbox-postrun"}}
    assert spec["ingress"] == [
        {
            "from": [{"podSelector": {"matchLabels": {"app": "sandbox-dispatcher"}}}],
            "ports": [{"protocol": "TCP", "port": 8080}],
        },
    ]


def test_the_post_run_service_may_reach_dns_and_https_only():
    spec = _policy("postrun-egress")["spec"]
    assert spec["podSelector"] == {"matchLabels": {"app": "sandbox-postrun"}}
    assert [rule["ports"] for rule in spec["egress"]] == [
        [{"protocol": "UDP", "port": 53}, {"protocol": "TCP", "port": 53}],
        [{"protocol": "TCP", "port": 443}],
    ]
