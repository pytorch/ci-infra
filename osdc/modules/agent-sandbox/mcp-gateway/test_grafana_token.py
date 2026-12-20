"""The Grafana MCP services' caller tokens, as the gateway reads and sends them."""

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import gateway
import grafana_token
import pytest
import yaml
from gateway_credentials import NotConfigured
from gateway_grants import ServiceGrant

GRANT = ServiceGrant(access="read")
GROUPS = yaml.safe_load((Path(__file__).resolve().parents[1] / "grafana" / "groups.yaml").read_text())["groups"]


@pytest.fixture
def healthz():
    """A stand-in for a server's /healthz: answers with `status`, and records the paths asked."""
    state = {"status": 200, "paths": []}

    class Healthz(BaseHTTPRequestHandler):
        def do_GET(self):
            state["paths"].append(self.path)
            self.send_response(state["status"])
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Healthz)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    state["url"] = f"http://127.0.0.1:{server.server_port}/healthz"
    yield state
    server.shutdown()
    server.server_close()


def test_the_token_is_sent_as_a_bearer_and_reread_on_each_call(tmp_path, healthz):
    (tmp_path / "token").write_text("abc\n")
    token = grafana_token.GrafanaToken("metrics", str(tmp_path), health_url=healthz["url"])
    token.prepare("aaaaaaaaaaaa", GRANT)
    assert healthz["paths"] == ["/healthz"]
    assert token.header(GRANT) == "Bearer abc"
    (tmp_path / "token").write_text("rotated")
    assert token.header(GRANT) == "Bearer rotated"


@pytest.mark.parametrize("content", [None, "", "  \n", b"\xff\xfe"])
def test_no_token_is_not_configured(tmp_path, content):
    if isinstance(content, bytes):
        (tmp_path / "token").write_bytes(content)
    elif content is not None:
        (tmp_path / "token").write_text(content)
    token = grafana_token.GrafanaToken("osdc-logs", str(tmp_path), health_url="http://127.0.0.1:1/healthz")
    with pytest.raises(NotConfigured, match="Grafana osdc-logs MCP caller token not configured"):
        token.prepare("aaaaaaaaaaaa", GRANT)
    with pytest.raises(NotConfigured):
        token.header(GRANT)


@pytest.mark.parametrize("url", ["http://127.0.0.1:1/healthz", None])
def test_a_server_that_is_down_is_not_configured(tmp_path, healthz, url):
    (tmp_path / "token").write_text("abc")
    healthz["status"] = 503
    token = grafana_token.GrafanaToken("metrics", str(tmp_path), health_url=url or healthz["url"])
    with pytest.raises(NotConfigured, match="Grafana metrics MCP server is not up"):
        token.prepare("aaaaaaaaaaaa", GRANT)


def test_the_gateway_serves_each_grafana_group_at_its_server():
    """One service per group of grafana/groups.yaml, each with its own server and caller token."""
    assert list(gateway.GRAFANA_GROUPS) == list(GROUPS)
    table = gateway.service_table()
    for group in GROUPS:
        url, credentials = table["grafana_" + group.replace("-", "_")]
        server = f"http://grafana-{group}-mcp-server.ai-sandbox.svc.cluster.local:8000"
        assert url == f"{server}/mcp"
        assert isinstance(credentials, grafana_token.GrafanaToken)
        assert credentials.health_url == f"{server}/healthz"
        assert credentials.token_dir == f"/var/run/secrets/grafana-{group}-mcp"
