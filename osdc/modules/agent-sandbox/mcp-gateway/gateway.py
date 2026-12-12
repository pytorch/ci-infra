#!/usr/bin/env python3
"""The MCP gateway: the only way a sandbox task reaches an MCP service.

A task pod holds no credential. It sends plain MCP (streamable HTTP) to
`http://mcp-gateway.ai-sandbox.svc.cluster.local:8080/<service>/mcp`. The gateway
recognises the task by its source address, from registrations the dispatcher makes on the
admin port (gateway_registry.py), and answers 403 to any address without a live
registration granting that service, before reading the body. For a granted call it drops
every header the caller sent but a few protocol ones, adds the service's credential and the
grant's narrowing headers, and forwards the call to the service's root.

Two listeners in one process:
- MCP, :8080: reachable from task pods only (NetworkPolicy mcp-gateway-ingress).
- Admin, :8081: `PUT /v1/tasks/<task_id>` registers or refreshes a task, `DELETE` removes
  it. Only the dispatcher reaches it, and each call carries the mcp-gateway-token Secret as
  a bearer token, read per request so a rotation reaches running pods.

Each call is logged as one JSON line (task, service, JSON-RPC method, tool, status,
duration; never arguments or results), and a task past MCP_CALL_CAP calls gets 429, so one
task cannot spend a credential's budget that every task shares.
"""

from __future__ import annotations

import contextlib
import hmac
import http.client
import json
import os
import re
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Protocol
from urllib.parse import urlsplit

from gateway_registry import Registration, Registry, ServiceGrant, normalise

MCP_PORT = int(os.environ.get("MCP_PORT", "8080"))
ADMIN_PORT = int(os.environ.get("ADMIN_PORT", "8081"))
ADMIN_TOKEN_FILE = os.environ.get("ADMIN_TOKEN_FILE", "/var/run/secrets/mcp-gateway/token")
MCP_CALL_CAP = int(os.environ.get("MCP_CALL_CAP", "300"))
GITHUB_MCP_URL = os.environ.get("GITHUB_MCP_URL", "http://github-mcp-server.ai-sandbox.svc.cluster.local:8082/")
MAX_BODY_BYTES = 1024 * 1024
MAX_ADMIN_BODY_BYTES = 64 * 1024
UPSTREAM_TIMEOUT_S = 60
CLIENT_TIMEOUT_S = 30
# A whole request (line, headers and body) must arrive within this, however slowly each
# piece trickles in: CLIENT_TIMEOUT_S bounds one read, this bounds them all.
REQUEST_DEADLINE_S = 60
# Concurrent connections per pod, and per source address: one task cannot take every thread.
MAX_CONNECTIONS = int(os.environ.get("MAX_CONNECTIONS", "256"))
MAX_CONNECTIONS_PER_ADDRESS = int(os.environ.get("MAX_CONNECTIONS_PER_ADDRESS", "32"))
# A pod reports ready only after this long: by then every running task has been re-sent
# to it (the dispatcher re-sends every 30 s, mcp_gateway.REREGISTER_S), so a pod that
# just started does not answer a running task with 403.
READY_AFTER_S = 40
TASK_ID_RE = re.compile(r"[0-9a-f]{12}")
SERVICE_PATH_RE = re.compile(r"/([a-z][a-z0-9_-]{0,31})/mcp")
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


class Refused(Exception):
    """The service's credential cannot be had for this grant (GitHub refused the token)."""


class NotConfigured(Exception):
    """The service's credential is not installed on this cluster."""


class Credentials(Protocol):
    def prepare(self, task_id: str, grant: ServiceGrant) -> None:
        """Make sure a credential can be had for the grant; Refused or NotConfigured if not."""

    def header(self, grant: ServiceGrant) -> str:
        """The Authorization value for one call under the grant."""


def _token() -> str:
    """The expected bearer token, whitespace dropped. Empty when the Secret cannot be read,
    which refuses every registration."""
    try:
        with open(ADMIN_TOKEN_FILE) as f:
            return "".join(f.read().split())
    except OSError:
        return ""


def _log(**fields) -> None:
    print(json.dumps(fields, sort_keys=True), flush=True)


