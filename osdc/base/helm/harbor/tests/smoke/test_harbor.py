"""Smoke tests for Harbor pull-through cache."""

import ipaddress

import pytest
from helpers import filter_pods, find_helm_release, retry_with_backoff, run_kubectl

pytestmark = [pytest.mark.live]

HARBOR_NAMESPACE = "harbor-system"


# ============================================================================
# Harbor Helm Release
# ============================================================================


class TestHarborHelm:
    """Verify Harbor Helm release is deployed."""

    def test_harbor_release_exists(self, all_helm_releases):
        release = find_helm_release(all_helm_releases, "harbor", namespace=HARBOR_NAMESPACE)
        assert release is not None, "Harbor Helm release not found in harbor-system"

    def test_harbor_release_deployed(self, all_helm_releases):
        release = find_helm_release(all_helm_releases, "harbor", namespace=HARBOR_NAMESPACE)
        assert release is not None, "Harbor Helm release not found"
        assert release["status"] == "deployed", f"Harbor release status is '{release['status']}', expected 'deployed'"


# ============================================================================
# Harbor Pods
# ============================================================================


_EXPECTED_COMPONENTS = ["core", "registry", "jobservice", "portal", "nginx", "redis", "database"]


class TestHarborPods:
    """Verify Harbor component pods are running."""

    def test_harbor_pods_running(self, all_pods):
        harbor_pods = filter_pods(all_pods, namespace=HARBOR_NAMESPACE, labels={"app": "harbor"})
        assert len(harbor_pods) > 0, "No Harbor pods found in harbor-system"
        for pod in harbor_pods:
            name = pod["metadata"]["name"]
            phase = pod["status"].get("phase", "Unknown")
            assert phase == "Running", f"Harbor pod {name} phase is {phase}, expected Running"

    def test_harbor_components_present(self, all_pods):
        harbor_pods = filter_pods(all_pods, namespace=HARBOR_NAMESPACE, labels={"app": "harbor"})
        pod_components = set()
        for pod in harbor_pods:
            component = pod.get("metadata", {}).get("labels", {}).get("component", "")
            if component:
                pod_components.add(component)
        missing = [c for c in _EXPECTED_COMPONENTS if c not in pod_components]
        assert not missing, f"Harbor components missing: {missing}. Found: {sorted(pod_components)}"


# ============================================================================
# Harbor Secrets
# ============================================================================


_REQUIRED_SECRETS = ["harbor-s3-credentials", "harbor-admin-password"]


class TestHarborSecrets:
    """Verify required Harbor secrets exist."""

    @pytest.mark.parametrize("secret_name", _REQUIRED_SECRETS)
    def test_secret_exists(self, secret_name):
        result = run_kubectl(["get", "secret", secret_name], namespace=HARBOR_NAMESPACE)
        assert result["metadata"]["name"] == secret_name


# ============================================================================
# Harbor Service Account
# ============================================================================


class TestHarborServiceAccount:
    """Verify Harbor registry service account with IRSA."""

    @pytest.fixture
    def harbor_sa(self):
        return run_kubectl(["get", "serviceaccount", "harbor-registry"], namespace=HARBOR_NAMESPACE)

    def test_service_account_exists(self, harbor_sa):
        assert harbor_sa["metadata"]["name"] == "harbor-registry"

    def test_service_account_has_irsa_annotation(self, harbor_sa):
        annotations = harbor_sa.get("metadata", {}).get("annotations", {})
        irsa_key = "eks.amazonaws.com/role-arn"
        assert irsa_key in annotations, (
            f"Harbor registry SA missing IRSA annotation ({irsa_key}). Annotations: {annotations}"
        )
        assert annotations[irsa_key].startswith("arn:aws:iam::"), (
            f"IRSA annotation value doesn't look like an IAM role ARN: {annotations[irsa_key]}"
        )


# ============================================================================
# Harbor Proxy Cache Projects
# ============================================================================


_EXPECTED_PROJECTS = [
    "dockerhub-cache",
    "ghcr-cache",
    "ecr-public-cache",
    "nvcr-cache",
    "k8s-cache",
    "quay-cache",
]


