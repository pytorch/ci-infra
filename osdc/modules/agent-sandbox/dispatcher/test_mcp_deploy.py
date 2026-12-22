"""The MCP gateway and GitHub MCP server as deployed: kubernetes/base and deploy.sh."""

from __future__ import annotations

import re
from pathlib import Path

import manifest
import yaml

MODULE = Path(__file__).resolve().parent.parent
BASE = MODULE / "kubernetes" / "base"


def docs(name: str) -> list[dict]:
    return [d for d in yaml.safe_load_all((BASE / name).read_text()) if d]


def one(name: str, kind: str, resource: str) -> dict:
    (found,) = [d for d in docs(name) if d["kind"] == kind and d["metadata"]["name"] == resource]
    return found


def policy(name: str) -> dict:
    return one("networkpolicy.yaml", "NetworkPolicy", name)


def container(deployment: dict) -> dict:
    (c,) = deployment["spec"]["template"]["spec"]["containers"]
    return c


def test_the_server_runs_read_only_with_the_ceiling():
    args = container(one("github-mcp-server.yaml", "Deployment", "github-mcp-server"))["args"]
    assert args[0] == "http"
    assert "--read-only" in args
    toolsets = args[args.index("--toolsets") + 1].split(",")
    assert sorted(toolsets) == sorted(manifest.MCP_SERVICES["github"])
    assert not any("lockdown" in a for a in args)


def test_the_server_image_is_pinned_by_digest():
    image = container(one("github-mcp-server.yaml", "Deployment", "github-mcp-server"))["image"]
    assert re.fullmatch(r"ghcr\.io/github/github-mcp-server:v\d+\.\d+\.\d+@sha256:[0-9a-f]{64}", image)


def test_both_services_run_two_pods_with_a_budget():
    for name, file in (("mcp-gateway", "mcp-gateway.yaml"), ("github-mcp-server", "github-mcp-server.yaml")):
        deployment = one(file, "Deployment", name)
        assert deployment["spec"]["replicas"] >= 2
        assert deployment["spec"]["strategy"]["type"] == "RollingUpdate"
        assert deployment["spec"]["strategy"]["rollingUpdate"]["maxUnavailable"] == 0
        pdb = one(file, "PodDisruptionBudget", name)
        assert pdb["spec"]["minAvailable"] == 1
        assert pdb["spec"]["selector"]["matchLabels"] == {"app": name}


def test_the_gateway_serves_one_port():
    service = one("mcp-gateway.yaml", "Service", "mcp-gateway")
    assert [p["port"] for p in service["spec"]["ports"]] == [8080]
    ports = container(one("mcp-gateway.yaml", "Deployment", "mcp-gateway"))["ports"]
    assert [p["containerPort"] for p in ports] == [8080]


def test_backend_takes_only_the_gateway():
    p = policy("github-mcp-server-ingress")
    assert p["spec"]["podSelector"]["matchLabels"] == {"app": "github-mcp-server"}
    (rule,) = p["spec"]["ingress"]
    assert rule["from"] == [{"podSelector": {"matchLabels": {"app": "mcp-gateway"}}}]
    assert [port["port"] for port in rule["ports"]] == [8082]


def test_tasks_reach_only_the_gateway_mcp_port():
    rules = policy("sandbox-task-egress")["spec"]["egress"]
    to_gateway = [r for r in rules if {"podSelector": {"matchLabels": {"app": "mcp-gateway"}}} in r.get("to", [])]
    assert [[p["port"] for p in r["ports"]] for r in to_gateway] == [[8080]]
    assert "github-mcp-server" not in yaml.safe_dump(rules)


def test_only_tasks_and_git_proxy_reach_the_gateway():
    rules = policy("mcp-gateway-ingress")["spec"]["ingress"]
    assert [r["from"] for r in rules] == [
        [{"podSelector": {"matchLabels": {"app": "sandbox-task"}}}],
        [{"podSelector": {"matchLabels": {"app": "git-proxy"}}}],
    ]
    assert [[p["port"] for p in r["ports"]] for r in rules] == [[8080], [8080]]


def test_the_gateway_reaches_the_servers_and_github_only():
    rules = policy("mcp-gateway-egress")["spec"]["egress"]
    text = yaml.safe_dump(rules)
    assert "github-mcp-server" in text
    assert "clickhouse-mcp-server" in text
    assert sorted({p["port"] for r in rules for p in r["ports"]}) == [53, 443, 8000, 8082, 8083]


