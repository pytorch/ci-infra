"""Smoke tests for centralized logging (Alloy DaemonSet + Events Deployment).

Validates that the logging namespace exists and, when grafana-cloud-credentials
are present, that the Alloy logging DaemonSet and events Deployment are deployed
and healthy.
"""

from __future__ import annotations

import re
import time

import pytest
from helpers import (
    BACKOFF_ATTEMPTS,
    assert_daemonset_healthy,
    assert_deployment_ready,
    assert_logs_fresh_in_loki,
    fetch_grafana_cloud_credentials,
    filter_pods,
    find_helm_release,
    loki_read_url,
    query_loki,
    retry_with_backoff,
    run_kubectl,
)

pytestmark = [pytest.mark.live]


@pytest.fixture
def logging_ns(resolve_config) -> str:
    """Resolve the logging namespace from cluster config."""
    return resolve_config("logging.namespace", "logging")


# ============================================================================
# Namespace
# ============================================================================


class TestLoggingNamespace:
    """Verify the logging namespace exists."""

    def test_namespace_exists(self, all_namespaces: dict, logging_ns: str) -> None:
        ns_names = {item["metadata"]["name"] for item in all_namespaces.get("items", [])}
        assert logging_ns in ns_names, f"Namespace '{logging_ns}' not found"


# ============================================================================
# Alloy Logging (conditional on credentials secret)
# ============================================================================


class TestAlloyLogging:
    """Verify Alloy logging DaemonSet is deployed when credentials exist."""

    @pytest.fixture(autouse=True)
    def _require_credentials(self, logging_ns: str) -> None:
        """Skip all tests in this class if grafana-cloud-credentials secret is missing."""
        try:
            run_kubectl(["get", "secret", "grafana-cloud-credentials", "-o", "json"], namespace=logging_ns)
        except Exception:
            pytest.skip("grafana-cloud-credentials secret not found; logging Alloy not expected")

    def test_helm_release_deployed(self, all_helm_releases: list[dict]) -> None:
        release = find_helm_release(all_helm_releases, "alloy-logging")
        assert release is not None, "Helm release 'alloy-logging' not found but grafana-cloud-credentials exists"
        status = release.get("status", "")
        assert status == "deployed", f"alloy-logging status is '{status}', expected 'deployed'"

    def test_daemonset_ready(self, all_daemonsets: dict, all_nodes: dict, logging_ns: str) -> None:
        assert_daemonset_healthy(all_daemonsets, all_nodes, logging_ns, name_contains="alloy-logging")

    def test_configmap_exists(self, logging_ns: str) -> None:
        result = run_kubectl(["get", "configmap", "alloy-logging-config", "-o", "json"], namespace=logging_ns)
        data = result.get("data", {})
        assert "config.alloy" in data, "ConfigMap 'alloy-logging-config' missing 'config.alloy' key"

    def test_configmap_has_pipeline_content(self, logging_ns: str) -> None:
        """Verify ConfigMap contains expected pipeline structure."""
        result = run_kubectl(["get", "configmap", "alloy-logging-config", "-o", "json"], namespace=logging_ns)
        config = result.get("data", {}).get("config.alloy", "")
        assert "loki.source.journal" in config, "ConfigMap missing journal log source (loki.source.journal)"
        assert "loki.write" in config, "ConfigMap missing Loki writer (loki.write)"

    def test_configmap_has_journal_pipeline(self, logging_ns: str) -> None:
        """Verify ConfigMap contains the journal log source for system log collection."""
        result = run_kubectl(["get", "configmap", "alloy-logging-config", "-o", "json"], namespace=logging_ns)
        config = result.get("data", {}).get("config.alloy", "")
        assert "loki.source.journal" in config, (
            "ConfigMap missing journal log source (loki.source.journal); system/kubelet logs will not be collected"
        )

    def test_configmap_labels_journal_streams_with_their_fleet(self, logging_ns: str) -> None:
        """Each journal stream carries its node's fleet, "unknown" until discovery finds it."""
        result = run_kubectl(["get", "configmap", "alloy-logging-config", "-o", "json"], namespace=logging_ns)
        config = result.get("data", {}).get("config.alloy", "")
        assert "__meta_kubernetes_node_label_node_fleet" in config, (
            "ConfigMap does not read the node's node-fleet label"
        )
        assert re.search(
            r'fleet\s*=\s*array\.concat\(discovery\.relabel\.node_fleet\.output,\s*\[\{"fleet"\s*=\s*"unknown"\}\]\)',
            config,
        ), 'ConfigMap missing the fleet stream label (default "unknown")'

    def test_configmap_has_level_normalization(self, logging_ns: str) -> None:
        """Verify ConfigMap contains level normalization stage.replace blocks.

        The journal pipeline maps syslog PRIORITY integers (0-7 per RFC 5424)
        to level strings (error/warn/info/debug). We check that stage.replace
        blocks exist and that "error" and "warn" appear as replace targets,
        using regex to be resilient to HCL whitespace formatting.
        """
        result = run_kubectl(["get", "configmap", "alloy-logging-config", "-o", "json"], namespace=logging_ns)
        config = result.get("data", {}).get("config.alloy", "")
        assert re.search(r'replace\s*=\s*"error"', config), (
            'ConfigMap missing level normalization: no stage.replace targeting "error"'
        )
        assert re.search(r'replace\s*=\s*"warn"', config), (
            'ConfigMap missing level normalization: no stage.replace targeting "warn"'
        )


