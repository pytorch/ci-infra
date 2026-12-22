#!/usr/bin/env python3
"""The MCP gateway: the only way a sandbox task reaches an MCP service.

A task pod holds no service credential. It sends plain MCP (streamable HTTP) to
`http://mcp-gateway.ai-sandbox.svc.cluster.local:8080/<service>/mcp` with the grant the
dispatcher signed for it as `Authorization: Bearer` (gateway_grants.py). The gateway answers
403, before reading the body, unless the grant's signature checks, the request comes from
the grant's pod IP, the grant has not expired, and it grants that service. A POST body must
be one JSON-RPC message, or the answer is 400: a batch would pass many calls as one. For a
granted call it drops every header the caller sent but a few protocol ones (the grant
included), adds the service's credential and its headers from the grant (UPSTREAM_HEADERS),
and forwards the call to the service's URL. A GitHub call must stay within the grant's
repositories (_outside_repos): the token can read any public one.

`GET /<service>/check` answers whether the service's credential can be had for the grant
(204, or the reason), so a task finds out before its harness runs. `GET /git-grant` is
git-proxy's check before it fetches a private repository: 204 when the grant it forwards
names that repository and is the fetching pod's own. One listener, :8080, reachable from
task pods and git-proxy only (NetworkPolicy mcp-gateway-ingress).

Each call is logged as one JSON line (task, service, JSON-RPC method, tool, status,
outcome, duration; never results, and no arguments but a query's, LOGGED_SQL),
whatever happens to it, and a task past
MCP_CALL_CAP calls gets 429. The cap counts calls, not their cost: for ClickHouse, whose
hourly quota every task shares (clickhouse/user.sql), one task's calls can still use up
the quota.
"""

from __future__ import annotations

import contextlib
import http.client
import json
import os
import re
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urljoin, urlsplit

import clickhouse_token
import github_app
import grafana_token
from gateway_credentials import Credentials, NotConfigured, Refused
from gateway_grants import Calls, Grant, ServiceGrant, verify

__all__ = ["Credentials", "NotConfigured", "Refused", "main", "server", "service_table"]

