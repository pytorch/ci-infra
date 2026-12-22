#!/usr/bin/env bash
set -euo pipefail
#
# Harbor pull-through cache deploy script.
# Called from the justfile's _deploy-harbor and _configure-harbor-projects
# recipes.
#
# Usage:
#   deploy.sh <cluster-id>                 full Harbor deploy
#   deploy.sh --configure-projects-only    configure proxy cache projects on
#                                          the current kubectl context only
#
# Both modes open one port-forward to svc/harbor and wait for the Harbor API
# once; the full deploy runs the admin password migration and the proxy cache
# project configuration over it.

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
OSDC_UPSTREAM="${OSDC_UPSTREAM:-$(cd "$SCRIPT_DIR/../../.." && pwd)}"
# shellcheck source=/dev/null
source "$OSDC_UPSTREAM/scripts/mise-activate.sh"
# shellcheck source=/dev/null
source "$OSDC_UPSTREAM/scripts/kubectl-apply.sh"
CFG="$OSDC_UPSTREAM/scripts/cluster-config.py"
SCRIPTS="$OSDC_UPSTREAM/scripts"

HARBOR_PF_PORT=8080
HARBOR_URL="http://localhost:${HARBOR_PF_PORT}"
HARBOR_PF_PID=""
GENERATED_HARBOR_PDB=""

cleanup() {
  if [[ -n "$HARBOR_PF_PID" ]]; then
    kill "$HARBOR_PF_PID" 2>/dev/null || true
  fi
  if [[ -n "$GENERATED_HARBOR_PDB" ]]; then
    rm -f "$GENERATED_HARBOR_PDB"
  fi
}
trap cleanup EXIT

harbor_port_forward_start() {
  kubectl port-forward --address 127.0.0.1 -n harbor-system svc/harbor "${HARBOR_PF_PORT}:80" &
  HARBOR_PF_PID=$!
  local max_retries=12 attempt
  for attempt in $(seq 1 "$max_retries"); do
    if curl -sf -o /dev/null "${HARBOR_URL}/api/v2.0/health" 2>/dev/null; then
      return 0
    fi
    if [ "$attempt" -eq "$max_retries" ]; then
      echo "  Harbor API not reachable after $max_retries attempts"
      exit 1
    fi
    echo "  Waiting for Harbor API (attempt $attempt/$max_retries)..."
    sleep 5
  done
}

# Ensure Harbor admin password matches the K8s secret.
# harborAdminPassword only takes effect on first install; on upgrades the
# DB may still hold the old default. Always attempt migration — it's
# idempotent (401 = already migrated, 200 = just migrated).
harbor_migrate_admin_password() {
  local admin_pw="$1" http_code
  echo "Ensuring Harbor admin password is up to date..."
  http_code=$(curl -s -o /dev/null -w "%{http_code}" \
    -X PUT "${HARBOR_URL}/api/v2.0/users/1/password" \
    -u "admin:Harbor12345" \
    -H "Content-Type: application/json" \
    -d "{\"old_password\":\"Harbor12345\",\"new_password\":\"${admin_pw}\"}")
  if [ "$http_code" = "200" ]; then
    echo "  Admin password migrated from default"
  elif [ "$http_code" = "401" ]; then
    echo "  Password already up to date"
  else
    echo "  Warning: password migration returned HTTP $http_code"
  fi
}

# Upstream registry credentials are optional: the secrets may not exist.
# HARBOR_ECR_URL, HARBOR_S3_KEY and HARBOR_S3_SECRET enable the ECR endpoint.
harbor_configure_projects() {
  local admin_pw="$1"
  local cred_args=()
  echo "Configuring Harbor proxy cache projects..."
  if kubectl get secret harbor-dockerhub-credentials -n harbor-system >/dev/null 2>&1; then
    local dh_user dh_token
    dh_user=$(kubectl get secret harbor-dockerhub-credentials -n harbor-system \
      -o jsonpath='{.data.username}' | base64 -d)
    dh_token=$(kubectl get secret harbor-dockerhub-credentials -n harbor-system \
      -o jsonpath='{.data.token}' | base64 -d)
    cred_args+=(--dockerhub-username "$dh_user" --dockerhub-token "$dh_token")
    echo "  Docker Hub credentials found"
  fi
  if kubectl get secret harbor-github-credentials -n harbor-system >/dev/null 2>&1; then
    local gh_user gh_token
    gh_user=$(kubectl get secret harbor-github-credentials -n harbor-system \
      -o jsonpath='{.data.username}' | base64 -d)
    gh_token=$(kubectl get secret harbor-github-credentials -n harbor-system \
      -o jsonpath='{.data.token}' | base64 -d)
    cred_args+=(--github-username "$gh_user" --github-token "$gh_token")
    echo "  GitHub credentials found"
  fi
  if [[ -n "${HARBOR_ECR_URL:-}" ]]; then
    cred_args+=(--ecr-registry-url "$HARBOR_ECR_URL")
    cred_args+=(--ecr-access-key "$HARBOR_S3_KEY" --ecr-secret-key "$HARBOR_S3_SECRET")
  fi

  uv run "$SCRIPTS/python/configure_harbor_projects.py" \
    --harbor-url "$HARBOR_URL" \
    --admin-password "$admin_pw" \
    ${cred_args[@]+"${cred_args[@]}"}
}

