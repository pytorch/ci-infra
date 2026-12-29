"""Smoke tests for the git-object-cache module.

Validates the deployed state: the namespace, the locked-down StatefulSet and its Services, the
public configuration client pods mount, the NetworkPolicies and their PolicyEndpoints, and, from
inside the cache pods, that every replica is ready, serves each root over verified TLS and
reaches the other replicas.
"""

from __future__ import annotations

import ipaddress
import json
import re

import pytest
from goc_config import NAMESPACE, OID_RE, ServiceConfig
from helpers import filter_services, retry_with_backoff, run_kubectl

pytestmark = [pytest.mark.live]

STATEFULSET = "git-object-cache"
RUNNER_NAMESPACE = "arc-runners"
PUBLIC_CONFIGMAP = "osdc-git-cache-v1"
SERVER_LABELS = {"app.kubernetes.io/name": "git-object-cache"}
IMAGE_RE = re.compile(r"harbor:30002/osdc/git-object-cache:[0-9a-f]{12}@sha256:[0-9a-f]{64}")
API_POLICY = "kubernetes-api-egress"
MIN_CERT_DAYS = 10

READY_SCRIPT = """
import urllib.error, urllib.request
try:
    with urllib.request.urlopen("http://localhost:9090/readyz", timeout=10) as r:
        print(r.status, r.read().decode())
except urllib.error.HTTPError as e:
    print(e.code, e.read().decode())
"""

# argv: host, path, CA bundle.
LOOKUP_SCRIPT = """
import http.client, json, ssl, sys, time
host, path, bundle = sys.argv[1:]
conn = http.client.HTTPSConnection(host, timeout=20, context=ssl.create_default_context(cadata=bundle))
conn.connect()
left = ssl.cert_time_to_seconds(conn.sock.getpeercert()["notAfter"]) - time.time()
conn.request("GET", path)
answer = conn.getresponse()
print(json.dumps({"code": answer.status, "body": answer.read().decode(), "cert_seconds_left": left}))
"""

# argv: host.
PEER_SCRIPT = """
import socket, ssl, sys
context = ssl.create_default_context(cafile="/etc/tls/ca.crt")
with socket.create_connection((sys.argv[1], 8444), timeout=10) as raw:
    with context.wrap_socket(raw, server_hostname=sys.argv[1]) as tls:
        print(tls.version())
"""


def _in_pod(pod: str, script: str, *args: str) -> str:
    command = ["exec", pod, "-c", "server", "--", "python3", "-c", script, *args]
    return run_kubectl(command, namespace=NAMESPACE, json_output=False)


@pytest.fixture(scope="module")
def replicas(goc_settings) -> dict[str, str]:
    """Host name of each replica's Service, by pod name."""
    return {
        f"{STATEFULSET}-{i}": origin.removeprefix("https://") for i, origin in enumerate(goc_settings.service.replicas)
    }


@pytest.fixture(scope="module")
def public_data() -> dict[str, str]:
    return run_kubectl(["get", "configmap", PUBLIC_CONFIGMAP], namespace=RUNNER_NAMESPACE).get("data", {})


class TestGitObjectCacheWorkload:
    def test_namespace_exists(self, all_namespaces: dict) -> None:
        names = [ns["metadata"]["name"] for ns in all_namespaces.get("items", [])]
        assert NAMESPACE in names, f"Namespace '{NAMESPACE}' not found — git-object-cache not deployed."

    def test_statefulset_ready(self, goc_settings) -> None:
        def check() -> None:
            sts = run_kubectl(["get", "statefulset", STATEFULSET], namespace=NAMESPACE)
            status = sts["status"]
            assert sts["spec"]["replicas"] == goc_settings.replicas
            assert status.get("readyReplicas", 0) == goc_settings.replicas, f"status: {status}"
            assert status.get("currentRevision") == status.get("updateRevision"), f"mid rollout: {status}"

        retry_with_backoff(check)

    def test_pods_are_locked_down(self) -> None:
        sts = run_kubectl(["get", "statefulset", STATEFULSET], namespace=NAMESPACE)
        pod = sts["spec"]["template"]["spec"]
        assert pod["nodeSelector"] == {"role": "base-infrastructure"}
        [container] = pod["containers"]
        assert IMAGE_RE.fullmatch(container["image"]), f"image is not digest pinned: {container['image']!r}"
        context = container["securityContext"]
        assert context["readOnlyRootFilesystem"] is True
        assert context["allowPrivilegeEscalation"] is False
        assert context["runAsNonRoot"] is True
        assert context["capabilities"]["drop"] == ["ALL"]
        secrets = {v["secret"]["secretName"] for v in pod["volumes"] if "secret" in v}
        assert secrets == {"git-object-cache-tls", "git-object-cache-peer"}, "the CA key must not reach the servers"

    def test_services(self, all_services: dict, replicas: dict[str, str]) -> None:
        services = {s["metadata"]["name"]: s["spec"] for s in filter_services(all_services, namespace=NAMESPACE)}
        names = {host.split(".")[0]: pod for pod, host in replicas.items()}
        assert set(services) == {*names, "git-object-cache-headless", "git-object-cache-metrics"}
        for name, pod in names.items():
            assert services[name]["selector"] == SERVER_LABELS | {"statefulset.kubernetes.io/pod-name": pod}
            ports = {(p["port"], p["targetPort"]) for p in services[name]["ports"]}
            assert ports == {(443, "https"), (8444, "peer")}