def test_the_app_secret_is_optional_and_only_the_gateway_mounts_it():
    mounting = [
        f.name
        for f in BASE.glob("*.yaml")
        if "mcp-gateway-github-app" in f.read_text() and f.name != "kustomization.yaml"
    ]
    assert mounting == ["mcp-gateway.yaml"]
    volumes = one("mcp-gateway.yaml", "Deployment", "mcp-gateway")["spec"]["template"]["spec"]["volumes"]
    (app,) = [v for v in volumes if v.get("secret", {}).get("secretName") == "mcp-gateway-github-app"]
    assert app["secret"]["optional"] is True


def test_no_service_account_token_and_no_root():
    for name, file in (("mcp-gateway", "mcp-gateway.yaml"), ("github-mcp-server", "github-mcp-server.yaml")):
        spec = one(file, "Deployment", name)["spec"]["template"]["spec"]
        assert spec["automountServiceAccountToken"] is False
        sc = container(one(file, "Deployment", name))["securityContext"]
        assert sc["runAsNonRoot"] is True
        assert sc["allowPrivilegeEscalation"] is False
        assert sc["readOnlyRootFilesystem"] is True


def test_kustomize_and_deploy_include_both():
    kustomization = yaml.safe_load((BASE / "kustomization.yaml").read_text())
    assert {"mcp-gateway.yaml", "github-mcp-server.yaml"} <= set(kustomization["resources"])
    deploy = (MODULE / "deploy.sh").read_text()
    assert 'build_and_push ci-agent-sandbox-mcp-gateway "$MCP_GATEWAY_TAG" "$MODULE_DIR/mcp-gateway"' in deploy
    assert "__MCP_GATEWAY_IMAGE__" in deploy
    assert "secret generic mcp-grant-key" in deploy
    assert "rollout status deployment/mcp-gateway" in deploy
    assert "rollout status deployment/github-mcp-server" in deploy


def test_a_task_sticks_to_one_gateway_pod():
    """Each pod counts a task's calls on its own, so the 300-call cap holds only if a task's
    calls all reach one pod (REQ-011)."""
    service = one("mcp-gateway.yaml", "Service", "mcp-gateway")
    assert service["spec"]["sessionAffinity"] == "ClientIP"


def test_the_grant_key_is_mounted_only_where_grants_are_signed_or_verified():
    """REQ-002: the dispatcher signs grants with it and the gateway verifies them."""
    mounting = sorted(f.name for f in BASE.glob("*.yaml") if "mcp-grant-key" in f.read_text())
    assert mounting == ["dispatcher.yaml", "mcp-gateway.yaml"]
    # Optional for the dispatcher: without the Secret only MCP-granted tasks fail (with
    # errors.dispatch), not every task the dispatcher would no longer start to run.
    dispatcher = one("dispatcher.yaml", "Deployment", "sandbox-dispatcher")
    (key,) = [v for v in dispatcher["spec"]["template"]["spec"]["volumes"] if v["name"] == "mcp-grant-key"]
    assert key["secret"] == {"secretName": "mcp-grant-key", "optional": True}
    gateway = one("mcp-gateway.yaml", "Deployment", "mcp-gateway")
    (volume,) = [v for v in gateway["spec"]["template"]["spec"]["volumes"] if v["name"] == "mcp-grant-key"]
    assert volume["secret"] == {"secretName": "mcp-grant-key"}
    env = {e["name"]: e["value"] for e in container(gateway)["env"]}
    (mount,) = [m for m in container(gateway)["volumeMounts"] if m["name"] == "mcp-grant-key"]
    assert env["GRANT_KEY_DIR"] == mount["mountPath"]


def test_replicas_land_on_different_nodes():
    for name, file in (("mcp-gateway", "mcp-gateway.yaml"), ("github-mcp-server", "github-mcp-server.yaml")):
        spec = one(file, "Deployment", name)["spec"]["template"]["spec"]
        (term,) = spec["affinity"]["podAntiAffinity"]["requiredDuringSchedulingIgnoredDuringExecution"]
        assert term["topologyKey"] == "kubernetes.io/hostname"
        assert term["labelSelector"] == {"matchLabels": {"app": name}}
        assert term["matchLabelKeys"] == ["pod-template-hash"]


# --- The ClickHouse MCP server ---------------------------------------------------------


def clickhouse_env() -> dict:
    return {
        e["name"]: e for e in container(one("clickhouse-mcp-server.yaml", "Deployment", "clickhouse-mcp-server"))["env"]
    }


