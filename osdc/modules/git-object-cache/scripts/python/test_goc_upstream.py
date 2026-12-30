"""Tests of goc_upstream.py, goc_observer.py and the fixtures they run on, with real git over real TLS."""

from __future__ import annotations

import contextlib
import http.client
import random
import socket
import ssl
import threading
import time
from email.message import Message
from email.utils import formatdate

import goc_observer
import goc_upstream
import pytest
from goc_config import Limits, Root, ServiceConfig
from goc_fixtures import FakeGitHub, RepoBuilder, loopback, make_tls
from goc_git import run_git
from goc_metrics import Metrics
from goc_observer import OP_DISCOVERY, OP_FETCH
from goc_upstream import Upstream, UpstreamError

NOW = 1_800_000_000.0
NAME = "pytorch/pytorch"
MISSING = "1234567890" * 4
GET_REFS = "info/refs?service=git-upload-pack"


@pytest.fixture
def github(tmp_path):
    server = FakeGitHub(tmp_path / "github", make_tls(tmp_path / "tls"))
    server.start()
    yield server
    server.close()


@pytest.fixture
def repo(github):
    return RepoBuilder(github.root, NAME)


@pytest.fixture
def metrics():
    return Metrics()


@pytest.fixture
def connect(github, metrics):
    """Makes the Upstream under test; keywords are limits or constructor arguments."""
    started = []

    def make(origin=None, ca_file=None, **limits):
        config = ServiceConfig((Root("pt", NAME),), ("https://a",), limits=Limits(**limits))
        upstream = Upstream(config, metrics, origin or github.origin, ca_file or github.ca_file, clock=lambda: NOW)
        upstream.start()
        started.append(upstream)
        return upstream

    yield make
    for upstream in started:
        upstream.close()


@pytest.fixture
def upstream(connect):
    return connect()


@pytest.fixture
def quarantine(tmp_path):
    path = tmp_path / "quarantine.git"
    run_git(None, "init", "--quiet", "--bare", "--template=", str(path))
    return path


def value(metrics, metric, **labels):
    return metrics.registry.get_sample_value(f"git_object_cache_{metric}_total", labels) or 0


def upstream_bytes(metrics, op, direction, repo="pt"):
    return value(metrics, "upstream_bytes", repo=repo, op=op, direction=direction)


def outcomes(metrics, op, outcome, repo="pt"):
    return value(metrics, "upstream_requests", repo=repo, op=op, outcome=outcome)


def packs(git_dir):
    return sorted(git_dir.glob("objects/pack/*.pack"))


def raw_request(upstream, token, call, method, tail, body=None, headers=None, chunked=False):
    url = upstream._observer.url(token, call)
    host, _, path = url.removeprefix("http://").partition("/")
    conn = http.client.HTTPConnection(host, timeout=10)
    conn.request(method, f"/{path}/{tail}", body, headers or {}, encode_chunked=chunked)
    with conn.getresponse() as response:
        result = response.status, response.read()
    conn.close()
    return result


# ls_refs


def test_ls_refs_takes_one_request_and_only_the_asked_refs(repo, github, upstream, metrics):
    first = repo.commit({"a": b"1"})
    main = repo.commit({"a": b"2"})
    tag = repo.tag("v1.0", first)
    repo.tag("v2.0", main, annotated=False)
    repo.tag("ciflow/trunk/1", main)
    repo.set_ref("refs/heads/release/2.0", first)
    repo.set_ref("refs/pull/1/head", first)

    snapshot = upstream.ls_refs("pt", NAME, ["HEAD", "refs/heads/release/", "refs/tags/v"])

    assert snapshot.head == "refs/heads/main"
    assert snapshot.refs == {
        "refs/heads/main": main,
        "refs/heads/release/2.0": first,
        "refs/tags/v1.0": tag,
        "refs/tags/v2.0": main,
    }
    assert snapshot.peeled == {"refs/tags/v1.0": first}
    (request,) = github.requests
    assert (request.method, request.op, request.status) == ("POST", "ls-refs", 200)
    assert not {"Authorization", "Cookie"} & set(request.headers)
    assert outcomes(metrics, OP_DISCOVERY, "ok") == 1
    assert upstream_bytes(metrics, OP_DISCOVERY, "sent") == request.bytes_in > 0
    assert upstream_bytes(metrics, OP_DISCOVERY, "received") == request.bytes_out > 0