MCP_PORT = int(os.environ.get("MCP_PORT", "8080"))
# Secret mcp-grant-key: `key` verifies grants, and `previous-key`, when present, keeps those
# signed before a rotation working until they expire. Read per request, so a rotation
# reaches running pods.
GRANT_KEY_DIR = os.environ.get("GRANT_KEY_DIR", "/var/run/secrets/mcp-grant")
GRANT_KEY_FILES = ("key", "previous-key")
MCP_CALL_CAP = int(os.environ.get("MCP_CALL_CAP", "300"))
GITHUB_MCP_URL = os.environ.get("GITHUB_MCP_URL", "http://github-mcp-server.ai-sandbox.svc.cluster.local:8082/")
CLICKHOUSE_MCP_URL = os.environ.get(
    "CLICKHOUSE_MCP_URL", "http://clickhouse-mcp-server.ai-sandbox.svc.cluster.local:8083/mcp"
)
# The Grafana datasource groups (grafana/groups.yaml), each served as grafana_<group> by its
# own server, which takes calls with its own caller token.
GRAFANA_GROUPS = ("metrics", "osdc-logs")
# The tool calls whose query is logged, by (service, tool): the argument that holds it, or
# the arguments it is built from, logged together as JSON. Every task queries as the same
# ClickHouse user (clickhouse/user.sql), or its Grafana group's one account, so this is the
# only record of which task ran which query. Cut to MAX_LOGGED_SQL characters.
LOGGED_SQL: dict[tuple[str, str], str | tuple[str, ...]] = {
    ("clickhouse", "run_query"): "query",
    ("grafana_metrics", "query_prometheus"): "expr",
    ("grafana_metrics", "query_prometheus_histogram"): ("metric", "labels", "percentile", "rateInterval"),
    ("grafana_osdc_logs", "query_loki_logs"): "logql",
    ("grafana_osdc_logs", "query_loki_stats"): "logql",
    ("grafana_osdc_logs", "query_loki_patterns"): "logql",
    ("grafana_osdc_logs", "analyze_loki_labels"): "selector",
}
MAX_LOGGED_SQL = 4096
# The GitHub searches the server scopes to their owner and repo arguments, prefixing
# `repo:<owner>/<repo>` when the query names no repo of its own. Every other search
# ignores them, so the gateway refuses a query to any other tool.
SCOPED_SEARCH_TOOLS = frozenset({"search_issues", "search_pull_requests"})
# Search qualifiers that would widen a search past its owner and repo arguments. ASCII, as
# Go's \W is: with Unicode word characters, `érepo:a/b` would pass here while the server
# sees a repo filter and leaves the grant's out.
SEARCH_SCOPE_RE = re.compile(r"(?:^|\W)(?:repo|org|user):", re.IGNORECASE | re.ASCII)
MAX_BODY_BYTES = 1024 * 1024
UPSTREAM_TIMEOUT_S = 60
CLIENT_TIMEOUT_S = 30
# A whole request (line, headers and body) must arrive within this, however slowly each
# piece trickles in: CLIENT_TIMEOUT_S bounds one read, this bounds them all.
REQUEST_DEADLINE_S = 60
# Concurrent connections per pod, and per source address: one task cannot take every thread.
MAX_CONNECTIONS = int(os.environ.get("MAX_CONNECTIONS", "256"))
MAX_CONNECTIONS_PER_ADDRESS = int(os.environ.get("MAX_CONNECTIONS_PER_ADDRESS", "32"))
SERVICE_PATH_RE = re.compile(r"/([a-z][a-z0-9_-]{0,31})/(mcp|check)")
# The repository in the URI of a fetch git-proxy is asked to allow.
GIT_URI_RE = re.compile(r"/([A-Za-z0-9._-]+/[A-Za-z0-9._-]+)\.git/")
# Request headers a task may send through: the protocol's own. Everything else (an
# Authorization, X-MCP-* narrowing, cookies) is dropped, so nothing can widen a grant.
# Mcp-Method, Mcp-Name and Mcp-Param-* are required from MCP 2026-07-28 on; the server
# checks each against the body, so they cannot widen one either.
FORWARDED_REQUEST_HEADERS = (
    "Content-Type",
    "Accept",
    "Mcp-Session-Id",
    "Mcp-Protocol-Version",
    "Last-Event-ID",
    "Mcp-Method",
    "Mcp-Name",
)
FORWARDED_REQUEST_HEADER_PREFIX = "mcp-param-"
RETURNED_HEADERS = ("Content-Type", "Mcp-Session-Id", "Mcp-Protocol-Version", "Cache-Control")


def _keys() -> list[bytes]:
    """The keys grants are verified with, whitespace dropped. Empty when the Secret cannot
    be read, which refuses every grant."""
    keys = []
    for name in GRANT_KEY_FILES:
        try:
            with open(os.path.join(GRANT_KEY_DIR, name)) as f:
                key = "".join(f.read().split())
        except (OSError, ValueError):  # missing, unreadable, or not text
            continue
        if key:
            keys.append(key.encode())
    return keys


def _log(**fields) -> None:
    print(json.dumps(fields, sort_keys=True), flush=True)


def _rpc(body: bytes) -> tuple[str, str] | None:
    """(JSON-RPC method, tool name) of a request body, for the log; None unless the body is
    one JSON object. A batch (a JSON array) would carry many calls under one count and one
    log line: MCP dropped batching in 2025-06-18, but a server may still take one sent as an
    older version."""
    try:
        doc = json.loads(body)
    except (ValueError, RecursionError):  # not JSON, or nested deeper than the parser goes
        return None
    if not isinstance(doc, dict):
        return None
    method = doc.get("method") if isinstance(doc.get("method"), str) else ""
    params = doc.get("params") if isinstance(doc.get("params"), dict) else {}
    tool = params.get("name") if method == "tools/call" and isinstance(params.get("name"), str) else ""
    return method, tool