def test_the_clickhouse_server_image_is_pinned_by_digest():
    """One release, pinned by digest, like github-mcp-server."""
    image = container(one("clickhouse-mcp-server.yaml", "Deployment", "clickhouse-mcp-server"))["image"]
    assert re.fullmatch(r"ghcr\.io/clickhouse/mcp-clickhouse:\d+\.\d+\.\d+@sha256:[0-9a-f]{64}", image)


def test_the_clickhouse_server_requires_the_callers_token():
    """HTTP mode with the deploy-minted token, never with auth off."""
    env = clickhouse_env()
    assert env["CLICKHOUSE_MCP_SERVER_TRANSPORT"]["value"] == "http"
    assert env["CLICKHOUSE_MCP_AUTH_TOKEN"]["valueFrom"] == {
        "secretKeyRef": {"name": "clickhouse-mcp-token", "key": "token"}
    }
    assert "CLICKHOUSE_MCP_AUTH_DISABLED" not in env
    assert "FASTMCP_SERVER_AUTH" not in env
    service = one("clickhouse-mcp-server.yaml", "Service", "clickhouse-mcp-server")
    (port,) = service["spec"]["ports"]
    assert (
        env["CLICKHOUSE_MCP_ALLOWED_HOSTS"]["value"]
        == f"clickhouse-mcp-server.ai-sandbox.svc.cluster.local:{port['port']}"
    )
    assert env["CLICKHOUSE_MCP_BIND_PORT"]["value"] == str(port["port"])


def test_a_gateway_pod_sticks_to_one_clickhouse_server_pod():
    """list_tables page tokens are kept by the pod that issued them."""
    service = one("clickhouse-mcp-server.yaml", "Service", "clickhouse-mcp-server")
    assert service["spec"]["sessionAffinity"] == "ClientIP"


def test_the_clickhouse_server_keeps_no_sessions():
    """Each pod would otherwise refuse a call from a session another replica opened, or one
    opened before it restarted."""
    deployment = one("clickhouse-mcp-server.yaml", "Deployment", "clickhouse-mcp-server")
    assert deployment["spec"]["replicas"] > 1
    assert clickhouse_env()["FASTMCP_STATELESS_HTTP"]["value"] == "true"


def test_the_clickhouse_server_queries_as_the_read_only_user_and_cannot_write():
    env = clickhouse_env()
    assert env["CLICKHOUSE_USER"]["value"] == "agent_sandbox_mcp"
    assert "agent_sandbox_mcp" in (MODULE / "clickhouse" / "user.sql").read_text()
    for name in ("CLICKHOUSE_ALLOW_WRITE_ACCESS", "CLICKHOUSE_ALLOW_DROP", "CHDB_ENABLED"):
        assert env[name]["value"] == "false"
    for name, key in (("CLICKHOUSE_HOST", "host"), ("CLICKHOUSE_PASSWORD", "password")):
        ref = env[name]["valueFrom"]["secretKeyRef"]
        assert ref == {"name": "clickhouse-mcp-server", "key": key, "optional": True}


def test_the_clickhouse_server_runs_each_call_with_its_tasks_role():
    """clickhouse_role_middleware.py, from a ConfigMap kustomize builds from the file, is the
    module mcp-clickhouse loads; the ConfigMap's hash suffix rolls the server when it changes."""
    env = clickhouse_env()
    assert env["MCP_MIDDLEWARE_MODULE"]["value"] == "clickhouse_role_middleware"
    deployment = one("clickhouse-mcp-server.yaml", "Deployment", "clickhouse-mcp-server")
    (mount,) = [m for m in container(deployment)["volumeMounts"] if m["name"] == "middleware"]
    assert mount["readOnly"] is True
    assert env["PYTHONPATH"]["value"] == mount["mountPath"]
    (volume,) = [v for v in deployment["spec"]["template"]["spec"]["volumes"] if v["name"] == "middleware"]
    assert volume["configMap"]["name"] == "clickhouse-mcp-middleware"
    kustomization = yaml.safe_load((BASE / "kustomization.yaml").read_text())
    (generator,) = [g for g in kustomization["configMapGenerator"] if g["name"] == "clickhouse-mcp-middleware"]
    assert generator["files"] == ["clickhouse-mcp/clickhouse_role_middleware.py"]
    assert (BASE / generator["files"][0]).is_file()


