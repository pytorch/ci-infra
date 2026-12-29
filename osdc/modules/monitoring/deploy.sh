#!/usr/bin/env bash
set -euo pipefail
#
# Monitoring module deploy script.
# Called by: just deploy-module <cluster> monitoring
# Args: $1=cluster-id  $2=cluster-name  $3=region
#
# Deploys:
#   1. Monitoring namespace
#   2. kube-prometheus-stack Helm chart — CRDs, node-exporter, kube-state-metrics,
#      Prometheus Operator (Prometheus/Grafana/AlertManager are DISABLED)
#   3. Custom ServiceMonitors/PodMonitors + DCGM exporter DaemonSet
#   4. Grafana Alloy (if grafana-cloud-credentials secret exists) — primary
#      metrics pipeline, scrapes targets and pushes to Grafana Cloud

CLUSTER="$1"
export CNAME="$2"
export REGION="$3"
MODULE_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_ROOT="${OSDC_ROOT:-$(cd "$MODULE_DIR/../.." && pwd)}"
UPSTREAM_ROOT="${OSDC_UPSTREAM:-$REPO_ROOT}"
# shellcheck source=/dev/null
source "$UPSTREAM_ROOT/scripts/mise-activate.sh"
# shellcheck source=/dev/null
source "$UPSTREAM_ROOT/scripts/helm-upgrade.sh"
# shellcheck source=/dev/null
source "$UPSTREAM_ROOT/scripts/kubectl-apply.sh"
CFG="$UPSTREAM_ROOT/scripts/cluster-config.py"

# Short digest of the Grafana Cloud credentials, for the Alloy pod template.
# Alloy reads them through secretKeyRef env vars, which Kubernetes never
# refreshes in running pods; a digest annotation makes a rotation change the
# rendered chart, so helm_upgrade_if_changed rolls Alloy only when needed.
# The values never leave this shell: printf is a builtin, so they are not
# visible in any process's arguments.
# One read both gates Alloy and feeds the digest: returns 2, printing nothing,
# only when the API confirms the secret is missing; any other read error is
# printed and returned as 1, so an unreadable secret never skips Alloy.
alloy_credentials_digest() {
  local namespace="$1" data err errfile rc=0
  errfile=$(mktemp) || return 1
  data=$(kubectl get secret grafana-cloud-credentials -n "$namespace" \
    -o jsonpath='{.data.username}{"\n"}{.data.password}' 2>"$errfile") || rc=$?
  err=$(<"$errfile")
  rm -f "$errfile"
  if [[ $rc -ne 0 ]]; then
    if [[ "$err" == *NotFound* ]]; then
      return 2
    fi
    echo "ERROR: failed to read secret grafana-cloud-credentials in '${namespace}' (exit ${rc}):" >&2
    printf '%s\n' "$err" >&2
    return 1
  fi
  [[ -z "$err" ]] || printf '%s\n' "$err" >&2
  local username="${data%%$'\n'*}" password=""
  [[ "$data" == *$'\n'* ]] && password="${data#*$'\n'}"
  if [[ -z "$username" || -z "$password" ]]; then
    echo "ERROR: secret grafana-cloud-credentials in '${namespace}' lacks a non-empty 'username' or 'password' key." >&2
    return 1
  fi
  local digest
  digest=$(printf 'username=%s\npassword=%s\n' "$username" "$password" | sha256sum) || return 1
  digest="${digest:0:12}"
  if [[ ! "$digest" =~ ^[0-9a-f]{12}$ ]]; then
    echo "ERROR: could not compute the grafana-cloud-credentials digest." >&2
    return 1
  fi
  echo "$digest"
}

# --- Read per-installation monitoring config ---
NAMESPACE=$(uv run "$CFG" "$CLUSTER" monitoring.namespace monitoring)

# --- Create namespace ---
echo "Ensuring namespace '${NAMESPACE}' exists..."
kubectl_ensure_namespace "$NAMESPACE"

# --- Install kube-prometheus-stack (CRDs + exporters only) ---
# Prometheus, Grafana, and AlertManager are disabled in values.yaml.
# This chart provides: monitoring.coreos.com CRDs, node-exporter,
# kube-state-metrics, and the Prometheus Operator for CRD lifecycle.
echo "Installing kube-prometheus-stack (CRDs + exporters)..."
helm repo add prometheus-community https://prometheus-community.github.io/helm-charts 2>/dev/null || true
helm repo update prometheus-community

helm_upgrade_if_changed kube-prometheus-stack "$NAMESPACE" \
  --history-max 3 \
  -f "$MODULE_DIR/helm/values.yaml" \
  --timeout 10m \
  --wait \
  prometheus-community/kube-prometheus-stack \
  --version 82.10.3

echo "kube-prometheus-stack installed (CRDs + exporters)."

