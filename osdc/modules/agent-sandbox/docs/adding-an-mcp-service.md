# Adding an MCP service

An MCP service is how a sandbox task reads a credential-backed system (GitHub today;
ClickHouse and Grafana next) without a credential in its pod. The task calls the MCP
gateway at `/<service>/mcp` with the grant the dispatcher signed for it; the gateway
verifies the grant, attaches the service's credential and forwards the call to the
service's MCP server, which runs read-only. This
guide lists every step to add one, with the file to change and the rule each step keeps.
GitHub is the worked example throughout: `kubernetes/base/github-mcp-server.yaml`,
`mcp-gateway/github_app.py`, and the `github` entries below.

The rules all come from one contract: no service credential ever reaches a task pod (its
signed grant opens only the gateway, only from its own IP);
a task reaches only the services its manifest grants; a write is impossible at the
upstream, not just discouraged by a flag; and every call is attributable to a task.

## 1. Pin the server

`kubernetes/base/<service>-mcp-server.yaml`: the service's official MCP server (or one
vetted the same way), an exact release pinned by image digest, with a comment naming the
version and the date it was checked. Upgrading is a reviewed change of that line, like
GitHub's `ghcr.io/github/github-mcp-server:v2.3.0@sha256:...`.

Run it in streamable HTTP mode, read-only by its own flag, as a non-root user with a
read-only root filesystem, two replicas and a PodDisruptionBudget, on the base nodes
(never the ai-sandbox fleet). Add its pods and surge to `quota.yaml` and its file to
`_standing_pods()` in `scripts/test_generate_sizes.py`, which recomputes the quota.

## 2. Use a credential the upstream enforces as read-only

The credential is the only real authorization boundary, so it must be unable to write
even if the server's flags or the gateway's rules were wrong: GitHub's is an App
installation token with read permissions only, and only those the grant's toolsets need.
Every grant carries an `access` (`read`, the default and, for now, the only value the
dispatcher and the gateway accept); decide what read is for the new service's credential
(for GitHub, the token's permissions). Create it out of band and keep it in a
Secret that only the component that needs it mounts (the gateway for GitHub). Make the
mount optional so a cluster without it still deploys, and have `deploy.sh` print the
`kubectl create secret` command when it is missing.

## 3. Route it through the gateway

`mcp-gateway/`: a `Credentials` implementation (`gateway_credentials.py`) and one entry in
`gateway.service_table()` naming the server's URL. `prepare(task_id, grant)` runs when a
task checks the service before its harness starts (`GET /<service>/check`) and raises
`Refused` (the upstream refused the grant; the task stops with `errors.mcp` and the
reason) or `NotConfigured` (no credential on this cluster); `header(grant)` returns the
`Authorization` value for one call. The gateway already drops every header the task sent
but the protocol's own, so a credential can only come from here.

A server that keeps its upstream credential in its own Secret must still authenticate its
caller: the gateway holds a random token in its Secret, `header()` returns `Bearer <token>`,
and the server requires the same token. Never run one with caller auth off: its pods hold a
working credential, and NetworkPolicy here is best-effort only (`networkpolicy.yaml`).

`header()` sets only `Authorization`. A server that takes more headers gets them from its
entry in `UPSTREAM_HEADERS` in `gateway.py`, each either a grant field (`GrantField`,
comma-joined, left out when empty) or a fixed value: GitHub's are `X-MCP-Toolsets` and
`X-MCP-Exclude-Tools` from the grant and `X-MCP-Readonly: true`. A service without an
entry gets only its credential. Tests hold every such header apart from those a task may
send, so a task can never set one, and every `GrantField` to a real grant field.

## 4. Define the grant and its ceiling

`dispatcher/manifest.py`: the service's name in `MCP_SERVICES` with its ceiling (GitHub's
toolsets); `access` is common to every service (`MCP_ACCESS`). Its grant's fields go in
`MCP_GRANT_FIELDS` (the keys it may carry and those it must; GitHub's are `repos`,
`toolsets`, `access` and `exclude_tools`, the first two required). `_mcp_services()`
refuses a grant with a field outside its service's, or missing one it requires, and
`McpService` leaves a field the service does not define empty. A field that needs more
than a list of strings (GitHub's `repos` as one owner's repositories) gets its check in
`_mcp_services()`. The gateway (`_service()` in `mcp-gateway/gateway_grants.py`) reads
GitHub's `repos`, `toolsets` and `exclude_tools` and only the `access` of any other
service; a new field it must act on goes there too.