read_admin_password() {
  kubectl get secret harbor-admin-password -n harbor-system \
    -o jsonpath='{.data.password}' | base64 -d
}

# Print the registry-mirror-ecr ConfigMap's value; empty when the ConfigMap
# does not exist. Any other read error fails the deploy, so a transient API
# error is never mistaken for "absent" and never restarts the DaemonSet.
read_ecr_configmap() {
  local err_file value err rc=0
  err_file=$(mktemp)
  value=$(kubectl get configmap registry-mirror-ecr -n kube-system \
    -o jsonpath='{.data.registry}' 2>"$err_file") || rc=$?
  err=$(cat "$err_file")
  rm -f "$err_file"
  if [[ $rc -eq 0 ]]; then
    printf '%s' "$value"
    return 0
  fi
  if [[ "$err" == *NotFound* ]]; then
    return 0
  fi
  echo "ERROR: failed to read ConfigMap kube-system/registry-mirror-ecr (exit ${rc}):" >&2
  printf '%s\n' "$err" >&2
  return "$rc"
}

if [[ "${1:-}" == "--configure-projects-only" ]]; then
  HARBOR_ADMIN_PW=$(read_admin_password)
  harbor_port_forward_start
  harbor_configure_projects "$HARBOR_ADMIN_PW"
  exit 0
fi

CLUSTER="$1"
# shellcheck source=/dev/null
source "$OSDC_UPSTREAM/scripts/helm-upgrade.sh"
# shellcheck source=/dev/null
source "$OSDC_UPSTREAM/scripts/state-config.sh"
: "${STATE_REGION:?state-config.sh did not export STATE_REGION}"

BUCKET=$(uv run "$CFG" "$CLUSTER" state_bucket)

# Ensure kubectl is configured for the target cluster
just kubeconfig "$CLUSTER"

echo ""
echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
echo "⎈  Harbor Pull-Through Cache - ${CLUSTER}"
echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"

# Harbor is the first k8s workload deployed — wait for base nodes
echo "Waiting for base nodes to be ready..."
kubectl wait --for=condition=Ready nodes -l role=base-infrastructure --timeout=10m
echo ""

# Get Terraform outputs (init with cluster-specific backend)
cd "$OSDC_UPSTREAM/modules/eks/terraform"
tofu init -reconfigure \
  -backend-config="bucket=${BUCKET}" \
  -backend-config="key=${CLUSTER}/base/terraform.tfstate" \
  -backend-config="region=${STATE_REGION}" \
  -backend-config="dynamodb_table=ciforge-terraform-locks" \
  >/dev/null 2>&1
HARBOR_ROLE=$(tofu output -raw harbor_role_arn)
HARBOR_BUCKET=$(tofu output -raw harbor_s3_bucket)
HARBOR_S3_KEY=$(tofu output -raw harbor_s3_access_key_id)
HARBOR_S3_SECRET=$(tofu output -raw harbor_s3_secret_access_key)
AWS_REGION=$(tofu output -raw aws_region 2>/dev/null || echo "us-west-2")
AWS_ACCOUNT=$(aws sts get-caller-identity --query Account --output text)
cd - >/dev/null
echo ""

ECR_REGISTRY="${AWS_ACCOUNT}.dkr.ecr.${AWS_REGION}.amazonaws.com"

# Create namespace (needed before creating secrets/service accounts)
kubectl_ensure_namespace harbor-system

# Create ServiceAccount for Harbor registry (IRSA)
# The Harbor chart only sets serviceAccountName on the pod spec but does NOT create the SA.
echo "Creating harbor-registry ServiceAccount..."
kubectl_apply_if_changed -f - <<EOF
apiVersion: v1
kind: ServiceAccount
metadata:
    name: harbor-registry
    namespace: harbor-system
    annotations:
        eks.amazonaws.com/role-arn: "${HARBOR_ROLE}"
EOF

# Create S3 credentials secret for Harbor registry
# The goharbor/distribution S3 driver does not support IRSA (web identity tokens),
# so we provide static IAM credentials via a Kubernetes Secret.
echo "Creating Harbor S3 credentials secret..."
kubectl create secret generic harbor-s3-credentials \
  --namespace harbor-system \
  --from-literal=REGISTRY_STORAGE_S3_ACCESSKEY="${HARBOR_S3_KEY}" \
  --from-literal=REGISTRY_STORAGE_S3_SECRETKEY="${HARBOR_S3_SECRET}" \
  --dry-run=client -o yaml | kubectl_apply_secret_if_changed -f -
