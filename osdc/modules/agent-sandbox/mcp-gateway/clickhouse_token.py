"""The caller token for the ClickHouse MCP service.

ClickHouse's MCP server keeps its own credential, the read-only agent_sandbox_mcp user
(clickhouse/), and takes calls only with the token in Secret clickhouse-mcp-token, which
deploy.sh mints and only the server and the gateway read. The gateway sends it as
`Authorization: Bearer` on each call it forwards for a granted task. A grant also names the
databases its task reads (`tables`), which the gateway sends as X-ClickHouse-Tables.

The token is read on each call, so a rotated Secret is used without a restart. A task's
check also asks the server's /health, which answers 200 only when the server can query
ClickHouse, so a cluster without the server's ClickHouse user stops the task before its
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

TOKEN_DIR = os.environ.get("CLICKHOUSE_TOKEN_DIR", "/var/run/secrets/clickhouse-mcp")
# The server's own probe of ClickHouse gives up after 2 s.
HEALTH_TIMEOUT_S = 5


class ClickHouseToken:
    def __init__(self, token_dir: str = TOKEN_DIR, *, health_url: str) -> None:
        self.token_dir = token_dir
        self.health_url = health_url

    def _token(self) -> str:
        try:
            with open(os.path.join(self.token_dir, "token")) as f:
                token = "".join(f.read().split())
        except (OSError, ValueError):  # missing, unreadable, or not text
            token = ""
        if not token:
            raise NotConfigured("ClickHouse MCP caller token not configured")
        return token

    def _healthy(self) -> bool:
        """The server's /health (unauthenticated) answers 200: it can query ClickHouse."""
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
        """The token is there and the server can query ClickHouse, so the task's calls can work."""
        self._token()
        if not self._healthy():
            raise NotConfigured("the ClickHouse MCP server cannot query ClickHouse")

    def header(self, grant: ServiceGrant) -> str:  # noqa: ARG002 (Credentials protocol)
        return f"Bearer {self._token()}"