class TestHarborProxyCacheProjects:
    """Verify Harbor proxy cache projects are expected (requires running Harbor)."""

    def test_harbor_core_running_for_proxy_projects(self, all_pods):
        """Proxy cache projects require a running Harbor core. Verify it is up."""
        harbor_pods = filter_pods(all_pods, namespace=HARBOR_NAMESPACE, labels={"app": "harbor"})
        core_pods = [p for p in harbor_pods if p.get("metadata", {}).get("labels", {}).get("component") == "core"]
        assert len(core_pods) > 0, "No Harbor core pods found -- proxy cache projects cannot function"
        for pod in core_pods:
            phase = pod["status"].get("phase", "Unknown")
            assert phase == "Running", f"Harbor core pod {pod['metadata']['name']} is {phase}"


# ============================================================================
# Harbor PodDisruptionBudgets
# ============================================================================


# Components covered by Harbor PDBs. Replicas key is derived as
# f"harbor.{component}_replicas" — single source of truth is clusters.yaml.
_HARBOR_PDB_COMPONENTS: list[tuple[str, str]] = [
    ("harbor-core", "core"),
    ("harbor-registry", "registry"),
    ("harbor-nginx", "nginx"),
]


class TestHarborPDBs:
    """Verify Harbor PodDisruptionBudgets exist, are healthy, and match clusters.yaml."""

    @pytest.mark.parametrize(("pdb_name", "component"), _HARBOR_PDB_COMPONENTS)
    def test_pdb_exists_and_healthy(self, all_pods, resolve_config, pdb_name, component):
        pdb = run_kubectl(["get", "pdb", pdb_name], namespace=HARBOR_NAMESPACE)
        assert pdb["metadata"]["name"] == pdb_name

        expected_max = resolve_config("harbor.pdb_max_unavailable")
        assert pdb["spec"].get("maxUnavailable") == expected_max, (
            f"{pdb_name}: spec.maxUnavailable={pdb['spec'].get('maxUnavailable')!r}, expected {expected_max!r}"
        )

        status = pdb.get("status", {})
        current = status.get("currentHealthy", 0)
        desired = status.get("desiredHealthy", 0)
        assert current >= desired, f"{pdb_name}: currentHealthy={current} < desiredHealthy={desired}"

        selector_labels = pdb["spec"].get("selector", {}).get("matchLabels", {})
        assert selector_labels, f"{pdb_name}: selector.matchLabels is empty"
        matched = filter_pods(all_pods, namespace=HARBOR_NAMESPACE, labels=selector_labels)
        replicas_key = f"harbor.{component}_replicas"
        expected_replicas = int(resolve_config(replicas_key))
        assert len(matched) == expected_replicas, (
            f"{pdb_name}: selector matches {len(matched)} pods, expected {expected_replicas} "
            f"(selector={selector_labels})"
        )


# ============================================================================
# Harbor NetworkPolicies (base/kubernetes/harbor-networkpolicy.yaml)
# ============================================================================


_ALLOY_PEER = {
    "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "monitoring"}},
    "podSelector": {"matchLabels": {"app.kubernetes.io/name": "alloy"}},
}

_EXPECTED_POLICIES: dict[str, dict] = {
    "harbor-internal-ingress": {
        "podSelector": {},
        "policyTypes": ["Ingress"],
        "ingress": [{"from": [{"podSelector": {}}]}],
    },
    "harbor-nginx-ingress": {
        "podSelector": {"matchLabels": {"app": "harbor", "component": "nginx"}},
        "policyTypes": ["Ingress"],
        "ingress": [{"ports": [{"protocol": "TCP", "port": 8080}]}],
    },
    "harbor-metrics-ingress": {
        "podSelector": {"matchLabels": {"app": "harbor"}},
        "policyTypes": ["Ingress"],
        "ingress": [{"from": [_ALLOY_PEER], "ports": [{"protocol": "TCP", "port": 8001}]}],
    },
}

