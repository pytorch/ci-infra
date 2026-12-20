"""groups.yaml and the Grafana HTTP API, for service_accounts.py and check_accounts.py.

A token goes only over https (or http to this machine, for the tests' stand-in), and no
redirect is followed, so it never reaches another host.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path

import yaml

GROUPS_FILE = Path(__file__).resolve().parent / "groups.yaml"
LOOPBACK = frozenset({"127.0.0.1", "localhost", "::1"})
HTTP_TIMEOUT_S = 60


@dataclass(frozen=True)
class Group:
    name: str
    datasources: tuple[str, ...]
    categories: tuple[str, ...]

    @property
    def service(self) -> str:
        """The MCP service a manifest grants it by."""
        return "grafana_" + self.name.replace("-", "_")

    @property
    def account(self) -> str:
        """Its Grafana service account."""
        return f"agent-sandbox-{self.name}"

    @property
    def token_secret(self) -> str:
        """The Kubernetes Secret holding its account's token, read by its server only."""
        return f"grafana-{self.name}-token"

    @property
    def token_env(self) -> str:
        """The variable check_accounts.py reads its token from."""
        return "GRAFANA_TOKEN_" + self.name.replace("-", "_").upper()


@dataclass(frozen=True)
class Config:
    url: str
    dashboard_roles: tuple[str, ...]
    logs_control: str
    groups: tuple[Group, ...]


def load(path: Path = GROUPS_FILE) -> Config:
    doc = yaml.safe_load(path.read_text())
    groups = tuple(Group(name, tuple(g["datasources"]), tuple(g["categories"])) for name, g in doc["groups"].items())
    return Config(doc["url"], tuple(doc["dashboard_roles"]), doc["logs_control"], groups)


def url_allowed(url: str) -> bool:
    parts = urllib.parse.urlsplit(url)
    return parts.scheme == "https" or (parts.scheme == "http" and parts.hostname in LOOPBACK)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs) -> None:  # noqa: ARG002 (handler protocol)
        return None


OPENER = urllib.request.build_opener(_NoRedirect)


def call(base: str, token: str, method: str, path: str, body: object = None) -> tuple[int, object]:
    """(HTTP status, the JSON answer or its text) for one API call with this token."""
    if not url_allowed(base):
        raise ValueError(f"{base}: a token goes only over https")
    request = urllib.request.Request(  # noqa: S310  (url_allowed admits https and loopback only)
        base.rstrip("/") + path,
        data=None if body is None else json.dumps(body).encode(),
        method=method,
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json", "Accept": "application/json"},
    )
    try:
        with OPENER.open(request, timeout=HTTP_TIMEOUT_S) as response:
            status, raw = response.status, response.read()
    except urllib.error.HTTPError as exc:
        status, raw = exc.code, exc.read()
    text = raw.decode(errors="replace")
    try:
        return status, json.loads(text) if text else None
    except json.JSONDecodeError:
        return status, text