echo ""

# Auto-generate Harbor admin password (once, on first deploy)
if ! kubectl get secret harbor-admin-password -n harbor-system >/dev/null 2>&1; then
  echo "Generating Harbor admin password..."
  HARBOR_ADMIN_PW=$(openssl rand -base64 32 | tr -d '/+=' | head -c 32)
  kubectl create secret generic harbor-admin-password \
    --namespace harbor-system \
    --from-literal=password="${HARBOR_ADMIN_PW}"
else
  echo "Harbor admin password secret already exists, reusing..."
fi
HARBOR_ADMIN_PW=$(read_admin_password)

# Auto-generate Harbor internal DB password (once, on first deploy)
if ! kubectl get secret harbor-db-password -n harbor-system >/dev/null 2>&1; then
  echo "Generating Harbor DB password..."
  HARBOR_DB_PW=$(openssl rand -base64 32 | tr -d '/+=' | head -c 32)
  kubectl create secret generic harbor-db-password \
    --namespace harbor-system \
    --from-literal=password="${HARBOR_DB_PW}"
else
  echo "Harbor DB password secret already exists, reusing..."
fi
HARBOR_DB_PW=$(kubectl get secret harbor-db-password -n harbor-system \
  -o jsonpath='{.data.password}' | base64 -d)
echo ""

# Read per-cluster Harbor config
HARBOR_CORE_REPLICAS=$(uv run "$CFG" "$CLUSTER" harbor.core_replicas 2)
HARBOR_REGISTRY_REPLICAS=$(uv run "$CFG" "$CLUSTER" harbor.registry_replicas 2)
HARBOR_NGINX_REPLICAS=$(uv run "$CFG" "$CLUSTER" harbor.nginx_replicas 3)
HARBOR_PDB_MAX_UNAVAILABLE=$(uv run "$CFG" "$CLUSTER" harbor.pdb_max_unavailable 1)

# Validate: positive integer or "1%"-"100%". Rejects 0/"0%" (deadlocks
# all evictions), empty strings (renders broken YAML), and any value
# containing sed/shell metacharacters that would corrupt the substitution.
if [[ ! "$HARBOR_PDB_MAX_UNAVAILABLE" =~ ^([1-9][0-9]*|[1-9][0-9]?%|100%)$ ]]; then
  echo "ERROR: harbor.pdb_max_unavailable='${HARBOR_PDB_MAX_UNAVAILABLE}' is invalid." >&2
  echo "       Expected: positive integer (e.g., 1, 2, 5) or percentage '1%'-'100%' (quoted)." >&2
  exit 1
fi

# Optional resource-request overrides for small clusters
# (harbor.resource_requests.<nginx|database>.<cpu|memory>). Passed only when
# set, so clusters without them send the same Helm input as before and the
# input-hash check below does not trigger a Harbor upgrade.
HARBOR_RESOURCE_SETS=()
for spec in nginx:nginx database:database.internal; do
  component="${spec%%:*}"
  value_path="${spec#*:}"
  for res in cpu memory; do
    req=$(uv run "$CFG" "$CLUSTER" "harbor.resource_requests.${component}.${res}" "")
    if [[ -n "$req" ]]; then
      if [[ ! "$req" =~ ^[0-9]+(\.[0-9]+)?(m|Ki|Mi|Gi)?$ ]]; then
        echo "ERROR: harbor.resource_requests.${component}.${res}='${req}' is not a Kubernetes quantity." >&2
        exit 1
      fi
      HARBOR_RESOURCE_SETS+=(--set "${value_path}.resources.requests.${res}=${req}")
    fi
  done
done

# Install Harbor (using traditional Helm repo to avoid ghcr.io auth/rate-limit issues)
echo "Installing Harbor..."
helm repo add harbor https://helm.goharbor.io 2>/dev/null || true
helm repo update harbor
# Override each component's image to use ECR mirror
# (Harbor chart has no global.imageRegistry; each component sets image.repository individually)
ECR_HARBOR="${ECR_REGISTRY}/mirror/goharbor"

