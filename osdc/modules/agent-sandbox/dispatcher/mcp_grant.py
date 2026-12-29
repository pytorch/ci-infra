"""The grant a task presents to the MCP gateway (mcp-gateway/gateway_grants.py).

For a task whose manifest grants `mcp_services`, the dispatcher signs the task's id, its
pod IP, its granted services and an expiry (the task deadline plus the claim grace) with
the key in Secret mcp-grant-key, which only the dispatcher and the gateway mount, and gives
it to the task as SANDBOX_MCP_TOKEN. The task's harness sends it to the gateway on every
call. It opens nothing but the gateway, only from that pod's IP, only for that grant, and
only until it expires.

A task that clones a private repository (kube.PRIVATE_REPOS) gets the repository in the
same grant as `git_repo`, and its fetches present the grant to git-proxy, which has the
gateway check it the same way (mcp-gateway/gateway.py, /git-grant). Such a grant may name
no services.

Format: `v1.<payload>.<signature>`, base64url without padding; the payload is the grant as
JSON, the signature HMAC-SHA256 over `v1.<payload>`.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os

KEY_FILE = os.environ.get("MCP_GRANT_KEY_FILE", "/var/run/secrets/mcp-grant/key")
VERSION = "v1"


class GrantError(RuntimeError):
    """The task's grant could not be signed."""


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _key() -> bytes:
    try:
        with open(KEY_FILE) as f:
            key = "".join(f.read().split())
    except (OSError, ValueError) as exc:  # missing, unreadable, or not text
        raise GrantError(f"no MCP grant key at {KEY_FILE}: {type(exc).__name__}") from None
    if not key:
        raise GrantError(f"the MCP grant key at {KEY_FILE} is empty")
    return key.encode()


def _service(s) -> dict:
    grant = {"repos": list(s.repos), "toolsets": list(s.toolsets), "access": s.access}
    if s.exclude_tools:
        grant["exclude_tools"] = list(s.exclude_tools)
    if s.tables:
        grant["tables"] = list(s.tables)
    return grant


def sign(task_id: str, pod_ip: str, services: tuple, expires_at: int, git_repo: str = "") -> str:
    """The signed grant for a task's MCP services and private clone. GrantError without a key."""
    doc = {
        "task_id": task_id,
        "pod_ip": pod_ip,
        "services": {s.name: _service(s) for s in services},
        "expires_at": expires_at,
    }
    if git_repo:
        doc["git_repo"] = git_repo
    signed = f"{VERSION}.{_b64(json.dumps(doc, separators=(',', ':')).encode())}"
    return f"{signed}.{_b64(hmac.new(_key(), signed.encode(), hashlib.sha256).digest())}"
