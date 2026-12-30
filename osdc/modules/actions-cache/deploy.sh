#!/usr/bin/env bash
set -euo pipefail
#
# actions-cache module deploy.  Called by: just deploy-module <cluster> actions-cache
# Args: $1=cluster-id  $2=cluster-name  $3=region
#
# Runs after the bucket + fetcher role (deploy-module phase 1, terraform) and the
# namespace, ServiceAccount and NetworkPolicy (phase 2, kustomize). Builds the fetcher
# image into Harbor when its content tag is new, renders the sync scripts ConfigMap the
# arc-runners pods mount, annotates the fetcher ServiceAccount with its IRSA role and
# rolls out the fetcher Deployment.

CLUSTER="$1"
_CNAME="$2" # unused but required by deploy-module interface
REGION="$3"
MODULE_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_ROOT="${OSDC_ROOT:-$(cd "$MODULE_DIR/../.." && pwd)}"
UPSTREAM_ROOT="${OSDC_UPSTREAM:-$REPO_ROOT}"
# shellcheck source=/dev/null
source "$UPSTREAM_ROOT/scripts/mise-activate.sh"
# shellcheck source=/dev/null
source "$UPSTREAM_ROOT/scripts/kubectl-apply.sh"
# shellcheck source=/dev/null
source "$UPSTREAM_ROOT/scripts/harbor-image.sh"
# shellcheck source=/dev/null
source "$UPSTREAM_ROOT/scripts/state-config.sh"
: "${STATE_REGION:?state-config.sh did not export STATE_REGION}"
CFG="$UPSTREAM_ROOT/scripts/cluster-config.py"

NAMESPACE="actions-cache"
RUNNER_NAMESPACE="arc-runners"
DEPLOYMENT="actions-cache-fetcher"
SERVICE_ACCOUNT="actions-cache-fetcher"
SYNC_CONFIGMAP="actions-cache-sync-script"
IMAGE_NAME="osdc/actions-cache-fetcher"
SYNC_SCRIPT="$MODULE_DIR/scripts/python/sync.py"
SPECS_SCRIPT="$MODULE_DIR/scripts/python/fetcher_specs.py"

log() { echo "[actions-cache] $*"; }
die() {
  echo "[actions-cache] ERROR: $*" >&2
  exit 1
}

# --- Cleanup trap ---
PF_PID=""
BUILD_CONTEXT=""
NETRC_FILE=""
IMAGE_TAR=""
cleanup() {
  [[ -n "$PF_PID" ]] && kill "$PF_PID" 2>/dev/null || true
  [[ -n "$BUILD_CONTEXT" ]] && rm -rf "$BUILD_CONTEXT" 2>/dev/null || true
  [[ -n "$NETRC_FILE" ]] && rm -f "$NETRC_FILE" 2>/dev/null || true
  [[ -n "$IMAGE_TAR" ]] && rm -f "$IMAGE_TAR" 2>/dev/null || true
}
trap cleanup EXIT

# --- Preflight ---
# The sync ConfigMap lives in arc-runners, which the arc module creates.
if ! kubectl get namespace "$RUNNER_NAMESPACE" >/dev/null 2>&1; then
  die "namespace $RUNNER_NAMESPACE not found: deploy arc first (just deploy-module $CLUSTER arc)."
fi
for script in "$SYNC_SCRIPT" "$SPECS_SCRIPT"; do
  [[ -f "$script" ]] || die "missing $script"
done

# --- Read actions_cache config ---
DEFAULT_REPOS=$(python3 "$SPECS_SCRIPT" --default-repos "$MODULE_DIR/repos.yaml")
REPOS=$(uv run "$CFG" "$CLUSTER" actions_cache.repos "$DEFAULT_REPOS")
POLL_INTERVAL_SECONDS=$(uv run "$CFG" "$CLUSTER" actions_cache.poll_interval_seconds "30")
RETENTION_HOURS=$(uv run "$CFG" "$CLUSTER" actions_cache.retention_hours "24")
# The values are sed-substituted into a quoted YAML string, so only the characters
# of repo entries and plain integers get through.
[[ "$REPOS" =~ ^[A-Za-z0-9._/:,@*-]+$ ]] \
  || die "actions_cache.repos must list owner/repo:branch, owner/repo:release/*[:N] or owner/repo@<sha>, got '$REPOS'"