# ============================================================================
# Alloy Events (conditional on credentials secret)
# ============================================================================


class TestAlloyEvents:
    """Verify Alloy events Deployment is deployed when credentials exist."""

    @pytest.fixture(autouse=True)
    def _require_credentials(self, logging_ns: str) -> None:
        """Skip all tests in this class if grafana-cloud-credentials secret is missing."""
        try:
            run_kubectl(["get", "secret", "grafana-cloud-credentials", "-o", "json"], namespace=logging_ns)
        except Exception:
            pytest.skip("grafana-cloud-credentials secret not found; alloy-events not expected")

    def test_helm_release_deployed(self, all_helm_releases: list[dict]) -> None:
        release = find_helm_release(all_helm_releases, "alloy-events")
        assert release is not None, "Helm release 'alloy-events' not found but grafana-cloud-credentials exists"
        status = release.get("status", "")
        assert status == "deployed", f"alloy-events status is '{status}', expected 'deployed'"

    def test_deployment_ready(self, all_deployments: dict, logging_ns: str) -> None:
        assert_deployment_ready(all_deployments, logging_ns, name="alloy-events")

    def test_events_pod_running(self, all_pods: dict, logging_ns: str) -> None:
        """Verify alloy-events pod is in Running phase."""
        alloy_labels = {"app.kubernetes.io/instance": "alloy-events"}
        state = {"pods": filter_pods(all_pods, namespace=logging_ns, labels=alloy_labels)}

        def check() -> None:
            pods = state["pods"]
            assert len(pods) > 0, f"No alloy-events pods found (after {BACKOFF_ATTEMPTS} attempts)"
            not_running = [p["metadata"]["name"] for p in pods if p["status"].get("phase") != "Running"]
            assert not not_running, f"Alloy events pods not Running: {not_running}"

        def refresh() -> None:
            state["pods"] = filter_pods(run_kubectl(["get", "pods", "-A"]), namespace=logging_ns, labels=alloy_labels)

        retry_with_backoff(check, refresh=refresh)


# ============================================================================
# Remote Verification (Grafana Cloud Loki)
# ============================================================================


