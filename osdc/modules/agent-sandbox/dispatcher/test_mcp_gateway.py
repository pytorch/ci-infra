"""Tests for registering MCP-granted tasks with every MCP gateway pod."""

import json
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import mcp_gateway
import pytest
from manifest import McpService

TOKEN = "gateway-token"  # noqa: S105  (a test fixture)
SERVICES = (McpService("github", ("pytorch/pytorch",), ("issues",)),)


class HTTPServerV6(ThreadingHTTPServer):
    # Threaded with daemon threads, so shutting a fake pod down never waits on a request.
    address_family = socket.AF_INET6
    daemon_threads = True


def fake_pod(answer=(204, None)):
    """A gateway pod's admin port: records (method, path, token, body), answers `answer`."""
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def _serve(self):
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length)) if length else None
            seen.append((self.command, self.path, self.headers.get("Authorization"), body))
            code, doc = answer
            payload = json.dumps(doc).encode() if doc is not None else b""
            self.send_response(code)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        do_PUT = do_DELETE = _serve

        def log_message(self, *a):
            pass

    server = HTTPServerV6(("::1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, seen


def closed_port() -> int:
    s = socket.socket(socket.AF_INET6)
    s.bind(("::1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


@pytest.fixture
def pods(tmp_path, monkeypatch):
    """pods(*answers) -> the fake pods' records; gateway_pods() returns their addresses."""
    (tmp_path / "token").write_text(TOKEN + "\n")
    monkeypatch.setattr(mcp_gateway, "TOKEN_FILE", str(tmp_path / "token"))
    servers = []

    def _pods(*answers, extra=()):
        records = []
        for answer in answers:
            server, seen = fake_pod(answer)
            servers.append(server)
            records.append((("::1", server.server_address[1]), seen))
        monkeypatch.setattr(mcp_gateway, "gateway_pods", lambda: [a for a, _ in records] + list(extra))
        return [seen for _, seen in records]

    yield _pods
    for s in servers:
        s.shutdown()
        s.server_close()


def test_register_sends_the_token_and_body(pods):
    (seen,) = pods((204, None))
    mcp_gateway.register("aaaaaaaaaaaa", "fd00::42", SERVICES, 1_000)
    ((method, path, token, body),) = seen
    assert (method, path, token) == ("PUT", "/v1/tasks/aaaaaaaaaaaa", f"Bearer {TOKEN}")
    assert body == {
        "pod_ip": "fd00::42",
        "expires_at": 1_000,
        "services": {"github": {"repos": ["pytorch/pytorch"], "toolsets": ["issues"]}},
    }


def test_registrations_go_to_every_gateway_pod_and_are_resent(pods, monkeypatch):
    monkeypatch.setattr(mcp_gateway, "REREGISTER_S", 0.2)
    first, second = pods((204, None), (204, None))
    mcp_gateway.register("aaaaaaaaaaaa", "fd00::42", SERVICES, 1_000)
    stop = threading.Event()
    thread = mcp_gateway.keep_registered("aaaaaaaaaaaa", "fd00::42", SERVICES, 1_000, stop)
    time.sleep(0.7)
    stop.set()
    thread.join(timeout=2)
    counts = [len([s for s in seen if s[0] == "PUT"]) for seen in (first, second)]
    assert all(c >= 3 for c in counts), counts  # the first registration and at least two re-sends
    time.sleep(0.4)
    assert [len([s for s in seen if s[0] == "PUT"]) for seen in (first, second)] == counts  # none after stop
    mcp_gateway.unregister("aaaaaaaaaaaa")
    for seen in (first, second):
        assert seen[-1][:3] == ("DELETE", "/v1/tasks/aaaaaaaaaaaa", f"Bearer {TOKEN}")


def test_one_pod_down_still_registers(pods):
    (seen,) = pods((204, None), extra=[("::1", closed_port())])
    mcp_gateway.register("aaaaaaaaaaaa", "fd00::42", SERVICES, 1_000)
    assert len(seen) == 1


def test_any_refusal_fails_the_registration(pods):
    pods((204, None), (422, {"error": "github: the GitHub App is not installed on a/b"}))
    with pytest.raises(mcp_gateway.GatewayError, match="not installed on a/b"):
        mcp_gateway.register("aaaaaaaaaaaa", "fd00::42", SERVICES, 1_000)


@pytest.mark.parametrize(
    ("answer", "message"),
    [
        ((422, {"error": "x refused"}), "x refused"),
        ((503, {"error": "github: GitHub App credential not configured"}), "not configured"),
        ((500, {"error": "boom"}), "no MCP gateway pod accepted"),
    ],
)
def test_register_raises_the_gateways_reason(pods, answer, message):
    pods(answer)
    with pytest.raises(mcp_gateway.GatewayError, match=message):
        mcp_gateway.register("aaaaaaaaaaaa", "fd00::42", SERVICES, 1_000)


def test_every_pod_unreachable_fails_the_registration(pods):
    pods(extra=[("::1", closed_port())])
    with pytest.raises(mcp_gateway.GatewayError, match="no MCP gateway pod accepted"):
        mcp_gateway.register("aaaaaaaaaaaa", "fd00::42", SERVICES, 1_000)


def test_no_pods_fails_the_registration(pods):
    pods()
    with pytest.raises(mcp_gateway.GatewayError, match="no MCP gateway pod"):
        mcp_gateway.register("aaaaaaaaaaaa", "fd00::42", SERVICES, 1_000)


def test_no_token_is_an_error(pods, tmp_path, monkeypatch):
    pods((204, None))
    monkeypatch.setattr(mcp_gateway, "TOKEN_FILE", str(tmp_path / "missing"))
    with pytest.raises(mcp_gateway.GatewayError, match="token"):
        mcp_gateway.register("aaaaaaaaaaaa", "fd00::42", SERVICES, 1_000)


def test_unregister_never_raises(pods, monkeypatch, capsys):
    pods(extra=[("::1", closed_port())])
    mcp_gateway.unregister("aaaaaaaaaaaa")

    def no_pods():
        raise mcp_gateway.GatewayError("cannot find the MCP gateway pods")

    monkeypatch.setattr(mcp_gateway, "gateway_pods", no_pods)
    mcp_gateway.unregister("aaaaaaaaaaaa")
    assert "aaaaaaaaaaaa" in capsys.readouterr().out


def test_a_failed_resend_is_logged_not_raised(pods, monkeypatch, capsys):
    monkeypatch.setattr(mcp_gateway, "REREGISTER_S", 0.1)
    pods((500, {"error": "boom"}))
    stop = threading.Event()
    thread = mcp_gateway.keep_registered("aaaaaaaaaaaa", "fd00::42", SERVICES, 1_000, stop)
    time.sleep(0.35)
    stop.set()
    thread.join(timeout=2)
    assert not thread.is_alive()
    assert "re-sending" in capsys.readouterr().out


def test_gateway_pods_resolves_every_address(monkeypatch):
    infos = [
        (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("fd00::1", 8081, 0, 0)),
        (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("fd00::2", 8081, 0, 0)),
        (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("fd00::1", 8081, 0, 0)),
    ]
    monkeypatch.setattr(mcp_gateway.socket, "getaddrinfo", lambda host, port, **kw: infos)
    assert mcp_gateway.gateway_pods() == [("fd00::1", 8081), ("fd00::2", 8081)]

    def unresolvable(host, port, **kw):
        raise socket.gaierror("Name or service not known")

    monkeypatch.setattr(mcp_gateway.socket, "getaddrinfo", unresolvable)
    with pytest.raises(mcp_gateway.GatewayError, match="cannot find the MCP gateway pods"):
        mcp_gateway.gateway_pods()
