"""Tests for goc_http.py and goc_wire.py: real git clients over TLS, and hostile requests byte by byte."""

from __future__ import annotations

import contextlib
import gzip
import http.client
import logging
import socket
import socketserver
import ssl
import threading
import time

import goc_backend
import goc_wire
import pytest
from goc_config import GENERATION_HEADER
from goc_git import run_git
from goc_http import ClientApp, ClientHandler
from goc_wire import Handler, Server
from test_goc_backend import NAME, Replica, children, noise, wait_until

OID = "a" * 40
DISCOVERY = "/v1/git/pt.git/info/refs?service=git-upload-pack"
UPLOAD_PACK = "/v1/git/pt.git/git-upload-pack"
RPC = "Content-Type: application/x-git-upload-pack-request"
MAX_BODY = 200_000


class Lookups:
    def lookup(self, repo_id: str, oid: str, profile: str) -> dict:
        if repo_id == "broken":
            raise ValueError("a bug")
        return {"repoId": repo_id, "oid": oid, "profile": profile}


class Site:
    """A replica's client port."""

    def __init__(self, replica: Replica, connections: int = 100):
        self.replica = replica
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(replica.tls.cert_file, replica.tls.key_file)
        app = ClientApp(replica.config, Lookups(), replica.backend, replica.metrics)
        # On both loopbacks: `localhost` is ::1 first, where the port could be another program's.
        self.server = Server("::", 0, ClientHandler, app, lambda: context, connections)
        self.server.start()
        self.trust = ssl.create_default_context(cafile=str(replica.tls.ca_file))

    def close(self) -> None:
        self.server.drain(0)
        self.server.disconnect()
        self.replica.close()

    def git(self, cwd, *args: str, **kwargs):
        return self.replica.git(self.server.port, cwd, *args, **kwargs)

    def connect(self) -> ssl.SSLSocket:
        raw = socket.create_connection(("localhost", self.server.port), timeout=10)
        return self.trust.wrap_socket(raw, server_hostname="localhost")

    def ask(self, *head: str, body: bytes = b"") -> tuple[http.client.HTTPResponse, bytes]:
        """Send one request as given, and read its answer to the end of the connection's use."""
        with self.connect() as conn:
            conn.sendall("\r\n".join([*head, "", ""]).encode("latin-1") + body)
            return read_answer(conn, head[0].partition(" ")[0])

    def rpc(self, body: bytes, *headers: str, generation: str | None = None) -> tuple[http.client.HTTPResponse, bytes]:
        handle = generation or self.replica.handle
        head = [f"POST {UPLOAD_PACK} HTTP/1.1", RPC, f"{GENERATION_HEADER}: {handle}", "Git-Protocol: version=2"]
        return self.ask(*head, *headers, body=body)

    def ask_for_pack(self, have: str | None = None) -> ssl.SSLSocket:
        """A client that has read nothing of its answer."""
        body = want(self.replica.main, have=have)
        conn = self.connect()
        head = [f"POST {UPLOAD_PACK} HTTP/1.1", RPC, f"{GENERATION_HEADER}: {self.replica.handle}"]
        conn.sendall(
            "\r\n".join([*head, "Git-Protocol: version=2", f"Content-Length: {len(body)}", "", ""]).encode() + body
        )
        return conn

    def start_fetch(self, have: str | None = None) -> ssl.SSLSocket:
        """A client that read the start of a pack much larger than what the sockets hold."""
        conn = self.ask_for_pack(have)
        reach_the_pack(conn)
        return conn


def read_answer(conn: socket.socket, method: str = "GET") -> tuple[http.client.HTTPResponse, bytes]:
    answer = http.client.HTTPResponse(conn, method=method)
    answer.begin()
    return answer, answer.read()


def pkt(line: bytes) -> bytes:
    return b"%04x%b" % (len(line) + 4, line)