Each field must be enforced: by the credential (GitHub's token is minted for the grant's
repositories), by a narrowing the server applies per request (GitHub's `X-MCP-Toolsets`
and `X-MCP-Exclude-Tools`),
or by the gateway. A field nothing enforces limits nothing. Tests in
`dispatcher/test_manifest.py`: a grant loads, and an unknown field, a value outside the
ceiling and an empty list are refused. Tie the ceiling to the server's flags with a test,
as `dispatcher/test_mcp_deploy.py` does for `--toolsets`.

## 5. Allow it in NetworkPolicy

`kubernetes/base/networkpolicy.yaml`: the server takes ingress from `app: mcp-gateway` only,
the gateway's egress gains the server's port, and the server's egress is DNS and its
upstream. Task pods get nothing new: they reach the gateway's MCP port already. Add the
policy tests to `dispatcher/test_mcp_deploy.py`.

## 6. Rely on the signed grant

Nothing to add beyond step 4's fields: the dispatcher signs every task's grant with its
services (`dispatcher/mcp_grant.py`), the task checks each before its harness runs, and the
gateway serves a request only for the services its grant names. A harness that configures
MCP (`MCP_HARNESSES` in `dispatcher/manifest.py`) gives the task one MCP server per granted
service, from `SANDBOX_MCP_SERVICES`, with the grant from `SANDBOX_MCP_TOKEN`. Check that
both still hold with the new name.

## 7. Document it

A section for the service in the README's MCP services section: what it reaches, its
credential and where it lives, its ceiling, and its tool names (`mcp__<service>__<tool>` in
both claude-code and pi).

## 8. Prove it on staging

A capability manifest granting the service and a step in `test-agent-sandbox`
(`osdc/integration-tests/workflows/integration-test.yaml.tpl`) that makes one real call
through the gateway and fails unless it succeeded: one known record, read with one tool,
checked in the run's `execution_file`, as `osdc-integration-test-mcp-github` reads
pytorch/pytorch issue 1 with `mcp__github__issue_read`. The step runs on every cluster
that deploys this module, prod included, so create the service's Secret on each of them
before the PR merges, or the first deploy after it fails its integration test.

## Worked outlines

**ClickHouse** (`ClickHouse/mcp-clickhouse`). Streamable HTTP, health at `/health`.
Read-only by default (`CLICKHOUSE_ALLOW_WRITE_ACCESS=false`), and the credential makes it
so at the upstream: a ClickHouse user with `readonly=1` and grants on the queried
databases only.
The server reads that user from its own Secret (`CLICKHOUSE_USER`, `CLICKHOUSE_PASSWORD`)
and requires a caller token in HTTP mode, which does not start without one
(`CLICKHOUSE_MCP_AUTH_TOKEN`, sent as `Authorization: Bearer`): the gateway holds it and
its `Credentials` sends it (step 3). `run_query` takes any SQL, so no request can be held
to some databases: the user's grants are the ceiling and the grant, and a per-task list of
databases needs one ClickHouse user per set. `access: read` is that `readonly=1` user.

**Grafana** (`grafana/mcp-grafana`). `-t streamable-http`, with `--disable-write` so write
tools are skipped. The credential is a service account with the Viewer role. Its
streamable HTTP mode takes the token per request (`X-Grafana-Service-Account-Token`), so
the gateway can hold it and the server then holds no credential; it needs the gateway to
send that header (step 3). `--enabled-tools` is set once per server, so a grant of tool
groups needs the gateway to filter `tools/list` and `tools/call` by tool name (it already
reads the name for its log), or one service-account token per group. `access: read` is
that Viewer service account.