_INTERNAL_POLICY = "harbor-internal-ingress"


def _network_policy_enabled(resolve_config) -> bool:
    value = resolve_config("vpc_cni.enable_network_policy", False)
    assert isinstance(value, bool), f"vpc_cni.enable_network_policy must be a YAML boolean, got {value!r}"
    return value


def _harbor_policy_endpoints() -> list[dict]:
    return run_kubectl(["get", "policyendpoints.networking.k8s.aws"], namespace=HARBOR_NAMESPACE).get("items", [])


class TestHarborNetworkPolicies:
    """Verify the harbor-system ingress policies and, when enforced, that they are programmed."""

    @pytest.fixture(scope="class")
    def harbor_policies(self) -> dict[str, dict]:
        result = run_kubectl(["get", "networkpolicies"], namespace=HARBOR_NAMESPACE)
        return {p["metadata"]["name"]: p for p in result.get("items", [])}

    def test_only_expected_policies(self, harbor_policies):
        """Policies are additive: any other policy in the namespace widens what Harbor admits."""
        assert set(harbor_policies) == set(_EXPECTED_POLICIES), (
            f"NetworkPolicies in {HARBOR_NAMESPACE}: {sorted(harbor_policies)}, expected exactly {sorted(_EXPECTED_POLICIES)}"
        )

    @pytest.mark.parametrize("name", sorted(_EXPECTED_POLICIES))
    def test_policy_shape(self, harbor_policies, name):
        assert name in harbor_policies, f"NetworkPolicy {name} not found in {HARBOR_NAMESPACE}"
        spec = harbor_policies[name]["spec"]
        actual = {key: spec.get(key) for key in ("podSelector", "policyTypes", "ingress")}
        assert actual == _EXPECTED_POLICIES[name], (
            f"NetworkPolicy {name}: {actual}, expected {_EXPECTED_POLICIES[name]}"
        )

    def test_policy_endpoints_cover_harbor_pods_when_on(self, resolve_config):
        """Each policy is programmed, and the namespace-wide one covers every running Harbor pod."""
        if not _network_policy_enabled(resolve_config):
            pytest.skip("vpc_cni.enable_network_policy is off")

        def check() -> None:
            endpoints = _harbor_policy_endpoints()
            pods = run_kubectl(["get", "pods", "-l", "app=harbor"], namespace=HARBOR_NAMESPACE).get("items", [])
            by_policy: dict[str, list[dict]] = {}
            for pe in endpoints:
                by_policy.setdefault(pe["spec"]["policyRef"]["name"], []).append(pe)
            missing = sorted(set(_EXPECTED_POLICIES) - set(by_policy))
            assert not missing, f"No PolicyEndpoint in {HARBOR_NAMESPACE} for NetworkPolicies {missing}"
            covered = {
                ipaddress.ip_address(ep["podIP"])
                for pe in by_policy[_INTERNAL_POLICY]
                for ep in pe["spec"].get("podSelectorEndpoints") or []
            }
            running = {
                p["metadata"]["name"]: ipaddress.ip_address(p["status"]["podIP"])
                for p in pods
                if p["status"].get("phase") == "Running"
                and p["status"].get("podIP")
                and not p["metadata"].get("deletionTimestamp")
            }
            assert running, f"No running Harbor pods in {HARBOR_NAMESPACE}"
            uncovered = sorted(name for name, ip in running.items() if ip not in covered)
            assert not uncovered, f"{_INTERNAL_POLICY} PolicyEndpoints do not cover running Harbor pods {uncovered}"

        retry_with_backoff(check)

    def test_no_policy_endpoints_when_off(self, resolve_config):
        """A PolicyEndpoint left with enforcement off means an incomplete disable."""
        if _network_policy_enabled(resolve_config):
            pytest.skip("vpc_cni.enable_network_policy is on")
        left = [pe["metadata"]["name"] for pe in _harbor_policy_endpoints()]
        assert not left, f"PolicyEndpoints remain in {HARBOR_NAMESPACE} with enforcement off: {left}"