# --- Install Prometheus Pushgateway ---
echo "Installing Prometheus Pushgateway..."
helm_upgrade_if_changed prometheus-pushgateway "$NAMESPACE" \
  --history-max 3 \
  --set nodeSelector.role=base-infrastructure \
  --set "tolerations[0].key=CriticalAddonsOnly" \
  --set "tolerations[0].operator=Exists" \
  --set "tolerations[0].effect=NoSchedule" \
  --set resources.requests.cpu=50m \
  --set resources.requests.memory=64Mi \
  --set resources.limits.cpu=100m \
  --set resources.limits.memory=128Mi \
  --set persistentVolume.enabled=false \
  --set containerSecurityContext.readOnlyRootFilesystem=true \
  --set containerSecurityContext.allowPrivilegeEscalation=false \
  --timeout 2m \
  --wait \
  prometheus-community/prometheus-pushgateway \
  --version 3.6.0
echo "Prometheus Pushgateway installed."

# --- Apply ServiceMonitors, PodMonitors, and DCGM ServiceMonitor ---
# Applied AFTER kube-prometheus-stack because it provides the
# monitoring.coreos.com CRDs (ServiceMonitor, PodMonitor).
# The main kubernetes/kustomization.yaml (namespace + DCGM DaemonSet) is
# applied by the justfile before deploy.sh runs.
echo "Applying monitors (ServiceMonitors + PodMonitors)..."
kubectl_apply_if_changed -k "$MODULE_DIR/kubernetes/monitors/"

# --- Optionally install Alloy for Grafana Cloud push ---
# Gate: only install when the grafana-cloud-credentials secret exists.
# Alloy independently discovers ServiceMonitor/PodMonitor CRDs, scrapes targets,
# and pushes metrics to Grafana Cloud — fully decoupled from Prometheus.
ALLOY_DIGEST_RC=0
ALLOY_CREDENTIALS_SHA=$(alloy_credentials_digest "$NAMESPACE") || ALLOY_DIGEST_RC=$?
if [[ $ALLOY_DIGEST_RC -ne 0 && $ALLOY_DIGEST_RC -ne 2 ]]; then
  exit "$ALLOY_DIGEST_RC"
fi
if [[ $ALLOY_DIGEST_RC -eq 0 ]]; then
  GRAFANA_CLOUD_URL=$(uv run "$CFG" "$CLUSTER" monitoring.grafana_cloud_url "")
  echo "Installing Alloy (pushing to ${GRAFANA_CLOUD_URL})..."
  helm repo add grafana https://grafana.github.io/helm-charts 2>/dev/null || true
  helm repo update grafana

  # Derive Grafana Cloud base URL (strip the push path for mimir.rules.kubernetes)
  GCLOUD_BASE_URL="${GRAFANA_CLOUD_URL%/api/prom/push}"
  if [[ "$GCLOUD_BASE_URL" == "$GRAFANA_CLOUD_URL" ]]; then
    echo "WARNING: grafana_cloud_url does not end with /api/prom/push — mimir.rules.kubernetes may not work correctly"
    echo "  URL: $GRAFANA_CLOUD_URL"
  fi

  # Build a temporary override with per-cluster env vars
  ALLOY_OVERRIDE=$(mktemp)
  cat >"$ALLOY_OVERRIDE" <<EOF
controller:
  podAnnotations:
    osdc.io/credentials-sha256: "${ALLOY_CREDENTIALS_SHA}"
alloy:
  extraEnv:
    - name: GCLOUD_RW_API_USER
      valueFrom:
        secretKeyRef:
          name: grafana-cloud-credentials
          key: username
    - name: GCLOUD_RW_API_KEY
      valueFrom:
        secretKeyRef:
          name: grafana-cloud-credentials
          key: password
    - name: GCLOUD_RW_URL
      value: "${GRAFANA_CLOUD_URL}"
    - name: GCLOUD_BASE_URL
      value: "${GCLOUD_BASE_URL}"
    - name: CLUSTER_NAME
      value: "${CNAME}"
    # Centralized Deployment — generous limits, GOMEMLIMIT at ~85% of cgroup. Mirrors alloy-events tuning.
    - name: GOMEMLIMIT
      value: "7000MiB"
EOF

  ALLOY_CHART_VERSION=$(uv run "$CFG" "$CLUSTER" alloy_chart_version 1.6.2)
  helm_upgrade_if_changed alloy "$NAMESPACE" \
    --history-max 3 \
    -f "$MODULE_DIR/helm/alloy-values.yaml" \
    -f "$ALLOY_OVERRIDE" \
    --version "${ALLOY_CHART_VERSION}" \
    --timeout 5m \
    --wait \
    grafana/alloy

  rm -f "$ALLOY_OVERRIDE"
  # Also verifies convergence when an earlier deploy left a rollout unfinished.
  kubectl rollout status deployment/alloy -n "$NAMESPACE" --timeout=3m
  echo "Alloy installed — pushing metrics to Grafana Cloud."
else
  echo "No grafana-cloud-credentials secret found, skipping Alloy (no remote metrics push)."
fi

echo "Monitoring module deployed."