def test_ls_refs_without_head(repo, upstream):
    main = repo.commit({"a": b"1"})
    snapshot = upstream.ls_refs("pt", NAME, ["refs/heads/main"])
    assert (snapshot.head, snapshot.refs) == (None, {"refs/heads/main": main})


def test_ls_refs_of_a_detached_head_and_of_an_empty_repo(repo, upstream):
    assert upstream.ls_refs("pt", NAME, ["HEAD"]) == goc_upstream.RefSnapshot(None, {}, {})
    run_git(repo.git_dir, "update-ref", "--no-deref", "HEAD", repo.commit({"a": b"1"}, ref="refs/heads/x"))
    assert upstream.ls_refs("pt", NAME, ["HEAD"]) == goc_upstream.RefSnapshot(None, {}, {})


def test_a_dependency_shares_one_metric_label(github, upstream, metrics):
    RepoBuilder(github.root, "Google/GoogleTest").commit({"a": b"1"})
    upstream.ls_refs("dep-google-googletest-0", "google/googletest", ["HEAD"])
    assert outcomes(metrics, OP_DISCOVERY, "ok", repo="dependency") == 1


REF = b"003d" + b"a" * 40 + b" refs/heads/main\n"


@pytest.mark.parametrize(
    "body",
    [
        b"",
        b"0",
        b"zzzz",
        REF,
        REF[:-5],
        REF + b"0000" + b"x",
        b"0001",
        b"0004",
        b"0010ERR no way\n0000",
        b"0037" + b"g" * 40 + b" refs/heads\n0000",
        b"004f" + b"a" * 64 + b" refs/head\n0000",
        b"0034" + b"a" * 40 + b" HEAD peel" + b"0000",
        b"0042" + b"a" * 40 + b" refs/tags/v peeled:12\n0000",
        b"<html>unicorn</html>",
    ],
)
def test_an_unusable_ls_refs_answer_is_refused(body):
    with pytest.raises(ValueError):  # noqa: PT011 - the text varies with what is wrong
        goc_upstream._parse_refs(body, ["refs/"])


def test_ref_lines_are_read_whole():
    assert goc_upstream._parse_refs(REF + b"0000", ["refs/heads/"]).refs == {"refs/heads/main": "a" * 40}
    assert goc_upstream._parse_refs(REF + b"0000", ["refs/tags/"]).refs == {}
    line = b"a" * 40 + b" refs/tags/\xff new-attribute:1\n"
    odd = goc_upstream._parse_refs(b"%04x%b0000" % (len(line) + 4, line), ["refs/tags/"])
    assert odd.refs == {"refs/tags/\udcff": "a" * 40}


def test_a_malformed_answer_is_transient(repo, upstream, monkeypatch):
    repo.commit({"a": b"1"})
    monkeypatch.setattr(goc_upstream, "_parse_refs", lambda *_: int("no"))
    with pytest.raises(UpstreamError, match="unusable ls-refs") as caught:
        upstream.ls_refs("pt", NAME, ["HEAD"])
    assert caught.value.kind == "transient"


def test_ls_refs_past_its_deadline_is_cut(repo, upstream, monkeypatch):
    repo.commit({"a": b"1"})
    monkeypatch.setattr(goc_upstream, "LS_REFS_TIMEOUT_S", 0)
    with pytest.raises(UpstreamError) as caught:
        upstream.ls_refs("pt", NAME, ["HEAD"])
    assert caught.value.kind == "transient"


# Failures, the same whether ls_refs or git's own discovery meets them


@pytest.fixture(params=["ls_refs", "fetch"])
def ask(request, upstream, quarantine):
    if request.param == "ls_refs":
        return lambda name=NAME: upstream.ls_refs("pt", name, ["HEAD"])
    return lambda name=NAME: upstream.fetch("pt", name, quarantine, [MISSING])