def test_the_clickhouse_servers_timeout_is_within_the_users():
    profile = (MODULE / "clickhouse" / "user.sql").read_text()
    (limit,) = re.findall(r"max_execution_time = (\d+) CONST", profile)
    assert int(clickhouse_env()["CLICKHOUSE_MCP_QUERY_TIMEOUT"]["value"]) <= int(limit)
    assert int(clickhouse_env()["CLICKHOUSE_MCP_MAX_RESULT_BYTES"]["value"]) > 0


def test_only_the_clickhouse_server_reads_the_clickhouse_password():
    """The password is in a Secret no other pod, task pods included, can read."""
    readers = sorted(
        f.name
        for f in BASE.glob("*.yaml")
        if f.name != "kustomization.yaml"
        and any(ref.get("name") == "clickhouse-mcp-server" for d in docs(f.name) for ref in _secret_refs(d))
    )
    assert readers == ["clickhouse-mcp-server.yaml"]


def _secret_refs(node):
    """Every secretKeyRef, secretRef and secret volume under a document."""
    if isinstance(node, dict):
        for key, value in node.items():
            if key in ("secretKeyRef", "secretRef"):
                yield value
            elif key == "secret" and isinstance(value, dict):
                yield {"name": value.get("secretName")}
            else:
                yield from _secret_refs(value)
    elif isinstance(node, list):
        for item in node:
            yield from _secret_refs(item)


def test_the_clickhouse_server_runs_two_pods_on_different_nodes_without_root():
    deployment = one("clickhouse-mcp-server.yaml", "Deployment", "clickhouse-mcp-server")
    assert deployment["spec"]["replicas"] >= 2
    assert deployment["spec"]["strategy"]["rollingUpdate"]["maxUnavailable"] == 0
    pdb = one("clickhouse-mcp-server.yaml", "PodDisruptionBudget", "clickhouse-mcp-server")
    assert pdb["spec"]["minAvailable"] == 1
    spec = deployment["spec"]["template"]["spec"]
    assert spec["automountServiceAccountToken"] is False
    (term,) = spec["affinity"]["podAntiAffinity"]["requiredDuringSchedulingIgnoredDuringExecution"]
    assert term["labelSelector"] == {"matchLabels": {"app": "clickhouse-mcp-server"}}
    sc = container(deployment)["securityContext"]
    assert sc["runAsNonRoot"] is True
    assert sc["allowPrivilegeEscalation"] is False
    assert sc["readOnlyRootFilesystem"] is True


def test_the_clickhouse_server_takes_only_the_gateway_and_reaches_only_clickhouse():
    (rule,) = policy("clickhouse-mcp-server-ingress")["spec"]["ingress"]
    assert rule["from"] == [{"podSelector": {"matchLabels": {"app": "mcp-gateway"}}}]
    assert [p["port"] for p in rule["ports"]] == [8083]
    egress = policy("clickhouse-mcp-server-egress")["spec"]["egress"]
    assert sorted({p["port"] for r in egress for p in r["ports"]}) == [53, 8443]
    assert "clickhouse-mcp-server" not in yaml.safe_dump(policy("sandbox-task-egress")["spec"]["egress"])


def test_kustomize_and_deploy_include_the_clickhouse_server():
    assert "clickhouse-mcp-server.yaml" in yaml.safe_load((BASE / "kustomization.yaml").read_text())["resources"]
    deploy = (MODULE / "deploy.sh").read_text()
    assert "kubectl create secret generic clickhouse-mcp-token" in deploy
    assert "secret/clickhouse-mcp-server is missing" in deploy
    assert "rollout status deployment/clickhouse-mcp-server" in deploy


def test_only_the_server_and_the_gateway_read_the_clickhouse_caller_token():
    """No task pod can read the token the server requires."""
    readers = sorted(
        f.name
        for f in BASE.glob("*.yaml")
        if f.name != "kustomization.yaml"
        and any(ref.get("name") == "clickhouse-mcp-token" for d in docs(f.name) for ref in _secret_refs(d))
    )
    assert readers == ["clickhouse-mcp-server.yaml", "mcp-gateway.yaml"]
    gateway = one("mcp-gateway.yaml", "Deployment", "mcp-gateway")
    (volume,) = [v for v in gateway["spec"]["template"]["spec"]["volumes"] if v["name"] == "clickhouse-mcp-token"]
    assert volume["secret"] == {"secretName": "clickhouse-mcp-token", "optional": True}
    env = {e["name"]: e["value"] for e in container(gateway)["env"]}
    (mount,) = [m for m in container(gateway)["volumeMounts"] if m["name"] == "clickhouse-mcp-token"]
    assert env["CLICKHOUSE_TOKEN_DIR"] == mount["mountPath"]
    service = one("clickhouse-mcp-server.yaml", "Service", "clickhouse-mcp-server")
    port = service["spec"]["ports"][0]["port"]
    assert env["CLICKHOUSE_MCP_URL"] == f"http://clickhouse-mcp-server.ai-sandbox.svc.cluster.local:{port}/mcp"