def _rpc(body: bytes) -> tuple[str, str]:
    """(JSON-RPC method, tool name) of a request body, for the log only."""
    try:
        doc = json.loads(body)
    except ValueError:
        return "", ""
    if isinstance(doc, list):
        return "batch", ""
    if not isinstance(doc, dict):
        return "", ""
    method = doc.get("method") if isinstance(doc.get("method"), str) else ""
    params = doc.get("params") if isinstance(doc.get("params"), dict) else {}
    tool = params.get("name") if method == "tools/call" and isinstance(params.get("name"), str) else ""
    return method, tool


class _Handler(BaseHTTPRequestHandler):
    registry: Registry
    services: dict[str, tuple[str, Credentials]]

    started: float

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


class AdminHandler(_Handler):
    def _authorised(self) -> bool:
        expected = _token()
        presented = self.headers.get("Authorization", "")
        if not expected or not hmac.compare_digest(presented.encode(), f"Bearer {expected}".encode()):
            self._answer(401, {"error": "missing or wrong bearer token"})
            return False
        return True

    def _task_id(self) -> str | None:
        m = re.fullmatch(r"/v1/tasks/([0-9a-f]{12})", self.path)
        if m is None:
            self._answer(404, {"error": "not found"})
            return None
        return m.group(1)

    def do_GET(self) -> None:
        # Unauthenticated: the kubelet's readiness probe. Nothing else is served by GET.
        if self.path != "/ready":
            self._answer(404, {"error": "not found"})
        elif time.monotonic() - self.started < READY_AFTER_S:
            self._answer(503, {"ready": False})
        else:
            self._answer(200, {"ready": True})

    def do_DELETE(self) -> None:
        if not self._authorised():
            return
        task_id = self._task_id()
        if task_id is not None:
            self.registry.remove(task_id)
            self._answer(204)

    def do_PUT(self) -> None:
        # Before the body is read, so an unauthenticated caller cannot make it buffer one.
        if not self._authorised():
            return
        task_id = self._task_id()
        if task_id is None:
            return
        length = self._length(MAX_ADMIN_BODY_BYTES)
        if length is None:
            return
        try:
            body = self.rfile.read(length)
            self._request_read()
            registration = self._parse(task_id, body)
        except ValueError as exc:
            self._answer(400, {"error": str(exc)})
            return
        for name, grant in registration.services.items():
            try:
                self.services[name][1].prepare(task_id, grant)
            except Refused as exc:
                self._answer(422, {"error": f"{name}: {exc}"})
                return
            except NotConfigured as exc:
                self._answer(503, {"error": f"{name}: {exc}"})
                return
        if not self.registry.put(registration):
            self._answer(410, {"error": f"task {task_id} was already removed"})
            return
        _log(event="registered", task_id=task_id, pod_ip=registration.pod_ip, services=sorted(registration.services))
        self._answer(204)

    def _parse(self, task_id: str, body: bytes) -> Registration:
        doc = json.loads(body)  # ValueError on bad JSON
        if not isinstance(doc, dict):
            raise ValueError("a registration is a JSON object")
        pod_ip, expires_at, services = doc.get("pod_ip"), doc.get("expires_at"), doc.get("services")
        if not isinstance(pod_ip, str):
            raise ValueError("pod_ip must be a string")
        if isinstance(expires_at, bool) or not isinstance(expires_at, int):
            raise ValueError("expires_at must be epoch seconds")
        if not isinstance(services, dict) or not services:
            raise ValueError("services must name at least one service")
        grants = {}
        for name, grant in services.items():
            if name not in self.services:
                raise ValueError(f"unknown service {name!r}")
            repos = grant.get("repos") if isinstance(grant, dict) else None
            toolsets = grant.get("toolsets") if isinstance(grant, dict) else None
            if not (isinstance(repos, list) and isinstance(toolsets, list)) or not all(
                isinstance(v, str) for v in repos + toolsets
            ):
                raise ValueError(f"{name}: repos and toolsets must be lists of strings")
            grants[name] = ServiceGrant(tuple(repos), tuple(toolsets))
        registration = Registration(task_id, pod_ip, grants, expires_at)
        registration.pod_ip = _checked_address(pod_ip)
        return registration