[[ "$POLL_INTERVAL_SECONDS" =~ ^[1-9][0-9]*$ ]] \
  || die "actions_cache.poll_interval_seconds must be a positive integer, got '$POLL_INTERVAL_SECONDS'"
[[ "$RETENTION_HOURS" =~ ^[1-9][0-9]*$ ]] \
  || die "actions_cache.retention_hours must be a positive integer, got '$RETENTION_HOURS'"

# --- Read terraform outputs ---
log "Reading terraform outputs..."
BUCKET_CFG=$(uv run "$CFG" "$CLUSTER" state_bucket)
cd "$MODULE_DIR/terraform"
tofu init -reconfigure \
  -backend-config="bucket=${BUCKET_CFG}" \
  -backend-config="key=${CLUSTER}/actions-cache/terraform.tfstate" \
  -backend-config="region=${STATE_REGION}" \
  -backend-config="dynamodb_table=ciforge-terraform-locks" \
  >/dev/null
ROLE_ARN=$(tofu output -raw fetcher_role_arn)
BUCKET=$(tofu output -raw bucket_name)
cd - >/dev/null
log "Bucket: ${BUCKET} (${REGION}); fetcher role: ${ROLE_ARN}"

# --- Fetcher image: build + push to Harbor only when its content tag is new ---
TAG=$(python3 "$MODULE_DIR/scripts/python/image_tag.py" "$MODULE_DIR")
LOCAL_REF="localhost:8081/${IMAGE_NAME}:${TAG}"

HARBOR_ADMIN_PW=$(kubectl get secret harbor-admin-password -n harbor-system \
  -o jsonpath='{.data.password}' | base64 -d)

NETRC_FILE=$(mktemp)
chmod 600 "$NETRC_FILE"
cat >"$NETRC_FILE" <<EOF
machine localhost
login admin
password ${HARBOR_ADMIN_PW}
EOF

kubectl port-forward -n harbor-system svc/harbor 8081:80 &
PF_PID=$!

for i in $(seq 1 30); do
  if curl -s -o /dev/null -w "" "http://localhost:8081/api/v2.0/health" 2>/dev/null; then
    break
  fi
  if [ "$i" -eq 30 ]; then
    die "Harbor port-forward not ready after 30s"
  fi
  sleep 1
done

# Create Harbor project "osdc" if it doesn't exist (409 = already exists)
HTTP_CODE=$(curl -s -o /dev/null -w "%{http_code}" \
  -X POST "http://localhost:8081/api/v2.0/projects" \
  --netrc-file "$NETRC_FILE" \
  -H "Content-Type: application/json" \
  -d '{"project_name":"osdc","public":true}')
if [[ "$HTTP_CODE" == "201" ]]; then
  log "Created Harbor project 'osdc'"
elif [[ "$HTTP_CODE" == "409" ]]; then
  log "Harbor project 'osdc' already exists"
else
  log "Warning: Harbor project creation returned HTTP $HTTP_CODE"
fi

crane auth login localhost:8081 -u admin -p "$HARBOR_ADMIN_PW" --insecure
# The Deployment pins the digest, so rebuilding an existing tag would also restart the fetcher.
IMAGE_RC=0
harbor_image_exists "$LOCAL_REF" || IMAGE_RC=$?
if ((IMAGE_RC == 0)); then
  log "Image ${IMAGE_NAME}:${TAG} already exists — skipping build."
elif ((IMAGE_RC != 1)); then
  die "could not check whether ${IMAGE_NAME}:${TAG} exists in Harbor; not rebuilding it."