# --- The Grafana MCP servers -----------------------------------------------------------

GRAFANA_FILE = "grafana-mcp-servers.yaml"


def grafana_groups() -> dict:
    return yaml.safe_load((MODULE / "grafana" / "groups.yaml").read_text())["groups"]


def grafana_deployment(group: str) -> dict:
    return one(GRAFANA_FILE, "Deployment", f"grafana-{group}-mcp-server")


def flag(args: list[str], name: str) -> str:
    return args[args.index(name) + 1]


def test_each_grafana_group_has_its_server_with_its_categories_and_no_writes():
    """The server's tools are fixed by --enabled-tools."""
    servers = sorted(d["metadata"]["name"] for d in docs(GRAFANA_FILE) if d["kind"] == "Deployment")
    assert servers == sorted(f"grafana-{g}-mcp-server" for g in grafana_groups())
    for group, spec in grafana_groups().items():
        args = container(grafana_deployment(group))["args"]
        assert flag(args, "--enabled-tools").split(",") == spec["categories"]
        assert "--disable-write" in args
        assert flag(args, "--transport") == "streamable-http"
        assert flag(args, "--usage-stats") == "disabled"


def test_the_grafana_servers_bound_queries():
    for group in grafana_groups():
        args = container(grafana_deployment(group))["args"]
        assert flag(args, "--prometheus-guardrail-mode") == "enforce"
        assert flag(args, "--loki-guardrail-mode") == "enforce"
        assert int(flag(args, "--loki-guardrail-max-bytes")) == 10 * 1024**3
        assert int(flag(args, "--datasource-max-concurrent-queries")) == 4


def test_the_grafana_server_image_is_pinned_by_digest():
    for group in grafana_groups():
        image = container(grafana_deployment(group))["image"]
        assert re.fullmatch(r"grafana/mcp-grafana:\d+\.\d+\.\d+@sha256:[0-9a-f]{64}", image)


def test_each_grafana_server_requires_its_callers_token_and_reads_its_accounts():
    """The caller token is required, so a server never serves unauthenticated; the account
    token is optional, so a cluster without it still deploys. Neither is ever an argument."""
    for group in grafana_groups():
        deployment = grafana_deployment(group)
        env = {e["name"]: e for e in container(deployment)["env"]}
        assert env["MCP_GRAFANA_SERVER_TOKEN"]["valueFrom"] == {
            "secretKeyRef": {"name": f"grafana-{group}-mcp-token", "key": "token"}
        }
        assert env["GRAFANA_SERVICE_ACCOUNT_TOKEN"]["valueFrom"] == {
            "secretKeyRef": {"name": f"grafana-{group}-token", "key": "token", "optional": True}
        }
        assert env["GRAFANA_URL"]["value"] == yaml.safe_load((MODULE / "grafana" / "groups.yaml").read_text())["url"]
        args = container(deployment)["args"]
        assert not any("token" in a for a in args if not a.startswith("--"))
        assert "--server-auth-token" not in args
        service = one(GRAFANA_FILE, "Service", f"grafana-{group}-mcp-server")
        (port,) = service["spec"]["ports"]
        assert (
            flag(args, "--allowed-hosts") == f"grafana-{group}-mcp-server.ai-sandbox.svc.cluster.local:{port['port']}"
        )
        assert flag(args, "--address") == f":{port['port']}"


def test_the_grafana_servers_differ_only_by_group():
    """One shape, so a fix to one is a fix to all."""

    def shape(group: str) -> str:
        deployment = grafana_deployment(group)
        text = yaml.safe_dump(deployment).replace(f"grafana-{group}-", "grafana-GROUP-")
        return text.replace(",".join(grafana_groups()[group]["categories"]), "CATEGORIES")

    shapes = {shape(g) for g in grafana_groups()}
    assert len(shapes) == 1


