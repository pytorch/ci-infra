"""Run each ClickHouse MCP tool call with the ClickHouse role for the databases its task was
granted (loaded by mcp-clickhouse: MCP_MIDDLEWARE_MODULE, clickhouse-mcp-server.yaml).

The MCP gateway sends a task's grant as X-ClickHouse-Tables, for example
`default.*,materialized_views.*`, and drops any copy the task sends. The role for those
databases is agent_sandbox_mcp_default__materialized_views (clickhouse/roles.sql). A call
without the header, or with an entry lacking `.*` or containing `__` (which joins names in
a role name), is refused; any other malformed entry names a role the user does not hold,
which ClickHouse refuses.
"""

from __future__ import annotations

HEADER = "x-clickhouse-tables"
ROLE_PREFIX = "agent_sandbox_mcp_"


def role_for(header: str | None) -> str:
    """The set role for the databases in X-ClickHouse-Tables; ValueError when it is missing
    or has an entry that could name another set's role."""
    if not header:
        raise ValueError("no databases granted")
    entries = header.split(",")
    if any(not e.endswith(".*") or "__" in e for e in entries):
        raise ValueError(f"not a <database>.* entry: {header!r}")
    return ROLE_PREFIX + "__".join(sorted(e.removesuffix(".*") for e in entries))


def setup_middleware(mcp) -> None:
    """Called by mcp-clickhouse at start with its FastMCP server."""
    from fastmcp.exceptions import ToolError
    from fastmcp.server.dependencies import get_context, get_http_headers
    from fastmcp.server.middleware import Middleware
    from mcp_clickhouse.mcp_server import CLIENT_CONFIG_OVERRIDES_KEY

    class ClickHouseRole(Middleware):
        # Tool calls only: listing tools or initializing sends no query.
        async def on_call_tool(self, context, call_next):
            try:
                role = role_for(get_http_headers().get(HEADER))
            except ValueError as exc:
                raise ToolError(f"X-ClickHouse-Tables: {exc}") from None
            # Request-scoped (serializable=False): mcp-clickhouse refuses session state.
            await get_context().set_state(CLIENT_CONFIG_OVERRIDES_KEY, {"settings": {"role": role}}, serializable=False)
            return await call_next(context)

    mcp.add_middleware(ClickHouseRole())
