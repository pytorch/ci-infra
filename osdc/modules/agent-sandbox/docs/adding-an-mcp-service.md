# Adding an MCP service

An MCP service is how a sandbox task reads a credential-backed system (GitHub today;
ClickHouse and Grafana next) without a credential in its pod. The task calls the MCP
gateway at `/<service>/mcp`; the gateway checks the task's grant, attaches the service's
credential and forwards the call to the service's MCP server, which runs read-only. This
guide lists every step to add one, with the file to change and the rule each step keeps.
GitHub is the worked example throughout: `kubernetes/base/github-mcp-server.yaml`,
`mcp-gateway/github_app.py`, and the `github` entries below.

The rules all come from one contract: no credential, token or key ever reaches a task pod;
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
installation token with four read permissions. Create it out of band and keep it in a
Secret that only the component that needs it mounts (the gateway for GitHub). Make the
mount optional so a cluster without it still deploys, and have `deploy.sh` print the
`kubectl create secret` command when it is missing.

## 3. Route it through the gateway

`mcp-gateway/`: a `Credentials` implementation (`gateway_credentials.py`) and one entry in
`gateway.service_table()` naming the server's URL. `prepare(task_id, grant)` runs when a
task registers and raises `Refused` (the upstream refused the grant; the task fails with
the reason) or `NotConfigured` (no credential on this cluster); `header(grant)` returns the
`Authorization` value for one call. The gateway already drops every header the task sent
but the protocol's own, so a credential can only come from here.

A server that reads its credential from its own Secret, rather than per request, needs a
`Credentials` that sends none: make `header()` return `""` and have the gateway leave the
`Authorization` header out when it is empty (a one-line change with its first such
service). Map the grant to whatever narrowing the server takes per request, as GitHub's
`X-MCP-Toolsets` and `X-MCP-Readonly`.

## 4. Define the grant and its ceiling

`dispatcher/manifest.py`: the service's name in `MCP_SERVICES` with its ceiling (GitHub's
toolsets), and its grant's fields in `_mcp_services()`. Tests in
`dispatcher/test_manifest.py`: a grant loads, and an unknown field, a value outside the
ceiling and an empty list are refused. Tie the ceiling to the server's flags with a test,
as `dispatcher/test_mcp_deploy.py` does for `--toolsets`.

## 5. Allow it in NetworkPolicy

`kubernetes/base/networkpolicy.yaml`: the server takes ingress from `app: mcp-gateway` only,
the gateway's egress gains the server's port, and the server's egress is DNS and its
upstream. Task pods get nothing new: they reach the gateway's MCP port already. Add the
policy tests to `dispatcher/test_mcp_deploy.py`.

## 6. Rely on the registration

Nothing to add: the dispatcher registers every task whose grant names services with every
gateway pod (`dispatcher/mcp_gateway.py`), and the gateway serves an address only for the
services its registration grants. A harness that configures MCP (`MCP_HARNESSES` in
`dispatcher/manifest.py`) gives the task one MCP server per granted service, from
`SANDBOX_MCP_SERVICES`. Check that both still hold with the new name.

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

**ClickHouse** (`ClickHouse/mcp-clickhouse`). Streamable HTTP, health at `/health`. Read-only
by default (`CLICKHOUSE_ALLOW_WRITE_ACCESS=false`), and the credential makes it so at the
upstream: a ClickHouse user with `readonly=1` and grants on the queried databases only.
The server reads that user from its own Secret (`CLICKHOUSE_USER`, `CLICKHOUSE_PASSWORD`),
so its `Credentials` sends no header (step 3). Grant: the databases a task may query,
within a ceiling set in `MCP_SERVICES`.

**Grafana** (`grafana/mcp-grafana`). `-t streamable-http`, with `--disable-write` so write
tools are skipped. The credential is a service account with the Viewer role. Its
streamable HTTP mode takes the token per request (`X-Grafana-Service-Account-Token`), so
the gateway can hold it and the server then holds no credential. `Credentials.header()`
sets only `Authorization` today, so this service also needs the gateway to send a
service-specific header (a small change with its first such service).
Grant: the tool groups a task may use, within a ceiling the server's `--enabled-tools`
sets.