def test_the_grafana_servers_run_two_pods_on_different_nodes_without_root():
    for group in grafana_groups():
        name = f"grafana-{group}-mcp-server"
        deployment = grafana_deployment(group)
        assert deployment["spec"]["replicas"] >= 2
        assert deployment["spec"]["strategy"]["rollingUpdate"]["maxUnavailable"] == 0
        assert one(GRAFANA_FILE, "PodDisruptionBudget", name)["spec"]["minAvailable"] == 1
        spec = deployment["spec"]["template"]["spec"]
        assert spec["automountServiceAccountToken"] is False
        (term,) = spec["affinity"]["podAntiAffinity"]["requiredDuringSchedulingIgnoredDuringExecution"]
        assert term["labelSelector"] == {"matchLabels": {"app": name}}
        sc = container(deployment)["securityContext"]
        assert (sc["runAsNonRoot"], sc["allowPrivilegeEscalation"], sc["readOnlyRootFilesystem"]) == (True, False, True)


def test_the_grafana_servers_take_only_the_gateway_and_reach_only_https():
    names = sorted(f"grafana-{g}-mcp-server" for g in grafana_groups())
    selector = {"matchExpressions": [{"key": "app", "operator": "In", "values": names}]}
    ingress = policy("grafana-mcp-servers-ingress")
    assert ingress["spec"]["podSelector"] == selector
    (rule,) = ingress["spec"]["ingress"]
    assert rule["from"] == [{"podSelector": {"matchLabels": {"app": "mcp-gateway"}}}]
    assert [p["port"] for p in rule["ports"]] == [8000]
    egress = policy("grafana-mcp-servers-egress")
    assert egress["spec"]["podSelector"] == selector
    assert sorted({p["port"] for r in egress["spec"]["egress"] for p in r["ports"]}) == [53, 443]
    assert "grafana-" not in yaml.safe_dump(policy("sandbox-task-egress")["spec"]["egress"])


def test_only_each_grafana_server_reads_its_accounts_token():
    for group in grafana_groups():
        readers = sorted(
            f.name
            for f in BASE.glob("*.yaml")
            if f.name != "kustomization.yaml"
            and any(ref.get("name") == f"grafana-{group}-token" for d in docs(f.name) for ref in _secret_refs(d))
        )
        assert readers == [GRAFANA_FILE]


def test_kustomize_and_deploy_include_the_grafana_servers():
    assert GRAFANA_FILE in yaml.safe_load((BASE / "kustomization.yaml").read_text())["resources"]
    deploy = (MODULE / "deploy.sh").read_text()
    (groups,) = re.findall(r"^GRAFANA_GROUPS=\(([^)]*)\)$", deploy, re.MULTILINE)
    assert groups.split() == list(grafana_groups())
    assert 'kubectl create secret generic "grafana-${group}-mcp-token"' in deploy
    assert "secret/grafana-${group}-token is missing" in deploy
    assert 'rollout status "deployment/grafana-${group}-mcp-server"' in deploy


def test_only_each_grafana_server_and_the_gateway_read_its_caller_token():
    """No task pod can read the token a server requires; the gateway mounts each optionally,
    so the other services never wait on one."""
    gateway = one("mcp-gateway.yaml", "Deployment", "mcp-gateway")
    volumes = {v["name"]: v for v in gateway["spec"]["template"]["spec"]["volumes"]}
    mounts = {m["name"]: m for m in container(gateway)["volumeMounts"]}
    for group in grafana_groups():
        secret = f"grafana-{group}-mcp-token"
        readers = sorted(
            f.name
            for f in BASE.glob("*.yaml")
            if f.name != "kustomization.yaml"
            and any(ref.get("name") == secret for d in docs(f.name) for ref in _secret_refs(d))
        )
        assert readers == [GRAFANA_FILE, "mcp-gateway.yaml"]
        assert volumes[secret]["secret"] == {"secretName": secret, "optional": True}
        assert mounts[secret]["mountPath"] == f"/var/run/secrets/grafana-{group}-mcp"


def test_the_gateway_reaches_the_grafana_servers():
    rules = policy("mcp-gateway-egress")["spec"]["egress"]
    names = sorted(f"grafana-{g}-mcp-server" for g in grafana_groups())
    selector = {"podSelector": {"matchExpressions": [{"key": "app", "operator": "In", "values": names}]}}
    (rule,) = [r for r in rules if selector in r.get("to", [])]
    assert [p["port"] for p in rule["ports"]] == [8000]
