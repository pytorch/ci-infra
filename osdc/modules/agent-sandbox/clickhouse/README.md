# The agent-sandbox ClickHouse users

The ClickHouse user the sandbox's ClickHouse MCP service queries as, and the one its
Grafana ClickHouse datasource logs in as. It is the real limit
on what a task can do in ClickHouse, so it is made by hand from these reviewed files, once
per ClickHouse service rather than per cluster:

- `user.sql`: its settings profile (read-only and resource limits, none of them changeable
  by a query), the user, and its hourly quota.
- `roles.sql`: the roles a task's grant picks from, made by `make_roles.py` from the
  databases in `grants.sql`. One role per database, one per set of databases, and the
  user holding only the set roles, none by default: each query runs with the role for the
  databases its task was granted, and a query without a role reads nothing. After adding
  or removing a database in `grants.sql`, run `python3 make_roles.py`.
- `grants.sql`: `SELECT` on each reviewed table, granted to its database's role, nothing
  else.
- `check_user.py`: checks the user with its own credential: writes, tables outside the
  allowlist, table functions and `SETTINGS` overrides refused, other users' running
  queries hidden, its grants and their tables' engines equal to `grants.sql`, and each
  role reading exactly its databases.
- `grafana_user.sql`: `agent_sandbox_grafana`, the user of the Grafana ClickHouse
  datasource the sandbox's `grafana_clickhouse` service reads through. The same limits and
  quota values as `user.sql`, but its own; a timeout a query may lower, which the Grafana
  plugin sets on every query; and `roles.sql`'s role for every database as its default
  role, since the plugin cannot name one per query. `check_user.py --user
  agent_sandbox_grafana` checks it.

## Create it

1. Make a password and its SHA-256, so the password itself never reaches the console:

   ```bash
   PASSWORD=$(openssl rand -base64 48 | tr -d '/+=' | head -c 40)
   printf %s "$PASSWORD" | shasum -a 256 | cut -d' ' -f1
   ```

2. In the ClickHouse Cloud SQL console, as an admin, run `user.sql` with
   `<SHA256_OF_PASSWORD>` replaced by that hash, then `roles.sql`, then `grants.sql`.
3. Check it. Every line must be `PASS`; it takes about 30 seconds, since one query runs
   into the time limit:

   ```bash
   CLICKHOUSE_URL=https://<host>:8443 CLICKHOUSE_PASSWORD="$PASSWORD" python3 check_user.py
   ```

4. One check needs an admin: create a table in `default`, check that the user cannot read
   it (`SELECT * FROM default.<table>` fails with an access error), and drop it.

For the Grafana datasource's user, make a second password the same way, run
`grafana_user.sql` with its hash after `roles.sql` and `grants.sql`, and check it:

```bash
CLICKHOUSE_URL=https://<host>:8443 CLICKHOUSE_PASSWORD="$GRAFANA_PASSWORD" \
  python3 check_user.py --user agent_sandbox_grafana
```

Then give the ClickHouse MCP server the user, on each cluster that deploys this module.
The server reads the Secret only when it starts, so restart it if it is already running:

```bash
kubectl create secret generic clickhouse-mcp-server -n ai-sandbox \
  --from-literal=host=<ClickHouse host> --from-literal=password="$PASSWORD"
kubectl rollout restart deployment/clickhouse-mcp-server -n ai-sandbox
```

## Change it

Change `grants.sql` or `user.sql` in a PR, with the integration test's ClickHouse step
(`osdc/integration-tests/workflows/integration-test.yaml.tpl`) updated to match:
`GRANTS_SHA256` for a change to `grants.sql`, `SETTINGS_SHA256` for a change to a profile
value, and the step's settings list for a setting added, removed or renamed. A database
added or removed also means rerunning `make_roles.py` and updating `ROLES_SHA256`,
`grafana_user.sql`'s role, and the test's grant (`GRANTED`, its manifest's `tables`). `test_check_user.py` fails until they
match.

That step compares the one live user, which every cluster shares, with the commit under
test, so it fails whenever the two differ. Apply the changed files as an admin right before
the PR merges (`roles.sql` before `grants.sql`), then run `check_user.py`. Until the PR merges, the step fails on runs of
main; once the merged commit deploys, every cluster passes again. If the PR does not
merge, apply the previous files again; `roles.sql` replaces the roles the user and each set
role held, and where the previous commit has none, revoke them
(`REVOKE <the set roles> FROM agent_sandbox_mcp`).