class GrantField(str):
    """An UPSTREAM_HEADERS value taken from this field of the grant, comma-joined; the header
    is left out when the field is empty."""


# The headers the gateway sends each service's server beside its credential: from the signed
# grant (GrantField) or fixed, never from the task, whose own headers stop at
# FORWARDED_REQUEST_HEADERS. A service without an entry gets only its credential.
UPSTREAM_HEADERS: dict[str, dict[str, str]] = {
    # github-mcp-server's per-request limits: the grant's toolsets, the tools it must
    # neither list nor run, whoever asks, and read-only.
    "github": {
        "X-MCP-Toolsets": GrantField("toolsets"),
        "X-MCP-Exclude-Tools": GrantField("exclude_tools"),
        "X-MCP-Readonly": "true",
    },
    # The databases the task may read; the server runs each call with their ClickHouse role.
    "clickhouse": {"X-ClickHouse-Tables": GrantField("tables")},
}


def _sql(service: str, tool: str, body: bytes) -> dict[str, str | bool]:
    """The call's query for the log when LOGGED_SQL names its tool, cut to MAX_LOGGED_SQL
    characters; empty otherwise, or when the argument is not a string."""
    argument = LOGGED_SQL.get((service, tool))
    if argument is None:
        return {}
    arguments = json.loads(body).get("params", {}).get("arguments")
    if not isinstance(arguments, dict):
        return {}
    if isinstance(argument, tuple):
        parts = {name: arguments[name] for name in argument if name in arguments}
        sql = json.dumps(parts, sort_keys=True) if parts else None
    else:
        sql = arguments.get(argument)
    if not isinstance(sql, str):
        return {}
    return {"sql": sql[:MAX_LOGGED_SQL], "sql_truncated": len(sql) > MAX_LOGGED_SQL}


def _outside_repos(service: str, grant: ServiceGrant, method: str, tool: str, body: bytes) -> str | None:
    """Why a GitHub call reaches past the grant's repositories, or None. The token reads
    any public repository, so the gateway holds each call to the grant's: a tool call by
    its owner and repo arguments (a call naming none is refused), a repo:// resource by its
    URI. Completions are refused: the server completes a repo:// resource's arguments for
    whatever owner and repo the request names, and no task needs them."""
    if service != "github":
        return None
    if method == "completion/complete":
        return "completions are not served"
    if method not in ("tools/call", "resources/read"):
        return None
    params = json.loads(body).get("params")
    params = params if isinstance(params, dict) else {}
    granted = {r.lower() for r in grant.repos}
    if method == "resources/read":
        uri = params.get("uri")
        uri = uri.lower() if isinstance(uri, str) else ""
        if uri.startswith("repo://") and not any(uri.startswith(f"repo://{r}/") for r in granted):
            return f"{uri} is outside this task's repositories ({', '.join(grant.repos)})"
        return None
    arguments = params.get("arguments")
    arguments = arguments if isinstance(arguments, dict) else {}
    owner, repo, query = (arguments.get(k) for k in ("owner", "repo", "query"))
    if not (isinstance(owner, str) and isinstance(repo, str)):
        return f"{tool} must name one of this task's repositories ({', '.join(grant.repos)}) with owner and repo"
    if f"{owner}/{repo}".lower() not in granted:
        return f"{owner}/{repo} is outside this task's repositories ({', '.join(grant.repos)})"
    if query is not None and tool not in SCOPED_SEARCH_TOOLS:
        return f"{tool} searches past owner and repo; only {', '.join(sorted(SCOPED_SEARCH_TOOLS))} take a query"
    if isinstance(query, str) and SEARCH_SCOPE_RE.search(query):
        return "leave repo:, org: and user: out of the query; owner and repo scope the search"
    # The server sends a query containing `field.` to GitHub's advanced search (its own
    # case-sensitive check), where a top-level OR escapes the repo: it prepends.
    if isinstance(query, str) and "field." in query:
        return "leave field. out of the query; it switches to advanced search, which searches past the repository"
    return None


