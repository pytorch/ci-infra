"""Smoke tests for base Kubernetes resources (DaemonSets, StorageClass, nodes)."""

import hashlib
import json

import pytest
from helpers import assert_daemonset_every_node_ready, assert_daemonset_healthy, filter_services, run_kubectl

pytestmark = [pytest.mark.live]

NAMESPACE = "kube-system"


# ============================================================================
# Base DaemonSets
# ============================================================================


class TestBaseDaemonSets:
    """Verify base DaemonSets are running on all expected nodes."""

    def test_nvidia_device_plugin(self, all_daemonsets, all_nodes):
        # 0/0 is OK if no GPU nodes are present
        assert_daemonset_healthy(
            all_daemonsets, all_nodes, NAMESPACE, "nvidia-device-plugin-daemonset", allow_zero=True
        )

    def test_registry_mirror_config(self, all_daemonsets, all_nodes):
        assert_daemonset_healthy(all_daemonsets, all_nodes, NAMESPACE, "registry-mirror-config")

    def test_registry_mirror_ecr_gate_matches_cluster_config(self, all_daemonsets, resolve_config):
        """Both directions: a stale ConfigMap routes CI pulls at a Harbor with no ECR endpoint."""
        enabled = bool(resolve_config("harbor.ecr_pullthrough", False))
        # --ignore-not-found prints nothing when absent, which is not JSON — so read
        # it raw and parse only when there is something to parse.
        raw = run_kubectl(
            ["get", "configmap", "registry-mirror-ecr", "--ignore-not-found", "-o", "json"],
            namespace=NAMESPACE,
            json_output=False,
        )
        present = bool(raw.strip())
        assert present == enabled, (
            f"harbor.ecr_pullthrough={enabled} but registry-mirror-ecr ConfigMap "
            f"{'exists' if present else 'is missing'} in {NAMESPACE}"
        )
        if enabled:
            registry = json.loads(raw).get("data", {}).get("registry", "")
            msg = f"registry-mirror-ecr points at {registry!r}, which is not an ECR registry host"
            assert ".dkr.ecr." in registry, msg
            assert registry.endswith(".amazonaws.com"), msg

    def test_registry_mirror_reads_the_ecr_gate_optionally(self, all_daemonsets):
        """optional: true is load-bearing — without it the DaemonSet fails to start fleet-wide."""
        ds = next(
            (d for d in all_daemonsets.get("items", []) if d["metadata"]["name"] == "registry-mirror-config"),
            None,
        )
        assert ds is not None, "registry-mirror-config DaemonSet not found"
        # The mirror script runs in the initContainer; the main container is a sleep.
        spec = ds["spec"]["template"]["spec"]
        pod_containers = spec.get("initContainers", []) + spec.get("containers", [])
        env = [e for c in pod_containers for e in c.get("env", []) if e.get("name") == "ECR_PULLTHROUGH_REGISTRY"]
        assert env, "registry-mirror-config has no ECR_PULLTHROUGH_REGISTRY env var"
        ref = env[0].get("valueFrom", {}).get("configMapKeyRef", {})
        assert ref.get("name") == "registry-mirror-ecr", f"unexpected configMapKeyRef: {ref}"
        assert ref.get("optional") is True, (
            "ECR_PULLTHROUGH_REGISTRY must be optional: true — every cluster without the "
            "ConfigMap would otherwise fail to start the DaemonSet"
        )

    def test_node_performance_tuning(self, all_daemonsets, all_nodes):
        assert_daemonset_healthy(all_daemonsets, all_nodes, NAMESPACE, "node-performance-tuning", allow_zero=True)

    def test_nodelocaldns_daemonset(self, all_daemonsets, all_nodes, resolve_config):
        """NodeLocal DNSCache DaemonSet runs on every Linux node."""
        if not resolve_config("nodelocaldns.enabled", True):
            pytest.skip("nodelocaldns.enabled is false on this cluster")
        # NLD is IPv6-only; non-IPv6 clusters are auto-skipped unless force-enabled.
        if (
            resolve_config("base.ip_family", "ipv6") != "ipv6"
            and resolve_config("nodelocaldns.enabled", False) is not True
        ):
            pytest.skip("NLD is IPv6-only and not force-enabled on this non-IPv6 cluster")
        assert_daemonset_healthy(all_daemonsets, all_nodes, NAMESPACE, "node-local-dns")

    def test_nfsd_mitigation(self):
        """Fail-closed CVE-2026-99362 block: every node needs its own verified, Ready pod."""
        assert_daemonset_every_node_ready(NAMESPACE, "nfsd-mitigation", init_container_name="disable-nfsd")

    def test_tls_mitigation(self):
        """Fail-closed CVE-2026-145930 block: every Linux node needs its own verified, Ready pod."""
        assert_daemonset_every_node_ready(NAMESPACE, "tls-mitigation", init_container_name="disable-tls")

    def test_registry_mirror_waits_for_tls_mitigation(self, all_daemonsets):
        """The CVE-2026-145930 gate: the registry-mirror startup taint stays until tls-mitigation verified the node."""
        marker = "/run/osdc-tls-mitigation/verified"
        by_name = {
            d["metadata"]["name"]: d for d in all_daemonsets.get("items", []) if d["metadata"]["namespace"] == NAMESPACE
        }
        assert "tls-mitigation" in by_name, "tls-mitigation DaemonSet not found"
        assert "registry-mirror-config" in by_name, "registry-mirror-config DaemonSet not found"
        spec = by_name["registry-mirror-config"]["spec"]["template"]["spec"]
        (init,) = [c for c in spec["initContainers"] if c["name"] == "configure-mirrors"]
        args = init["args"][0]
        wait = f"until [ -f {marker} ]; do"
        assert wait in args, (
            "registry-mirror-config removes its startup taint without waiting for tls-mitigation: "
            "apply base/kubernetes/registry-mirror-config.yaml from the same commit as tls-mitigation.yaml"
        )
        assert args.index(wait) < args.index("taint_remover.py"), "the wait must come before the taint removal"
        mounts = {m["name"]: m.get("mountPath") for m in init.get("volumeMounts", [])}
        assert mounts.get("tls-mitigation-marker") == "/run/osdc-tls-mitigation"
        # A tls-mitigation revision that never writes the marker would keep every new node tainted.
        script = run_kubectl(["get", "configmap", "tls-mitigation-script"], namespace=NAMESPACE)
        disable_tls = script.get("data", {}).get("disable-tls.sh", "")
        assert 'MARKER_DIR="${HOST_ROOT}/run/osdc-tls-mitigation"' in disable_tls, (
            "the live tls-mitigation script does not write the marker registry-mirror-config waits for: "
            "apply tls-mitigation.yaml and registry-mirror-config.yaml from one commit"
        )
        assert 'MARKER_FILE="${MARKER_DIR}/verified"' in disable_tls
        assert ': >"$MARKER_FILE"' in disable_tls, "the live tls-mitigation script never creates the marker"
        # The init container runs the script only when it matches this annotation.
        annotations = by_name["tls-mitigation"]["spec"]["template"]["metadata"].get("annotations", {})
        assert hashlib.sha256(disable_tls.encode()).hexdigest() == annotations.get(
            "tls-mitigation.osdc.io/script-sha256"
        ), "ConfigMap tls-mitigation-script and DaemonSet tls-mitigation differ: apply tls-mitigation.yaml whole"