def _checked_address(address: str) -> str:
    try:
        return normalise(address)
    except ValueError:
        raise ValueError(f"pod_ip {address!r} is not an address") from None


class McpHandler(_Handler):
    def do_POST(self) -> None:
        self._proxy()

    def do_GET(self) -> None:
        self._proxy()

    def do_DELETE(self) -> None:
        self._proxy()

    def _proxy(self) -> None:
        started = time.monotonic()
        # Before anything else, the body included: an address without a live registration
        # gets nothing.
        registration = self.registry.lookup(self.client_address[0])
        if registration is None:
            self._answer(403, {"error": "no live task is registered for this address"})
            return
        m = SERVICE_PATH_RE.fullmatch(self.path)
        if m is None:
            self._answer(404, {"error": "not found; MCP services are at /<service>/mcp"})
            return
        name = m.group(1)
        grant = registration.services.get(name)
        if grant is None or name not in self.services:
            self._answer(403, {"error": f"this task is not granted {name}"})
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
        method, tool = _rpc(body) if body else (self.command, "")
        status = self._forward(registration, name, grant, body)
        _log(
            task_id=registration.task_id,
            service=name,
            method=method,
            tool=tool,
            status=status,
            duration_ms=int((time.monotonic() - started) * 1000),
        )

    def _forward(self, registration: Registration, name: str, grant: ServiceGrant, body: bytes) -> int:
        if not self.registry.count_call(registration, MCP_CALL_CAP):
            self._answer(429, {"error": f"this task has made its {MCP_CALL_CAP} calls"})
            return 429
        url, credentials = self.services[name]
        try:
            authorization = credentials.header(grant)
        except (Refused, NotConfigured) as exc:
            self._answer(502, {"error": f"{name}: {exc}"})
            return 502
        headers = {h: self.headers[h] for h in FORWARDED_REQUEST_HEADERS if self.headers.get(h)}
        headers.update({k: v for k, v in self.headers.items() if k.lower().startswith(FORWARDED_REQUEST_HEADER_PREFIX)})
        headers.update(
            {
                "Authorization": authorization,
                "X-MCP-Toolsets": ",".join(grant.toolsets),
                "X-MCP-Readonly": "true",
            }
        )
        target = urlsplit(url)
        conn = http.client.HTTPConnection(target.hostname, target.port or 80, timeout=UPSTREAM_TIMEOUT_S)
        try:
            conn.request(self.command, target.path or "/", body if self.command == "POST" else None, headers)
            upstream = conn.getresponse()
        except TimeoutError:
            conn.close()
            self._answer(504, {"error": f"{name} did not answer within {UPSTREAM_TIMEOUT_S}s"})
            return 504
        except OSError as exc:
            conn.close()
            self._answer(502, {"error": f"{name} unreachable: {type(exc).__name__}"})
            return 502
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
        except OSError:
            pass  # the client went away, or the stream stalled past the timeout
        finally:
            conn.close()
            self.close_connection = True
        return upstream.status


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


def servers(
    registry: Registry, services: dict[str, tuple[str, Credentials]], mcp_port: int, admin_port: int, host: str = "::"
) -> tuple[HTTPServerV6, HTTPServerV6]:
    """The MCP and admin servers, sharing one registry and one service table."""
    shared = {"registry": registry, "services": services, "started": time.monotonic()}
    mcp = HTTPServerV6((host, mcp_port), type("BoundMcpHandler", (McpHandler,), shared))
    admin = HTTPServerV6((host, admin_port), type("BoundAdminHandler", (AdminHandler,), shared))
    return mcp, admin


def service_table() -> dict[str, tuple[str, Credentials]]:
    """Each service's upstream URL and credentials. No service is wired yet."""
    return {}


def main() -> None:
    if not _token():
        raise SystemExit(f"[mcp-gateway] missing: a token in {ADMIN_TOKEN_FILE}")
    mcp, admin = servers(Registry(), service_table(), MCP_PORT, ADMIN_PORT)
    threading.Thread(target=admin.serve_forever, daemon=True).start()
    print(f"[mcp-gateway] MCP on [::]:{MCP_PORT}, admin on [::]:{ADMIN_PORT}", flush=True)
    mcp.serve_forever()


if __name__ == "__main__":
    main()
