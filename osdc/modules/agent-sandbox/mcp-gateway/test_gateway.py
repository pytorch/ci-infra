"""Tests for the MCP gateway against a fake upstream MCP server, both on ::1."""

import contextlib
import http.client
import json
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler
from typing import ClassVar

import gateway
import pytest
from gateway_registry import Registry

TOKEN = "admin-token"  # noqa: S105  (a test fixture)
TASK = "aaaaaaaaaaaa"
GITHUB = {"github": {"repos": ["pytorch/pytorch"], "toolsets": ["issues"]}}
CALL = {
    "jsonrpc": "2.0",
    "id": 3,
    "method": "tools/call",
    "params": {"name": "issue_read", "arguments": {"secret_arg": "XYZZY"}},
}


class Upstream(BaseHTTPRequestHandler):
    """A stand-in MCP server: records each request, answers per `mode`."""

    seen: ClassVar[list] = []
    mode = "json"

    def _serve(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        Upstream.seen.append((self.command, self.path, dict(self.headers), body))
        if Upstream.mode == "slow":
            time.sleep(2)
        if Upstream.mode == "sse":
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.write(b"data: one\n\n")
            self.wfile.flush()
            time.sleep(1.5)
            self.wfile.write(b"data: two\n\n")
            self.wfile.flush()
            return
        payload = json.dumps({"jsonrpc": "2.0", "id": 1, "result": {}}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Mcp-Session-Id", "session-1")
        if Upstream.mode == "leak":
            self.send_header("Authorization", "Bearer upstream-secret")
            self.send_header("Set-Cookie", "a=b")
        self.end_headers()
        with contextlib.suppress(BrokenPipeError):  # the gateway gave up on a slow answer
            self.wfile.write(payload)

    do_POST = do_GET = do_DELETE = _serve

    def log_message(self, fmt, *args):
        pass


class FakeCredentials:
    def __init__(self):
        self.prepared = []
        self.fail_prepare = None
        self.fail_header = None

    def prepare(self, task_id, grant):
        if self.fail_prepare:
            raise self.fail_prepare
        self.prepared.append((task_id, grant))

    def header(self, grant):
        if self.fail_header:
            raise self.fail_header
        return "Bearer minted-" + ",".join(grant.repos)


class Gateway:
    def __init__(self, mcp_port, admin_port, registry, creds, upstream_port):
        self.mcp_port, self.admin_port = mcp_port, admin_port
        self.registry, self.creds, self.upstream_port = registry, creds, upstream_port

    def register(self, services=None, pod_ip="::1", expires_at=None, task=TASK, token=TOKEN):
        body = {
            "pod_ip": pod_ip,
            "expires_at": int(time.time()) + 600 if expires_at is None else expires_at,
            "services": GITHUB if services is None else services,
        }
        return admin(self, "PUT", f"/v1/tasks/{task}", json.dumps(body).encode(), token)

    def call(self, path="/github/mcp", body=CALL, method="POST", headers=None):
        conn = http.client.HTTPConnection("::1", self.mcp_port, timeout=10)
        data = json.dumps(body).encode() if body is not None and method == "POST" else None
        conn.request(method, path, data, {"Content-Type": "application/json", **(headers or {})})
        resp = conn.getresponse()
        return resp.status, dict(resp.getheaders()), resp.read()


def admin(gw, method, path, body=None, token=TOKEN):
    conn = http.client.HTTPConnection("::1", gw.admin_port, timeout=10)
    headers = {"Authorization": f"Bearer {token}"} if token is not None else {}
    conn.request(method, path, body, headers)
    resp = conn.getresponse()
    return resp.status, resp.read()


@pytest.fixture
def start(tmp_path, monkeypatch):
    """start() -> a running gateway with one fake upstream; call it after monkeypatching."""
    (tmp_path / "token").write_text(TOKEN + "\n")
    monkeypatch.setattr(gateway, "ADMIN_TOKEN_FILE", str(tmp_path / "token"))
    Upstream.seen = []
    Upstream.mode = "json"
    running = []

    def _start(upstream_url=None):
        up = gateway.HTTPServerV6(("::1", 0), Upstream)
        threading.Thread(target=up.serve_forever, daemon=True).start()
        creds = FakeCredentials()
        url = upstream_url or f"http://[::1]:{up.server_address[1]}/"
        services = {"github": (url, creds), "grafana": (url, FakeCredentials())}
        registry = Registry()
        mcp, adm = gateway.servers(registry, services, 0, 0, host="::1")
        for s in (mcp, adm):
            threading.Thread(target=s.serve_forever, daemon=True).start()
        running.extend([up, mcp, adm])
        return Gateway(mcp.server_address[1], adm.server_address[1], registry, creds, up.server_address[1])

    yield _start
    for s in running:
        s.shutdown()
        s.server_close()


def raw(port, data: bytes, wait: float = 3.0) -> bytes:
    """Send bytes on a fresh connection; return what comes back before close or `wait`."""
    with socket.create_connection(("::1", port), timeout=wait) as sock:
        sock.sendall(data)
        chunks = []
        try:
            while chunk := sock.recv(65536):
                chunks.append(chunk)
        except TimeoutError:
            pass
        return b"".join(chunks)


# --- Who may call -------------------------------------------------------------------------


def test_unregistered_expired_or_ungranted_is_403_before_the_body(start):
    gw = start()
    head = b"POST /github/mcp HTTP/1.1\r\nHost: x\r\nContent-Length: 2097152\r\n\r\n"
    assert raw(gw.mcp_port, head).startswith(b"HTTP/1.0 403")  # unregistered, body never sent
    assert gw.register(pod_ip="2600::9")[0] == 204  # someone else's address
    assert raw(gw.mcp_port, head).startswith(b"HTTP/1.0 403")
    assert gw.register(expires_at=int(time.time()) - 1)[0] == 204  # expired
    assert gw.call()[0] == 403
    assert gw.register()[0] == 204
    assert gw.call("/grafana/mcp")[0] == 403  # a known service, not granted
    assert gw.call("/other/mcp")[0] == 403  # no such service
    assert Upstream.seen == []


def test_admin_without_the_right_token_is_401_before_the_body(start, tmp_path):
    gw = start()
    body = json.dumps({"pod_ip": "::1", "expires_at": 1, "services": GITHUB}).encode()
    assert admin(gw, "PUT", f"/v1/tasks/{TASK}", body, token=None)[0] == 401
    assert admin(gw, "PUT", f"/v1/tasks/{TASK}", body, token="wrong")[0] == 401
    assert admin(gw, "DELETE", f"/v1/tasks/{TASK}", token="wrong")[0] == 401
    head = f"PUT /v1/tasks/{TASK} HTTP/1.1\r\nHost: x\r\nContent-Length: 999999\r\n\r\n".encode()
    assert raw(gw.admin_port, head).startswith(b"HTTP/1.0 401")
    (tmp_path / "token").write_text("")  # an unreadable or empty token refuses everyone
    assert admin(gw, "PUT", f"/v1/tasks/{TASK}", body, token="")[0] == 401
    assert gw.registry.lookup("::1") is None


@pytest.mark.parametrize(
    "body",
    [
        b"not json",
        b"[]",
        json.dumps({"pod_ip": "nope", "expires_at": 1, "services": GITHUB}).encode(),
        json.dumps({"pod_ip": "::1", "expires_at": "1", "services": GITHUB}).encode(),
        json.dumps({"pod_ip": "::1", "expires_at": 1, "services": {"gitlab": GITHUB["github"]}}).encode(),
        json.dumps({"pod_ip": "::1", "expires_at": 1, "services": {"github": {"repos": "x"}}}).encode(),
        json.dumps({"pod_ip": "::1", "expires_at": 1, "services": {}}).encode(),
    ],
)
def test_a_malformed_registration_is_400(start, body):
    gw = start()
    assert admin(gw, "PUT", f"/v1/tasks/{TASK}", body)[0] == 400
    assert admin(gw, "PUT", "/v1/tasks/not-a-task", json.dumps({}).encode())[0] in (400, 404)


def test_admin_paths(start):
    gw = start()
    assert admin(gw, "PUT", "/v1/other")[0] == 404
    assert admin(gw, "GET", "/v1/tasks/x")[0] == 404
    head = f"PUT /v1/tasks/{TASK} HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer {TOKEN}\r\n\r\n".encode()
    assert raw(gw.admin_port, head).startswith(b"HTTP/1.0 411")
    big = f"PUT /v1/tasks/{TASK} HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer {TOKEN}\r\nContent-Length: 999999\r\n\r\n"
    assert raw(gw.admin_port, big.encode()).startswith(b"HTTP/1.0 413")


def test_put_then_delete_registration(start):
    gw = start()
    assert gw.register()[0] == 204
    assert gw.call()[0] == 200
    assert admin(gw, "DELETE", f"/v1/tasks/{TASK}")[0] == 204
    assert gw.call()[0] == 403
    assert admin(gw, "DELETE", f"/v1/tasks/{TASK}")[0] == 204


def test_registration_prepares_each_service_credential(start):
    gw = start()
    gw.register()
    ((task, grant),) = gw.creds.prepared
    assert task == TASK
    assert (grant.repos, grant.toolsets) == (("pytorch/pytorch",), ("issues",))


def test_refused_and_not_configured_credentials(start):
    gw = start()
    gw.creds.fail_prepare = gateway.Refused("the GitHub App is not installed on a/b")
    status, body = gw.register()
    assert status == 422
    assert json.loads(body) == {"error": "github: the GitHub App is not installed on a/b"}
    gw.creds.fail_prepare = gateway.NotConfigured("GitHub App credential not configured")
    status, body = gw.register()
    assert status == 503
    assert "not configured" in json.loads(body)["error"]
    assert gw.registry.lookup("::1") is None


# --- What reaches the service -------------------------------------------------------------


def test_a_registered_task_is_proxied_to_the_service_root(start):
    gw = start()
    gw.register()
    status, _, body = gw.call()
    assert status == 200
    assert json.loads(body)["jsonrpc"] == "2.0"
    ((method, path, _, sent),) = Upstream.seen
    assert (method, path) == ("POST", "/")
    assert json.loads(sent) == CALL


def test_get_and_delete_are_proxied(start):
    gw = start()
    gw.register()
    assert gw.call(method="GET", body=None)[0] == 200
    assert gw.call(method="DELETE", body=None)[0] == 200
    assert [(m, p) for m, p, _, _ in Upstream.seen] == [("GET", "/"), ("DELETE", "/")]


@pytest.mark.parametrize(
    "path", ["/github/mcp/x/all", "/github/mcp/readonly", "/github/", "/github/mcp?x=1", "/github/mcp/"]
)
def test_only_the_service_path_is_proxied(start, path):
    gw = start()
    gw.register()
    assert gw.call(path)[0] == 404
    assert Upstream.seen == []


def test_only_listed_headers_reach_the_service(start):
    gw = start()
    gw.register()
    gw.call(
        headers={
            "Authorization": "Bearer caller-token",
            "X-MCP-Toolsets": "all",
            "X-MCP-Readonly": "false",
            "X-MCP-Tools": "create_issue",
            "X-MCP-Lockdown": "false",
            "Cookie": "a=b",
            "Accept": "application/json, text/event-stream",
            "Mcp-Session-Id": "session-1",
            "Mcp-Protocol-Version": "2025-06-18",
        }
    )
    ((_, _, sent, _),) = Upstream.seen
    names = {k.lower() for k in sent}
    assert sent["Authorization"] == "Bearer minted-pytorch/pytorch"
    assert sent["X-MCP-Readonly"] == "true"
    assert sent["Accept"] == "application/json, text/event-stream"
    assert sent["Mcp-Session-Id"] == "session-1"
    assert sent["Mcp-Protocol-Version"] == "2025-06-18"
    assert not names & {"x-mcp-tools", "x-mcp-lockdown", "cookie"}


def test_the_grants_toolsets_replace_the_callers(start):
    gw = start()
    gw.register({"github": {"repos": ["pytorch/pytorch"], "toolsets": ["issues", "repos"]}})
    gw.call(headers={"X-MCP-Toolsets": "all"})
    assert Upstream.seen[0][2]["X-MCP-Toolsets"] == "issues,repos"


def test_no_credential_in_the_response(start):
    gw = start()
    gw.register()
    Upstream.mode = "leak"
    _, headers, _ = gw.call()
    names = {k.lower() for k in headers}
    assert "authorization" not in names
    assert "set-cookie" not in names
    assert headers.get("Mcp-Session-Id") == "session-1"


def test_an_event_stream_is_passed_through_as_it_arrives(start):
    gw = start()
    gw.register()
    Upstream.mode = "sse"
    body = json.dumps(CALL).encode()
    head = f"POST /github/mcp HTTP/1.1\r\nHost: x\r\nContent-Length: {len(body)}\r\n\r\n".encode()
    with socket.create_connection(("::1", gw.mcp_port), timeout=5) as sock:
        sock.sendall(head + body)
        started, got = time.monotonic(), b""
        while b"data: one" not in got:
            chunk = sock.recv(4096)
            assert chunk, f"closed before the first event: {got!r}"
            got += chunk
        assert time.monotonic() - started < 1.2  # before the upstream's second event
        while chunk := sock.recv(4096):
            got += chunk
    assert b"text/event-stream" in got
    assert got.index(b"data: one") < got.index(b"data: two")


# --- Logs and limits ----------------------------------------------------------------------


def test_one_log_line_per_call_without_arguments(start, capsys):
    gw = start()
    gw.register()
    capsys.readouterr()
    gw.call()
    out = ""
    for _ in range(40):  # logged once the response has gone out
        out += capsys.readouterr().out
        if out.strip():
            break
        time.sleep(0.05)
    lines = [json.loads(line) for line in out.splitlines() if line.startswith("{")]
    assert len(lines) == 1
    line = lines[0]
    assert {k: line[k] for k in ("task_id", "service", "method", "tool", "status")} == {
        "task_id": TASK,
        "service": "github",
        "method": "tools/call",
        "tool": "issue_read",
        "status": 200,
    }
    assert isinstance(line["duration_ms"], int)
    assert "XYZZY" not in out


def test_the_call_past_the_cap_is_429(start, monkeypatch):
    monkeypatch.setattr(gateway, "MCP_CALL_CAP", 3)
    gw = start()
    gw.register()
    assert [gw.call()[0] for _ in range(4)] == [200, 200, 200, 429]
    assert len(Upstream.seen) == 3


def test_oversized_body_is_413(start):
    gw = start()
    gw.register()
    head = f"POST /github/mcp HTTP/1.1\r\nHost: x\r\nContent-Length: {gateway.MAX_BODY_BYTES + 1}\r\n\r\n"
    assert raw(gw.mcp_port, head.encode()).startswith(b"HTTP/1.0 413")
    assert Upstream.seen == []


def test_a_post_without_a_length_is_411(start):
    gw = start()
    gw.register()
    assert raw(gw.mcp_port, b"POST /github/mcp HTTP/1.1\r\nHost: x\r\n\r\n").startswith(b"HTTP/1.0 411")


def test_slow_upstream_is_504(start, monkeypatch):
    monkeypatch.setattr(gateway, "UPSTREAM_TIMEOUT_S", 0.5)
    gw = start()
    gw.register()
    Upstream.mode = "slow"
    assert gw.call()[0] == 504


def test_an_unreachable_upstream_is_502(start):
    closed = socket.socket(socket.AF_INET6)
    closed.bind(("::1", 0))
    port = closed.getsockname()[1]
    closed.close()
    gw = start(upstream_url=f"http://[::1]:{port}/")
    gw.register()
    assert gw.call()[0] == 502


def test_a_credential_failing_at_call_time_is_502(start):
    gw = start()
    gw.register()
    gw.creds.fail_header = gateway.Refused("token request refused")
    status, _, body = gw.call()
    assert status == 502
    assert b"token request refused" in body
    assert Upstream.seen == []


def test_a_stalled_client_is_dropped(start, monkeypatch):
    monkeypatch.setattr(gateway, "CLIENT_TIMEOUT_S", 0.5)
    gw = start()
    gw.register()
    started = time.monotonic()
    got = raw(gw.mcp_port, b"POST /github/mcp HTTP/1.1\r\nHost: x\r\nContent-Length: 10\r\n\r\nabc", wait=5)
    assert time.monotonic() - started < 3
    assert Upstream.seen == []
    assert not got.startswith(b"HTTP/1.0 200")


# --- Start-up -----------------------------------------------------------------------------


def test_main_refuses_to_start_without_a_token(tmp_path, monkeypatch):
    monkeypatch.setattr(gateway, "ADMIN_TOKEN_FILE", str(tmp_path / "missing"))
    with pytest.raises(SystemExit, match="token"):
        gateway.main()


def test_main_serves_both_ports(tmp_path, monkeypatch):
    (tmp_path / "token").write_text(TOKEN)
    monkeypatch.setattr(gateway, "ADMIN_TOKEN_FILE", str(tmp_path / "token"))
    started = []

    class FakeServer:
        def __init__(self, address, handler):
            self.address, self.handler = address, handler

        def serve_forever(self):
            started.append((self.address, self.handler.__name__))

    monkeypatch.setattr(gateway, "HTTPServerV6", FakeServer)
    monkeypatch.setattr(gateway.threading, "Thread", lambda target, daemon: type("T", (), {"start": target})())
    gateway.main()
    assert sorted(a[0][1] for a in started) == sorted([gateway.MCP_PORT, gateway.ADMIN_PORT])


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (json.dumps(CALL).encode(), ("tools/call", "issue_read")),
        (b'{"jsonrpc": "2.0", "id": 1, "method": "tools/list"}', ("tools/list", "")),
        (b'[{"method": "tools/list"}]', ("batch", "")),
        (b'"text"', ("", "")),
        (b"not json", ("", "")),
        (b'{"method": 5, "params": []}', ("", "")),
    ],
)
def test_the_log_names_the_method_and_tool(body, expected):
    assert gateway._rpc(body) == expected


