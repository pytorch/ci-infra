"""Tests for the MCP gateway against a fake upstream MCP server, both on ::1."""

import contextlib
import dataclasses
import http.client
import json
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler
from typing import ClassVar

import gateway
import pytest
from test_gateway_grants import KEY, sign

TASK = "aaaaaaaaaaaa"
GITHUB = {"github": {"repos": ["pytorch/pytorch"], "toolsets": ["issues"]}}
CALL = {
    "jsonrpc": "2.0",
    "id": 3,
    "method": "tools/call",
    "params": {"name": "issue_read", "arguments": {"owner": "pytorch", "repo": "pytorch", "secret_arg": "XYZZY"}},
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
        if Upstream.mode == "garbled":  # http.client raises BadStatusLine, not an OSError
            self.wfile.write(b"NOT HTTP\r\n\r\n")
            return
        if Upstream.mode == "cut":  # a chunked answer that stops mid-chunk: IncompleteRead
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            self.wfile.write(b"a\r\ndata: one\n\r\n20\r\ndata: tw")
            self.wfile.flush()
            return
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


def grant(services=None, pod_ip="::1", expires_at=None, task=TASK, key=KEY):
    """A grant as the dispatcher signs it, for a task on ::1 by default."""
    return sign(
        {
            "task_id": task,
            "pod_ip": pod_ip,
            "services": GITHUB if services is None else services,
            "expires_at": int(time.time()) + 600 if expires_at is None else expires_at,
        },
        key=key,
    )


def bearer(token=None):
    return f"Bearer {grant() if token is None else token}"


class Gateway:
    def __init__(self, mcp_port, creds, upstream_port):
        self.mcp_port, self.creds, self.upstream_port = mcp_port, creds, upstream_port

    def call(self, path="/github/mcp", body=CALL, method="POST", headers=None, token=None):
        conn = http.client.HTTPConnection("::1", self.mcp_port, timeout=10)
        data = json.dumps(body).encode() if body is not None and method == "POST" else None
        sent = {"Content-Type": "application/json", "Authorization": bearer(token), **(headers or {})}
        conn.request(method, path, data, sent)
        resp = conn.getresponse()
        return resp.status, dict(resp.getheaders()), resp.read()

    def check(self, service="github", token=None):
        status, _, body = self.call(f"/{service}/check", body=None, method="GET", token=token)
        return status, json.loads(body) if body else None


@pytest.fixture
def start(tmp_path, monkeypatch):
    """start() -> a running gateway with one fake upstream; call it after monkeypatching."""
    (tmp_path / "key").write_text(KEY.decode() + "\n")
    monkeypatch.setattr(gateway, "GRANT_KEY_DIR", str(tmp_path))
    Upstream.seen = []
    Upstream.mode = "json"
    running = []

    def _start(upstream_url=None):
        up = gateway.HTTPServerV6(("::1", 0), Upstream)
        threading.Thread(target=up.serve_forever, daemon=True).start()
        creds = FakeCredentials()
        url = upstream_url or f"http://[::1]:{up.server_address[1]}/"
        services = {"github": (url, creds), "grafana": (url, FakeCredentials())}
        mcp = gateway.server(services, 0, host="::1")
        threading.Thread(target=mcp.serve_forever, daemon=True).start()
        running.extend([up, mcp])
        return Gateway(mcp.server_address[1], creds, up.server_address[1])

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


def test_without_a_valid_grant_or_for_an_ungranted_service_is_403_before_the_body(start):
    gw = start()
    head = b"POST /github/mcp HTTP/1.1\r\nHost: x\r\nContent-Length: 2097152\r\n\r\n"
    assert raw(gw.mcp_port, head).startswith(b"HTTP/1.0 403")  # no grant, body never sent
    for token in (
        grant(pod_ip="2600::9"),  # another pod's
        grant(expires_at=int(time.time()) - 1),  # expired
        grant(key=b"x" * 32),  # not signed with the gateway's key
        grant() + "x",  # tampered
    ):
        sent = head.replace(b"\r\n\r\n", f"\r\nAuthorization: {bearer(token)}\r\n\r\n".encode())
        assert raw(gw.mcp_port, sent).startswith(b"HTTP/1.0 403")
    assert gw.call(headers={"Authorization": "Basic " + grant()})[0] == 403
    assert gw.call("/grafana/mcp")[0] == 403  # a known service, not granted
    assert gw.call("/other/mcp")[0] == 403  # no such service
    assert gw.check("grafana")[0] == 403
    assert Upstream.seen == []


def test_a_grant_signed_with_the_previous_key_is_served(start, tmp_path):
    gw = start()
    old = b"o" * 32
    assert gw.call(token=grant(key=old))[0] == 403
    (tmp_path / "previous-key").write_text(old.decode())
    assert gw.call(token=grant(key=old))[0] == 200


def test_no_readable_key_refuses_every_grant(start, tmp_path):
    gw = start()
    (tmp_path / "key").write_text("")
    assert gw.call()[0] == 403
    (tmp_path / "key").write_bytes(b"\xff\xfe not text")
    assert gw.call()[0] == 403
    assert Upstream.seen == []


# --- Checking a grant ---------------------------------------------------------------------


def test_a_check_prepares_the_services_credential(start):
    gw = start()
    assert gw.check() == (204, None)
    ((task, granted),) = gw.creds.prepared
    assert task == TASK
    assert (granted.repos, granted.toolsets, granted.access) == (("pytorch/pytorch",), ("issues",), "read")
    assert Upstream.seen == []


def test_a_check_answers_why_a_credential_cannot_be_had(start):
    gw = start()
    gw.creds.fail_prepare = gateway.Refused("the GitHub App is not installed on a/b")
    assert gw.check() == (422, {"error": "github: the GitHub App is not installed on a/b"})
    gw.creds.fail_prepare = gateway.NotConfigured("GitHub App credential not configured")
    status, body = gw.check()
    assert status == 503
    assert "not configured" in body["error"]


def test_every_check_is_logged_with_its_status(start, capsys):
    gw = start()
    gw.check()
    gw.creds.fail_prepare = gateway.Refused("the GitHub App is not installed on a/b")
    gw.check()
    lines = []
    for _ in range(40):  # logged once the response has gone out
        lines += [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.startswith("{")]
        if len(lines) >= 2:
            break
        time.sleep(0.05)
    assert [(line["event"], line["service"], line["status"]) for line in lines] == [
        ("checked", "github", 204),
        ("checked", "github", 422),
    ]
    assert all(line["task_id"] == TASK for line in lines)


def test_a_check_is_a_get(start):
    gw = start()
    assert gw.call("/github/check")[0] == 405
    assert gw.creds.prepared == []


# --- What reaches the service -------------------------------------------------------------


def test_a_granted_call_is_proxied_to_the_service_root(start):
    gw = start()
    status, _, body = gw.call()
    assert status == 200
    assert json.loads(body)["jsonrpc"] == "2.0"
    ((method, path, _, sent),) = Upstream.seen
    assert (method, path) == ("POST", "/")
    assert json.loads(sent) == CALL


def test_get_and_delete_are_proxied(start):
    gw = start()
    assert gw.call(method="GET", body=None)[0] == 200
    assert gw.call(method="DELETE", body=None)[0] == 200
    assert [(m, p) for m, p, _, _ in Upstream.seen] == [("GET", "/"), ("DELETE", "/")]


@pytest.mark.parametrize(
    "path", ["/github/mcp/x/all", "/github/mcp/readonly", "/github/", "/github/mcp?x=1", "/github/mcp/"]
)
def test_only_the_service_path_is_proxied(start, path):
    gw = start()
    assert gw.call(path)[0] == 404
    assert Upstream.seen == []


def test_only_listed_headers_reach_the_service(start):
    gw = start()
    gw.call(
        headers={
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
    assert sent["Authorization"] == "Bearer minted-pytorch/pytorch"  # not the task's grant
    assert sent["X-MCP-Readonly"] == "true"
    assert sent["Accept"] == "application/json, text/event-stream"
    assert sent["Mcp-Session-Id"] == "session-1"
    assert sent["Mcp-Protocol-Version"] == "2025-06-18"
    assert not names & {"x-mcp-tools", "x-mcp-lockdown", "cookie"}


def test_the_grants_toolsets_replace_the_callers(start):
    gw = start()
    gw.call(
        headers={"X-MCP-Toolsets": "all"},
        token=grant({"github": {"repos": ["pytorch/pytorch"], "toolsets": ["issues", "repos"]}}),
    )
    assert Upstream.seen[0][2]["X-MCP-Toolsets"] == "issues,repos"


def test_the_grants_tool_exclusions_reach_the_service(start):
    gw = start()
    gw.call(token=grant({"github": {**GITHUB["github"], "exclude_tools": ["search_issues", "list_issues"]}}))
    assert Upstream.seen[0][2]["X-MCP-Exclude-Tools"] == "search_issues,list_issues"


def test_a_callers_tool_exclusions_never_reach_the_service(start):
    """Only the grant decides: a task cannot send its own (or clear the grant's)."""
    gw = start()
    gw.call(headers={"X-MCP-Exclude-Tools": "nothing"})
    assert "x-mcp-exclude-tools" not in {k.lower() for k in Upstream.seen[0][2]}


def test_no_credential_in_the_response(start):
    gw = start()
    Upstream.mode = "leak"
    _, headers, _ = gw.call()
    names = {k.lower() for k in headers}
    assert "authorization" not in names
    assert "set-cookie" not in names
    assert headers.get("Mcp-Session-Id") == "session-1"


def test_an_event_stream_is_passed_through_as_it_arrives(start):
    gw = start()
    Upstream.mode = "sse"
    body = json.dumps(CALL).encode()
    head = f"POST /github/mcp HTTP/1.1\r\nHost: x\r\nAuthorization: {bearer()}\r\nContent-Length: {len(body)}\r\n\r\n"
    head = head.encode()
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
    assert line["outcome"] == "ok"
    assert isinstance(line["duration_ms"], int)
    assert "XYZZY" not in out


def log_lines(capsys, count=1):
    """The JSON log lines printed so far, waiting up to 2 s for `count` of them."""
    out = ""
    for _ in range(40):  # logged once the response has gone out
        out += capsys.readouterr().out
        lines = [json.loads(line) for line in out.splitlines() if line.startswith("{")]
        if len(lines) >= count:
            break
        time.sleep(0.05)
    return lines


def test_a_garbled_upstream_answer_is_502_and_logged(start, capsys):
    gw = start()
    capsys.readouterr()
    Upstream.mode = "garbled"
    assert gw.call()[0] == 502
    [line] = log_lines(capsys)
    assert (line["task_id"], line["status"], line["outcome"]) == (TASK, 502, "upstream error")


def test_a_stream_cut_short_is_logged(start, capsys):
    gw = start()
    capsys.readouterr()
    Upstream.mode = "cut"
    with contextlib.suppress(http.client.HTTPException):
        gw.call()
    [line] = log_lines(capsys)
    assert (line["status"], line["outcome"]) == (200, "stream ended early")


def test_an_unexpected_error_is_still_logged(start, capsys):
    gw = start()
    capsys.readouterr()
    gw.creds.fail_header = RuntimeError("boom")
    with contextlib.suppress(http.client.HTTPException, OSError):
        gw.call()
    [line] = log_lines(capsys)
    assert (line["task_id"], line["outcome"]) == (TASK, "error: RuntimeError")


def test_the_call_past_the_cap_is_429(start, monkeypatch):
    monkeypatch.setattr(gateway, "MCP_CALL_CAP", 3)
    gw = start()
    assert [gw.call()[0] for _ in range(4)] == [200, 200, 200, 429]
    assert len(Upstream.seen) == 3


def post(port, body: bytes):
    """POST raw bytes to /github/mcp with a valid grant: (status, body)."""
    conn = http.client.HTTPConnection("::1", port, timeout=10)
    conn.request("POST", "/github/mcp", body, {"Content-Type": "application/json", "Authorization": bearer()})
    resp = conn.getresponse()
    return resp.status, resp.read()


@pytest.mark.parametrize(
    "body",
    [
        json.dumps([CALL, CALL]).encode(),  # a batch: many calls under one count and log line
        b'"text"',
        b"not json",
        b"",
        b"[" * 100_000,  # deeper than the parser recurses
    ],
    ids=["batch", "string", "not-json", "empty", "deep"],
)
def test_a_body_that_is_not_one_json_object_is_400(start, body):
    gw = start()
    status, answer = post(gw.mcp_port, body)
    assert status == 400
    assert b"one JSON-RPC message" in answer
    assert Upstream.seen == []


def test_a_refused_batch_is_logged_and_not_counted(start, monkeypatch, capsys):
    monkeypatch.setattr(gateway, "MCP_CALL_CAP", 1)
    gw = start()
    capsys.readouterr()
    assert post(gw.mcp_port, json.dumps([CALL, CALL]).encode())[0] == 400
    lines = log_lines(capsys)  # written after the answer goes out, so wait for it
    assert [(line["task_id"], line["status"]) for line in lines] == [(TASK, 400)]
    assert gw.call()[0] == 200


# --- Which repositories ------------------------------------------------------------------


def github_call(tool, **arguments):
    return {**CALL, "id": "call-7", "params": {"name": tool, "arguments": arguments}}


def refusal(gw, body):
    """The JSON-RPC error a call outside the grant gets, after checking nothing was sent."""
    status, _, answer = gw.call(body=body)
    assert status == 200
    assert Upstream.seen == []
    doc = json.loads(answer)
    assert (doc["id"], doc["error"]["code"]) == (body["id"], -32602)
    return doc["error"]["message"]


@pytest.mark.parametrize(
    "body",
    [
        github_call("issue_read", method="get", owner="PyTorch", repo="pytorch", issue_number=1),
        github_call("search_issues", owner="pytorch", repo="pytorch", query="cuda graph crash"),
        github_call("search_pull_requests", owner="pytorch", repo="pytorch", query="is:open label:x"),
        {**CALL, "method": "resources/read", "params": {"uri": "repo://pytorch/pytorch/contents/README.md"}},
        {**CALL, "method": "resources/read", "params": {"uri": "ui://github/issue"}},
        {**CALL, "method": "tools/list", "params": {}},
    ],
    ids=["tool", "search-issues", "search-prs", "repo-resource", "other-resource", "tools-list"],
)
def test_a_call_within_the_grants_repositories_is_forwarded(start, body):
    gw = start()
    assert gw.call(body=body)[0] == 200
    assert [json.loads(sent) for _, _, _, sent in Upstream.seen] == [body]


@pytest.mark.parametrize(
    ("body", "reason"),
    [
        (github_call("issue_read", method="get", owner="triton-lang", repo="triton"), "triton-lang/triton is outside"),
        (github_call("issue_read", method="get", issue_number=1), "must name one of this task's repositories"),
        (github_call("issue_read", owner="pytorch", repo=["pytorch"]), "must name one of this task's repositories"),
        (github_call("search_issues", query="cuda graph crash"), "must name one of this task's repositories"),
        (github_call("search_issues", owner="pytorch", repo="pytorch", query="crash repo:a/b"), "leave repo:"),
        (github_call("search_issues", owner="pytorch", repo="pytorch", query="(ORG:a crash)"), "leave repo:"),
        (github_call("search_pull_requests", owner="pytorch", repo="pytorch", query="-user:a"), "leave repo:"),
        (github_call("search_issues", owner="pytorch", repo="pytorch", query="cuda \u00e9repo:a/b"), "leave repo:"),
        (github_call("search_issues", owner="pytorch", repo="pytorch", query="x OR kernel OR myfield.txt"), "field."),
        (github_call("search_code", owner="pytorch", repo="pytorch", query="secret"), "only search_issues"),
        (
            {
                **CALL,
                "method": "completion/complete",
                "params": {
                    "ref": {"type": "ref/resource", "uri": "repo://{owner}/{repo}/refs/heads/{branch}/contents"},
                    "argument": {"name": "branch", "value": ""},
                    "context": {"arguments": {"owner": "torvalds", "repo": "linux"}},
                },
            },
            "completions are not served",
        ),
        (
            {**CALL, "method": "resources/read", "params": {"uri": "repo://torvalds/linux/contents/README"}},
            "outside this task's repositories",
        ),
        (
            {**CALL, "method": "resources/read", "params": {"uri": "repo://pytorch/pytorch-evil/contents/x"}},
            "outside this task's repositories",
        ),
    ],
    ids=[
        "other-repo",
        "no-repo",
        "repo-not-a-string",
        "unscoped-search",
        "repo-qualifier",
        "org-qualifier",
        "user-qualifier",
        "non-ascii-before-qualifier",
        "advanced-search",
        "search-ignoring-repo",
        "completion",
        "other-repo-resource",
        "prefix-of-a-repo-resource",
    ],
)
def test_a_call_past_the_grants_repositories_is_refused(start, body, reason):
    gw = start()
    assert reason in refusal(gw, body)


def test_a_refusal_is_logged_and_not_counted(start, monkeypatch, capsys):
    monkeypatch.setattr(gateway, "MCP_CALL_CAP", 1)
    gw = start()
    capsys.readouterr()
    refusal(gw, github_call("issue_read", owner="triton-lang", repo="triton"))
    ((line,),) = [log_lines(capsys)]
    assert {k: line[k] for k in ("tool", "status", "outcome")} == {
        "tool": "issue_read",
        "status": 200,
        "outcome": "outside the grant",
    }
    assert gw.call()[0] == 200


def test_another_service_is_not_held_to_repositories(start):
    gw = start()
    body = github_call("query", sql="SELECT 1")
    assert gw.call("/grafana/mcp", body=body, token=grant({"grafana": {}}))[0] == 200
    assert len(Upstream.seen) == 1


def test_oversized_body_is_413(start):
    gw = start()
    head = f"POST /github/mcp HTTP/1.1\r\nHost: x\r\nAuthorization: {bearer()}\r\n"
    head += f"Content-Length: {gateway.MAX_BODY_BYTES + 1}\r\n\r\n"
    assert raw(gw.mcp_port, head.encode()).startswith(b"HTTP/1.0 413")
    assert Upstream.seen == []


def test_a_post_without_a_length_is_411(start):
    gw = start()
    head = f"POST /github/mcp HTTP/1.1\r\nHost: x\r\nAuthorization: {bearer()}\r\n\r\n"
    assert raw(gw.mcp_port, head.encode()).startswith(b"HTTP/1.0 411")


def test_slow_upstream_is_504(start, monkeypatch):
    monkeypatch.setattr(gateway, "UPSTREAM_TIMEOUT_S", 0.5)
    gw = start()
    Upstream.mode = "slow"
    assert gw.call()[0] == 504


def test_an_unreachable_upstream_is_502(start):
    closed = socket.socket(socket.AF_INET6)
    closed.bind(("::1", 0))
    port = closed.getsockname()[1]
    closed.close()
    gw = start(upstream_url=f"http://[::1]:{port}/")
    assert gw.call()[0] == 502


def test_a_credential_failing_at_call_time_is_502(start):
    gw = start()
    gw.creds.fail_header = gateway.Refused("token request refused")
    status, _, body = gw.call()
    assert status == 502
    assert b"token request refused" in body
    assert Upstream.seen == []


def test_a_stalled_client_is_dropped(start, monkeypatch):
    monkeypatch.setattr(gateway, "CLIENT_TIMEOUT_S", 0.5)
    gw = start()
    started = time.monotonic()
    head = f"POST /github/mcp HTTP/1.1\r\nHost: x\r\nAuthorization: {bearer()}\r\nContent-Length: 10\r\n\r\nabc"
    got = raw(gw.mcp_port, head.encode(), wait=5)
    assert time.monotonic() - started < 3
    assert Upstream.seen == []
    assert not got.startswith(b"HTTP/1.0 200")


# --- Start-up -----------------------------------------------------------------------------


def test_main_refuses_to_start_without_a_key(tmp_path, monkeypatch):
    monkeypatch.setattr(gateway, "GRANT_KEY_DIR", str(tmp_path))
    with pytest.raises(SystemExit, match="key"):
        gateway.main()


def test_main_serves_the_mcp_port(tmp_path, monkeypatch):
    (tmp_path / "key").write_text(KEY.decode())
    monkeypatch.setattr(gateway, "GRANT_KEY_DIR", str(tmp_path))
    started = []

    class FakeServer:
        def __init__(self, address, handler):
            self.address, self.handler = address, handler

        def serve_forever(self):
            started.append(self.address)

    monkeypatch.setattr(gateway, "HTTPServerV6", FakeServer)
    gateway.main()
    assert [a[1] for a in started] == [gateway.MCP_PORT]


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (json.dumps(CALL).encode(), ("tools/call", "issue_read")),
        (b'{"jsonrpc": "2.0", "id": 1, "method": "tools/list"}', ("tools/list", "")),
        (b'[{"method": "tools/list"}]', None),
        (b'"text"', None),
        (b"not json", None),
        (b"[" * 100_000, None),
        (b'{"method": 5, "params": []}', ("", "")),
    ],
)
def test_the_method_and_tool_of_one_json_rpc_message(body, expected):
    assert gateway._rpc(body) == expected


def test_new_protocol_headers_reach_the_service(start):
    """MCP 2026-07-28 requires Mcp-Method, Mcp-Name and Mcp-Param-* (checked against the
    body by the server, so they cannot widen a grant)."""
    gw = start()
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
    started = time.monotonic()
    with socket.create_connection(("::1", gw.mcp_port), timeout=5) as sock:
        sock.sendall(
            f"POST /github/mcp HTTP/1.1\r\nHost: x\r\nAuthorization: {bearer()}\r\nContent-Length: 100\r\n\r\n".encode()
        )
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


def test_a_service_without_upstream_headers_gets_only_its_credential(start):
    """GitHub's X-MCP-* headers are GitHub's alone: another service's call carries
    its credential and the protocol's headers, nothing else."""
    gw = start()
    status, _, _ = gw.call("/grafana/mcp", token=grant({"grafana": {"access": "read"}}))
    assert status == 200
    ((_, _, sent, _),) = Upstream.seen
    assert sent["Authorization"] == "Bearer minted-"
    assert not {k.lower() for k in sent if k.lower().startswith("x-mcp-")}


def test_a_task_can_never_set_or_shadow_a_header_the_gateway_sets():
    """No UPSTREAM_HEADERS name is one a task's request may carry through, or the credential."""
    task_headers = {h.lower() for h in gateway.FORWARDED_REQUEST_HEADERS} | {"authorization"}
    for service, headers in gateway.UPSTREAM_HEADERS.items():
        for header in headers:
            assert header.lower() not in task_headers, (service, header)
            assert not header.lower().startswith(gateway.FORWARDED_REQUEST_HEADER_PREFIX), (service, header)


def test_every_header_from_the_grant_names_a_grant_field():
    """A typo would otherwise send nothing, silently."""
    fields = {f.name for f in dataclasses.fields(gateway.ServiceGrant)}
    for headers in gateway.UPSTREAM_HEADERS.values():
        for value in headers.values():
            if isinstance(value, gateway.GrantField):
                assert value in fields, value


# --- ClickHouse: the SQL is logged ---------------------------------------------------------


@pytest.fixture
def clickhouse(start):
    """A gateway serving clickhouse at /mcp on the fake upstream, beside the fixture's."""
    upstream = start().upstream_port
    mcp = gateway.server({"clickhouse": (f"http://[::1]:{upstream}/mcp", FakeCredentials())}, 0, host="::1")
    threading.Thread(target=mcp.serve_forever, daemon=True).start()
    yield Gateway(mcp.server_address[1], None, upstream)
    mcp.shutdown()
    mcp.server_close()


CLICKHOUSE = {"clickhouse": {"access": "read", "tables": ["default.*", "ci.*"]}}


def _query(clickhouse, query, headers=None):
    body = {**CALL, "params": {"name": "run_query", "arguments": {"query": query}}}
    return clickhouse.call("/clickhouse/mcp", body=body, token=grant(CLICKHOUSE), headers=headers)


def test_a_clickhouse_call_carries_the_databases_its_grant_names(clickhouse):
    """The server runs the call with the role for these databases; a task's own copy of the
    header never reaches it."""
    assert _query(clickhouse, "SELECT 1", headers={"X-ClickHouse-Tables": "misc.*"})[0] == 200
    ((_, _, sent, _),) = Upstream.seen
    assert [v for k, v in sent.items() if k.lower() == "x-clickhouse-tables"] == ["default.*,ci.*"]


def _logged(capsys):
    (line,) = [json.loads(x) for x in capsys.readouterr().out.splitlines() if '"service"' in x]
    return line


def test_a_clickhouse_query_is_logged_with_its_task(clickhouse, capsys):
    """Every task queries as one ClickHouse user, so the gateway's line says whose query it was."""
    capsys.readouterr()
    assert _query(clickhouse, "SELECT 1")[0] == 200
    line = _logged(capsys)
    assert (line["task_id"], line["service"], line["tool"]) == (TASK, "clickhouse", "run_query")
    assert (line["sql"], line["sql_truncated"]) == ("SELECT 1", False)
    ((_, path, sent, _),) = Upstream.seen
    assert path == "/mcp"
    assert not {k.lower() for k in sent if k.lower().startswith("x-mcp-")}


def test_a_long_query_is_cut_in_the_log(clickhouse, capsys):
    capsys.readouterr()
    query = "SELECT " + "x" * gateway.MAX_LOGGED_SQL
    _query(clickhouse, query)
    line = _logged(capsys)
    assert line["sql"] == query[: gateway.MAX_LOGGED_SQL]
    assert line["sql_truncated"] is True


@pytest.mark.parametrize(
    ("service", "tool", "argument"),
    [
        ("grafana_metrics", "query_prometheus", "expr"),
        ("grafana_osdc_logs", "query_loki_logs", "logql"),
        ("grafana_osdc_logs", "query_loki_stats", "logql"),
        ("grafana_osdc_logs", "query_loki_patterns", "logql"),
        ("grafana_osdc_logs", "analyze_loki_labels", "selector"),
    ],
)
def test_a_grafana_query_tools_query_is_logged(service, tool, argument):
    """Every task queries as its group's one Grafana account, so the gateway's line says whose
    query it was."""
    body = json.dumps({**CALL, "params": {"name": tool, "arguments": {argument: "up"}}}).encode()
    assert gateway._sql(service, tool, body) == {"sql": "up", "sql_truncated": False}


@pytest.mark.parametrize(
    ("service", "tool", "arguments", "logged"),
    [
        (
            "grafana_metrics",
            "query_prometheus_histogram",
            {"metric": "m", "percentile": 99, "labels": 'job="a"', "rateInterval": "5m", "stepSeconds": 60},
            {"metric": "m", "percentile": 99, "labels": 'job="a"', "rateInterval": "5m"},
        ),
    ],
)
def test_a_query_built_from_several_arguments_is_logged_whole(service, tool, arguments, logged):
    """The histogram tool builds its PromQL from several arguments: logging one alone would not
    say what ran."""
    body = json.dumps({**CALL, "params": {"name": tool, "arguments": arguments}}).encode()
    line = gateway._sql(service, tool, body)
    assert json.loads(line["sql"]) == logged
    assert line["sql_truncated"] is False


@pytest.mark.parametrize(
    ("service", "tool", "arguments"),
    [
        ("github", "run_query", {"query": "SELECT 1"}),
        ("grafana_metrics", "search_dashboards", {"query": "ci"}),
        ("clickhouse", "list_tables", {"database": "default"}),
        ("clickhouse", "run_query", {"query": 1}),
        ("clickhouse", "run_query", "SELECT 1"),
        ("grafana_metrics", "query_prometheus_histogram", {"stepSeconds": 60}),
    ],
)
def test_only_a_clickhouse_querys_sql_is_logged(service, tool, arguments):
    body = json.dumps({**CALL, "params": {"name": tool, "arguments": arguments}}).encode()
    assert gateway._sql(service, tool, body) == {}


def git_grant(gw, token, source="fd00::42", uri="/pytorch/ciforge.git/info/refs?service=git-upload-pack"):
    """git-proxy's auth_request for one fetch: its status."""
    headers = {"X-Sandbox-Grant": token, "X-Sandbox-Source": source, "X-Original-URI": uri}
    return gw.call("/git-grant", body=None, method="GET", headers=headers)[0]


def test_git_proxy_may_fetch_only_the_repository_the_pods_grant_names(start):
    gw = start()
    doc = {"task_id": TASK, "pod_ip": "fd00::42", "services": {}, "git_repo": "pytorch/ciforge"}
    token = sign({**doc, "expires_at": int(time.time()) + 600}, key=KEY)
    assert git_grant(gw, token) == 204
    assert git_grant(gw, token, uri="/PyTorch/CIForge.git/git-upload-pack") == 204
    assert git_grant(gw, token, source="fd00::43") == 403
    assert git_grant(gw, token, uri="/pytorch/other.git/info/refs?service=git-upload-pack") == 403
    assert git_grant(gw, sign({**doc, "expires_at": int(time.time()) - 1}, key=KEY)) == 403
    assert git_grant(gw, grant(pod_ip="fd00::42")) == 403  # an MCP grant names no repository
    assert git_grant(gw, "") == 403