def failure(ask, *args):
    with pytest.raises(UpstreamError) as caught:
        ask(*args)
    return caught.value.kind, caught.value.retry_at


@pytest.mark.parametrize("status", [401, 404, 410, 451])
def test_a_repo_that_is_gone_is_withdrawn(repo, github, ask, metrics, status):
    github.fail(NAME, status=status)
    assert failure(ask) == ("withdrawn", None)
    assert outcomes(metrics, OP_DISCOVERY, "withdrawn") == 1


def test_a_missing_or_private_repo_is_withdrawn(github, ask):
    assert failure(ask, "pytorch/private") == ("withdrawn", None)
    assert [r.status for r in github.requests] == [401]


@pytest.mark.parametrize("status", [401, 403, 404, 429])
@pytest.mark.parametrize(
    ("headers", "retry_at"),
    [
        ({"Retry-After": "7200"}, NOW + 7200),
        ({"Retry-After": formatdate(NOW + 90, usegmt=True)}, NOW + 90),
        ({"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1800003600"}, NOW + 3600),
        ({"X-RateLimit-Remaining": "0"}, None),
    ],
)
def test_a_throttled_repo_is_never_withdrawn(repo, github, upstream, status, headers, retry_at):
    github.fail(NAME, status=status, headers=headers)
    assert failure(lambda: upstream.ls_refs("pt", NAME, ["HEAD"])) == ("throttled", retry_at)


def test_a_throttled_discovery_of_git(repo, github, upstream, quarantine, metrics):
    github.fail(NAME, status=429, headers={"Retry-After": "60"}, times=1)
    assert failure(lambda: upstream.fetch("pt", NAME, quarantine, [MISSING])) == ("throttled", NOW + 60)
    assert len(github.requests) == 1
    assert outcomes(metrics, OP_DISCOVERY, "throttled") == 1


@pytest.mark.parametrize("status", [301, 403, 500, 503])
def test_other_statuses_are_transient_and_never_followed(repo, github, ask, status):
    github.fail(NAME, status=status, headers={"Location": f"{github.origin}/other/repo"})
    assert failure(ask) == ("transient", None)
    assert [r.name for r in github.requests] == [NAME]


@pytest.mark.parametrize(
    ("headers", "expected"),
    [
        ({"Retry-After": "soon"}, None),
        ({"Retry-After": "-5"}, None),
        ({"Retry-After": "9" * 400}, None),
        ({"Retry-After": ""}, None),
        ({"Retry-After": "soon", "X-RateLimit-Reset": "1800000060"}, NOW + 60),
        ({"X-RateLimit-Reset": "nan"}, None),
        ({"Retry-After": "Fri, 15 Jan 2027 08:01:00 -0000"}, NOW + 60),
        ({}, None),
    ],
)
def test_malformed_deadlines_still_throttle(headers, expected):
    message = Message()
    for key, header in headers.items():
        message[key] = header
    assert goc_observer.classify(OP_FETCH, 429, message, NOW) == ("throttled", expected)


def test_an_unreachable_or_untrusted_upstream_is_transient(repo, github, connect, tmp_path, metrics):
    other = make_tls(tmp_path / "other")
    untrusting = connect(ca_file=other.ca_file)
    assert failure(lambda: untrusting.ls_refs("pt", NAME, ["HEAD"])) == ("transient", None)
    with socket.create_server(("127.0.0.1", 0)) as unused:
        port = unused.getsockname()[1]
    nowhere = connect(origin=f"https://127.0.0.1:{port}")
    assert failure(lambda: nowhere.ls_refs("pt", NAME, ["HEAD"])) == ("transient", None)
    assert github.requests == []
    assert outcomes(metrics, OP_DISCOVERY, "transient") == 2


# fetch


