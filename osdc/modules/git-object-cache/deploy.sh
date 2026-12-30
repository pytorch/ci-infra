#!/usr/bin/env bash
set -euo pipefail
#
# git-object-cache module deploy.  Called by: just deploy-module <cluster> git-object-cache
# Args: $1=cluster-id  $2=cluster-name  $3=region
#
# Runs after phase 2 (kustomize: namespace, accounts, visibility record, NetworkPolicies). Refuses to
# run the cache where NetworkPolicies are not enforced, builds the image into Harbor when its
# content tag is new, renders the cluster's configuration, has the certificates issued, then
# rolls out the servers.

CLUSTER="$1"
MODULE_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_ROOT="${OSDC_ROOT:-$(cd "$MODULE_DIR/../.." && pwd)}"
UPSTREAM_ROOT="${OSDC_UPSTREAM:-$REPO_ROOT}"
# shellcheck source=/dev/null
source "$UPSTREAM_ROOT/scripts/mise-activate.sh"
# shellcheck source=/dev/null
source "$UPSTREAM_ROOT/scripts/kubectl-apply.sh"
# shellcheck source=/dev/null
source "$UPSTREAM_ROOT/scripts/harbor-image.sh"
CFG="$UPSTREAM_ROOT/scripts/cluster-config.py"

NAMESPACE="git-object-cache"
RUNNER_NAMESPACE="arc-runners"
STATEFULSET="git-object-cache"
POD_SELECTOR="app.kubernetes.io/name=git-object-cache"
CONFIGMAP="git-object-cache-config"
ROTATOR="git-object-cache-cert-rotator"
BOOTSTRAP_JOB="git-object-cache-cert-bootstrap"
IMAGE_NAME="osdc/git-object-cache"
PYTHON_DIR="$MODULE_DIR/scripts/python"
MANIFESTS="$MODULE_DIR/kubernetes"
REPLICA_LETTERS=({a..z})

log() { echo "[git-object-cache] $*"; }
die() {
  echo "[git-object-cache] ERROR: $*" >&2
  exit 1
}

# The image holds exactly these files and the Dockerfile, and its tag hashes the same ones.
runtime_files() {
  find "$PYTHON_DIR" -maxdepth 1 -name 'goc_*.py' ! -name 'goc_fixtures*.py' ! -name 'goc_bench*.py' -print0
}

# --- Cleanup trap ---
PF_PID=""
WORK_DIR=$(mktemp -d)
cleanup() {
  [[ -n "$PF_PID" ]] && kill "$PF_PID" 2>/dev/null || true
  rm -rf "$WORK_DIR" 2>/dev/null || true
}
trap cleanup EXIT

# --- Preflight ---
if ! kubectl get namespace "$RUNNER_NAMESPACE" >/dev/null 2>&1; then
  die "namespace $RUNNER_NAMESPACE not found: deploy arc first (just deploy-module $CLUSTER arc)."
fi

# Without enforcement every pod in the cluster, release jobs included, could read this cache.
refuse_unenforced() {
  local existing
  existing=$(kubectl get statefulset "$STATEFULSET" -n "$NAMESPACE" --ignore-not-found -o name)
  if [[ -n "$existing" ]]; then
    log "Scaling the cache to 0..."
    kubectl scale "statefulset/$STATEFULSET" -n "$NAMESPACE" --replicas=0
  fi
  die "NetworkPolicies are not enforced: $1. The cache does not run without them." \
    "See 'NetworkPolicy enforcement' in docs/operations.md and modules/git-object-cache/README.md."
}

CONFIGURED=$(uv run "$CFG" "$CLUSTER" vpc_cni.enable_network_policy false)
[[ "$CONFIGURED" == "true" ]] \
  || refuse_unenforced "vpc_cni.enable_network_policy is $CONFIGURED for $CLUSTER in clusters.yaml"
CONTROLLER=$(kubectl get configmap amazon-vpc-cni -n kube-system \
  -o jsonpath='{.data.enable-network-policy-controller}')
[[ "$CONTROLLER" == "true" ]] \
  || refuse_unenforced "ConfigMap kube-system/amazon-vpc-cni has enable-network-policy-controller='$CONTROLLER'"