def test_new_protocol_headers_reach_the_service(start):
    """MCP 2026-07-28 requires Mcp-Method, Mcp-Name and Mcp-Param-* (checked against the
    body by the server, so they cannot widen a grant)."""
    gw = start()
    gw.register()
    gw.call(
        headers={
            "Mcp-Protocol-Version": "2026-07-28",
            "Mcp-Method": "tools/call",
            "Mcp-Name": "issue_read",
            "Mcp-Param-owner": "pytorch",
            "Mcp-Param-repo": "pytorch",
        }
    )
    sent = {k.lower(): v for k, v in Upstream.seen[0][2].items()}
    assert sent["mcp-method"] == "tools/call"
    assert sent["mcp-name"] == "issue_read"
    assert (sent["mcp-param-owner"], sent["mcp-param-repo"]) == ("pytorch", "pytorch")


def test_a_registration_after_its_removal_is_refused(start):
    gw = start()
    assert gw.register()[0] == 204
    assert admin(gw, "DELETE", f"/v1/tasks/{TASK}")[0] == 204
    status, body = gw.register()
    assert status == 410
    assert "removed" in json.loads(body)["error"]
    assert gw.call()[0] == 403


def test_not_ready_until_a_resend_interval_has_passed(start, monkeypatch):
    gw = start()
    assert admin(gw, "GET", "/ready", token=None)[0] == 503
    monkeypatch.setattr(gateway, "READY_AFTER_S", 0)
    assert admin(gw, "GET", "/ready", token=None)[0] == 200


