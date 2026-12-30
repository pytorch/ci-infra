"""Unit tests for git_object_cache_probe.py, with real sockets and TLS on this host."""

import errno
import http.server
import json
import re
import runpy
import socket
import sys
import threading
from pathlib import Path

import git_object_cache_probe as probe
import pytest
from git_object_cache_probe import CONNECTED, TIMED_OUT, CheckError

MODULE = Path(__file__).resolve().parents[3] / "modules" / "git-object-cache"
sys.path.insert(0, str(MODULE / "scripts" / "python"))

from goc_fixtures import LoopbackServer, loopback, make_tls  # noqa: E402

FIXTURES = MODULE / "fixtures" / "v1"
MISS = json.loads((FIXTURES / "lookup_miss_unknown.json").read_text())
OID = MISS["oid"]


class FakeTime:
    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


@pytest.fixture
def mount(tmp_path, monkeypatch):
    """A valid configuration, on a file system that refuses writes as a read-only one does."""
    directory = tmp_path / "v1"
    directory.mkdir()
    (directory / "config.json").write_text((FIXTURES / "config.json").read_text())
    (directory / "ca.pem").write_bytes(make_tls(tmp_path / "tls").ca_file.read_bytes())
    monkeypatch.setattr(probe, "MOUNT", directory)

    def touch(path):
        raise OSError(errno.EROFS, "Read-only file system")

    monkeypatch.setattr(Path, "touch", touch)
    return directory


@pytest.fixture
def replica(tmp_path):
    """Starts servers that give every lookup one answer: (their origin, the paths they were asked)."""
    servers = []

    def start(body, status=200, tls=None):
        asked = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                asked.append(self.path)
                self.send_response(status)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        server = LoopbackServer(Handler, tls or make_tls(tmp_path / "other-tls"))
        servers.append(server)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return f"https://localhost:{server.server_address[1]}", asked

    yield start
    for server in servers:
        server.shutdown()
        server.server_close()


@pytest.fixture
def script(monkeypatch):
    """Gives connect() these outcomes, in order; a list per (host, port), its last one repeating."""

    def install(outcomes):
        seen = []

        def connect(host, port):
            seen.append((host, port))
            queue = outcomes[(host, port)]
            return queue.pop(0) if len(queue) > 1 else queue[0]

        monkeypatch.setattr(probe, "connect", connect)
        monkeypatch.setattr(probe, "time", FakeTime())
        return seen

    return install


def _listener(backlog):
    host = loopback()
    server = socket.socket(socket.AF_INET6 if ":" in host else socket.AF_INET)
    server.bind((host, 0))
    if backlog is not None:
        server.listen(backlog)
    return server, server.getsockname()[1]


def test_connect_tells_an_open_port_from_a_refusing_one():
    server, port = _listener(backlog=5)
    with server:
        assert probe.connect(loopback(), port) == CONNECTED
    server, port = _listener(backlog=None)
    with server:
        assert "ConnectionRefusedError" in probe.connect(loopback(), port)


def test_connect_times_out_on_silence(monkeypatch):
    monkeypatch.setattr(probe, "CONNECT_TIMEOUT_SECONDS", 0.2)
    server, port = _listener(backlog=0)
    waiting = []
    with server:
        # Nobody accepts, so the kernel drops the handshakes that no longer fit in the queue.
        for _ in range(4):
            client = socket.socket(server.family)
            client.setblocking(False)
            client.connect_ex(server.getsockname())
            waiting.append(client)
        assert probe.connect(loopback(), port) == TIMED_OUT
        for client in waiting:
            client.close()


def test_connect_does_not_take_a_missing_name_for_silence(monkeypatch):
    def getaddrinfo(*args, **kwargs):
        raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")

    monkeypatch.setattr(probe.socket, "getaddrinfo", getaddrinfo)
    assert probe.connect("git-a", 443).startswith("no address")


def test_connect_is_no_timeout_when_one_address_answers_otherwise(monkeypatch):
    server, silent = _listener(backlog=None)
    server.close()
    entry = (server.family, socket.SOCK_STREAM, 0, "", (loopback(), silent))
    real = socket.socket.connect
    calls = []

    def connect(self, address):
        calls.append(address)
        if len(calls) == 1:
            raise TimeoutError
        return real(self, address)

    fake = type("Fake", (socket.socket,), {"connect": connect})
    monkeypatch.setattr(probe.socket, "getaddrinfo", lambda *a, **k: [entry, entry])
    monkeypatch.setattr(probe.socket, "socket", fake)
    outcome = probe.connect("git-a", 443)
    assert outcome != TIMED_OUT
    assert "ConnectionRefusedError" in outcome


