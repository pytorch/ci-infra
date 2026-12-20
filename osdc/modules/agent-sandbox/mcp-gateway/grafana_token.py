"""The caller token for each Grafana MCP service, one per datasource group.

Each group's server (grafana-mcp-servers.yaml) keeps its own credential, its group's Grafana
service-account token, and takes calls only with the token in Secret
grafana-<group>-mcp-token, which deploy.sh mints and only that server and the gateway read.
The gateway sends it as `Authorization: Bearer` on each call it forwards for a granted
task; which datasources the call reaches is Grafana's to decide, by the group's account.

The token is read on each call, so a rotated Secret is used without a restart. A task's
check also asks the server's /healthz, so a server that is not up stops the task before its
harness runs.
"""

from __future__ import annotations

import http.client
import os
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from gateway_credentials import NotConfigured

if TYPE_CHECKING:  # pragma: no cover (imports for annotations only)
    from gateway_grants import ServiceGrant

HEALTH_TIMEOUT_S = 5


class GrafanaToken:
    def __init__(self, group: str, token_dir: str, *, health_url: str) -> None:
        self.group = group
        self.token_dir = token_dir
        self.health_url = health_url

    def _token(self) -> str:
        try:
            with open(os.path.join(self.token_dir, "token")) as f:
                token = "".join(f.read().split())
        except (OSError, ValueError):  # missing, unreadable, or not text
            token = ""
        if not token:
            raise NotConfigured(f"Grafana {self.group} MCP caller token not configured")
        return token

    def _up(self) -> bool:
        """The server's /healthz (unauthenticated) answers 200."""
        target = urlsplit(self.health_url)
        conn = http.client.HTTPConnection(target.hostname, target.port or 80, timeout=HEALTH_TIMEOUT_S)
        try:
            conn.request("GET", target.path)
            return conn.getresponse().status == 200
        except (OSError, http.client.HTTPException):
            return False
        finally:
            conn.close()

    def prepare(self, task_id: str, grant: ServiceGrant) -> None:  # noqa: ARG002 (Credentials protocol)
        """The token is there and the server is up, so the task's calls can work."""
        self._token()
        if not self._up():
            raise NotConfigured(f"the Grafana {self.group} MCP server is not up")

    def header(self, grant: ServiceGrant) -> str:  # noqa: ARG002 (Credentials protocol)
        return f"Bearer {self._token()}"
