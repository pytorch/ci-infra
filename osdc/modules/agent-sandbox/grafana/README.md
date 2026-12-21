# The agent-sandbox Grafana accounts

A task reads PyTorch's Grafana (pytorchci.grafana.net) one datasource group at a time:
metrics or OSDC logs (`groups.yaml`). There is no ClickHouse group: the sandbox's ClickHouse
MCP (`clickhouse`) already reads the same tables, with per-task database grants; one can be
added later if a task needs Grafana's own SQL. Each group has its own Grafana service
account, `agent-sandbox-<group>`, with no basic role (a Viewer can query every datasource),
Query permission on its group's datasources only, and the fixed roles that read dashboards
and folders. Grafana, not the sandbox, refuses everything else, so the accounts are made by
hand from these reviewed files:

- `groups.yaml`: the groups, their datasources by name, and their servers' tool categories.
- `service_accounts.py`: makes each group's account match `groups.yaml`, removing anything
  added by hand. Safe to re-run; it creates a token only with `--mint`, and never prints one.
- `check_accounts.py`: checks each group's account with its own token: its datasources
  query and every other is refused, no write goes through, dashboards read, and the OSDC
  logs group sees none of the sandbox's own logs.

## Create them

Each step needs a Grafana admin (its own admin service-account token in
`GRAFANA_ADMIN_TOKEN`, never stored here).

1. **The OSDC logs datasource.** In the Grafana Cloud portal, create an access policy on the
   pytorchci stack with `logs:read` only and these two label selectors, then a token under it:

   ```
   {fleet=~".+", fleet!~"ai-sandbox|unknown"}
   {namespace=~".+", namespace!~"ai-sandbox|agent-sandbox-system"}
   ```

   Loki applies them to every query and returns a line that matches either: journal lines
   from a node whose fleet is known and is not the sandbox's, and events from any namespace
   but the sandbox's. A journal line without a `fleet` label matches neither, so none from
   the sandbox fleet (or from a node whose fleet is not yet known) reaches the datasource.
   In Grafana, create the Loki datasource `osdc-logs-agent-sandbox` with
   URL `https://logs-prod-021.grafana.net`, basic auth with the stack's Loki user and that
   token as password.
2. **The accounts.** Run `GRAFANA_ADMIN_TOKEN=... python3 service_accounts.py`. It stops if
   a datasource `groups.yaml` names is missing.
3. **Their tokens.** For each group, run
   `python3 service_accounts.py --mint <group> --context <ctx> [--context <ctx>...]`, naming
   the kube context of each cluster that deploys this module. It stores the token in the
   group's Secret on each with `kubectl`, which reads it from stdin, and never prints it; the
   group's server reads the Secret only when it starts, hence the restart it prints.
4. **Check them.** Every line must be `PASS`. The group tokens are read back from a
   cluster's Secrets, since `--mint` never shows them:

   ```bash
   GRAFANA_ADMIN_TOKEN=... \
     GRAFANA_TOKEN_METRICS="$(kubectl --context <ctx> get secret grafana-metrics-token -n ai-sandbox -o jsonpath='{.data.token}' | base64 -d)" \
     GRAFANA_TOKEN_OSDC_LOGS="$(kubectl --context <ctx> get secret grafana-osdc-logs-token -n ai-sandbox -o jsonpath='{.data.token}' | base64 -d)" \
     python3 check_accounts.py
   ```

## Change them

Change `groups.yaml` in a PR, then run `service_accounts.py` and `check_accounts.py` after
it merges. To rotate a group's token, mint a new one, restart its server on every cluster,
check it, then delete the old token in Grafana. Review the access policy's selectors before
container output is ever shipped to this Loki: its streams must carry `namespace`.