def test_the_ready_wait_outlasts_a_resend():
    assert gateway.READY_AFTER_S > 30  # the dispatcher re-sends every 30 s (mcp_gateway.REREGISTER_S)


def _idle(port):
    sock = socket.create_connection(("::1", port), timeout=5)
    sock.sendall(b"POST /github/mcp HTTP/1.1\r\nHost: x\r\n")  # headers never finished
    return sock


def test_connections_past_the_cap_are_refused(start, monkeypatch):
    monkeypatch.setattr(gateway, "MAX_CONNECTIONS", 2)
    gw = start()
    held = [_idle(gw.mcp_port), _idle(gw.mcp_port)]
    time.sleep(0.2)
    assert raw(gw.mcp_port, b"GET /github/mcp HTTP/1.1\r\nHost: x\r\n\r\n").startswith(b"HTTP/1.0 503")
    for s in held:
        s.close()
    time.sleep(0.3)
    assert raw(gw.mcp_port, b"GET /github/mcp HTTP/1.1\r\nHost: x\r\n\r\n").startswith(b"HTTP/1.0 403")


def test_connections_past_the_per_address_cap_are_refused(start, monkeypatch):
    monkeypatch.setattr(gateway, "MAX_CONNECTIONS_PER_ADDRESS", 1)
    gw = start()
    held = _idle(gw.mcp_port)
    time.sleep(0.2)
    assert raw(gw.mcp_port, b"GET /github/mcp HTTP/1.1\r\nHost: x\r\n\r\n").startswith(b"HTTP/1.0 503")
    held.close()


def test_a_slow_drip_client_is_cut_at_the_request_deadline(start, monkeypatch):
    monkeypatch.setattr(gateway, "REQUEST_DEADLINE_S", 1)
    monkeypatch.setattr(gateway, "CLIENT_TIMEOUT_S", 5)
    gw = start()
    gw.register()
    started = time.monotonic()
    with socket.create_connection(("::1", gw.mcp_port), timeout=5) as sock:
        sock.sendall(b"POST /github/mcp HTTP/1.1\r\nHost: x\r\nContent-Length: 100\r\n\r\n")
        closed = False
        for _ in range(20):  # one byte every 0.25 s: each recv timeout alone would never fire
            try:
                sock.sendall(b"x")
            except OSError:
                closed = True
                break
            time.sleep(0.25)
            sock.settimeout(0.01)
            try:
                if sock.recv(1024) == b"":
                    closed = True
                    break
            except TimeoutError:
                pass
            sock.settimeout(5)
    assert closed
    assert time.monotonic() - started < 3
    assert Upstream.seen == []