class TestGitObjectCachePublicConfig:
    def test_config_is_the_clusters(self, public_data: dict[str, str], goc_settings) -> None:
        assert json.loads(public_data["config.json"]) == goc_settings.service.public_config()

    def test_nothing_private_is_published(self, public_data: dict[str, str]) -> None:
        assert set(public_data) == {"config.json", "ca.pem"}
        assert "PRIVATE KEY" not in "".join(public_data.values())
        blocks = re.findall(r"-----BEGIN ([A-Z ]+)-----", public_data["ca.pem"])
        assert blocks
        assert set(blocks) == {"CERTIFICATE"}


class TestGitObjectCacheNetworkPolicies:
    def test_policies_are_exactly_the_modules(self, goc_policies: dict[str, dict]) -> None:
        """Policies are additive: any other one in the namespace widens who may reach the cache."""
        items = run_kubectl(["get", "networkpolicies"], namespace=NAMESPACE)["items"]
        live = {p["metadata"]["name"]: p["spec"] for p in items}
        assert live.pop(API_POLICY, None), f"NetworkPolicy {API_POLICY} not found"
        assert live == goc_policies

    def test_policy_endpoints_cover_every_cache_pod(self, goc_policies: dict[str, dict]) -> None:
        def check() -> None:
            endpoints = run_kubectl(["get", "policyendpoints.networking.k8s.aws"], namespace=NAMESPACE)["items"]
            covered: dict[str, set] = {name: set() for name in [*goc_policies, API_POLICY]}
            for endpoint in endpoints:
                pods = endpoint["spec"].get("podSelectorEndpoints") or []
                ips = {ipaddress.ip_address(pod["podIP"]) for pod in pods}
                covered.setdefault(endpoint["spec"]["policyRef"]["name"], set()).update(ips)
            selector = ",".join(f"{key}={value}" for key, value in SERVER_LABELS.items())
            pods = run_kubectl(["get", "pods", "-l", selector], namespace=NAMESPACE)["items"]
            running = {
                p["metadata"]["name"]: ipaddress.ip_address(p["status"]["podIP"])
                for p in pods
                if p["status"].get("phase") == "Running" and not p["metadata"].get("deletionTimestamp")
            }
            assert running, f"no Running cache pod in {NAMESPACE}"
            missing = [
                f"{policy}: {pod}" for policy, ips in covered.items() for pod, ip in running.items() if ip not in ips
            ]
            assert not missing, f"PolicyEndpoints do not cover running cache pods: {missing}"

        retry_with_backoff(check)


class TestGitObjectCacheServing:
    """Runs inside the cache pods. A pod reaches the client port of its own Service only: the
    NetworkPolicy admits no other cache pod there."""

    def test_every_replica_is_ready(self, replicas: dict[str, str]) -> None:
        for pod in replicas:
            assert _in_pod(pod, READY_SCRIPT).startswith("200"), f"{pod}: /readyz"

    def test_every_replica_serves_main_of_every_root(
        self, replicas: dict[str, str], public_data: dict[str, str], goc_settings
    ) -> None:
        config: ServiceConfig = goc_settings.service

        def check() -> None:
            record = run_kubectl(["get", "configmap", "git-object-cache-visibility"], namespace=NAMESPACE)
            repos = json.loads(record["data"]["visibility.json"])["repos"]
            for root in config.roots:
                main = (repos.get(root.canonical, {}).get("latest_main") or {}).get("oid", "")
                assert OID_RE.fullmatch(main), f"{root.canonical}: no main observed yet"
                for pod, host in replicas.items():
                    path = f"/v1/lookup/{root.repo_id}/{main}?profile=pin-main"
                    answer = json.loads(_in_pod(pod, LOOKUP_SCRIPT, host, path, public_data["ca.pem"]))
                    days = answer["cert_seconds_left"] / 86400
                    assert days > MIN_CERT_DAYS, f"{host}: certificate expires in {days:.1f} days"
                    assert answer["code"] == 200, f"{host}{path}: {answer}"
                    found = json.loads(answer["body"])
                    assert found["status"] == "hit", f"{host}{path}: {found['status']}"
                    assert found["main"]["oid"] == main

        retry_with_backoff(check)

    def test_replicas_reach_each_other(self, replicas: dict[str, str]) -> None:
        for pod in replicas:
            for other, host in replicas.items():
                if other != pod:
                    assert _in_pod(pod, PEER_SCRIPT, host).startswith("TLSv1."), f"{pod} -> {host}:8444"