def test_open_port_may_take_a_moment(script):
    seen = script({("a", 443): [TIMED_OUT, "ConnectionRefusedError", CONNECTED]})
    probe.expect_open("a", 443)
    assert len(seen) == 3


def test_open_port_fails_when_it_stays_closed(script):
    script({("a", 443): [TIMED_OUT]})
    with pytest.raises(CheckError, match="a port 443 cannot be reached: timed out"):
        probe.expect_open("a", 443)


def test_blocked_port_needs_timeouts_in_a_row(script):
    seen = script(
        {("a", 443): [CONNECTED, TIMED_OUT, TIMED_OUT, CONNECTED, TIMED_OUT, TIMED_OUT, TIMED_OUT, CONNECTED]}
    )
    probe.expect_blocked("a", 443)
    assert len(seen) == 7


@pytest.mark.parametrize("outcome", [CONNECTED, "ConnectionRefusedError: refused", "no address: unknown"])
def test_blocked_port_fails_on_anything_but_silence(script, outcome):
    script({("a", 443): [outcome]})
    with pytest.raises(CheckError, match=f"not blocked by a NetworkPolicy: {re.escape(outcome)}"):
        probe.expect_blocked("a", 443)


def test_check_mount_returns_the_configuration(mount):
    assert probe.check_mount() == json.loads((FIXTURES / "config.json").read_text())


@pytest.mark.parametrize(
    ("file", "content", "problem"),
    [
        ("config.json", None, "no valid configuration"),
        ("config.json", "{", "no valid configuration"),
        ("config.json", '{"version": 2, "replicas": ["https://a"], "roots": [{}]}', "no version 1"),
        ("config.json", '{"version": 1, "replicas": [], "roots": [{}]}', "no version 1"),
        ("ca.pem", None, "no valid configuration"),
        ("ca.pem", "not a certificate", "no valid configuration"),
    ],
)
def test_check_mount_refuses_an_invalid_configuration(mount, file, content, problem):
    if content is None:
        (mount / file).unlink()
    else:
        (mount / file).write_text(content)
    with pytest.raises(CheckError, match=problem):
        probe.check_mount()


def test_check_mount_refuses_a_writable_mount(mount, monkeypatch):
    monkeypatch.setattr(Path, "touch", lambda path: None)
    with pytest.raises(CheckError, match="is writable"):
        probe.check_mount()


def test_check_mount_wants_a_read_only_mount_not_missing_permissions(mount, monkeypatch):
    def touch(path):
        raise PermissionError(errno.EACCES, "Permission denied")

    monkeypatch.setattr(Path, "touch", touch)
    with pytest.raises(CheckError, match="not because it is read-only"):
        probe.check_mount()


def _trusted(mount, tmp_path):
    tls = make_tls(tmp_path / "trusted")
    (mount / "ca.pem").write_bytes(tls.ca_file.read_bytes())
    return tls


def test_lookup_returns_the_answer(mount, tmp_path, replica):
    origin, asked = replica(json.dumps(MISS).encode(), tls=_trusted(mount, tmp_path))
    assert probe.lookup(probe.open_replica(origin), "not-registered", OID, "pin") == MISS
    assert asked == [f"/v1/lookup/not-registered/{OID}?profile=pin"]


def test_lookup_trusts_only_the_mounted_ca(mount, replica):
    origin, asked = replica(json.dumps(MISS).encode())
    with pytest.raises(CheckError, match="CERTIFICATE_VERIFY_FAILED"):
        probe.lookup(probe.open_replica(origin), "not-registered", OID, "pin")
    assert asked == []


@pytest.mark.parametrize(
    ("body", "status", "problem"),
    [
        (b"", 503, "HTTP 503"),
        (b"<html>", 200, "JSONDecodeError"),
        (json.dumps({**MISS, "repoId": "pt"}).encode(), 200, "the answer to another one"),
        (json.dumps({**MISS, "version": 2}).encode(), 200, "the answer to another one"),
    ],
)
def test_lookup_refuses_a_bad_answer(mount, tmp_path, replica, body, status, problem):
    origin, _ = replica(body, status, _trusted(mount, tmp_path))
    with pytest.raises(CheckError, match=problem):
        probe.lookup(probe.open_replica(origin), "not-registered", OID, "pin")