def want(oid: str, padding: int = 0, have: str | None = None) -> bytes:
    """A protocol v2 fetch of `oid`, made longer by `padding` bytes of repeated wants."""
    line = pkt(f"want {oid}\n".encode())
    wants = line * (1 + padding // len(line))
    haves = pkt(f"have {have}\n".encode()) if have else b""
    return pkt(b"command=fetch") + b"0001" + pkt(b"no-progress") + wants + haves + pkt(b"done\n") + b"0000"


def reach_the_pack(conn: ssl.SSLSocket) -> None:
    """Read the start of an answer, up to well inside its pack: git sends the status long before."""
    assert conn.recv(12) == b"HTTP/1.1 200"
    received = 0
    while received < 1_000_000:
        data = conn.recv(65536)
        assert data, "the answer ended before its pack"
        received += len(data)


def chunked(body: bytes, size: int = 1000) -> bytes:
    pieces = [body[i : i + size] for i in range(0, len(body), size)]
    return b"".join(b"%x\r\n%b\r\n" % (len(piece), piece) for piece in pieces) + b"0\r\n\r\n"


@pytest.fixture
def site(tmp_path):
    files = {"README": b"second\n", "src/new.c": b"int new;\n"}
    site = Site(Replica(tmp_path, files, max_upload_pack_request_bytes=MAX_BODY))
    yield site
    site.close()


@pytest.fixture
def large(tmp_path):
    """A site whose only pack fits in no socket buffer."""
    site = Site(Replica(tmp_path, {"large": noise(24_000_000)}))
    yield site
    site.close()


class TestGitClients:
    def test_full_clone(self, site, tmp_path):
        site.git(tmp_path, "clone", "--quiet", f"https://localhost:{site.server.port}/v1/git/pt.git", "clone")
        assert run_git(tmp_path / "clone" / ".git", "rev-parse", "HEAD").decode().strip() == site.replica.main
        assert (tmp_path / "clone" / "README").read_bytes() == b"second\n"
        assert (tmp_path / "clone" / "src" / "old.c").exists()
        run_git(tmp_path / "clone" / ".git", "fsck", "--full")
        wait_until(lambda: site.replica.requests("discovery", "ok") == 1)
        wait_until(lambda: site.replica.requests("upload-pack", "ok") >= 1)

    @pytest.mark.parametrize("option", ["--filter=tree:0", "--filter=blob:none", "--depth=1"])
    def test_partial_and_shallow_fetches_then_a_checkout(self, site, tmp_path, option):
        run_git(None, "init", "--quiet", str(tmp_path / "work"))
        work = tmp_path / "work"
        site.git(work, "remote", "add", "origin", f"https://localhost:{site.server.port}/v1/git/pt.git")
        site.git(work, "config", "remote.origin.promisor", "true")
        site.git(work, "fetch", "--quiet", "--no-tags", option, "origin", site.replica.main)
        site.git(work, "checkout", "--quiet", "FETCH_HEAD")
        assert (work / "src" / "new.c").read_bytes() == b"int new;\n"
        history = site.git(work, "rev-list", "FETCH_HEAD").stdout.split()
        assert len(history) == (1 if option == "--depth=1" else 2)

    def test_lazy_fetch_of_more_blobs_than_one_buffer_holds(self, tmp_path):
        files = {f"dir{i % 40}/file{i}": b"%d\n" % i for i in range(2000)}
        site = Site(Replica(tmp_path, files))
        with contextlib.closing(site):
            url = f"https://localhost:{site.server.port}/v1/git/pt.git"
            site.git(tmp_path, "clone", "--quiet", "--filter=blob:none", url, "clone")
            assert len(list((tmp_path / "clone").glob("dir*/file*"))) == 2000

    def test_only_heads_and_tags_are_advertised(self, site, tmp_path):
        listing = site.git(tmp_path, "ls-remote", f"https://localhost:{site.server.port}/v1/git/pt.git").stdout
        assert sorted(line.split("\t")[1] for line in listing.splitlines()) == ["HEAD", "refs/heads/main"]

    def test_a_push_and_an_expired_generation_fail(self, site, tmp_path):
        url = f"https://localhost:{site.server.port}/v1/git/pt.git"
        site.git(tmp_path, "clone", "--quiet", url, "clone")
        assert site.git(tmp_path / "clone", "push", "origin", "HEAD:refs/heads/x", check=False).returncode
        site.replica.now += site.replica.limits.generation_ttl_s
        failed = site.git(tmp_path, "ls-remote", url, check=False)
        assert "410" in failed.stderr
        wait_until(lambda: site.replica.requests("discovery", "gone") == 1)

    def test_a_missing_object_is_an_error_inside_the_answer(self, site):
        answer, body = site.rpc(want(OID), f"Content-Length: {len(want(OID))}")
        assert answer.status == 200
        assert b"ERR upload-pack: not our ref" in body
        wait_until(lambda: site.replica.requests("upload-pack", "git_error") == 1)

    def test_dual_stack(self, tmp_path):
        site = Site(Replica(tmp_path, {"a": b"a"}))
        with contextlib.closing(site):
            for host in ("127.0.0.1", "::1"):
                socket.create_connection((host, site.server.port), timeout=5).close()


class TestLookups:
    def test_an_answer(self, site):
        answer, body = site.ask(f"GET /v1/lookup/pt/{OID}?profile=pin-main HTTP/1.1", "Host: x")
        assert (answer.status, answer.getheader("Cache-Control")) == (200, "no-store")
        assert answer.getheader("Content-Length") == str(len(body))
        assert body == b'{"repoId": "pt", "oid": "%b", "profile": "pin-main"}' % OID.encode()

    @pytest.mark.parametrize(
        ("request_line", "status"),
        [
            (f"GET /v1/lookup/pt/{OID} HTTP/1.1", 400),
            (f"GET /v1/lookup/pt/{OID}? HTTP/1.1", 400),
            (f"GET /v1/lookup/pt/{OID}?profile= HTTP/1.1", 400),
            (f"GET /v1/lookup/pt/{OID}?pin HTTP/1.1", 400),
            (f"GET /v1/lookup/pt/{OID}?profile=other HTTP/1.1", 400),
            (f"GET /v1/lookup/pt/{OID}?profile=pin&profile=pin HTTP/1.1", 400),
            (f"GET /v1/lookup/pt/{OID}?profile=pin&x=1 HTTP/1.1", 400),
            (f"GET /v1/lookup/pt/{OID.upper()}?profile=pin HTTP/1.1", 400),
            (f"GET /v1/lookup/pt/{OID}a?profile=pin HTTP/1.1", 400),
            (f"GET /v1/lookup/p%74/{OID}?profile=pin HTTP/1.1", 400),
            (f"GET /v1/lookup/../{OID}?profile=pin HTTP/1.1", 400),
            (f"GET /v1/lookup/pt/{OID}/?profile=pin HTTP/1.1", 404),
            (f"GET //v1/lookup/pt/{OID}?profile=pin HTTP/1.1", 404),
            (f"GET /v2/lookup/pt/{OID}?profile=pin HTTP/1.1", 404),
            (f"GET https://localhost/v1/lookup/pt/{OID}?profile=pin HTTP/1.1", 404),
            ("GET / HTTP/1.1", 404),
            (f"POST /v1/lookup/pt/{OID}?profile=pin HTTP/1.1", 405),
            (f"HEAD /v1/lookup/pt/{OID}?profile=pin HTTP/1.1", 405),
            (f"GET /v1/lookup/broken/{OID}?profile=pin HTTP/1.1", 500),
        ],
    )
    def test_refusals(self, site, request_line, status):
        answer, _ = site.ask(request_line, "Host: x")
        assert answer.status == status
        assert answer.getheader("Location") is None

    def test_one_connection_serves_many_requests(self, site):
        line = f"GET /v1/lookup/pt/{OID}?profile=pin HTTP/1.1\r\n\r\n".encode()
        with site.connect() as conn:
            conn.sendall(line)
            assert read_answer(conn)[0].status == 200
            conn.sendall(b"GET /nothing HTTP/1.1\r\n\r\n")
            assert read_answer(conn)[0].status == 404
            conn.sendall(line.replace(b"\r\n\r\n", b"\r\nConnection: close\r\n\r\n"))
            answer, _ = read_answer(conn)
            assert (answer.status, answer.getheader("Connection")) == (200, "close")
            assert conn.recv(1) == b""


class TestGitRequests:
    @pytest.mark.parametrize(
        ("request_line", "status"),
        [
            ("GET /v1/git/pt.git/info/refs?service=git-receive-pack HTTP/1.1", 404),
            ("POST /v1/git/pt.git/git-receive-pack HTTP/1.1", 404),
            ("POST /v1/git/pt.git/git-upload-archive HTTP/1.1", 404),
            ("GET /v1/git/pt.git/info/refs HTTP/1.1", 404),
            (f"GET {DISCOVERY}&x=1 HTTP/1.1", 404),
            (f"POST {UPLOAD_PACK}? HTTP/1.1", 404),
            ("GET /v1/git/pt.git/HEAD HTTP/1.1", 404),
            ("GET /v1/git/pt.git/packed-refs HTTP/1.1", 404),
            ("GET /v1/git/pt.git/objects/info/packs HTTP/1.1", 404),
            (f"GET {DISCOVERY.replace('pt.git', 'pt.git/')} HTTP/1.1", 404),
            (f"GET {DISCOVERY.replace('pt.git', 'pt.git/../pt.git')} HTTP/1.1", 404),
            (f"GET {DISCOVERY.replace('pt.git', '../pt.git')} HTTP/1.1", 404),
            (f"GET {DISCOVERY.replace('pt.git', 'pt%2egit')} HTTP/1.1", 404),
            (f"GET {DISCOVERY.replace('/info', '%2finfo')} HTTP/1.1", 404),
            (f"GET {DISCOVERY.replace('pt.git', 'pt%00.git')} HTTP/1.1", 404),
            (f"GET {DISCOVERY.replace('v1', 'v2')} HTTP/1.1", 404),
            (f"GET {DISCOVERY.replace('pt.git', 'pt-extra.git')} HTTP/1.1", 410),
            (f"POST {DISCOVERY} HTTP/1.1", 405),
            (f"HEAD {DISCOVERY} HTTP/1.1", 405),
            (f"GET {UPLOAD_PACK} HTTP/1.1", 405),
            (f"POST {UPLOAD_PACK} HTTP/1.1", 415),
        ],
    )
    def test_nothing_but_smart_reads_of_one_repository(self, site, request_line, status):
        assert site.ask(request_line, f"{GENERATION_HEADER}: {site.replica.handle}")[0].status == status

    def test_the_generation_must_be_named_once_and_well(self, site):
        for headers in ([], ["", ""], [site.replica.handle] * 2, [f"{site.replica.handle}/.."]):
            lines = [f"{GENERATION_HEADER}: {value}" for value in headers]
            assert site.ask(f"GET {DISCOVERY} HTTP/1.1", *lines)[0].status == 400
        wait_until(lambda: site.replica.requests("discovery", "bad_request") == 4)

    @pytest.mark.parametrize(("damage", "status"), [("withdraw", 403), ("corrupt", 503)])
    def test_visibility_decides(self, site, damage, status):
        if damage == "withdraw":
            site.replica.visibility.withdraw(NAME, "404")
        else:
            site.replica.visibility_file.write_text("{")
        generation = f"{GENERATION_HEADER}: {site.replica.handle}"
        assert site.ask(f"GET {DISCOVERY} HTTP/1.1", generation)[0].status == status

    def test_an_unknown_protocol_version_is_not_forwarded(self, site):
        head = [f"GET {DISCOVERY} HTTP/1.1", f"{GENERATION_HEADER}: {site.replica.handle}"]
        assert b"version 2" in site.ask(*head, "Git-Protocol: version=2")[1]
        assert b"version 2" not in site.ask(*head, "Git-Protocol: version=2:x=$(id)")[1]

    def test_credentials_are_neither_used_nor_logged(self, site, caplog):
        caplog.set_level(logging.DEBUG)
        secrets = ("Authorization: Basic c2VjcmV0", "Cookie: c2VjcmV0", "X-Forwarded-For: c2VjcmV0")
        body = want(site.replica.main)
        answer, _ = site.rpc(body, *secrets, f"Content-Length: {len(body)}")
        wait_until(lambda: "upload-pack pt 200" in caplog.text)
        assert answer.status == 200
        assert "c2VjcmV0" not in caplog.text
        assert "want" not in caplog.text

    def test_what_git_says_of_a_bad_request_is_not_logged(self, site, caplog, capfd):
        body = pkt(b"command=fetch") + b"0001" + pkt(b"do-not-repeat-this\n") + b"0000"
        site.rpc(body, f"Content-Length: {len(body)}")
        wait_until(lambda: site.replica.requests("upload-pack", "git_error") == 1)
        assert "do-not-repeat-this" not in caplog.text + "".join(capfd.readouterr())
        assert "git http-backend for pytorch/pytorch exited" in caplog.text


class TestBodies:
    @pytest.mark.parametrize("framing", ["length", "chunked"])
    @pytest.mark.parametrize("encoding", ["identity", "gzip"])
    def test_every_framing_and_encoding(self, site, framing, encoding):
        body = want(site.replica.main)
        data = gzip.compress(body) if encoding == "gzip" else body
        framed = chunked(data, 7) if framing == "chunked" else data
        header = "Transfer-Encoding: chunked" if framing == "chunked" else f"Content-Length: {len(data)}"
        answer, pack = site.rpc(framed, header, f"Content-Encoding: {encoding}")
        assert answer.status == 200
        assert b"PACK" in pack

    @pytest.mark.parametrize("encoding", ["identity", "gzip"])
    def test_the_limit_is_on_the_decoded_size(self, site, encoding):
        line = len(pkt(f"want {OID}\n".encode()))
        body = want(site.replica.main, MAX_BODY - 200)
        assert MAX_BODY - 200 - line < len(body) <= MAX_BODY
        for data, status in ((body, 200), (body + b"0" * (MAX_BODY - len(body) + 1), 413)):
            sent = gzip.compress(data) if encoding == "gzip" else data
            answer, _ = site.rpc(sent, f"Content-Length: {len(sent)}", f"Content-Encoding: {encoding}")
            assert answer.status == status

    def test_a_gzip_bomb_is_never_expanded(self, site, monkeypatch):
        written = []
        read_body = Handler.read_body

        class Sink:
            def write(self, data):
                written.append(len(data))

        monkeypatch.setattr(Handler, "read_body", lambda handler, _sink, limit: read_body(handler, Sink(), limit))
        bomb = gzip.compress(bytes(100_000_000))
        answer, _ = site.rpc(bomb, f"Content-Length: {len(bomb)}", "Content-Encoding: gzip")
        assert answer.status == 413
        assert sum(written) <= MAX_BODY

    @pytest.mark.parametrize(
        ("headers", "body", "status"),
        [
            (["Content-Length: 4", "Content-Length: 4"], b"0000", 400),
            (["Content-Length: 4", "Transfer-Encoding: chunked"], b"0000", 400),
            (["Transfer-Encoding: gzip, chunked"], b"0\r\n\r\n", 400),
            (["Transfer-Encoding: chunked", "Transfer-Encoding: chunked"], b"0\r\n\r\n", 400),
            (["Content-Length: +4"], b"0000", 400),
            (["Content-Length: 4, 4"], b"0000", 400),
            (["Content-Length : 4"], b"0000", 400),
            (["Content-Length: 4", " folded: 1"], b"0000", 400),
            (["Transfer-Encoding: chunked"], b"zz\r\n0000\r\n0\r\n\r\n", 400),
            (["Transfer-Encoding: chunked"], b"-4\r\n0000\r\n0\r\n\r\n", 400),
            (["Transfer-Encoding: chunked"], b"4\r\n0000XX0\r\n\r\n", 400),
            (["Transfer-Encoding: chunked"], b"4\n0000\n0\n\n", 400),
            (["Transfer-Encoding: chunked"], b"0\r\nTrailer: x\r\n\r\n", 400),
            (["Content-Length: 4", "Content-Encoding: br"], b"0000", 415),
            (["Content-Length: 4", "Content-Encoding: gzip", "Content-Encoding: gzip"], b"0000", 415),
            (["Content-Length: 4", "Content-Encoding: gzip"], b"0000", 400),
            (["Content-Length: 25", "Content-Encoding: gzip"], gzip.compress(b"0000", mtime=0) + b"x", 400),
            (["Content-Length: 20", "Content-Encoding: gzip"], gzip.compress(b"0000", mtime=0)[:20], 400),
        ],
    )
    def test_ambiguous_or_malformed_bodies_end_the_connection(self, site, headers, body, status):
        answer, _ = site.rpc(body, *headers)
        assert (answer.status, answer.getheader("Connection")) == (status, "close")

    def test_data_in_a_chunk_after_the_gzip_stream(self, site):
        answer, _ = site.rpc(
            chunked(gzip.compress(b"0000"), 1000)[:-5] + b"1\r\nx\r\n0\r\n\r\n",
            "Transfer-Encoding: chunked",
            "Content-Encoding: gzip",
        )
        assert answer.status == 400

    def test_a_truncated_body(self, site):
        with site.connect() as conn:
            head = [f"POST {UPLOAD_PACK} HTTP/1.1", RPC, f"{GENERATION_HEADER}: {site.replica.handle}"]
            conn.sendall("\r\n".join([*head, "Content-Length: 100", "", "0000"]).encode())
            socket.socket.shutdown(conn, socket.SHUT_WR)
            wait_until(lambda: site.replica.requests("upload-pack", "bad_request") == 1)

    def test_a_body_nobody_asked_for_is_not_the_next_request(self, site):
        smuggled = b"GET /smuggled HTTP/1.1\r\n\r\n"
        with site.connect() as conn:
            head = f"GET /v1/lookup/pt/{OID}?profile=pin HTTP/1.1\r\nContent-Length: {len(smuggled)}\r\n\r\n"
            conn.sendall(head.encode() + smuggled)
            answer, _ = read_answer(conn)
            assert (answer.status, answer.getheader("Connection")) == (200, "close")
            assert conn.recv(1) == b""

    def test_expect_100_continue(self, site):
        body = want(site.replica.main)
        with site.connect() as conn:
            head = [f"POST {UPLOAD_PACK} HTTP/1.1", RPC, f"{GENERATION_HEADER}: {site.replica.handle}"]
            head += [f"Content-Length: {len(body)}", "Expect: 100-continue", "Git-Protocol: version=2", "", ""]
            conn.sendall("\r\n".join(head).encode())
            assert conn.recv(100) == b"HTTP/1.1 100 Continue\r\n\r\n"
            conn.sendall(body)
            assert read_answer(conn)[0].status == 200


class TestWire:
    @pytest.mark.parametrize(
        ("data", "status"),
        [
            (b"\r\n\r\n", 400),
            (b"GET /\r\n\r\n", 400),
            (b"GET / HTTP/1.1\n\n", 400),
            (b"GET /a b HTTP/1.1\r\n\r\n", 400),
            (b"GET /\xff HTTP/1.1\r\n\r\n", 400),
            (b"GET / HTTP/1.0\r\n\r\n", 505),
            (b"PRI * HTTP/2.0\r\n\r\n", 505),
            (b"GET /%b HTTP/1.1\r\n\r\n" % (b"a" * goc_wire.MAX_LINE), 431),
            (b"GET / HTTP/1.1\r\n%b\r\n" % (b"A: b\r\n" * goc_wire.MAX_HEADERS), 431),
            (b"GET / HTTP/1.1\r\nA: b\x00c\r\n\r\n", 400),
            (b"GET / HTTP/1.1\r\nA: b\rTransfer-Encoding: chunked\r\n\r\n", 400),
        ],
    )
    def test_malformed_heads(self, site, data, status):
        with site.connect() as conn:
            conn.sendall(data)
            assert read_answer(conn)[0].status == status
            assert conn.recv(1) == b""

    def test_a_stalled_handshake_holds_up_nobody_and_ends(self, site, monkeypatch):
        monkeypatch.setattr(goc_wire, "HANDSHAKE_TIMEOUT_S", 0.5)
        with socket.create_connection(("localhost", site.server.port), timeout=10) as stalled:
            stalled.sendall(b"\x16")
            assert site.ask("GET / HTTP/1.1")[0].status == 404
            assert stalled.recv(1) == b""

    @pytest.mark.parametrize("start", [b"GET / HT", b"GET / HTTP/1.1\r\nA: ", None])
    def test_trickling_does_not_prolong_a_request(self, site, monkeypatch, start):
        monkeypatch.setattr(goc_wire, "REQUEST_TIMEOUT_S", 0.3)
        if start is None:
            head = [f"POST {UPLOAD_PACK} HTTP/1.1", RPC, f"{GENERATION_HEADER}: {site.replica.handle}"]
            start = "\r\n".join([*head, "Content-Length: 100000", "", ""]).encode()
        began = time.monotonic()
        with site.connect() as conn:
            conn.sendall(start)
            with contextlib.suppress(OSError):
                while time.monotonic() - began < 0.8:
                    conn.sendall(b"0")
                    time.sleep(0.02)
            assert read_answer(conn)[0].status == 408

    def test_an_idle_connection_is_closed(self, site, monkeypatch):
        monkeypatch.setattr(goc_wire, "IDLE_TIMEOUT_S", 0.1)
        with site.connect() as conn:
            assert conn.recv(1) == b""

    def test_an_unexpected_failure_of_a_connection_is_logged(self, site, caplog, monkeypatch):
        monkeypatch.setattr(ClientHandler, "handle", lambda _handler: 1 / 0)
        with site.connect() as conn:
            assert conn.recv(1) == b""
        wait_until(lambda: "ZeroDivisionError" in caplog.text)

    def test_a_handler_must_say_how_it_responds(self):
        with pytest.raises(NotImplementedError):
            Handler.respond(object())

    def test_an_answer_nobody_reads_is_dropped(self, site):
        for line in ("GET / HTTP/1.1", f"GET /v1/lookup/pt/{OID}?profile=pin HTTP/1.1"):
            with site.connect() as conn:
                conn.sendall(f"{line}\r\n\r\n".encode() * 2000)
        assert site.ask("GET / HTTP/1.1")[0].status == 404


class TestConnectionLimit:
    @pytest.fixture
    def small(self, tmp_path):
        """A site for two connections at once."""
        site = Site(Replica(tmp_path, {"a": b"a"}), connections=2)
        yield site
        site.close()

    def refused(self, site: Site) -> bool:
        """Whether a new connection is closed before its handshake, however long that may take."""
        with socket.create_connection(("localhost", site.server.port), timeout=5) as conn:
            return conn.recv(1) == b""

    def serves(self, site: Site, connections: int) -> bool:
        """Whether that many at once complete their handshakes."""
        with contextlib.suppress(OSError), contextlib.ExitStack() as opened:
            for _ in range(connections):
                opened.enter_context(site.connect())
            return True
        return False

    def test_one_past_the_limit_is_closed_at_once(self, small, caplog):
        caplog.set_level(logging.DEBUG)
        with small.connect() as idle, socket.create_connection(("localhost", small.server.port)) as stalled:
            assert all(self.refused(small) for _ in range(5))
            assert "too many connections" in caplog.text
            idle.sendall(b"GET / HTTP/1.1\r\n\r\n")
            assert read_answer(idle)[0].status == 404
            stalled.close()
            wait_until(lambda: self.serves(small, 1))

    @pytest.mark.parametrize("failure", ["handshake", "stall", "handler", "thread"])
    def test_a_failed_connection_leaves_its_place(self, small, monkeypatch, failure):
        with monkeypatch.context() as broken:
            if failure == "stall":
                broken.setattr(goc_wire, "HANDSHAKE_TIMEOUT_S", 0.01)
            elif failure == "handler":
                broken.setattr(ClientHandler, "handle", lambda _handler: 1 / 0)
            elif failure == "thread":
                broken.setattr(socketserver.ThreadingMixIn, "process_request", lambda *_: 1 / 0)
            for _ in range(5):
                with contextlib.suppress(OSError):
                    if failure == "handler":
                        small.ask("GET / HTTP/1.1")
                        continue
                    with socket.create_connection(("localhost", small.server.port), timeout=5) as conn:
                        if failure == "handshake":
                            conn.sendall(b"GET / HTTP/1.1\r\n\r\n")
                        while conn.recv(100):
                            pass
        wait_until(lambda: self.serves(small, 2))


class TestInterruptedTransfers:
    def rest(self, conn: ssl.SSLSocket) -> bytes:
        tail = b""
        with contextlib.suppress(OSError):
            while data := conn.recv(65536):
                tail = (tail + data)[-16:]
        return tail

    @pytest.mark.parametrize(
        ("end", "outcome"), [("cancel_repo", "miss"), ("cancel_all", "miss"), ("cancel_repo", "bypass")]
    )
    def test_a_cancelled_answer_lacks_its_end(self, large, end, outcome):
        """Whether the pack comes from the pack cache or straight from git."""
        with large.start_fetch(have=large.replica.first if outcome == "bypass" else None) as conn:
            large.replica.readers.cancel_repo(NAME) if end == "cancel_repo" else large.replica.readers.cancel_all()
            assert not self.rest(conn).endswith(b"0\r\n\r\n")
        wait_until(lambda: large.replica.requests("upload-pack", "cancelled") == 1)
        wait_until(lambda: not children())
        labels = {"phase": "other", "outcome": outcome}
        assert large.replica.metrics.registry.get_sample_value("git_object_cache_pack_requests_total", labels) == 1

    def test_git_sees_that_a_cut_pack_is_not_whole(self, large, tmp_path):
        done = threading.Event()

        def cancel() -> None:
            while not done.wait(0.002):
                # The first upload-pack lists the refs, the second one sends the pack.
                if large.replica.requests("upload-pack", "ok") == 1:
                    large.replica.readers.cancel_all()

        thread = threading.Thread(target=cancel)
        thread.start()
        url = f"https://localhost:{large.server.port}/v1/git/pt.git"
        failed = large.git(tmp_path, "clone", "--quiet", url, "clone", check=False)
        done.set()
        thread.join()
        assert failed.returncode
        wait_until(lambda: large.replica.requests("upload-pack", "cancelled") >= 1)
        assert not (tmp_path / "clone").exists()

    def test_a_client_that_leaves_ends_git(self, large):
        large.start_fetch().close()
        wait_until(lambda: large.replica.requests("upload-pack", "client_gone") == 1)
        wait_until(lambda: not children())

    def test_a_client_that_stops_reading_is_cut(self, large, monkeypatch):
        monkeypatch.setattr(goc_wire, "WRITE_TIMEOUT_S", 0.2)
        with large.start_fetch():
            wait_until(lambda: large.replica.requests("upload-pack", "client_gone") == 1)
        wait_until(lambda: not children())

    def test_a_transfer_over_its_timeout_is_cut(self, tmp_path):
        site = Site(Replica(tmp_path, {"large": noise(24_000_000)}, git_transfer_timeout_s=1))
        with contextlib.closing(site), site.ask_for_pack():
            wait_until(lambda: site.replica.requests("upload-pack", "timeout") == 1)
        wait_until(lambda: not children())

    def test_the_whole_pack_arrives_when_nothing_happens(self, large):
        body = want(large.replica.main)
        answer, pack = large.rpc(body, f"Content-Length: {len(body)}")
        assert answer.status == 200
        assert len(pack) > 24_000_000
        wait_until(lambda: large.replica.requests("upload-pack", "ok") == 1)

    def test_over_the_limit_of_git_requests(self, tmp_path, monkeypatch):
        monkeypatch.setattr(goc_backend, "SLOT_WAIT_S", 0.05)
        site = Site(Replica(tmp_path, {"large": noise(24_000_000)}, max_concurrent_git=1))
        with contextlib.closing(site), site.start_fetch():
            generation = f"{GENERATION_HEADER}: {site.replica.handle}"
            assert site.ask(f"GET {DISCOVERY} HTTP/1.1", generation)[0].status == 503
            wait_until(lambda: site.replica.requests("discovery", "busy") == 1)


def test_a_drain_lets_running_requests_end(large):
    drained = []
    with large.connect() as idle:
        idle.sendall(b"GET / HTTP/1.1\r\n\r\n")
        assert read_answer(idle)[0].status == 404
        conn = large.start_fetch()
        assert not large.server.drain(0)
        with pytest.raises(ConnectionRefusedError):
            socket.create_connection(("localhost", large.server.port), timeout=5)
        waiting = threading.Thread(target=lambda: drained.append(large.server.drain(30)))
        waiting.start()
        idle.sendall(b"GET / HTTP/1.1\r\n\r\n")
        assert read_answer(idle)[0].getheader("Connection") == "close"
        with conn:
            while conn.recv(1 << 20):
                pass
        waiting.join(30)
    assert drained == [True]
