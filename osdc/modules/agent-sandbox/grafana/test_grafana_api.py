"""grafana_api.py: groups.yaml, and calls against a local stand-in server."""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import ClassVar

import grafana_api
import pytest


def test_groups_yaml_names_three_groups_and_their_services():
    config = grafana_api.load()
    assert config.url == "https://pytorchci.grafana.net"
    assert [g.service for g in config.groups] == ["grafana_metrics", "grafana_osdc_logs"]
    logs = config.groups[1]
    assert (logs.account, logs.token_secret, logs.token_env) == (
        "agent-sandbox-osdc-logs",
        "grafana-osdc-logs-token",
        "GRAFANA_TOKEN_OSDC_LOGS",
    )
    # Every group reads dashboards; only one datasource family each.
    assert all(g.categories[:3] == ("search", "dashboard", "datasource") for g in config.groups)


class Handler(BaseHTTPRequestHandler):
    seen: ClassVar[list] = []

    def _answer(self):
        length = int(self.headers.get("Content-Length") or 0)
        Handler.seen.append((self.command, self.path, self.headers.get("Authorization"), self.rfile.read(length)))
        if self.path == "/redirect":
            self.send_response(307)
            self.send_header("Location", "/elsewhere")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        status, payload = {
            "/json": (200, json.dumps({"ok": True}).encode()),
            "/text": (502, b"bad gateway"),
            "/empty": (204, b""),
        }.get(self.path, (403, b'{"message": "denied"}'))
        self.send_response(status)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    do_GET = do_POST = _answer

    def log_message(self, fmt, *args):
        pass


@pytest.fixture
def server(monkeypatch):
    for proxy in ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(proxy, raising=False)
    Handler.seen.clear()
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}"
    httpd.shutdown()
    httpd.server_close()


def test_a_call_sends_the_token_and_reads_json_or_text(server):
    assert grafana_api.call(server, "tok", "POST", "/json", {"a": 1}) == (200, {"ok": True})
    method, path, auth, body = Handler.seen[-1]
    assert (method, path, auth, json.loads(body)) == ("POST", "/json", "Bearer tok", {"a": 1})
    assert grafana_api.call(server, "tok", "GET", "/text") == (502, "bad gateway")
    assert grafana_api.call(server, "tok", "GET", "/denied") == (403, {"message": "denied"})
    assert grafana_api.call(server, "tok", "GET", "/empty") == (204, None)


def test_a_redirect_is_not_followed(server):
    status, _ = grafana_api.call(server, "tok", "GET", "/redirect")
    assert status == 307
    assert [p for _, p, _, _ in Handler.seen] == ["/redirect"]


@pytest.mark.parametrize("url", ["http://grafana.invalid", "ftp://grafana.invalid", "grafana.invalid"])
def test_a_token_goes_only_over_https_or_to_this_machine(url):
    assert not grafana_api.url_allowed(url)
    with pytest.raises(ValueError, match="https"):
        grafana_api.call(url, "tok", "GET", "/")
    assert grafana_api.url_allowed("https://pytorchci.grafana.net")