@pytest.mark.parametrize("framing", ["chunked", "length", "close"])
def test_fetch_gives_one_pack_and_counts_every_byte(repo, github, upstream, quarantine, metrics, framing):
    github.framing = framing
    repo.commit({"a": b"1"})
    pull = repo.commit({"big": bytes(range(256)) * 2000}, ref="refs/pull/1/head", parent=repo.oid("refs/heads/main"))
    tag = repo.tag("v1", pull)

    upstream.fetch("pt", NAME, quarantine, [pull, tag])

    assert len(packs(quarantine)) == 1
    refs = run_git(quarantine, "for-each-ref", "--format=%(refname) %(objectname)").decode().split("\n")[:-1]
    assert refs == [f"refs/new/0 {pull}", f"refs/new/1 {tag}"]
    run_git(quarantine, "rev-list", "--objects", pull, tag)
    for op, ops in ((OP_DISCOVERY, {"discovery"}), (OP_FETCH, {"ls-refs", "upload-pack"})):
        seen = [r for r in github.requests if r.op in ops]
        assert upstream_bytes(metrics, op, "sent") == sum(r.bytes_in for r in seen)
        assert upstream_bytes(metrics, op, "received") == sum(r.bytes_out for r in seen) > 0
        assert outcomes(metrics, op, "ok") == len(seen)


def test_fetch_asks_only_for_what_the_store_lacks(repo, github, upstream, quarantine, tmp_path):
    repo.commit({f"f{i}": bytes([i]) * 5000 + str(i).encode() for i in range(50)})
    store = tmp_path / "store.git"
    run_git(None, "clone", "--quiet", "--bare", "--no-local", str(repo.git_dir), str(store))
    (quarantine / "objects/info").mkdir(exist_ok=True)
    (quarantine / "objects/info/alternates").write_text(f"{store}/objects\n")
    new = repo.commit({"new": b"1"})

    upstream.fetch("pt", NAME, quarantine, [new])

    (pack,) = packs(quarantine)
    listing = run_git(None, "verify-pack", "-v", str(pack.with_suffix(".idx"))).decode()
    objects = [line[:40] for line in listing.splitlines() if line[40:41] == " "]
    assert new in objects
    # The commit, its tree and blob, and the old tree that completes the thin pack's delta.
    assert len(objects) <= 4


def test_a_large_request_is_relayed_whole(repo, github, upstream, quarantine, metrics, monkeypatch):
    monkeypatch.setitem(goc_upstream.FETCH_CONFIG, "http.postBuffer", "65536")
    repo.commit({f"d/{i}": b"%d" % i for i in range(1600)})
    tree = run_git(repo.git_dir, "ls-tree", "-r", "--object-only", "main").decode().split()

    upstream.fetch("pt", NAME, quarantine, tree)

    assert run_git(quarantine, "cat-file", "blob", tree[-1])
    posts = [r for r in github.requests if r.method == "POST"]
    assert any(r.headers.get("Transfer-Encoding") == "chunked" for r in posts)
    assert upstream_bytes(metrics, OP_FETCH, "sent") == sum(r.bytes_in for r in posts) > 65536


def test_objects_git_refuses_are_not_a_failure_of_upstream(repo, upstream, quarantine, metrics):
    bad = repo.commit({}, submodules={"m": ("--upload-pack=touch /tmp/x", MISSING)})
    assert failure(lambda: upstream.fetch("pt", NAME, quarantine, [bad])) == ("invalid", None)
    assert outcomes(metrics, OP_FETCH, "ok") == 1


def test_a_commit_upstream_lacks_is_not_found(repo, upstream, quarantine, metrics):
    main = repo.commit({"a": b"1"})
    assert failure(lambda: upstream.fetch("pt", NAME, quarantine, [main, MISSING])) == ("not_found", None)
    assert packs(quarantine) == []


def test_a_fetch_throttled_after_a_good_discovery(repo, github, upstream, quarantine, metrics):
    main = repo.commit({"a": b"1"})
    github.fail(NAME, status=429, headers={"Retry-After": "4000"}, op="upload-pack")
    assert failure(lambda: upstream.fetch("pt", NAME, quarantine, [main])) == ("throttled", NOW + 4000)
    assert github.count(NAME, "upload-pack") == 1
    assert outcomes(metrics, OP_DISCOVERY, "ok") == 1
    assert outcomes(metrics, OP_FETCH, "throttled") == 1

    github.recover(NAME)
    upstream.fetch("pt", NAME, quarantine, [main])


