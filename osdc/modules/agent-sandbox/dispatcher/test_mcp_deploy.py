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


def test_only_tasks_reach_the_gateway():
    (rule,) = policy("mcp-gateway-ingress")["spec"]["ingress"]
    assert rule["from"] == [{"podSelector": {"matchLabels": {"app": "sandbox-task"}}}]
    assert [p["port"] for p in rule["ports"]] == [8080]


def test_the_gateway_reaches_the_server_and_github_only():
    rules = policy("mcp-gateway-egress")["spec"]["egress"]
    text = yaml.safe_dump(rules)
    assert "github-mcp-server" in text
    assert sorted({p["port"] for r in rules for p in r["ports"]}) == [53, 443, 8082]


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
