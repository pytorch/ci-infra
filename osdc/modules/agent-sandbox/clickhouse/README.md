# The agent-sandbox ClickHouse user

The ClickHouse user the sandbox's ClickHouse MCP service queries as. It is the real limit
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

Then give the ClickHouse MCP server the user, on each cluster that deploys this module.
The server reads the Secret only when it starts, so restart it if it is already running:

```bash
kubectl create secret generic clickhouse-mcp-server -n ai-sandbox \
  --from-literal=host=<ClickHouse host> --from-literal=password="$PASSWORD"
kubectl rollout restart deployment/clickhouse-mcp-server -n ai-sandbox
```

## Change it

Change `grants.sql` or `user.sql` in a PR. After it merges, run the changed file as an
admin and then `check_user.py`.