class TestLoggingRemoteVerification:
    """Verify logs are actually arriving in Grafana Cloud Loki."""

    @pytest.fixture(autouse=True)
    def _require_remote(self, resolve_config, logging_ns: str):
        """Skip if no Loki URL configured or no credentials."""
        self.loki_write_url = resolve_config("logging.grafana_cloud_loki_url", "")
        if not self.loki_write_url:
            pytest.skip("No Loki URL configured")
        creds = fetch_grafana_cloud_credentials(logging_ns, "loki-username", "loki-api-key-read")
        if creds is None:
            pytest.skip("No grafana-cloud-credentials for logging")
        self.loki_user, self.loki_key = creds
        self.read_url = loki_read_url(self.loki_write_url)

    def test_logs_arriving(self, resolve_config) -> None:
        """Query Loki for recent logs from this cluster, verifying freshness.

        Checks that log entries were received within the last 5 minutes.
        This catches cases where a deploy broke the Alloy DaemonSet but
        stale log entries still exist in Loki from before the deploy.
        """
        max_staleness_seconds = 300  # 5 minutes

        cluster_name = resolve_config("cluster_name", "")
        if not cluster_name:
            pytest.skip("cluster_name not set in config")
        result = query_loki(
            self.read_url,
            f'{{cluster="{cluster_name}"}}',
            self.loki_user,
            self.loki_key,
        )
        if result is None:
            err = getattr(query_loki, "last_error", "unknown")
            pytest.skip(f"Loki query failed: {err}")
        status = result.get("status", "")
        assert status == "success", f"Loki query returned status '{status}'"
        streams = result.get("data", {}).get("result", [])
        assert len(streams) > 0, f"No log streams found for cluster '{cluster_name}' in last hour"

        # Verify freshness: check that at least one log entry is recent.
        # Loki query_range returns streams with "values": [[nanosecond_ts, line], ...]
        newest_ns = 0
        for stream in streams:
            for ts_ns, _ in stream.get("values", []):
                newest_ns = max(newest_ns, int(ts_ns))
        if newest_ns > 0:
            age = time.time() - (newest_ns / 1e9)
            assert age < max_staleness_seconds, (
                f"Logs are stale: newest entry is {age:.0f}s old "
                f"(threshold: {max_staleness_seconds}s). "
                f"Alloy DaemonSet may have stopped pushing after a deploy."
            )


# ============================================================================
# Per-Source Remote Verification (Grafana Cloud Loki)
# ============================================================================


class TestLoggingPerSourceVerification:
    """Verify each log source is producing fresh data in Grafana Cloud Loki."""

    @pytest.fixture(autouse=True)
    def _require_remote(self, resolve_config, logging_ns: str):
        """Skip if no Loki URL configured or no credentials."""
        self.loki_write_url = resolve_config("logging.grafana_cloud_loki_url", "")
        if not self.loki_write_url:
            pytest.skip("No Loki URL configured")
        creds = fetch_grafana_cloud_credentials(logging_ns, "loki-username", "loki-api-key-read")
        if creds is None:
            pytest.skip("No grafana-cloud-credentials for logging")
        self.loki_user, self.loki_key = creds
        self.read_url = loki_read_url(self.loki_write_url)

    @pytest.fixture(autouse=True)
    def _require_alloy_daemonset_healthy(self, all_daemonsets: dict, all_nodes: dict, logging_ns: str):
        """Fail fast with a shipper-side error instead of blaming Loki when
        alloy-logging hasn't converged. Without this, missing logs in Loki burn
        the full ~10-min remote retry budget before failing — and the failure
        message points at Loki, not at the DaemonSet that's actually broken.
        """
        assert_daemonset_healthy(all_daemonsets, all_nodes, logging_ns, name_contains="alloy-logging")

    def test_journal_logs_arriving(self, resolve_config) -> None:
        """Verify journal logs are being collected (kubelet always runs)."""
        cluster_name = resolve_config("cluster_name", "")
        if not cluster_name:
            pytest.skip("cluster_name not set in config")

        logql = f'{{cluster="{cluster_name}", unit="kubelet.service"}}'
        assert_logs_fresh_in_loki(
            self.read_url,
            logql,
            self.loki_user,
            self.loki_key,
            max_staleness=600,
            description="journal logs (kubelet.service)",
        )

    def test_journal_logs_carry_their_fleet(self, resolve_config) -> None:
        """Verify fresh journal lines carry a discovered fleet label (not "unknown")."""
        cluster_name = resolve_config("cluster_name", "")
        if not cluster_name:
            pytest.skip("cluster_name not set in config")

        logql = f'{{cluster="{cluster_name}", unit="kubelet.service", fleet=~".+", fleet!="unknown"}}'
        assert_logs_fresh_in_loki(
            self.read_url,
            logql,
            self.loki_user,
            self.loki_key,
            max_staleness=600,
            description="journal logs with their node's fleet",
        )

    def test_k8s_events_arriving(self, resolve_config) -> None:
        """Verify Kubernetes events are being collected (events always have kind label)."""
        cluster_name = resolve_config("cluster_name", "")
        if not cluster_name:
            pytest.skip("cluster_name not set in config")

        logql = f'{{cluster="{cluster_name}", kind=~".+"}}'
        assert_logs_fresh_in_loki(
            self.read_url,
            logql,
            self.loki_user,
            self.loki_key,
            max_staleness=600,
            description="k8s events",
        )