NODE_AGENTS=$(kubectl get pods -n kube-system -l k8s-app=aws-node \
  -o jsonpath='{range .items[*]}{.metadata.name}{" "}{.spec.containers[?(@.name=="aws-eks-nodeagent")].args}{"\n"}{end}')
[[ -n "$NODE_AGENTS" ]] || refuse_unenforced "no aws-node pod found in kube-system"
UNENFORCED=""
while read -r pod args; do
  [[ "$args" == *'"--enable-network-policy=true"'* ]] || UNENFORCED+=" $pod"
done <<<"$NODE_AGENTS"
[[ -z "$UNENFORCED" ]] \
  || refuse_unenforced "aws-node pods without --enable-network-policy=true:${UNENFORCED:0:300}"

# --- Cluster configuration ---
goc_config() {
  uv run python "$PYTHON_DIR/goc_config.py" "$1" --cluster "$CLUSTER" \
    --clusters-yaml "${CLUSTERS_YAML:-$REPO_ROOT/clusters.yaml}" --roots "$MODULE_DIR/roots.yaml"
}
REPLICAS=$(goc_config replicas)
PVC_SIZE=$(goc_config pvc-size)
CPU_REQUEST=$(goc_config cpu-request)
MEMORY_REQUEST=$(goc_config memory-request)
CPU_LIMIT=$(goc_config cpu-limit)
MEMORY_LIMIT=$(goc_config memory-limit)
SERVICE_JSON="$WORK_DIR/service.json"
goc_config service >"$SERVICE_JSON"
CONFIG_SHA256=$(sha256sum "$SERVICE_JSON" | cut -d' ' -f1)

# Checked before anything is changed: the API rejects a changed volumeClaimTemplate.
LIVE_PVC_SIZE=$(kubectl get statefulset "$STATEFULSET" -n "$NAMESPACE" --ignore-not-found \
  -o jsonpath='{.spec.volumeClaimTemplates[0].spec.resources.requests.storage}')
if [[ -n "$LIVE_PVC_SIZE" && "$LIVE_PVC_SIZE" != "$PVC_SIZE" ]]; then
  die "git_object_cache.pvc_size is $PVC_SIZE but the StatefulSet has $LIVE_PVC_SIZE. A deploy never" \
    "resizes volumes: follow the volume runbook in modules/git-object-cache/README.md."
fi

# --- Image: build + push to Harbor only when its content tag is new ---
TAG=$({
  printf '%s\0' "$MODULE_DIR/docker/Dockerfile"
  runtime_files
} | hash_files_content)
LOCAL_REF="127.0.0.1:8081/${IMAGE_NAME}:${TAG}"

HARBOR_ADMIN_PW=$(kubectl get secret harbor-admin-password -n harbor-system \
  -o jsonpath='{.data.password}' | base64 -d)
NETRC_FILE="$WORK_DIR/netrc"
(
  umask 077
  printf 'machine 127.0.0.1\nlogin admin\npassword %s\n' "$HARBOR_ADMIN_PW" >"$NETRC_FILE"
)

# Another listener on the port would answer the health request too, and get the admin password.
# kubectl binds the port some time after it starts, and stays up when it could bind ::1 only.
PF_LOG="$WORK_DIR/port-forward.log"
kubectl port-forward -n harbor-system svc/harbor 8081:80 >"$PF_LOG" &
PF_PID=$!
for i in $(seq 1 30); do
  if grep -qs '^Forwarding from 127\.0\.0\.1:8081 ' "$PF_LOG" \
    && curl -s -o /dev/null "http://127.0.0.1:8081/api/v2.0/health" 2>/dev/null; then
    break
  fi
  kill -0 "$PF_PID" 2>/dev/null || break
  if [[ "$i" -eq 30 ]]; then
    die "Harbor port-forward not ready after 30s: check that nothing else listens on port 8081"
  fi
  sleep 1
done
kill -0 "$PF_PID" 2>/dev/null \
  || die "the Harbor port-forward stopped: check that nothing else listens on port 8081"

HTTP_CODE=$(curl -s -o /dev/null -w "%{http_code}" \
  -X POST "http://127.0.0.1:8081/api/v2.0/projects" \
  --netrc-file "$NETRC_FILE" \
  -H "Content-Type: application/json" \
  -d '{"project_name":"osdc","public":true}')