POD_IP = "2001:db8::7"
OPEN = {("git-a.git-object-cache.svc", 443): [CONNECTED], ("git-b.git-object-cache.svc", 443): [CONNECTED]}
ALLOWED = {
    **OPEN,
    (POD_IP, 8443): [CONNECTED],
    ("git-a.git-object-cache.svc", 8444): [TIMED_OUT],
    ("git-object-cache-metrics.git-object-cache.svc", 9090): [TIMED_OUT],
    (POD_IP, 9090): [TIMED_OUT],
}


def test_allowed_pod_reads_every_replica_and_no_other_port(mount, script, monkeypatch):
    seen = script({key: list(value) for key, value in ALLOWED.items()})
    asked = []
    monkeypatch.setattr(probe, "lookup", lambda replica, *what: asked.append((replica.host, *what)))
    assert probe.allowed(POD_IP).startswith("2 replicas answer")
    assert [host for host, *_ in asked] == ["git-a.git-object-cache.svc", "git-b.git-object-cache.svc"]
    assert set(seen) == set(ALLOWED)


@pytest.mark.parametrize("key", [key for key, value in ALLOWED.items() if value == [TIMED_OUT]])
def test_allowed_pod_fails_on_each_port_that_is_open(mount, script, monkeypatch, key):
    script({**{k: list(v) for k, v in ALLOWED.items()}, key: [CONNECTED]})
    monkeypatch.setattr(probe, "lookup", lambda *args: None)
    with pytest.raises(CheckError, match=f"{re.escape(key[0])} port {key[1]} is not blocked"):
        probe.allowed(POD_IP)


def test_allowed_pod_needs_a_live_address_before_silence_counts(mount, script, monkeypatch):
    script({**{k: list(v) for k, v in ALLOWED.items()}, (POD_IP, 8443): [TIMED_OUT]})
    monkeypatch.setattr(probe, "lookup", lambda *args: None)
    with pytest.raises(CheckError, match="port 8443 cannot be reached"):
        probe.allowed(POD_IP)


GITHUB = ("github.com", 443)
REPLICA = ("git-a.git-object-cache.svc", 443)


def test_denied_pod_passes_on_silence(tmp_path, script, monkeypatch):
    monkeypatch.setattr(probe, "MOUNT", tmp_path / "absent")
    script({GITHUB: [CONNECTED], REPLICA: [TIMED_OUT]})
    assert "is blocked" in probe.denied()


@pytest.mark.parametrize(
    ("outcomes", "problem"),
    [
        ({GITHUB: [CONNECTED], REPLICA: [CONNECTED]}, "not blocked by a NetworkPolicy: connected"),
        ({GITHUB: [CONNECTED], REPLICA: ["no address: unknown"]}, "not blocked by a NetworkPolicy: no address"),
        ({GITHUB: [TIMED_OUT], REPLICA: [TIMED_OUT]}, "github.com port 443 cannot be reached"),
    ],
)
def test_denied_pod_fails(tmp_path, script, monkeypatch, outcomes, problem):
    monkeypatch.setattr(probe, "MOUNT", tmp_path / "absent")
    script(outcomes)
    with pytest.raises(CheckError, match=problem):
        probe.denied()


def test_denied_pod_has_no_mount(mount):
    with pytest.raises(CheckError, match="exists"):
        probe.denied()


def test_unconfigured_pod_wants_an_empty_mount(mount):
    with pytest.raises(CheckError, match=r"holds config\.json, ca\.pem"):
        probe.unconfigured()
    (mount / "config.json").unlink()
    (mount / "ca.pem").unlink()
    assert "finds no configuration" in probe.unconfigured()
    mount.rmdir()
    with pytest.raises(CheckError, match="not mounted"):
        probe.unconfigured()


@pytest.mark.parametrize("marked", [True, False])
def test_main_prints_the_result_line_only_when_asked(monkeypatch, capsys, marked):
    if marked:
        monkeypatch.setenv("PROBE_MARKER", "MARK=")
        monkeypatch.setenv("NODE_NAME", "node-1")
    monkeypatch.setattr(sys, "argv", ["probe", "unconfigured"])
    monkeypatch.setattr(Path, "is_dir", lambda path: True)
    monkeypatch.setattr(Path, "exists", lambda path: False)
    runpy.run_path(probe.__file__, run_name="__main__")
    out = capsys.readouterr().out.splitlines()
    assert out[0].startswith("PASS: ")
    assert [json.loads(line.removeprefix("MARK="))["node"] for line in out[1:]] == (["node-1"] if marked else [])