# ============================================================================
# NodeLocal DNSCache Services
# ============================================================================


class TestNodeLocalDNSServices:
    """Verify NodeLocal DNSCache supporting Services are present and correctly configured."""

    @pytest.fixture(autouse=True)
    def _skip_if_nld_disabled(self, resolve_config):
        if not resolve_config("nodelocaldns.enabled", True):
            pytest.skip("nodelocaldns.enabled is false on this cluster")
        # NLD is IPv6-only; non-IPv6 clusters are auto-skipped unless force-enabled.
        if (
            resolve_config("base.ip_family", "ipv6") != "ipv6"
            and resolve_config("nodelocaldns.enabled", False) is not True
        ):
            pytest.skip("NLD is IPv6-only and not force-enabled on this non-IPv6 cluster")

    def test_nodelocaldns_metrics_service_headless(self, all_services):
        """NLD metrics service is headless (clusterIP: None) for PodMonitor discovery."""
        svcs = filter_services(all_services, namespace=NAMESPACE, name="node-local-dns-metrics")
        assert len(svcs) == 1, f"node-local-dns-metrics service not found in {NAMESPACE}"
        cluster_ip = svcs[0]["spec"].get("clusterIP")
        assert cluster_ip == "None", f"expected headless service (clusterIP: None), got {cluster_ip!r}"

    def test_nodelocaldns_upstream_service_selects_kube_dns(self, all_services):
        """kube-dns-upstream service exists and selects kube-dns pods (NLD's forward target)."""
        svcs = filter_services(all_services, namespace=NAMESPACE, name="kube-dns-upstream")
        assert len(svcs) == 1, f"kube-dns-upstream service not found in {NAMESPACE}"
        selector = svcs[0]["spec"].get("selector", {})
        assert selector.get("k8s-app") == "kube-dns", f"expected selector k8s-app=kube-dns, got {selector!r}"


