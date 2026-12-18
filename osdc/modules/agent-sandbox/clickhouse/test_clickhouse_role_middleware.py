"""clickhouse_role_middleware.py, the module mcp-clickhouse loads (MCP_MIDDLEWARE_MODULE): each
tool call runs with the ClickHouse role for the databases the gateway's X-ClickHouse-Tables
names. fastmcp and mcp_clickhouse exist only in the server's image, so they are faked."""

import asyncio
import importlib.util
import itertools
import sys
import types
from pathlib import Path

import make_roles
import pytest

MODULE_FILE = (
    Path(__file__).resolve().parents[1] / "kubernetes" / "base" / "clickhouse-mcp" / "clickhouse_role_middleware.py"
)
KEY = "clickhouse_client_config_overrides"


def load():
    spec = importlib.util.spec_from_file_location("clickhouse_role_middleware", MODULE_FILE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


mw = load()


class ToolError(Exception):
    pass


class Middleware:
    pass


class Context:
    def __init__(self):
        self.state = []

    async def set_state(self, key, value, *, serializable=True):
        self.state.append((key, value, serializable))


@pytest.fixture
def server(monkeypatch):
    """The fastmcp and mcp_clickhouse names the module uses, and an MCP server it registers
    its middleware with. `headers` is the current request's, lowercased as FastMCP gives them."""
    ctx = Context()
    headers = {}
    fakes = {
        "fastmcp": types.ModuleType("fastmcp"),
        "fastmcp.exceptions": types.SimpleNamespace(ToolError=ToolError),
        "fastmcp.server": types.ModuleType("fastmcp.server"),
        "fastmcp.server.middleware": types.SimpleNamespace(Middleware=Middleware),
        "fastmcp.server.dependencies": types.SimpleNamespace(
            get_http_headers=lambda: dict(headers), get_context=lambda: ctx
        ),
        "mcp_clickhouse": types.ModuleType("mcp_clickhouse"),
        "mcp_clickhouse.mcp_server": types.SimpleNamespace(CLIENT_CONFIG_OVERRIDES_KEY=KEY),
    }
    for name, module in fakes.items():
        monkeypatch.setitem(sys.modules, name, module)
    added = []
    mcp = types.SimpleNamespace(add_middleware=added.append)
    mw.setup_middleware(mcp)
    (middleware,) = added
    return types.SimpleNamespace(middleware=middleware, ctx=ctx, headers=headers)


def call(middleware):
    calls = []

    async def call_next(context):
        calls.append(context)
        return "result"

    return asyncio.run(middleware.on_call_tool("the call", call_next)), calls


def test_role_for_matches_roles_sql_for_every_set_of_databases():
    dbs = make_roles.databases()
    for n in range(1, len(dbs) + 1):
        for subset in itertools.combinations(dbs, n):
            header = ",".join(f"{d}.*" for d in reversed(subset))
            assert mw.role_for(header) == make_roles.set_role(subset)


@pytest.mark.parametrize("header", [None, ""])
def test_role_for_refuses_a_missing_header(header):
    with pytest.raises(ValueError, match="no databases granted"):
        mw.role_for(header)


@pytest.mark.parametrize(
    "header", ["default", "ci.*,default", "ci__default.*", "default.workflow_job", "ci.*;x", "ci.*,"]
)
def test_role_for_refuses_entries_that_would_name_a_real_role(header):
    """Without `.*`, or with `__` (which joins names in a role name), an entry could map to
    a role the user holds."""
    with pytest.raises(ValueError, match="entry"):
        mw.role_for(header)


@pytest.mark.parametrize(
    "header",
    ["*.*", "Default.*", "ci.*,ci.*", "ci.*, default.*", "_ci.*"],
)
def test_a_malformed_header_maps_to_no_role_of_roles_sql(header):
    """The gateway sends only valid entries; anything else names a role the user does not
    hold, which ClickHouse refuses."""
    assert mw.role_for(header) not in make_roles.set_roles(make_roles.databases())


def test_a_tool_call_runs_with_the_role_for_its_databases(server):
    server.headers["x-clickhouse-tables"] = "default.*,ci.*"
    result, calls = call(server.middleware)
    assert (result, calls) == ("result", ["the call"])
    # Request-scoped: mcp-clickhouse refuses a session-scoped override.
    assert server.ctx.state == [(KEY, {"settings": {"role": "agent_sandbox_mcp_ci__default"}}, False)]


@pytest.mark.parametrize("headers", [{}, {"x-clickhouse-tables": ""}])
def test_a_tool_call_without_granted_databases_is_refused(server, headers):
    server.headers.update(headers)
    with pytest.raises(ToolError, match="X-ClickHouse-Tables"):
        call(server.middleware)
    assert server.ctx.state == []


def test_only_tool_calls_need_the_header(server):
    """Listing tools and initializing send no query, so a harness can start without it."""
    hooks = {name for name in vars(type(server.middleware)) if name.startswith("on_")}
    assert hooks == {"on_call_tool"}