# Use input-hash strategy for Harbor: the chart uses randAlphaNum/genCA
# which produce non-deterministic template output, making template-based
# comparison unreliable. Input hashing compares what we send to Helm,
# not what Helm renders — immune to random secret generation.
HELM_MAX_RETRIES=3
for attempt in $(seq 1 "$HELM_MAX_RETRIES"); do
  if helm_upgrade_by_input_hash harbor harbor-system \
    --create-namespace \
    --history-max 3 \
    -f "$OSDC_UPSTREAM/base/helm/harbor/values.yaml" \
    --set core.image.repository="${ECR_HARBOR}/harbor-core" \
    --set jobservice.image.repository="${ECR_HARBOR}/harbor-jobservice" \
    --set portal.image.repository="${ECR_HARBOR}/harbor-portal" \
    --set registry.registry.image.repository="${ECR_HARBOR}/registry-photon" \
    --set registry.controller.image.repository="${ECR_HARBOR}/harbor-registryctl" \
    --set database.internal.image.repository="${ECR_HARBOR}/harbor-db" \
    --set redis.internal.image.repository="${ECR_HARBOR}/redis-photon" \
    --set nginx.image.repository="${ECR_HARBOR}/nginx-photon" \
    --set exporter.image.repository="${ECR_HARBOR}/harbor-exporter" \
    --set persistence.imageChartStorage.s3.bucket="${HARBOR_BUCKET}" \
    --set persistence.imageChartStorage.s3.region="${AWS_REGION}" \
    --set persistence.imageChartStorage.s3.regionendpoint="https://s3.dualstack.${AWS_REGION}.amazonaws.com" \
    --set persistence.imageChartStorage.s3.existingSecret=harbor-s3-credentials \
    --set registry.serviceAccountName=harbor-registry \
    --set registry.automountServiceAccountToken=true \
    --set harborAdminPassword="${HARBOR_ADMIN_PW}" \
    --set database.internal.password="${HARBOR_DB_PW}" \
    --set core.replicas="${HARBOR_CORE_REPLICAS}" \
    --set registry.replicas="${HARBOR_REGISTRY_REPLICAS}" \
    --set nginx.replicas="${HARBOR_NGINX_REPLICAS}" \
    ${HARBOR_RESOURCE_SETS[@]+"${HARBOR_RESOURCE_SETS[@]}"} \
    --timeout 15m \
    --wait \
    --burst-limit 10000 \
    --qps 500 \
    harbor/harbor \
    --version 1.18.2; then
    break
  fi
  if [ "$attempt" -eq "$HELM_MAX_RETRIES" ]; then
    echo "Helm upgrade failed after $HELM_MAX_RETRIES attempts"
    exit 1
  fi
  echo "  Helm upgrade attempt $attempt/$HELM_MAX_RETRIES failed, retrying in 30s..."
  sleep 30
done
echo ""

# Apply Harbor PodDisruptionBudgets (chart has no native PDB support).
# Generated from base/kubernetes/harbor/pdb.yaml.tpl with maxUnavailable
# substituted from clusters.yaml -> harbor.pdb_max_unavailable.
echo "Applying Harbor PodDisruptionBudgets..."
GENERATED_HARBOR_PDB=$(mktemp)
sed -e "s|__MAX_UNAVAILABLE__|${HARBOR_PDB_MAX_UNAVAILABLE}|g" \
  "$OSDC_UPSTREAM/base/kubernetes/harbor/pdb.yaml.tpl" >"$GENERATED_HARBOR_PDB"
kubectl_apply_if_changed -f "$GENERATED_HARBOR_PDB"
echo ""

harbor_port_forward_start
harbor_migrate_admin_password "$HARBOR_ADMIN_PW"
echo ""

# Configure proxy cache projects
echo "Configuring proxy cache projects..."
ECR_PULLTHROUGH=$(uv run "$CFG" "$CLUSTER" harbor.ecr_pullthrough "false")
ECR_HOST=$(uv run "$CFG" "$CLUSTER" harbor.ecr_pullthrough_registry)
if [[ "$ECR_PULLTHROUGH" == "true" ]]; then
  # Same IAM user as S3: the ECR adapter shares the no-IRSA constraint.
  HARBOR_ECR_URL="https://${ECR_HOST}"
  ECR_CM_WANT="${ECR_HOST}"
else
  ECR_CM_WANT=""
fi
# Env var, so only read at pod start — restart only when it changes.
ECR_CM_HAVE=$(read_ecr_configmap)
if [[ "$ECR_CM_WANT" != "$ECR_CM_HAVE" ]]; then
  if [[ -n "$ECR_CM_WANT" ]]; then
    kubectl create configmap registry-mirror-ecr \
      --namespace kube-system \
      --from-literal=registry="${ECR_CM_WANT}" \
      --dry-run=client -o yaml | kubectl apply -f -
  else
    kubectl delete configmap registry-mirror-ecr --namespace kube-system \
      --ignore-not-found >/dev/null
  fi
  echo "  ECR pull-through changed ('${ECR_CM_HAVE}' -> '${ECR_CM_WANT}'), restarting registry-mirror-config"
  kubectl rollout restart daemonset/registry-mirror-config -n kube-system
fi
harbor_configure_projects "$HARBOR_ADMIN_PW"
echo ""
echo "Harbor deployed."
