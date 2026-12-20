-- The ClickHouse user of the Grafana ClickHouse datasource the agent sandbox's
-- grafana_clickhouse service reads through: its settings profile, the user, its quota and
-- its role. Run once as an admin, after roles.sql and grants.sql and after replacing
-- <SHA256_OF_PASSWORD> (clickhouse/README.md). Re-running it updates the profile, the quota
-- and the role, re-attaches the profile, and leaves the password as it is. The profile is
-- altered, never replaced: OR REPLACE would give it a new id and silently detach it.
--
-- The same limits as user.sql's, all CONST, but max_execution_time: the Grafana ClickHouse
-- plugin sets it on every query to enforce its timeout, so a query may lower it within
-- 1..30 seconds and never raise or remove it (0 means no limit, hence MIN 1).
CREATE SETTINGS PROFILE IF NOT EXISTS agent_sandbox_grafana;
ALTER SETTINGS PROFILE agent_sandbox_grafana SETTINGS
    readonly = 1 CONST,
    max_execution_time = 30 MIN 1 MAX 30 CHANGEABLE_IN_READONLY,
    max_memory_usage = 8000000000 CONST,
    max_rows_to_read = 2000000000 CONST,
    max_bytes_to_read = 100000000000 CONST,
    max_result_rows = 100000 CONST,
    max_result_bytes = 16777216 CONST,
    max_threads = 8 CONST,
    max_concurrent_queries_for_user = 10 CONST,
    max_memory_usage_for_user = 16000000000 CONST;

-- The password never appears here or in the console's history, only its SHA-256.
CREATE USER IF NOT EXISTS agent_sandbox_grafana
    IDENTIFIED WITH sha256_hash BY '<SHA256_OF_PASSWORD>'
    HOST ANY
    DEFAULT DATABASE default;
ALTER USER agent_sandbox_grafana SETTINGS PROFILE 'agent_sandbox_grafana';

-- Its own quota, at user.sql's values, so neither service can use up the other's.
CREATE QUOTA OR REPLACE agent_sandbox_grafana
    FOR INTERVAL 1 hour MAX queries = 30000, read_rows = 200000000000, execution_time = 7200
    TO agent_sandbox_grafana;

-- The tables of grants.sql, through roles.sql's role for every database, as the default
-- role: the plugin cannot name a role per query. No privilege of its own. Adding or
-- removing a database in grants.sql renames this role (test_check_user.py).
REVOKE ALL ON *.* FROM agent_sandbox_grafana;
GRANT agent_sandbox_mcp_benchmark__ci__default__infra_metrics__materialized_views TO agent_sandbox_grafana WITH REPLACE OPTION;
SET DEFAULT ROLE agent_sandbox_mcp_benchmark__ci__default__infra_metrics__materialized_views TO agent_sandbox_grafana;