# ============================================================================
# Base Nodes
# ============================================================================


class TestBaseNodes:
    """Verify base infrastructure nodes are present and correctly configured."""

    def test_base_node_count(self, all_nodes, resolve_config):
        expected_count = int(resolve_config("base.base_node_count", "3"))
        base_nodes = [
            n
            for n in all_nodes["items"]
            if n.get("metadata", {}).get("labels", {}).get("role") == "base-infrastructure"
        ]
        assert len(base_nodes) >= expected_count, f"Expected >= {expected_count} base nodes, found {len(base_nodes)}"

    def test_base_nodes_ready(self, all_nodes):
        base_nodes = [
            n
            for n in all_nodes["items"]
            if n.get("metadata", {}).get("labels", {}).get("role") == "base-infrastructure"
        ]
        for node in base_nodes:
            name = node["metadata"]["name"]
            conditions = {c["type"]: c["status"] for c in node.get("status", {}).get("conditions", [])}
            assert conditions.get("Ready") == "True", f"Base node {name} is not Ready"

    def test_base_nodes_have_critical_addons_taint(self, all_nodes):
        base_nodes = [
            n
            for n in all_nodes["items"]
            if n.get("metadata", {}).get("labels", {}).get("role") == "base-infrastructure"
        ]
        assert len(base_nodes) > 0, "No base nodes found"
        for node in base_nodes:
            name = node["metadata"]["name"]
            taints = node.get("spec", {}).get("taints", [])
            has_taint = any(t.get("key") == "CriticalAddonsOnly" and t.get("effect") == "NoSchedule" for t in taints)
            assert has_taint, f"Base node {name} missing CriticalAddonsOnly taint"


# ============================================================================
# StorageClass
# ============================================================================


class TestStorageClass:
    """Verify the gp3 StorageClass is configured as default."""

    def test_gp3_storageclass_exists(self, all_storageclasses):
        sc_names = [sc["metadata"]["name"] for sc in all_storageclasses.get("items", [])]
        assert "gp3" in sc_names, f"StorageClass 'gp3' not found. Available: {sc_names}"

    def test_gp3_is_default(self, all_storageclasses):
        for sc in all_storageclasses.get("items", []):
            if sc["metadata"]["name"] == "gp3":
                annotations = sc.get("metadata", {}).get("annotations", {})
                is_default = annotations.get("storageclass.kubernetes.io/is-default-class", "false")
                assert is_default == "true", "StorageClass 'gp3' is not the default"
                return
        pytest.fail("StorageClass 'gp3' not found")


# ============================================================================
# Read-only RBAC (osdc-readonly-rbac.yaml)
# ============================================================================


class TestReadonlyRbac:
    """The osdc-readonly group, which view-only IAM roles map to, stays read-only."""

    def test_clusterrole_is_read_only(self):
        role = run_kubectl(["get", "clusterrole", "osdc-readonly"])
        rules = role.get("rules", [])
        assert rules, "ClusterRole osdc-readonly has no rules"
        for rule in rules:
            assert set(rule.get("verbs", [])) <= {"get", "list", "watch"}, f"non-read verb in {rule}"
            for field in ("apiGroups", "resources", "verbs"):
                assert "*" not in rule.get(field, []), f"wildcard {field} in {rule}"
            for resource in rule.get("resources", []):
                assert resource != "secrets", f"secrets granted in {rule}"
                assert "/" not in resource, f"subresource {resource} granted in {rule}"

    def test_clusterrolebinding_binds_the_group(self):
        binding = run_kubectl(["get", "clusterrolebinding", "osdc-readonly"])
        assert binding["roleRef"]["kind"] == "ClusterRole"
        assert binding["roleRef"]["name"] == "osdc-readonly"
        assert binding.get("subjects") == [
            {"apiGroup": "rbac.authorization.k8s.io", "kind": "Group", "name": "osdc-readonly"}
        ]