# 409: the project already exists.
[[ "$HTTP_CODE" == "201" || "$HTTP_CODE" == "409" ]] \
  || log "Warning: Harbor project creation returned HTTP $HTTP_CODE"

# Keeps the Harbor login out of the caller's Docker configuration. harbor_image_exists uses it too.
crane() {
  DOCKER_CONFIG="$WORK_DIR/docker" command crane "$@"
}
printf '%s' "$HARBOR_ADMIN_PW" | crane auth login 127.0.0.1:8081 -u admin --password-stdin --insecure
# The pods pin the digest, so rebuilding an existing tag would also restart them.
IMAGE_RC=0
harbor_image_exists "$LOCAL_REF" || IMAGE_RC=$?
if ((IMAGE_RC == 0)); then
  log "Image ${IMAGE_NAME}:${TAG} already exists — skipping build."
elif ((IMAGE_RC != 1)); then
  die "could not check whether ${IMAGE_NAME}:${TAG} exists in Harbor; not rebuilding it."
else
  log "Building image (tag: ${TAG})..."
  BUILD_CONTEXT="$WORK_DIR/context"
  mkdir "$BUILD_CONTEXT"
  cp "$MODULE_DIR/docker/Dockerfile" "$BUILD_CONTEXT/"
  # COPY keeps file modes, and the pod's user must be able to read files root owns.
  while IFS= read -r -d '' src; do
    install -m 0755 "$src" "$BUILD_CONTEXT/"
  done < <(runtime_files)
  docker build --platform linux/amd64 -t "git-object-cache:${TAG}" "$BUILD_CONTEXT"

  log "Pushing image to Harbor..."
  docker save "git-object-cache:${TAG}" -o "$WORK_DIR/image.tar"
  crane push "$WORK_DIR/image.tar" "$LOCAL_REF" --insecure
fi

DIGEST=$(crane digest "$LOCAL_REF" --insecure)
[[ "$DIGEST" =~ ^sha256:[0-9a-f]{64}$ ]] || die "unexpected digest for ${LOCAL_REF}: '$DIGEST'"
kill "$PF_PID" 2>/dev/null || true
PF_PID=""
IMAGE="harbor:30002/${IMAGE_NAME}:${TAG}@${DIGEST}"
log "Using ${IMAGE}"

# --- Configuration, peer token and certificate objects ---
kubectl create configmap "$CONFIGMAP" --from-file="service.json=$SERVICE_JSON" \
  -n "$NAMESPACE" --dry-run=client -o yaml \
  | kubectl label --local -f - osdc.io/module=git-object-cache -o yaml \
  | kubectl_apply_if_changed -f -

# Creates an object that is absent, and never touches one that exists: these hold live keys and
# published certificates. The output stays hidden because an API error can quote the object.
create_if_absent() {
  local kind="$1" name="$2" namespace="$3" content="${4:-}" existing
  existing=$(kubectl get "$kind" "$name" -n "$namespace" --ignore-not-found -o name)
  [[ -z "$existing" ]] || return 0
  log "Creating $kind $namespace/$name..."
  kubectl create -f - >/dev/null 2>&1 <<EOF || die "could not create $kind $namespace/$name"
apiVersion: v1
kind: $kind
metadata:
  name: $name
  namespace: $namespace
  labels:
    osdc.io/module: git-object-cache
$content
EOF
}
PEER_TOKEN=$(python3 -c 'import secrets; print(secrets.token_hex(32))')
create_if_absent Secret git-object-cache-peer "$NAMESPACE" "stringData: {token: \"$PEER_TOKEN\"}"
# The certificate rotator fills these three.
create_if_absent Secret git-object-cache-ca "$NAMESPACE"
create_if_absent Secret git-object-cache-tls "$NAMESPACE"
create_if_absent ConfigMap osdc-git-cache-v1 "$RUNNER_NAMESPACE"

# --- API server egress ---
# Pods reach the API server through the `kubernetes` Service, whose address differs per cluster.
K8S_API_IP=$(kubectl get svc kubernetes -n default -o jsonpath='{.spec.clusterIP}')
[[ -n "$K8S_API_IP" ]] || die "could not read the kubernetes Service ClusterIP"
if [[ "$K8S_API_IP" == *:* ]]; then
  K8S_API_CIDR="${K8S_API_IP}/128"
