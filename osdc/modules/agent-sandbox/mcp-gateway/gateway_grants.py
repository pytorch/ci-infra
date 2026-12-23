"""Signed grants: how the gateway knows which task is calling and what it may use.

The dispatcher gives each task granted MCP services a grant it signs with a key only it and
the gateway hold (Secret mcp-grant-key): the task's id, its pod IP, its granted services and
an expiry (the task deadline plus the claim grace). The task's harness sends it as
`Authorization: Bearer`. The gateway accepts a request only if the signature checks under
one of its keys, the request comes from the grant's pod IP, and the grant has not expired.
The grant is useless anywhere else, and the gateway keeps nothing about tasks but a call
count, so any gateway pod serves any task the moment it starts.

Format: `v1.<payload>.<signature>`, base64url without padding; the payload is the grant as
JSON, the signature HMAC-SHA256 over `v1.<payload>` (dispatcher/mcp_grant.py signs).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import json
import re
import threading
import time
from dataclasses import dataclass

VERSION = "v1"
# A grant for 16 repositories per service fits well within this; past it, not a grant.
MAX_GRANT_BYTES = 16 * 1024
TASK_ID_RE = re.compile(r"[0-9a-f]{12}")
# The access a grant may carry (dispatcher/manifest.py MCP_ACCESS): read only, so a grant
# the dispatcher should never have signed cannot get a credential with more here either.
ACCESS = frozenset({"read"})
# exclude_tools entries, as dispatcher/manifest.py checks them (MCP_TOOL_RE).
TOOL_RE = re.compile(r"[a-z][a-z0-9_]{0,63}")


@dataclass(frozen=True)
class ServiceGrant:
    """What one granted service may reach: the repositories its credential is minted for,
    the toolsets the gateway allows, and the access its credential carries for them. Only
    GitHub's grant has repositories and toolsets, and ClickHouse's the databases its calls
    read (sent as X-ClickHouse-Tables); another service's is its access alone."""

    repos: tuple[str, ...] = ()
    toolsets: tuple[str, ...] = ()
    access: str = "read"
    # Tools the service must not offer or run (sent as X-MCP-Exclude-Tools).
    exclude_tools: tuple[str, ...] = ()
    tables: tuple[str, ...] = ()


@dataclass(frozen=True)
class Grant:
    task_id: str
    pod_ip: str
    services: dict[str, ServiceGrant]
    # Epoch seconds; past it the grant opens nothing.
    expires_at: int
    # The private repository git-proxy may fetch for this task, or empty (/git-grant).
    git_repo: str = ""


def normalise(address: str) -> str:
    """One written form per address: IPv6 compressed and lowercase, an IPv4-mapped IPv6
    address as IPv4, any zone dropped. ValueError for anything that is not an address."""
    ip = ipaddress.ip_address(address.split("%", 1)[0])
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return str(ip)


def _decode(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))  # ValueError when malformed


def _access(name: str, value: dict) -> str:
    access = value.get("access", "read")
    if not isinstance(access, str) or access not in ACCESS:
        raise ValueError(f"{name}: access must be one of {sorted(ACCESS)}")
    return access


def _service(name: str, value) -> ServiceGrant:
    if name == "clickhouse":
        tables = value.get("tables") if isinstance(value, dict) else None
        # Required, as the manifest requires it: without it the server has no role to run
        # a call with. Their format is dispatcher/manifest.py's to check (the grant is signed).
        if not (isinstance(tables, list) and tables) or not all(isinstance(t, str) for t in tables):
            raise ValueError(f"{name}: tables must be a non-empty list of strings")
        return ServiceGrant(access=_access(name, value), tables=tuple(tables))
    if name != "github":
        if not isinstance(value, dict):
            raise ValueError(f"{name}: a service's grant is a JSON object")
        return ServiceGrant(access=_access(name, value))
    repos = value.get("repos") if isinstance(value, dict) else None
    toolsets = value.get("toolsets") if isinstance(value, dict) else None
    if not (isinstance(repos, list) and isinstance(toolsets, list)) or not all(
        isinstance(v, str) for v in repos + toolsets
    ):
        raise ValueError(f"{name}: repos and toolsets must be lists of strings")
    # The manifest refuses both empty too; an empty toolsets header could read as "the
    # server's defaults", and no repositories leaves nothing to mint a token for.
    if not repos or not toolsets:
        raise ValueError(f"{name}: repos and toolsets must not be empty")
    access = _access(name, value)
    excluded = value.get("exclude_tools", [])
    if "exclude_tools" in value and not (
        isinstance(excluded, list) and excluded and all(isinstance(t, str) and TOOL_RE.fullmatch(t) for t in excluded)
    ):
        raise ValueError(f"{name}: exclude_tools must be a non-empty list of tool names")
    return ServiceGrant(tuple(repos), tuple(toolsets), access, tuple(excluded))


def _parse(doc) -> Grant:
    if not isinstance(doc, dict):
        raise ValueError("a grant is a JSON object")
    task_id, pod_ip, services, expires_at = (doc.get(k) for k in ("task_id", "pod_ip", "services", "expires_at"))
    if not isinstance(task_id, str) or not TASK_ID_RE.fullmatch(task_id):
        raise ValueError("task_id")
    if not isinstance(pod_ip, str):
        raise ValueError("pod_ip")
    if isinstance(expires_at, bool) or not isinstance(expires_at, int):
        raise ValueError("expires_at")
    git_repo = doc.get("git_repo", "")
    if not isinstance(git_repo, str):
        raise ValueError("git_repo")
    if not isinstance(services, dict) or not (services or git_repo):
        raise ValueError("services")
    services = {n: _service(n, v) for n, v in services.items()}
    return Grant(task_id, normalise(pod_ip), services, expires_at, git_repo)


def verify(token: str, keys: list[bytes], source: str, now: float | None = None) -> Grant | None:
    """The grant `token` carries for a request from `source`, or None: a malformed or
    tampered grant, one no key signed, another pod's, or an expired one."""
    if not keys or len(token) > MAX_GRANT_BYTES:
        return None
    parts = token.split(".")
    if len(parts) != 3 or parts[0] != VERSION:
        return None
    signed = f"{parts[0]}.{parts[1]}".encode()
    try:
        signature = _decode(parts[2])
        if not any(hmac.compare_digest(hmac.new(k, signed, hashlib.sha256).digest(), signature) for k in keys):
            return None
        grant = _parse(json.loads(_decode(parts[1])))
        source = normalise(source)
    except ValueError:
        return None
    if grant.pod_ip != source or grant.expires_at <= (time.time() if now is None else now):
        return None
    return grant


class Calls:
    """Calls per task on this gateway pod, forgotten once the task's grant expires."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        # task id -> (calls, the expiry of the grant they were counted under)
        self._counts: dict[str, tuple[int, int]] = {}

    def count(self, grant: Grant, cap: int, now: float | None = None) -> bool:
        """Count one call; False, uncounted, once the task has made `cap` calls."""
        now = time.time() if now is None else now
        with self._lock:
            for task_id in [t for t, (_, until) in self._counts.items() if until <= now]:
                del self._counts[task_id]
            calls, _ = self._counts.get(grant.task_id, (0, grant.expires_at))
            if calls >= cap:
                return False
            self._counts[grant.task_id] = (calls + 1, grant.expires_at)
            return True
