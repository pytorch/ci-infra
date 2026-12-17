"""The ClickHouse MCP service's caller token, as the gateway reads and sends it."""

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import clickhouse_token
import gateway
import pytest
from gateway_credentials import NotConfigured
from gateway_grants import ServiceGrant

GRANT = ServiceGrant(access="read")


@pytest.fixture
def health():
    """A stand-in for the server's /health: answers with `status`, and records the paths asked."""
    state = {"status": 200, "paths": []}

    class Health(BaseHTTPRequestHandler):
        def do_GET(self):
            state["paths"].append(self.path)
            self.send_response(state["status"])
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Health)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    state["url"] = f"http://127.0.0.1:{server.server_port}/health"
    yield state
    server.shutdown()
    server.server_close()


def _token(tmp_path, url):
    (tmp_path / "token").write_text("abc")
    return clickhouse_token.ClickHouseToken(str(tmp_path), health_url=url)


def test_the_token_is_sent_as_a_bearer_and_reread_on_each_call(tmp_path, health):
    (tmp_path / "token").write_text("abc\n")
    token = clickhouse_token.ClickHouseToken(str(tmp_path), health_url=health["url"])
    token.prepare("aaaaaaaaaaaa", GRANT)
    assert health["paths"] == ["/health"]
    assert token.header(GRANT) == "Bearer abc"
    (tmp_path / "token").write_text("rotated")
    assert token.header(GRANT) == "Bearer rotated"


@pytest.mark.parametrize("content", [None, "", "  \n", b"\xff\xfe"])
def test_no_token_is_not_configured(tmp_path, content):
    if isinstance(content, bytes):
        (tmp_path / "token").write_bytes(content)
    elif content is not None:
        (tmp_path / "token").write_text(content)
    token = clickhouse_token.ClickHouseToken(str(tmp_path), health_url="http://127.0.0.1:1/health")
    with pytest.raises(NotConfigured, match="ClickHouse MCP caller token not configured"):
        token.prepare("aaaaaaaaaaaa", GRANT)
    with pytest.raises(NotConfigured):
        token.header(GRANT)


@pytest.mark.parametrize("status", [503, 404, 500])
def test_a_server_that_cannot_query_clickhouse_is_not_configured(tmp_path, health, status):
    health["status"] = status
    with pytest.raises(NotConfigured, match="cannot query ClickHouse"):
        _token(tmp_path, health["url"]).prepare("aaaaaaaaaaaa", GRANT)


def test_an_unreachable_server_is_not_configured(tmp_path):
    with pytest.raises(NotConfigured, match="cannot query ClickHouse"):
        _token(tmp_path, "http://127.0.0.1:1/health").prepare("aaaaaaaaaaaa", GRANT)


def test_the_gateway_serves_clickhouse_at_its_mcp_path_and_checks_its_health():
    url, credentials = gateway.service_table()["clickhouse"]
    assert url == "http://clickhouse-mcp-server.ai-sandbox.svc.cluster.local:8083/mcp"
    assert isinstance(credentials, clickhouse_token.ClickHouseToken)
    assert credentials.health_url == "http://clickhouse-mcp-server.ai-sandbox.svc.cluster.local:8083/health"


def test_the_image_carries_every_gateway_module():
    here = Path(__file__).resolve().parent
    (copy,) = [line for line in (here / "Dockerfile").read_text().splitlines() if line.startswith("COPY ")]
    modules = {p.name for p in here.glob("*.py") if not p.name.startswith("test_")}
    assert modules <= set(copy.split()[1:-1])