class McpHandler(BaseHTTPRequestHandler):
    calls: Calls
    services: dict[str, tuple[str, Credentials]]

    def setup(self) -> None:
        self.timeout = CLIENT_TIMEOUT_S
        super().setup()
        # Cut the connection if the request is not all in by the deadline; cancelled once
        # it is (_request_read), so a long answer stream is not cut.
        self._deadline = threading.Timer(REQUEST_DEADLINE_S, self._cut)
        self._deadline.daemon = True
        self._deadline.start()

    def _cut(self) -> None:
        with contextlib.suppress(OSError):
            self.connection.shutdown(socket.SHUT_RDWR)

    def _request_read(self) -> None:
        self._deadline.cancel()

    def finish(self) -> None:
        self._deadline.cancel()
        super().finish()

    def _answer(self, code: int, doc: dict | None = None) -> None:
        body = json.dumps(doc).encode() if doc is not None else b""
        self.send_response(code)
        if doc is not None:
            self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)
        self.close_connection = True

    def _length(self, limit: int) -> int | None:
        """The request's Content-Length within `limit`, or None after answering 411/413."""
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            self._answer(411, {"error": "Content-Length is required"})
            return None
        if not 0 <= length <= limit:
            self._answer(413, {"error": f"body must be at most {limit} bytes"})
            return None
        return length

    def log_message(self, fmt: str, *args) -> None:
        pass

    def do_POST(self) -> None:
        self._proxy()

    def do_GET(self) -> None:
        if self.path == "/git-grant":
            self._git_grant()
            return
        self._proxy()

    def _git_grant(self) -> None:
        """git-proxy's auth_request for one fetch: 204 when the grant it forwards is the
        fetching pod's own, unexpired, and names the repository being fetched; else 403.
        git-proxy sets all three headers, so a caller's own copies do not reach here."""
        task = verify(
            self.headers.get("X-Sandbox-Grant", "").strip(), _keys(), self.headers.get("X-Sandbox-Source", "")
        )
        m = GIT_URI_RE.match(self.headers.get("X-Original-URI", ""))
        allowed = task is not None and task.git_repo and m is not None and m.group(1).lower() == task.git_repo.lower()
        self._answer(204 if allowed else 403)

    def do_DELETE(self) -> None:
        self._proxy()

    def _grant(self) -> Grant | None:
        """The grant this request carries for its source address, or None."""
        scheme, _, token = self.headers.get("Authorization", "").partition(" ")
        if scheme.lower() != "bearer":
            return None
        return verify(token.strip(), _keys(), self.client_address[0])

    def _proxy(self) -> None:
        started = time.monotonic()
        # Before anything else, the body included: a request without a valid grant for its
        # own address gets nothing.
        task = self._grant()
        if task is None:
            self._answer(403, {"error": "no valid MCP grant for this address"})
            return
        m = SERVICE_PATH_RE.fullmatch(self.path)
        if m is None:
            self._answer(404, {"error": "not found; MCP services are at /<service>/mcp"})
            return
        name, endpoint = m.groups()
        grant = task.services.get(name)
        if grant is None or name not in self.services:
            self._answer(403, {"error": f"this task is not granted {name}"})
            return
        if endpoint == "check":
            self._check(task, name, grant)
            return
        body = b""
        if self.command == "POST":
            length = self._length(MAX_BODY_BYTES)
            if length is None:
                return
            try:
                body = self.rfile.read(length)
            except OSError:
                self.close_connection = True
                return
            if len(body) != length:
                self.close_connection = True
                return
        self._request_read()
        rpc = _rpc(body) if self.command == "POST" else (self.command, "")
        method, tool = rpc or ("", "")
        sql = _sql(name, tool, body) if tool else {}
        # Set as the answer is decided, so the line below records the call whatever happens
        # after: the task hanging up, or an error nothing here expected.
        self.status, self.outcome = 0, "ok"
        try:
            if rpc is None:
                self.status = 400
                self._answer(400, {"error": "the body must be one JSON-RPC message, a JSON object (no batches)"})
            elif (reason := _outside_repos(name, grant, method, tool, body)) is not None:
                # A JSON-RPC error, not an HTTP one: the model reads it as the call's
                # result and can retry within the grant. Not counted, as nothing was sent.
                self.status, self.outcome = 200, "outside the grant"
                error = {"code": -32602, "message": reason}
                self._answer(200, {"jsonrpc": "2.0", "id": json.loads(body).get("id"), "error": error})
            else:
                self._forward(task, name, grant, body)
        except Exception as exc:
            self.outcome = f"error: {type(exc).__name__}"
            raise
        finally:
            _log(
                task_id=task.task_id,
                service=name,
                method=method,
                tool=tool,
                status=self.status,
                outcome=self.outcome,
                duration_ms=int((time.monotonic() - started) * 1000),
                **sql,
            )

    def _check(self, task: Grant, name: str, grant: ServiceGrant) -> None:
        """Whether the service's credential can be had for the grant, so a task finds out
        before its harness runs: 204, or 422 (the upstream refused) or 503 (no credential
        on this cluster) with the reason."""
        self._request_read()
        if self.command != "GET":
            self._answer(405, {"error": "check with GET"})
            return
        try:
            self.services[name][1].prepare(task.task_id, grant)
            status, doc = 204, None
        except Refused as exc:
            status, doc = 422, {"error": f"{name}: {exc}"}
        except NotConfigured as exc:
            status, doc = 503, {"error": f"{name}: {exc}"}
        self._answer(status, doc)
        # Every check, refused ones too, so a task that stopped before its harness ran
        # can be traced here.
        _log(event="checked", task_id=task.task_id, service=name, status=status)

    def _forward(self, task: Grant, name: str, grant: ServiceGrant, body: bytes) -> None:
        """Forward one call, setting self.status and, when it went wrong, self.outcome."""
        if not self.calls.count(task, MCP_CALL_CAP):
            self.status = 429
            self._answer(429, {"error": f"this task has made its {MCP_CALL_CAP} calls"})
            return
        url, credentials = self.services[name]
        try:
            authorization = credentials.header(grant)
        except (Refused, NotConfigured) as exc:
            self.status, self.outcome = 502, "no credential"
            self._answer(502, {"error": f"{name}: {exc}"})
            return
        headers = {h: self.headers[h] for h in FORWARDED_REQUEST_HEADERS if self.headers.get(h)}
        headers.update({k: v for k, v in self.headers.items() if k.lower().startswith(FORWARDED_REQUEST_HEADER_PREFIX)})
        headers["Authorization"] = authorization
        # After the task's: the gateway's headers win (and never share a name with them).
        for header, value in UPSTREAM_HEADERS.get(name, {}).items():
            if isinstance(value, GrantField):
                value = ",".join(getattr(grant, value))
            if value:
                headers[header] = value
        target = urlsplit(url)
        conn = http.client.HTTPConnection(target.hostname, target.port or 80, timeout=UPSTREAM_TIMEOUT_S)
        try:
            conn.request(self.command, target.path or "/", body if self.command == "POST" else None, headers)
            upstream = conn.getresponse()
        except TimeoutError:
            conn.close()
            self.status, self.outcome = 504, "upstream timeout"
            self._answer(504, {"error": f"{name} did not answer within {UPSTREAM_TIMEOUT_S}s"})
            return
        except (OSError, http.client.HTTPException) as exc:  # unreachable, or a garbled answer
            conn.close()
            self.status, self.outcome = 502, "upstream error"
            self._answer(502, {"error": f"{name} unreachable: {type(exc).__name__}"})
            return
        self.status = upstream.status
        try:
            self.send_response(upstream.status)
            for h in RETURNED_HEADERS:
                if upstream.getheader(h):
                    self.send_header(h, upstream.getheader(h))
            self.send_header("Connection", "close")
            self.end_headers()
            # As it arrives: an event stream is passed on event by event, not buffered.
            while chunk := upstream.read1(64 * 1024):
                self.wfile.write(chunk)
                self.wfile.flush()
        except (OSError, http.client.HTTPException):
            # The task went away, the stream stalled past the timeout, or the service cut it
            # short (IncompleteRead): the status line has gone out, so only the log says so.
            self.outcome = "stream ended early"
        finally:
            conn.close()
            self.close_connection = True