def test_a_404_on_the_transfer_withdraws_nothing(repo, github, upstream, quarantine):
    main = repo.commit({"a": b"1"})
    github.fail(NAME, status=404, op="upload-pack")
    assert failure(lambda: upstream.fetch("pt", NAME, quarantine, [main])) == ("transient", None)


@pytest.mark.parametrize(("framing", "size"), [("chunked", 1000), ("length", 1000), ("close", 1000), ("chunked", 0)])
def test_a_cut_body_is_transient_and_counted(repo, github, upstream, quarantine, metrics, framing, size):
    github.framing = framing
    main = repo.commit({"big": bytes(range(256)) * 2000})
    github.fail(NAME, op="upload-pack", cut_after=size)
    assert failure(lambda: upstream.fetch("pt", NAME, quarantine, [main])) == ("transient", None)
    assert outcomes(metrics, OP_FETCH, "transient") == 1
    assert upstream_bytes(metrics, OP_FETCH, "received") == sum(r.bytes_out for r in github.requests[1:])
    assert github.requests[-1].bytes_out == size
    assert packs(quarantine) == []


def test_a_short_body_is_cut_even_when_tls_ends_cleanly(github, connect, tmp_path, metrics):
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(tmp_path / "tls/tls.crt", tmp_path / "tls/tls.key")

    def serve_short(listener):
        with context.wrap_socket(listener.accept()[0], server_side=True) as conn:
            conn.recv(65536)
            conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 100\r\n\r\n0000")
            with contextlib.suppress(OSError):
                conn.unwrap()

    host = loopback()
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    with socket.create_server((host, 0), family=family) as listener:
        thread = threading.Thread(target=serve_short, args=(listener,))
        thread.start()
        short = connect(origin=f"https://localhost:{listener.getsockname()[1]}")
        assert failure(lambda: short.ls_refs("pt", NAME, ["HEAD"])) == ("transient", None)
        thread.join(10)
    assert outcomes(metrics, OP_DISCOVERY, "transient") == 1
    assert upstream_bytes(metrics, OP_DISCOVERY, "received") == 4


def test_a_silent_upstream_is_a_failure_before_the_last_main_counts_as_late(repo, github, connect, monkeypatch):
    limits = Limits()
    assert limits.min_refresh_interval_s + goc_upstream.LS_REFS_TIMEOUT_S < limits.fresh_window_s
    monkeypatch.setattr(goc_upstream, "LS_REFS_TIMEOUT_S", 1.2)
    repo.commit({"a": b"1"})
    github.fail(NAME, hang_s=30)
    upstream = connect()
    began = time.monotonic()
    assert failure(lambda: upstream.ls_refs("pt", NAME, ["HEAD"])) == ("transient", None)
    assert time.monotonic() - began < 10


def test_a_response_past_the_size_limit_is_cut_and_no_failure_of_upstream(repo, connect, quarantine, metrics):
    main = repo.commit({f"{i}": b"%d" % (i * 7919) * 40 for i in range(3000)})
    small = connect(max_fetch_bytes=20_000)
    assert failure(lambda: small.fetch("pt", NAME, quarantine, [main])) == ("invalid", None)
    assert upstream_bytes(metrics, OP_FETCH, "received") < 20_000 + 2 * goc_observer.CHUNK
    assert packs(quarantine) == []


# What a call leaves behind


@pytest.fixture
def calls(monkeypatch):
    """Every Call made, and a short wait for relays that git left hanging."""
    made = []
    original = goc_observer.Call

    def record(*args):
        made.append(original(*args))
        return made[-1]

    monkeypatch.setattr(goc_observer, "Call", record)
    monkeypatch.setattr(goc_observer, "SETTLE_S", 0.05)
    return made


