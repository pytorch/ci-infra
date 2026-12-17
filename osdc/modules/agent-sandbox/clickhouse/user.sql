-- The agent-sandbox ClickHouse user: its settings profile, the user and its quota. Run once
-- as an admin, after replacing <SHA256_OF_PASSWORD> (clickhouse/README.md), then run
-- roles.sql and grants.sql. Re-running it updates the profile and the quota, re-attaches the
-- profile, and leaves the user's password, roles and grants as they are. The profile is altered, never
-- replaced: OR REPLACE would give it a new id and silently detach it from the user.
--
-- Every setting is CONST, so no query can change it, a SETTINGS clause included:
--   readonly = 1     no writes, no DDL, no access management, no setting changes.
--   the limits       initial values, to revisit after staging. The MCP server's query
--                    timeout (clickhouse-mcp-server.yaml) stays at or below
--                    max_execution_time. The _for_user limits cap all the user's
--                    queries together, on each ClickHouse replica.
CREATE SETTINGS PROFILE IF NOT EXISTS agent_sandbox_mcp;
ALTER SETTINGS PROFILE agent_sandbox_mcp SETTINGS
    readonly = 1 CONST,
    max_execution_time = 30 CONST,
    max_memory_usage = 8000000000 CONST,
    max_rows_to_read = 2000000000 CONST,
    max_bytes_to_read = 100000000000 CONST,
    max_result_rows = 100000 CONST,
    max_result_bytes = 16777216 CONST,
    max_threads = 8 CONST,
    max_concurrent_queries_for_user = 10 CONST,
    max_memory_usage_for_user = 16000000000 CONST;

-- The password never appears here or in the console's history, only its SHA-256.
CREATE USER IF NOT EXISTS agent_sandbox_mcp
    IDENTIFIED WITH sha256_hash BY '<SHA256_OF_PASSWORD>'
    HOST ANY
    DEFAULT DATABASE default;
ALTER USER agent_sandbox_mcp SETTINGS PROFILE 'agent_sandbox_mcp';

-- Shared by every task granted clickhouse, beside the gateway's 300 calls per task. One
-- call can be many queries (a detailed list_tables runs one per table), so rows read and
-- execution time are the real limits and queries only a backstop. OR REPLACE is safe here:
-- the quota holds its own TO list.
CREATE QUOTA OR REPLACE agent_sandbox_mcp
    FOR INTERVAL 1 hour MAX queries = 30000, read_rows = 200000000000, execution_time = 7200
    TO agent_sandbox_mcp;