class HTTPServerV6(ThreadingHTTPServer):
    # OSDC EKS is IPv6-only, as in dispatcher/http_api.py.
    address_family = socket.AF_INET6
    daemon_threads = True
    request_queue_size = 128

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._open: dict[str, int] = {}
        self._open_lock = threading.Lock()

    def process_request(self, request, client_address) -> None:
        """One thread per connection, up to MAX_CONNECTIONS in all and
        MAX_CONNECTIONS_PER_ADDRESS from one address; past either, 503 and close."""
        address = client_address[0]
        with self._open_lock:
            total = sum(self._open.values())
            admitted = total < MAX_CONNECTIONS and self._open.get(address, 0) < MAX_CONNECTIONS_PER_ADDRESS
            if admitted:
                self._open[address] = self._open.get(address, 0) + 1
        if not admitted:
            with contextlib.suppress(OSError):
                request.sendall(b"HTTP/1.0 503 Service Unavailable\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            self.shutdown_request(request)
            return
        super().process_request(request, client_address)

    def process_request_thread(self, request, client_address) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            with self._open_lock:
                left = self._open.get(client_address[0], 1) - 1
                if left > 0:
                    self._open[client_address[0]] = left
                else:
                    self._open.pop(client_address[0], None)


def server(services: dict[str, tuple[str, Credentials]], port: int, host: str = "::") -> HTTPServerV6:
    """The MCP server, with its service table and a call count per task."""
    return HTTPServerV6((host, port), type("BoundMcpHandler", (McpHandler,), {"calls": Calls(), "services": services}))


def service_table() -> dict[str, tuple[str, Credentials]]:
    """Each service's upstream URL and credentials."""
    return {
        "github": (GITHUB_MCP_URL, github_app.GitHubApp()),
        "clickhouse": (
            CLICKHOUSE_MCP_URL,
            clickhouse_token.ClickHouseToken(health_url=urljoin(CLICKHOUSE_MCP_URL, "/health")),
        ),
        **{
            "grafana_" + group.replace("-", "_"): (
                f"http://grafana-{group}-mcp-server.ai-sandbox.svc.cluster.local:8000/mcp",
                grafana_token.GrafanaToken(
                    group,
                    f"/var/run/secrets/grafana-{group}-mcp",
                    health_url=f"http://grafana-{group}-mcp-server.ai-sandbox.svc.cluster.local:8000/healthz",
                ),
            )
            for group in GRAFANA_GROUPS
        },
    }


def main() -> None:
    if not _keys():
        raise SystemExit(f"[mcp-gateway] missing: a grant key in {GRANT_KEY_DIR}/key")
    mcp = server(service_table(), MCP_PORT)
    print(f"[mcp-gateway] MCP on [::]:{MCP_PORT}", flush=True)
    mcp.serve_forever()


if __name__ == "__main__":
    main()