else
  log "Building fetcher image (tag: ${TAG})..."
  BUILD_CONTEXT=$(mktemp -d)
  # Exactly the files image_tag.py hashes: the Dockerfile and fetcher*.py, no tests.
  cp "$MODULE_DIR/docker/Dockerfile" "$BUILD_CONTEXT/"
  for src in "$MODULE_DIR/scripts/python/"fetcher*.py; do
    [[ -f "$src" ]] || die "no fetcher*.py in $MODULE_DIR/scripts/python"
    cp "$src" "$BUILD_CONTEXT/"
  done

  docker build --platform linux/amd64 -t "actions-cache-fetcher:${TAG}" "$BUILD_CONTEXT"

  log "Pushing image to Harbor..."
  IMAGE_TAR=$(mktemp)
  docker save "actions-cache-fetcher:${TAG}" -o "$IMAGE_TAR"
  crane push "$IMAGE_TAR" "$LOCAL_REF" --insecure
  rm -f "$IMAGE_TAR"
  IMAGE_TAR=""
fi

DIGEST=$(crane digest "$LOCAL_REF" --insecure)
[[ "$DIGEST" =~ ^sha256:[0-9a-f]{64}$ ]] || die "unexpected digest for ${LOCAL_REF}: '$DIGEST'"

kill "$PF_PID" 2>/dev/null || true
PF_PID=""

IMAGE="harbor:30002/${IMAGE_NAME}:${TAG}@${DIGEST}"
log "Using ${IMAGE}"

# --- Sync scripts ConfigMap (mounted by the arc-runners init container) ---
log "Applying ConfigMap ${SYNC_CONFIGMAP} in ${RUNNER_NAMESPACE}..."
kubectl create configmap "$SYNC_CONFIGMAP" \
  --from-file="sync.py=$SYNC_SCRIPT" \
  --from-file="fetcher_specs.py=$SPECS_SCRIPT" \
  -n "$RUNNER_NAMESPACE" --dry-run=client -o yaml \
  | kubectl label --local -f - osdc.io/module=actions-cache -o yaml \
  | kubectl_apply_if_changed -f -

# --- IRSA annotation, before the Deployment so its first pod gets the role ---
# A failed read falls through to the annotate, which either fixes the
# annotation or fails the deploy with the API's own error.
if ! CURRENT_ROLE_ARN=$(kubectl get sa "$SERVICE_ACCOUNT" -n "$NAMESPACE" \
  -o jsonpath='{.metadata.annotations.eks\.amazonaws\.com/role-arn}'); then
  log "WARNING: could not read the ${SERVICE_ACCOUNT} ServiceAccount; annotating it anyway." >&2
  CURRENT_ROLE_ARN=""
fi
if [[ "$CURRENT_ROLE_ARN" == "$ROLE_ARN" ]]; then
  log "ServiceAccount ${SERVICE_ACCOUNT} already annotated with ${ROLE_ARN}."
else
  kubectl annotate sa "$SERVICE_ACCOUNT" -n "$NAMESPACE" \
    eks.amazonaws.com/role-arn="$ROLE_ARN" --overwrite
fi

# --- Fetcher Deployment + Service ---
log "Applying fetcher Deployment..."
sed -e "s|__IMAGE__|${IMAGE}|g" \
  -e "s|__BUCKET__|${BUCKET}|g" \
  -e "s|__REGION__|${REGION}|g" \
  -e "s|__REPOS__|${REPOS}|g" \
  -e "s|__POLL_INTERVAL_SECONDS__|${POLL_INTERVAL_SECONDS}|g" \
  -e "s|__RETENTION_HOURS__|${RETENTION_HOURS}|g" \
  "$MODULE_DIR/kubernetes/fetcher-deployment.yaml.tpl" \
  | kubectl_apply_if_changed -f -

# The first clone of a large repo, then its first archive, can take several minutes.
log "Waiting for the fetcher to publish every plain branch's archive (up to 15 min)..."
if ! kubectl rollout status "deployment/${DEPLOYMENT}" -n "$NAMESPACE" --timeout=900s; then
  log "Fetcher not ready. Runners keep downloading actions from GitHub meanwhile. Check:"
  log "  kubectl get pods -n $NAMESPACE -l app.kubernetes.io/name=${DEPLOYMENT}"
  log "  kubectl logs -n $NAMESPACE deployment/${DEPLOYMENT}"
  die "deployment/${DEPLOYMENT} did not become ready"
fi

log "Deployed — fetcher serving ${REPOS}."
log "Runner pods pick up the cache once the arc-runners* modules are redeployed."