@pytest.mark.parametrize("fault", [{"hang_s": 30}, {"hang_s": 30, "cut_after": 10}])
def test_a_timed_out_git_leaves_no_relay_and_no_socket(repo, github, connect, quarantine, calls, fault):
    main = repo.commit({"a": b"1"})
    github.fail(NAME, op="upload-pack", **fault)
    upstream = connect(fill_timeout_s=1)
    assert failure(lambda: upstream.fetch("pt", NAME, quarantine, [main])) == ("transient", None)
    (call,) = calls
    assert (call.running, call.sockets) == (0, set())
    assert upstream._observer._calls == {}


@pytest.mark.parametrize("framing", ["chunked", "length", "close"])
def test_a_fetch_with_no_room_left_is_cut_midway(repo, github, upstream, quarantine, metrics, calls, framing):
    github.framing = framing
    size = 8 * 1024**2
    main = repo.commit({"big": random.Random(0).randbytes(size)})  # noqa: S311
    room = iter([True] * 3)

    def has_room():
        return not github.count(NAME, "upload-pack") or next(room, False)

    with pytest.raises(UpstreamError) as caught:
        upstream.fetch("pt", NAME, quarantine, [main], has_room)

    assert (caught.value.kind, caught.value.retry_at) == ("transient", None)
    assert packs(quarantine) == []
    (call,) = calls
    assert (call.running, call.sockets) == (0, set())
    assert upstream._observer._calls == {}
    assert outcomes(metrics, OP_FETCH, "transient") == 1
    *whole, cut = github.requests
    whole = [r for r in whole if r.op == "ls-refs"]
    assert outcomes(metrics, OP_FETCH, "ok") == len(whole)
    assert upstream_bytes(metrics, OP_FETCH, "sent") == sum(r.bytes_in for r in [*whole, cut])
    received = upstream_bytes(metrics, OP_FETCH, "received") - sum(r.bytes_out for r in whole)
    assert received == call.exchanges[-1].received
    assert 4 <= received <= 4 * goc_observer.CHUNK < size


def test_close_fails_the_calls_in_progress(repo, github, quarantine, connect, calls):
    main = repo.commit({"a": b"1"})
    gate = github.gate(NAME)
    upstream = connect()
    failures = []
    thread = threading.Thread(
        target=lambda: failures.append(failure(lambda: upstream.fetch("pt", NAME, quarantine, [main])))
    )
    thread.start()
    assert gate.arrived.wait(10)
    upstream.close()
    thread.join(10)
    assert failures == [("transient", None)]
    assert calls[0].sockets == set()


def test_a_request_after_the_call_was_cut_never_leaves(repo, github, upstream):
    repo.commit({"a": b"1"})
    with upstream._observer.call("pt", NAME, 1000, 10) as (token, call):
        call.cut()
        assert raw_request(upstream, token, call, "GET", GET_REFS)[0] == 502
    assert github.requests == []


# The loopback listener


def test_the_listener_serves_only_a_running_calls_two_requests(repo, github, upstream):
    repo.commit({"a": b"1"})
    with upstream._observer.call("pt", NAME, 10_000, 10) as (token, call):
        for method, tail in (
            ("GET", "info/refs?service=git-receive-pack"),
            ("GET", "info/refs"),
            ("GET", "HEAD"),
            ("GET", "git-upload-pack"),
            ("POST", GET_REFS),
            ("POST", "git-receive-pack"),
            ("GET", f"../../other/repo.git/{GET_REFS}"),
        ):
            assert raw_request(upstream, token, call, method, tail)[0] == 404
        assert raw_request(upstream, "guess", call, "GET", GET_REFS)[0] == 404
        assert github.requests == []
        status, body = raw_request(upstream, token, call, "GET", GET_REFS)
        assert (status, body[:4]) == (200, b"001e")
    assert raw_request(upstream, token, call, "GET", GET_REFS)[0] == 404
    assert len(github.requests) == 1


