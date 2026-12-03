"""Smoke tests for BuildKit build service.

Validates that the BuildKit namespace, Deployments, Services, NetworkPolicies,
ConfigMap, and Karpenter NodePools are present and healthy.
"""

from __future__ import annotations

import json

import pytest
from helpers import assert_deployment_ready, filter_services, run_kubectl

pytestmark = [pytest.mark.live]

NAMESPACE = "buildkit"


# ============================================================================
# Namespace
# ============================================================================


class TestBuildKitNamespace:
    """Verify the buildkit namespace exists."""

    def test_namespace_exists(self, all_namespaces: dict) -> None:
        ns_names = [ns["metadata"]["name"] for ns in all_namespaces.get("items", [])]
        assert NAMESPACE in ns_names, f"Namespace '{NAMESPACE}' not found. Available: {ns_names}"


# ============================================================================
# Deployments
# ============================================================================


class TestBuildKitDeployments:
    """Verify buildkitd Deployments are running with correct replica counts."""

    def test_buildkitd_arm64_ready(self, all_deployments: dict) -> None:
        """buildkitd-arm64 Deployment exists and has expected replicas."""
        assert_deployment_ready(all_deployments, NAMESPACE, "buildkitd-arm64")

    def test_buildkitd_amd64_ready(self, all_deployments: dict) -> None:
        """buildkitd-amd64 Deployment exists and has expected replicas."""
        assert_deployment_ready(all_deployments, NAMESPACE, "buildkitd-amd64")

    def test_buildkitd_lb_ready(self, all_deployments: dict) -> None:
        """HAProxy load balancer Deployment exists with ready replicas."""
        assert_deployment_ready(all_deployments, NAMESPACE, "buildkitd-lb")


# ============================================================================
# Services
# ============================================================================


class TestBuildKitServices:
    """Verify BuildKit Services exist."""

    @pytest.mark.parametrize("svc_name", ["buildkitd-arm64", "buildkitd-amd64", "buildkitd"])
    def test_service_exists(self, all_services: dict, svc_name: str) -> None:
        svcs = filter_services(all_services, namespace=NAMESPACE, name=svc_name)
        assert len(svcs) == 1, f"Expected Service '{svc_name}' in namespace '{NAMESPACE}'"


# ============================================================================
# NetworkPolicies
# ============================================================================


_ALLOY_PEER = {
    "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "monitoring"}},
    "podSelector": {"matchLabels": {"app.kubernetes.io/name": "alloy"}},
}
_BARE_MONITORING_PEER = {"namespaceSelector": _ALLOY_PEER["namespaceSelector"]}
_KEDA_PEER = {"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "keda"}}}
_BUILDKITD_PEER = {"podSelector": {"matchLabels": {"app": "buildkitd"}}}


def _canonical(peers: list[dict]) -> list[str]:
    return sorted(json.dumps(peer, sort_keys=True) for peer in peers)


class TestBuildKitNetworkPolicies:
    """Verify the buildkit NetworkPolicies, and who may reach the metrics ports."""

    @pytest.fixture(scope="class")
    def policies(self) -> dict[str, dict]:
        result = run_kubectl(["get", "networkpolicies", "-o", "json"], namespace=NAMESPACE)
        return {p["metadata"]["name"]: p for p in result.get("items", [])}

    def test_networkpolicies_exist(self, policies: dict[str, dict]) -> None:
        assert len(policies) >= 1, "Expected at least 1 NetworkPolicy in buildkit namespace"

    @pytest.mark.parametrize(
        ("name", "pod_label", "port", "peers"),
        [
            ("buildkitd-lb-metrics-ingress", "buildkitd-lb", 9404, [_ALLOY_PEER, _KEDA_PEER, _BUILDKITD_PEER]),
            ("buildkitd-metrics-ingress", "buildkitd", 9090, [_ALLOY_PEER]),
        ],
    )
    def test_metrics_policy_peers(
        self, policies: dict[str, dict], name: str, pod_label: str, port: int, peers: list[dict]
    ) -> None:
        """Alloy is admitted as namespace AND pod labels in one peer, never the whole monitoring namespace."""
        assert name in policies, f"NetworkPolicy {name} not found in {NAMESPACE}"
        spec = policies[name]["spec"]
        assert spec.get("podSelector") == {"matchLabels": {"app": pod_label}}, (
            f"{name}: podSelector {spec.get('podSelector')}"
        )
        rules = spec.get("ingress", [])
        assert len(rules) == 1, f"{name}: expected one ingress rule, got {rules}"
        assert rules[0].get("ports") == [{"protocol": "TCP", "port": port}], f"{name}: ports {rules[0].get('ports')}"
        actual = rules[0].get("from", [])
        assert _BARE_MONITORING_PEER not in actual, f"{name} admits the whole monitoring namespace: {actual}"
        assert _canonical(actual) == _canonical(peers), f"{name}: peers {actual}, expected {peers}"


# ============================================================================
# ConfigMap
# ============================================================================


class TestBuildKitConfig:
    """Verify the buildkitd configuration ConfigMap exists."""

    def test_config_exists(self) -> None:
        result = run_kubectl(["get", "configmap", "buildkitd-config", "-o", "json"], namespace=NAMESPACE)
        name = result.get("metadata", {}).get("name", "")
        assert name == "buildkitd-config", "ConfigMap 'buildkitd-config' not found in buildkit namespace"


# ============================================================================
# Karpenter NodePools
# ============================================================================


EXPECTED_NODEPOOLS = {"buildkit-arm64", "buildkit-amd64"}


class TestBuildKitNodePools:
    """Verify Karpenter NodePools for each BuildKit architecture exist."""

    @pytest.mark.parametrize("name", sorted(EXPECTED_NODEPOOLS))
    def test_nodepool_exists(self, all_nodepools: dict, name: str) -> None:
        """Each expected BuildKit NodePool exists in the cluster."""
        existing = {np["metadata"]["name"] for np in all_nodepools.get("items", [])}
        assert name in existing, f"NodePool '{name}' not found. Existing: {sorted(existing)}"


# ============================================================================
# EC2NodeClass — instanceStorePolicy
# ============================================================================


class TestBuildKitEC2NodeClass:
    """Verify EC2NodeClass resources for BuildKit have instanceStorePolicy: RAID0."""

    def test_instance_store_policy(self) -> None:
        """BuildKit EC2NodeClasses must have instanceStorePolicy: RAID0."""
        result = run_kubectl(["get", "ec2nodeclasses.karpenter.k8s.aws", "-o", "json"])
        items = result.get("items", [])
        buildkit_classes = [ec2 for ec2 in items if "buildkit" in ec2.get("metadata", {}).get("name", "")]
        assert len(buildkit_classes) >= 1, "Expected at least 1 EC2NodeClass for BuildKit"
        for ec2 in buildkit_classes:
            policy = ec2.get("spec", {}).get("instanceStorePolicy")
            name = ec2["metadata"]["name"]
            assert policy == "RAID0", f"EC2NodeClass '{name}' has instanceStorePolicy={policy!r}, expected 'RAID0'"