else
  K8S_API_CIDR="${K8S_API_IP}/32"
fi
sed "s|__K8S_API_CIDR__|${K8S_API_CIDR}|g" "$MANIFESTS/networkpolicy-egress.yaml.tpl" | kubectl_apply_if_changed -f -

# --- Certificates ---
# Before the servers: they need a certificate to start, and one naming every configured replica.
kubectl_apply_if_changed -f "$MANIFESTS/arc-runners-rbac.yaml"
sed "s|__IMAGE__|${IMAGE}|g" "$MANIFESTS/cert-rotator.yaml.tpl" | kubectl_apply_if_changed -f -
log "Issuing certificates..."
# A Job started before this deploy holds the previous configuration, and would publish it again if
# it finished after the bootstrap Job. Stopping one is safe: the next run resumes its work.
if ! kubectl delete job -l "app.kubernetes.io/name=$ROTATOR" -n "$NAMESPACE" \
  --cascade=foreground --wait --timeout=120s; then
  die "could not stop the certificate Jobs: kubectl get jobs,pods -n $NAMESPACE -l app.kubernetes.io/name=$ROTATOR"
fi
kubectl create job "$BOOTSTRAP_JOB" --from="cronjob/$ROTATOR" -n "$NAMESPACE"
if ! kubectl wait --for=condition=complete "job/$BOOTSTRAP_JOB" -n "$NAMESPACE" --timeout=330s; then
  die "job/$BOOTSTRAP_JOB did not complete: kubectl logs -n $NAMESPACE job/$BOOTSTRAP_JOB"
fi

# --- Servers ---
log "Applying the servers (${REPLICAS} replicas)..."
sed -e "s|__IMAGE__|${IMAGE}|g" \
  -e "s|__REPLICAS__|${REPLICAS}|g" \
  -e "s|__PVC_SIZE__|${PVC_SIZE}|g" \
  -e "s|__CPU_REQUEST__|${CPU_REQUEST}|g" \
  -e "s|__MEMORY_REQUEST__|${MEMORY_REQUEST}|g" \
  -e "s|__CPU_LIMIT__|${CPU_LIMIT}|g" \
  -e "s|__MEMORY_LIMIT__|${MEMORY_LIMIT}|g" \
  -e "s|__CONFIG_SHA256__|${CONFIG_SHA256}|g" \
  "$MANIFESTS/statefulset.yaml.tpl" | kubectl_apply_if_changed -f -
WANTED_SERVICES=" "
for ((i = 0; i < REPLICAS; i++)); do
  name="git-${REPLICA_LETTERS[i]}"
  WANTED_SERVICES+="service/$name "
  sed -e "s|__REPLICA_NAME__|${name}|g" -e "s|__POD_NAME__|${STATEFULSET}-${i}|g" \
    "$MANIFESTS/replica-service.yaml.tpl" | kubectl_apply_if_changed -f -
done
LIVE_SERVICES=$(kubectl get service -n "$NAMESPACE" -l "$POD_SELECTOR,app.kubernetes.io/component=replica" -o name)
for service in $LIVE_SERVICES; do
  [[ "$WANTED_SERVICES" == *" $service "* ]] || kubectl delete "$service" -n "$NAMESPACE"
done
if ((REPLICAS >= 2)); then
  kubectl_apply_if_changed -f "$MANIFESTS/pdb.yaml.tpl"
else
  kubectl delete pdb "$STATEFULSET" -n "$NAMESPACE" --ignore-not-found
fi

log "Waiting for the rollout, one replica at a time (up to 20 min)..."
if ! kubectl rollout status "statefulset/$STATEFULSET" -n "$NAMESPACE" --timeout=1200s; then
  log "Clients fetch from GitHub while no replica is ready. Check:"
  log "  kubectl get pods -n $NAMESPACE -l $POD_SELECTOR"
  log "  kubectl logs -n $NAMESPACE statefulset/$STATEFULSET"
  die "statefulset/$STATEFULSET did not become ready"
fi
log "Deployed."