def test_only_gits_own_headers_go_upstream(repo, github, upstream, caplog):
    caplog.set_level("DEBUG")
    repo.commit({"a": b"1"})
    sent = {"Authorization": "Basic c2VjcmV0", "Cookie": "secret=1", "X-Other": "1", "Git-Protocol": "version=2"}
    with upstream._observer.call("pt", NAME, 10_000, 10) as (token, call):
        assert raw_request(upstream, token, call, "GET", GET_REFS, headers=sent)[0] == 200
    assert set(github.requests[0].headers) == {"Host", "Accept-Encoding", "Git-Protocol"}
    assert token not in caplog.text
    assert "secret" not in caplog.text


@pytest.mark.parametrize("headers", ["Content-Length: 100", "Transfer-Encoding: chunked"])
def test_a_git_that_hangs_up_in_its_request(repo, github, upstream, metrics, headers):
    repo.commit({"a": b"1"})
    with upstream._observer.call("pt", NAME, 1000, 10) as (token, _):
        port = upstream._observer._listener.server_port
        with socket.create_connection(("127.0.0.1", port)) as sock:
            head = f"POST /{token}/{NAME}.git/git-upload-pack HTTP/1.1\r\n{headers}\r\n\r\n"
            sock.sendall(head.encode() + (b"64\r\n" if "chunked" in headers else b"") + b"0000")
            sock.shutdown(socket.SHUT_WR)
            assert sock.recv(100).startswith(b"HTTP/1.1 502")
    assert outcomes(metrics, OP_FETCH, "transient") == 1


# The fixtures themselves


def test_repo_builder_is_deterministic_and_covers_every_entry_kind(tmp_path):
    def build(root):
        repo = RepoBuilder(root, "Owner/Repo.git")
        first = repo.commit({"a": b"1", 'odd "name"\\\n': b"2", "run": ("100755", b"#!"), "ln": ("120000", b"a")})
        second = repo.commit({"a": None}, submodules={"sub/x": ("../x.git", first), "bare": (None, first)})
        return repo, first, second

    repo, first, second = build(tmp_path / "one")
    assert build(tmp_path / "two")[1:] == (first, second)
    assert repo.git_dir == tmp_path / "one/owner/repo.git"
    tree = run_git(repo.git_dir, "ls-tree", "-r", "-z", second).decode().split("\0")[:-1]
    assert {entry.partition("\t")[2]: entry[:6] for entry in tree} == {
        ".gitmodules": "100644",
        "bare": "160000",
        "ln": "120000",
        'odd "name"\\\n': "100644",
        "run": "100755",
        "sub/x": "160000",
    }
    assert b"bare" not in run_git(repo.git_dir, "cat-file", "blob", f"{second}:.gitmodules")
    repo.tag("v1", first)
    repo.delete_ref("refs/tags/v1")
    assert repo.oid("refs/tags/v1") is None


def test_the_fake_serves_any_case_and_an_optional_suffix(repo, github):
    main = repo.commit({"a": b"1"})
    for path in ("PyTorch/PyTorch", "pytorch/pytorch.git"):
        out = run_git(None, "ls-remote", f"{github.origin}/{path}", env={"GIT_SSL_CAINFO": str(github.ca_file)})
        assert main in out.decode()
    assert github.count("PyTorch/pytorch", "discovery") == 2


@pytest.mark.parametrize("path", ["/a/b/HEAD", f"/-bad/b/{GET_REFS}", "/a/b/git-upload-pack"])
def test_the_fake_serves_nothing_else(github, path):
    context = ssl.create_default_context(cafile=github.ca_file)
    conn = http.client.HTTPSConnection("localhost", github.server_port, context=context, timeout=10)
    conn.request("GET", path)
    assert conn.getresponse().status == 404
    conn.close()
    assert github.requests == []


def test_a_hang_and_a_limited_fault_pass(repo, github, upstream):
    repo.commit({"a": b"1"})
    github.fail(NAME, status=500, times=1)
    github.fail(NAME, hang_s=0.01, op="ls-refs", times=1)
    assert failure(lambda: upstream.ls_refs("pt", NAME, ["HEAD"])) == ("transient", None)
    assert upstream.ls_refs("pt", NAME, ["HEAD"]).head == "refs/heads/main"
    assert upstream.ls_refs("pt", NAME, ["HEAD"]).head == "refs/heads/main"
