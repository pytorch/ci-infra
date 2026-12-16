"""Tests for harness_common: the result limits and process handling every harness shares."""

import json
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import ClassVar

import harness_common
import pytest


def test_a_short_report_is_kept_whole():
    assert harness_common.bounded_report("all good") == ("all good", False)


def test_a_long_report_is_cut_to_the_cap():
    report, cut = harness_common.bounded_report("x" * (harness_common.MAX_REPORT_BYTES + 1))
    assert cut
    assert report.endswith(harness_common.TRUNCATED)
    assert len(json.dumps(report)) <= harness_common.MAX_REPORT_BYTES


def test_the_report_cap_counts_the_json_escapes():
    # Each control character prints as a 6-byte \u escape.
    report, cut = harness_common.bounded_report("\x01" * harness_common.MAX_REPORT_BYTES)
    assert cut
    assert len(json.dumps(report)) <= harness_common.MAX_REPORT_BYTES


def _start(code: str) -> subprocess.Popen:
    return subprocess.Popen([sys.executable, "-c", code], start_new_session=True)


def test_a_process_that_finishes_in_time_is_not_stopped():
    proc = _start("pass")
    assert harness_common.wait_or_stop(proc, 30) is False
    assert proc.returncode == 0


def _gone(pid: int) -> bool:
    """The process no longer runs: it doesn't exist, or it's a zombie no one has reaped."""
    try:
        with open(f"/proc/{pid}/stat") as f:
            return f.read().rsplit(")", 1)[1].split()[0] == "Z"
    except FileNotFoundError:
        return True


def test_a_process_past_its_limit_is_stopped_with_its_children():
    proc = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import subprocess, sys, time\n"
            "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
            "print(child.pid, flush=True)\n"
            "time.sleep(60)\n",
        ],
        stdout=subprocess.PIPE,
        start_new_session=True,
    )
    child = int(proc.stdout.readline())
    start = time.monotonic()
    assert harness_common.wait_or_stop(proc, 0.5) is True
    assert time.monotonic() - start < harness_common.KILL_GRACE_S
    assert proc.returncode == -15
    time.sleep(0.2)
    assert _gone(child)


def test_a_process_that_ignores_sigterm_is_killed(monkeypatch):
    monkeypatch.setattr(harness_common, "KILL_GRACE_S", 0.5)
    proc = _start(
        "import signal, time\nsignal.signal(signal.SIGTERM, signal.SIG_IGN)\nprint('ready', flush=True)\ntime.sleep(60)\n"
    )
    time.sleep(0.3)
    start = time.monotonic()
    assert harness_common.wait_or_stop(proc, 0) is True
    assert time.monotonic() - start < 5
    assert proc.returncode == -9


def test_a_process_that_exits_as_it_is_stopped_is_not_an_error(monkeypatch):
    proc = _start("import time; time.sleep(60)")

    def gone(pid, sig):
        proc.kill()
        proc.wait()
        raise ProcessLookupError

    monkeypatch.setattr(harness_common.os, "killpg", gone)
    assert harness_common.wait_or_stop(proc, 0) is True


# --- The MCP check -----------------------------------------------------------------------


class _FakeGateway(BaseHTTPRequestHandler):
    seen: ClassVar[list] = []
    answer: ClassVar[tuple] = (204, None)

    def do_GET(self):
        _FakeGateway.seen.append((self.path, self.headers.get("Authorization")))
        code, doc = _FakeGateway.answer
        body = json.dumps(doc).encode() if doc is not None else b""
        self.send_response(code)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        pass


@pytest.fixture
def gateway(monkeypatch):
    _FakeGateway.seen, _FakeGateway.answer = [], (204, None)
    server = HTTPServer(("127.0.0.1", 0), _FakeGateway)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setattr(harness_common, "MCP_GATEWAY_URL", f"http://127.0.0.1:{server.server_address[1]}")
    yield _FakeGateway
    server.shutdown()
    server.server_close()


def test_each_granted_service_is_checked_with_the_tasks_grant(gateway):
    harness_common.check_mcp(("github", "grafana"), "v1.grant.sig")
    assert gateway.seen == [("/github/check", "Bearer v1.grant.sig"), ("/grafana/check", "Bearer v1.grant.sig")]


def test_a_refused_check_carries_the_gateways_reason(gateway):
    gateway.answer = (422, {"error": "github: the GitHub App is not installed on a/b"})
    with pytest.raises(harness_common.McpUnavailable, match=r"^github: the GitHub App is not installed on a/b$"):
        harness_common.check_mcp(("github",), "v1.grant.sig")


def test_a_refused_grant_names_the_service(gateway):
    gateway.answer = (403, {"error": "no valid MCP grant for this address"})
    with pytest.raises(harness_common.McpUnavailable, match=r"^github: no valid MCP grant for this address$"):
        harness_common.check_mcp(("github",), "v1.grant.sig")


def test_an_unreachable_gateway_is_unavailable(monkeypatch):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    monkeypatch.setattr(harness_common, "MCP_GATEWAY_URL", f"http://127.0.0.1:{port}")
    with pytest.raises(harness_common.McpUnavailable, match="unreachable"):
        harness_common.check_mcp(("github",), "v1.grant.sig")


def test_no_grant_is_unavailable(gateway):
    with pytest.raises(harness_common.McpUnavailable, match="no MCP grant"):
        harness_common.check_mcp(("github",), "")
    assert gateway.seen == []
