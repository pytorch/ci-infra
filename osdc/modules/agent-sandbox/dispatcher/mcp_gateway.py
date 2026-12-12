"""Registering MCP-granted tasks with every MCP gateway pod (mcp-gateway/gateway.py).

The gateway recognises a task by its pod IP, from registrations it keeps in memory, one
copy per gateway pod. So the dispatcher that runs a task granted `mcp_services` sends the
registration to every gateway pod (each address behind the headless mcp-gateway-pods
Service) once the task's sandbox is ready and before the task starts, re-sends it every
REREGISTER_S while the task runs, so a gateway pod that started meanwhile learns it, and
removes it from every pod when the task returns.

Starting is strict and the rest is best-effort: the task fails before it runs unless at
least one pod accepted the registration and none refused it (a refusal is the service's
credential failing, e.g. GitHub refusing a token for the grant). A failed re-send or
removal is logged; the registration's expiry collects anything left behind.

Each call carries the mcp-gateway-token Secret as a bearer token, read per call.
"""

from __future__ import annotations

import http.client
import json
import os
import socket
import threading

MCP_GATEWAY_PODS = os.environ.get("MCP_GATEWAY_PODS", "mcp-gateway-pods.ai-sandbox.svc.cluster.local")
ADMIN_PORT = int(os.environ.get("MCP_GATEWAY_ADMIN_PORT", "8081"))
TOKEN_FILE = os.environ.get("MCP_GATEWAY_TOKEN_FILE", "/var/run/secrets/mcp-gateway/token")
TIMEOUT_S = 15
REREGISTER_S = 30


class GatewayError(RuntimeError):
    """The task could not be registered with the MCP gateway."""


def gateway_pods() -> list[tuple[str, int]]:
    """(address, port) of every gateway pod, from the headless Service's DNS."""
    try:
        infos = socket.getaddrinfo(MCP_GATEWAY_PODS, ADMIN_PORT, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise GatewayError(f"cannot find the MCP gateway pods ({MCP_GATEWAY_PODS}): {exc}") from None
    return sorted({(info[4][0], info[4][1]) for info in infos})


def _token() -> str:
    try:
        with open(TOKEN_FILE) as f:
            return "".join(f.read().split())
    except OSError:
        return ""


def _send(method: str, pod: tuple[str, int], path: str, token: str, body: dict | None = None) -> tuple[int, dict]:
    """One admin call to one pod: (status, the JSON answer or {}). OSError on transport."""
    conn = http.client.HTTPConnection(pod[0], pod[1], timeout=TIMEOUT_S)
    try:
        data = json.dumps(body).encode() if body is not None else None
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        conn.request(method, path, data, headers)
        resp = conn.getresponse()
        raw = resp.read()
    finally:
        conn.close()
    try:
        doc = json.loads(raw) if raw else {}
    except ValueError:
        doc = {}
    return resp.status, doc if isinstance(doc, dict) else {}


def register(task_id: str, pod_ip: str, services: tuple, expires_at: int) -> None:
    """Register the task with every gateway pod. GatewayError, with the gateway's reason,
    when a pod refuses it or no pod accepts it."""
    token = _token()
    if not token:
        raise GatewayError(f"no token in {TOKEN_FILE}")
    body = {
        "pod_ip": pod_ip,
        "expires_at": expires_at,
        "services": {s.name: {"repos": list(s.repos), "toolsets": list(s.toolsets)} for s in services},
    }
    accepted, problems = 0, []
    for pod in gateway_pods():
        try:
            status, doc = _send("PUT", pod, f"/v1/tasks/{task_id}", token, body)
        except OSError as exc:
            problems.append(f"{pod[0]}: {type(exc).__name__}")
            continue
        if status == 204:
            accepted += 1
        elif status in (422, 503):
            raise GatewayError(doc.get("error") or f"the MCP gateway answered {status}")
        else:
            problems.append(f"{pod[0]}: HTTP {status} {doc.get('error', '')}".rstrip())
    if not accepted:
        raise GatewayError("no MCP gateway pod accepted the registration: " + ("; ".join(problems) or "no pods"))
    if problems:
        print(
            f"[sandbox-dispatcher] task {task_id}: MCP gateway pods not registered: {'; '.join(problems)}", flush=True
        )


def keep_registered(
    task_id: str, pod_ip: str, services: tuple, expires_at: int, stop: threading.Event
) -> threading.Thread:
    """Re-send the registration to every gateway pod every REREGISTER_S until `stop` is
    set, so a pod that starts while the task runs learns it. Never raises."""

    def loop() -> None:
        while not stop.wait(REREGISTER_S):
            try:
                register(task_id, pod_ip, services, expires_at)
            except GatewayError as exc:
                print(f"[sandbox-dispatcher] task {task_id}: re-sending the MCP registration failed: {exc}", flush=True)

    thread = threading.Thread(target=loop, daemon=True, name=f"mcp-register-{task_id}")
    thread.start()
    return thread


def unregister(task_id: str) -> None:
    """Remove the task from every gateway pod. Never raises: its expiry collects it."""
    try:
        pods = gateway_pods()
    except GatewayError as exc:
        print(f"[sandbox-dispatcher] task {task_id}: MCP registration not removed: {exc}", flush=True)
        return
    token = _token()
    for pod in pods:
        try:
            status, _ = _send("DELETE", pod, f"/v1/tasks/{task_id}", token)
        except OSError as exc:
            status = type(exc).__name__
        if status != 204:
            print(
                f"[sandbox-dispatcher] task {task_id}: MCP registration not removed from {pod[0]}: {status}", flush=True
            )
