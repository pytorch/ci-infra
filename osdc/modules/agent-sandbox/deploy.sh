#!/usr/bin/env bash
set -euo pipefail
#
# agent-sandbox module deploy. Called by: just deploy-module <cluster> agent-sandbox
# Args: $1=cluster-id  $2=cluster-name  $3=region
#
# Deploys the sandbox:
#   1. Builds the task, dispatcher and post-run images and pushes them to the in-cluster
#      Harbor `osdc` project under content-hash tags (skipped if a tag already exists).
#   2. Reads the sigv4-proxy and post-run IRSA role ARNs and the run-record bucket from
#      terraform outputs.
#   3. Applies the upstream agent-sandbox controller and its CRDs (kubernetes/controller).
#   4. Applies the namespace, quota, gvisor RuntimeClass, service accounts, dispatcher
#      RBAC, sigv4-proxy, git-proxy, the dispatcher + Service, the post-run service, the
#      NetworkPolicies and, from defs/ through scripts/generate_sizes.py, one task
#      SandboxTemplate + warm pool per sandbox size and the sandbox-sizes ConfigMap. The
#      image tags, the region, the Bedrock model, both IRSA role ARNs, the cluster id, the
#      run-record bucket, the cluster's API-server ClusterIP, its kube-dns ClusterIP, the
#      sandboxd token digest and the sizes digest are substituted in.
#
# The AWS credentials live on the sigv4-proxy pod (Bedrock) and the sandbox-postrun pod
# (writing run records); task pods hold none. Public repos are
# cloned directly, so the only GitHub credential is the one git-proxy holds, for private
# repos. Task pods are created per request by the dispatcher, so there is no standing
# sandbox Deployment.

CLUSTER="$1"
export CNAME="$2"
export REGION="$3"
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

# --- Cleanup trap (Harbor port-forward + temp files) ---
PF_PID=""
NETRC_FILE=""
IMAGE_TAR=""
BUILD_CONTEXT=""
cleanup() {
  [[ -n "$PF_PID" ]] && { kill "$PF_PID" && wait "$PF_PID"; } 2>/dev/null || true
  [[ -n "$NETRC_FILE" ]] && rm -f "$NETRC_FILE" 2>/dev/null || true
  [[ -n "$IMAGE_TAR" ]] && rm -f "$IMAGE_TAR" 2>/dev/null || true
  [[ -n "$BUILD_CONTEXT" ]] && rm -rf "$BUILD_CONTEXT" 2>/dev/null || true
}
trap cleanup EXIT

NAMESPACE=ai-sandbox
BUCKET_CFG=$(uv run "$CFG" "$CLUSTER" state_bucket)
# Bedrock model for /run. Required: without it the agent clones but every task
# returns errors.bedrock="no model configured".
BEDROCK_DEFAULT_MODEL_ID=$(uv run "$CFG" "$CLUSTER" agent_sandbox.default_model_id "")
if [[ -z "$BEDROCK_DEFAULT_MODEL_ID" ]]; then
  echo "[agent-sandbox] ERROR: agent_sandbox.default_model_id not set for $CLUSTER in clusters.yaml" >&2
  exit 1
fi

# --- Build + push the images (mirrors modules/zombie-cleanup) ---
# Content-hash tag per image over its own inputs, so a code change deploys a new
# immutable tag, an unchanged tree skips the build entirely, and editing one image does
# not re-roll the other. Tests are excluded — they never enter an image, and hashing
# them would rebuild on test-only edits. Every other file counts, not only code: the task
# image also copies pi's lockfile (agent/pi/). In a git checkout only tracked files
# count, so untracked local files (caches, coverage data, node_modules/) cannot change a
# tag; on a clean checkout the set is the one find lists. The build context holds these
# files alone, so an image never contains one its tag does not cover.
IMAGE="harbor:30002/osdc/ci-agent-sandbox"
DISPATCHER_IMAGE_REPO="harbor:30002/osdc/ci-agent-sandbox-dispatcher"
POSTRUN_IMAGE_REPO="harbor:30002/osdc/ci-agent-sandbox-postrun"
MCP_GATEWAY_IMAGE_REPO="harbor:30002/osdc/ci-agent-sandbox-mcp-gateway"
_image_files() {
  local dir="$1" rel
  # Fails outside git, and in a checkout that tracks nothing here (a vendored module).
  if ! git -C "$dir" ls-files --error-unmatch . >/dev/null 2>&1; then
    find "$dir" -type f ! -name 'test_*' ! -name 'conftest.py' ! -path '*/__pycache__/*' ! -path '*/testdata/*' -print0
    return
  fi
  git -C "$dir" ls-files -z | while IFS= read -r -d '' rel; do
    case "${rel##*/}" in test_* | conftest.py) continue ;; *) ;; esac
    case "/$rel" in */__pycache__/* | */testdata/*) continue ;; *) ;; esac
    if [[ -f "$dir/$rel" && ! -L "$dir/$rel" ]]; then
      printf '%s\0' "$dir/$rel"
    fi
  done
}
_hash_dir() { _image_files "$1" | hash_files_content; }
TAG=$(_hash_dir "$MODULE_DIR/agent")
DISPATCHER_TAG=$(_hash_dir "$MODULE_DIR/dispatcher")
POSTRUN_TAG=$(_hash_dir "$MODULE_DIR/postrun")
MCP_GATEWAY_TAG=$(_hash_dir "$MODULE_DIR/mcp-gateway")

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
  if curl -s -o /dev/null "http://localhost:8081/api/v2.0/health" 2>/dev/null; then
    break
  fi
  if [[ "$i" -eq 30 ]]; then
    echo "[agent-sandbox] ERROR: Harbor port-forward not ready after 30s" >&2
    exit 1
  fi
  sleep 1
done

# Nodes pull anonymously through the harbor:30002 mirror, so the project must be public.
HTTP_CODE=$(curl -s -o /dev/null -w "%{http_code}" \
  -X POST "http://localhost:8081/api/v2.0/projects" \
  --netrc-file "$NETRC_FILE" \
  -H "Content-Type: application/json" \
  -d '{"project_name":"osdc","public":true}')
case "$HTTP_CODE" in
  201) echo "[agent-sandbox] Created Harbor project 'osdc'" ;;
  409) : ;; # already exists
  *) echo "[agent-sandbox] Warning: Harbor project creation returned HTTP $HTTP_CODE" ;;
esac

crane auth login localhost:8081 -u admin -p "$HARBOR_ADMIN_PW" --insecure
build_and_push() {
  local name="$1" tag="$2" dir="$3" rc=0 file
  harbor_image_exists "localhost:8081/osdc/${name}:${tag}" || rc=$?
  if [[ $rc -eq 0 ]]; then
    echo "[agent-sandbox] Image osdc/${name}:${tag} already exists — skipping build."
    return 0
  elif [[ $rc -ne 1 ]]; then
    echo "[agent-sandbox] ERROR: could not tell whether osdc/${name}:${tag} is in Harbor; not rebuilding it blind" >&2
    return 1
  fi
  echo "[agent-sandbox] Building ${name} image (tag: ${tag})..."
  # amd64: the ai-sandbox fleet is a single x86 instance type (defs/ai-sandbox.yaml),
  # and the dispatcher runs on the x86 base nodes.
  BUILD_CONTEXT=$(mktemp -d)
  _image_files "$dir" | while IFS= read -r -d '' file; do
    mkdir -p "$BUILD_CONTEXT/$(dirname "${file#"$dir"/}")"
    cp -p "$file" "$BUILD_CONTEXT/${file#"$dir"/}"
  done
  docker build --platform linux/amd64 -t "${name}:${tag}" "$BUILD_CONTEXT"
  rm -rf "$BUILD_CONTEXT"
  BUILD_CONTEXT=""
  echo "[agent-sandbox] Pushing ${name} to Harbor..."
  IMAGE_TAR=$(mktemp)
  docker save "${name}:${tag}" -o "$IMAGE_TAR"
  crane push "$IMAGE_TAR" "localhost:8081/osdc/${name}:${tag}" --insecure
  rm -f "$IMAGE_TAR"
  IMAGE_TAR=""
}
build_and_push ci-agent-sandbox "$TAG" "$MODULE_DIR/agent"
build_and_push ci-agent-sandbox-dispatcher "$DISPATCHER_TAG" "$MODULE_DIR/dispatcher"
build_and_push ci-agent-sandbox-postrun "$POSTRUN_TAG" "$MODULE_DIR/postrun"
build_and_push ci-agent-sandbox-mcp-gateway "$MCP_GATEWAY_TAG" "$MODULE_DIR/mcp-gateway"

# `wait` reaps the job so bash doesn't print "Terminated" into the deploy log.
{ kill "$PF_PID" && wait "$PF_PID"; } 2>/dev/null || true
PF_PID=""
AGENT_IMAGE="${IMAGE}:${TAG}"
DISPATCHER_IMAGE="${DISPATCHER_IMAGE_REPO}:${DISPATCHER_TAG}"
POSTRUN_IMAGE="${POSTRUN_IMAGE_REPO}:${POSTRUN_TAG}"
MCP_GATEWAY_IMAGE="${MCP_GATEWAY_IMAGE_REPO}:${MCP_GATEWAY_TAG}"

# --- Read terraform outputs (the IRSA roles and the run-record bucket) ---
echo "[agent-sandbox] Reading terraform outputs..."
cd "$MODULE_DIR/terraform"
tofu init -reconfigure \
  -backend-config="bucket=${BUCKET_CFG}" \
  -backend-config="key=${CLUSTER}/agent-sandbox/terraform.tfstate" \
  -backend-config="region=${STATE_REGION}" \
  -backend-config="dynamodb_table=ciforge-terraform-locks" \
  >/dev/null 2>&1
SIGV4_ROLE_ARN=$(tofu output -raw sigv4_proxy_role_arn)
POSTRUN_ROLE_ARN=$(tofu output -raw postrun_role_arn)
RUNS_BUCKET=$(tofu output -raw runs_bucket)
RUNS_BUCKET_REGION=$(tofu output -raw runs_bucket_region)
cd - >/dev/null
echo "[agent-sandbox] sigv4-proxy IRSA role: ${SIGV4_ROLE_ARN}"
echo "[agent-sandbox] post-run IRSA role: ${POSTRUN_ROLE_ARN}, run records: s3://${RUNS_BUCKET}/${CLUSTER}/ (${RUNS_BUCKET_REGION})"

# --- API server address for the dispatcher's egress policy ---
# Pods reach the API server through the `kubernetes` Service ClusterIP, so the egress
# rule has to name that address; it differs per cluster and is IPv6 here.
K8S_API_IP=$(kubectl get svc kubernetes -n default -o jsonpath='{.spec.clusterIP}')
if [[ -z "$K8S_API_IP" ]]; then
  echo "[agent-sandbox] ERROR: could not read the kubernetes Service ClusterIP" >&2
  exit 1
fi
if [[ "$K8S_API_IP" == *:* ]]; then
  K8S_API_CIDR="${K8S_API_IP}/128"
else
  K8S_API_CIDR="${K8S_API_IP}/32"
fi

# --- kube-dns address for the git proxy's nginx resolver ---
# nginx resolves its upstream ONCE at startup without a `resolver`, pinning a GitHub IP
# until the pod restarts. The address is the cluster's DNS Service, which differs per
# cluster and is IPv6 here.
KUBE_DNS_IP=$(kubectl get svc kube-dns -n kube-system -o jsonpath='{.spec.clusterIP}')
if [[ -z "$KUBE_DNS_IP" ]]; then
  echo "[agent-sandbox] ERROR: could not read the kube-dns Service ClusterIP" >&2
  exit 1
fi
# nginx needs an IPv6 literal in brackets; an unbracketed one parses as host:port.
#
# The surrounding DOUBLE QUOTES are not decoration. kustomize drops the quotes around
# the `__KUBE_DNS_IP__` placeholder because a bare word needs none, so the substituted
# value lands unquoted — and `value: [fd00::a]` is YAML flow-sequence syntax, which the
# API server rejects with "cannot unmarshal array into ... EnvVar.value of type string".
# Putting the quotes in the replacement is what keeps it a string.
if [[ "$KUBE_DNS_IP" == *:* ]]; then
  KUBE_DNS_RESOLVER="\"[${KUBE_DNS_IP}]\""
else
  KUBE_DNS_RESOLVER="\"${KUBE_DNS_IP}\""
fi

# --- The git proxy's credential ---
# Created out of band: it is a GitHub token and deploy.sh has no business minting one.
# Warn rather than fail, so a cluster that only needs public repos still deploys — but
# warn LOUDLY, because without it git-proxy sits in CreateContainerConfigError and the
# rollout wait below just times out with "timed out waiting for the condition".
if ! kubectl get secret git-proxy-credentials -n "$NAMESPACE" >/dev/null 2>&1; then
  echo "[agent-sandbox] WARNING: secret/git-proxy-credentials is missing. git-proxy will not"
  echo "[agent-sandbox]          start and the rollout wait will time out. Create it with:"
  echo "[agent-sandbox]            TOKEN=<a token with contents:read on the allowlisted repos>"
  echo "[agent-sandbox]            kubectl create secret generic git-proxy-credentials -n ${NAMESPACE} \\"
  printf '%s\n' "[agent-sandbox]              --from-literal=basic-auth=\"\$(printf 'x-access-token:%s' \"\$TOKEN\" | base64 | tr -d '\\n')\""
fi

# --- The sandboxd token ---
# Task pods run sandboxd, which accepts a call only with this bearer token. The pod spec
# gets only its SHA-256 digest (substituted into every size's template); the dispatcher
# reads the token from the Secret and sends it on each call, so a claimed pod does see it:
# task pods are kept apart by sandbox-task-ingress, not by the token alone. Minted here on
# the first deploy — it is internal to this namespace, unlike the GitHub credential.
# Rotate by deleting the Secret and redeploying (unclaimed warm pods keep the old digest
# until they are replaced).
#
# TODO: a token per task pod, as sandboxd's guide recommends, so that one pod's token
# opens no other (raised in pytorch/ci-infra#1178). Not done here because a claim cannot
# change sandboxd's args, and a per-claim digest through claim env would force cold starts.
#
# Only a Secret that is really absent mints a token: --ignore-not-found makes absence an
# empty read, so any other failed read aborts here (set -e) instead of minting a second
# token whose digest would lock the dispatcher out of every new pod. A new token is stored
# before its digest reaches the template, so a deploy that dies in between leaves the two
# agreeing. Whitespace is dropped before hashing, as the dispatcher does before sending it.
SANDBOXD_TOKEN=$(kubectl get secret sandboxd-token -n "$NAMESPACE" --ignore-not-found -o jsonpath='{.data.token}' \
  | base64 -d | tr -d '[:space:]')
if [[ -z "$SANDBOXD_TOKEN" ]]; then
  SANDBOXD_TOKEN=$(head -c 32 /dev/urandom | base64 | tr -d '\n')
  # A first deploy has no namespace yet. From stdin, so the token never appears in a
  # process listing.
  kubectl_apply_if_changed -f "$MODULE_DIR/kubernetes/base/namespace.yaml"
  printf '%s' "$SANDBOXD_TOKEN" | kubectl create secret generic sandboxd-token -n "$NAMESPACE" --from-file=token=/dev/stdin
fi
SANDBOXD_TOKEN_SHA256=$(printf '%s' "$SANDBOXD_TOKEN" | shasum -a 256 | cut -d' ' -f1)
SANDBOXD_TOKEN=""

# --- The post-run token ---
# The bearer token the dispatcher presents to sandbox-postrun, which writes to the
# run-record bucket under this cluster's prefix. Separate from the sandboxd token because
# task pods see that one. Minted on the first deploy, only when the Secret is absent; a
# failed read mints one whose `create` then fails on the existing Secret, so a token is
# never replaced by accident. Rotate by deleting it and redeploying: both pods read the
# mounted file per request, and hand-offs may be refused until the kubelet has synced both.
if [[ -z "$(kubectl get secret postrun-token -n "$NAMESPACE" --ignore-not-found -o name)" ]]; then
  kubectl_apply_if_changed -f "$MODULE_DIR/kubernetes/base/namespace.yaml"
  head -c 32 /dev/urandom | base64 | tr -d '\n' \
    | kubectl create secret generic postrun-token -n "$NAMESPACE" --from-file=token=/dev/stdin
fi

# --- The key MCP grants are signed with ---
# The dispatcher signs each MCP-granted task's grant with it and the gateway verifies it
# (mcp-gateway/gateway_grants.py); nothing else mounts it. Minted on the first deploy like
# postrun-token, never replaced by accident. To rotate, in three steps, because the
# dispatcher and gateway pods see a changed Secret at different times (up to a minute or
# two): (1) add the new key as `previous-key`, so every gateway accepts it before anything
# signs with it; (2) once mounted everywhere, swap them: the new key as `key`, the old as
# `previous-key`; (3) after the longest task plus its grace (TASK_DEADLINE_S +
# CLAIM_GRACE_S, about 36 minutes), when no grant signed with the old key can be live,
# remove `previous-key`.
if [[ -z "$(kubectl get secret mcp-grant-key -n "$NAMESPACE" --ignore-not-found -o name)" ]]; then
  kubectl_apply_if_changed -f "$MODULE_DIR/kubernetes/base/namespace.yaml"
  head -c 32 /dev/urandom | base64 | tr -d '\n' \
    | kubectl create secret generic mcp-grant-key -n "$NAMESPACE" --from-file=key=/dev/stdin
fi

# --- The token the ClickHouse MCP server requires of its callers ---
# The server's HTTP mode does not start without one (clickhouse-mcp-server.yaml). Minted on
# the first deploy like mcp-grant-key, never replaced by accident; to rotate, replace it
# and restart the server. The gateway rereads the token on every call but the server only
# when it starts, so ClickHouse calls fail until the restart finishes: rotate when no
# task granted clickhouse is running.
if [[ -z "$(kubectl get secret clickhouse-mcp-token -n "$NAMESPACE" --ignore-not-found -o name)" ]]; then
  kubectl_apply_if_changed -f "$MODULE_DIR/kubernetes/base/namespace.yaml"
  head -c 32 /dev/urandom | base64 | tr -d '\n' \
    | kubectl create secret generic clickhouse-mcp-token -n "$NAMESPACE" --from-file=token=/dev/stdin
fi

# --- The ClickHouse user for the ClickHouse MCP server ---
# Created out of band, from clickhouse/README.md. The server reads it optionally, so a
# cluster without it still deploys; its queries then fail.
if ! kubectl get secret clickhouse-mcp-server -n "$NAMESPACE" >/dev/null 2>&1; then
  echo "[agent-sandbox] WARNING: secret/clickhouse-mcp-server is missing; the ClickHouse MCP server"
  echo "[agent-sandbox]          cannot query ClickHouse. Create it with:"
  echo "[agent-sandbox]            kubectl create secret generic clickhouse-mcp-server -n ${NAMESPACE} \\"
  echo "[agent-sandbox]              --from-literal=host=<ClickHouse host> --from-literal=password=<agent_sandbox_mcp's password>"
  echo "[agent-sandbox]          then restart the server, which reads it only when it starts:"
  echo "[agent-sandbox]            kubectl rollout restart deployment/clickhouse-mcp-server -n ${NAMESPACE}"
fi

# --- The Grafana MCP servers' caller tokens and account tokens ---
# One server per datasource group of grafana/groups.yaml. Each takes calls only with its
# caller token, minted here like clickhouse-mcp-token (to rotate, replace it and restart the
# server). Its account token is minted by an admin (grafana/README.md) and read optionally,
# so a cluster without it still deploys; its calls then fail.
GRAFANA_GROUPS=(metrics osdc-logs)
for group in "${GRAFANA_GROUPS[@]}"; do
  if [[ -z "$(kubectl get secret "grafana-${group}-mcp-token" -n "$NAMESPACE" --ignore-not-found -o name)" ]]; then
    kubectl_apply_if_changed -f "$MODULE_DIR/kubernetes/base/namespace.yaml"
    head -c 32 /dev/urandom | base64 | tr -d '\n' \
      | kubectl create secret generic "grafana-${group}-mcp-token" -n "$NAMESPACE" --from-file=token=/dev/stdin
  fi
  if ! kubectl get secret "grafana-${group}-token" -n "$NAMESPACE" >/dev/null 2>&1; then
    echo "[agent-sandbox] WARNING: secret/grafana-${group}-token is missing; the Grafana ${group} MCP server"
    echo "[agent-sandbox]          cannot reach Grafana. Mint it with grafana/service_accounts.py --mint ${group}"
    echo "[agent-sandbox]          --context <this cluster's context> (grafana/README.md), then restart the server,"
    echo "[agent-sandbox]          which reads it only when it starts:"
    echo "[agent-sandbox]            kubectl rollout restart deployment/grafana-${group}-mcp-server -n ${NAMESPACE}"
  fi
done

# --- The GitHub App for the MCP gateway's github service ---
# Created out of band: it is a GitHub credential, which deploy.sh has no business minting.
# The gateway mounts it optionally, so a cluster without it still deploys; tasks granted
# github then fail their check with "GitHub App credential not configured".
if ! kubectl get secret mcp-gateway-github-app -n "$NAMESPACE" >/dev/null 2>&1; then
  echo "[agent-sandbox] WARNING: secret/mcp-gateway-github-app is missing; tasks granted the github"
  echo "[agent-sandbox]          MCP service will fail their check. Create it with:"
  echo "[agent-sandbox]            kubectl create secret generic mcp-gateway-github-app -n ${NAMESPACE} \\"
  echo "[agent-sandbox]              --from-literal=app-id=<App ID> --from-file=private-key=<the App's .pem>"
fi

# Hash the rendered nginx template BEFORE applying, so the restart below can tell a real
# config change from a no-op deploy. On the FIRST deploy to a cluster the ConfigMap does
# not exist yet: --ignore-not-found makes that an empty read, hashed as `absent`, which
# differs from the post-apply hash, so the first deploy restarts. Any other failed read
# returns non-zero rather than a hash: a guessed hash would restart git-proxy for nothing.
# Failing here is safe, since nothing has been applied yet.
git_proxy_config_hash() {
  local doc
  doc=$(kubectl get configmap git-proxy-config -n "$NAMESPACE" --ignore-not-found \
    -o jsonpath='{.metadata.name}{"\n"}{.data.default\.conf\.template}') || return
  printf '%s' "${doc:-absent}" | shasum -a 256 | cut -d' ' -f1
}
if ! GIT_PROXY_CONFIG_HASH_BEFORE=$(git_proxy_config_hash); then
  echo "[agent-sandbox] ERROR: could not read configmap/git-proxy-config; nothing applied yet, re-run the deploy" >&2
  exit 1
fi

# The image the key refresher runs before the apply; empty when absent or unreadable, and
# the signing keys are then refreshed below.
JWKS_IMAGE_BEFORE=$(kubectl get cronjob jwks-refresher -n "$NAMESPACE" --ignore-not-found \
  -o jsonpath='{.spec.jobTemplate.spec.template.spec.containers[0].image}') || JWKS_IMAGE_BEFORE=""

# --- The agent-sandbox controller, before anything that uses its CRDs ---
echo "[agent-sandbox] Applying the agent-sandbox controller..."
# Bootstrap only. Applying a default on every deploy would reopen a drained cluster.
kubectl_apply_if_changed -f "$MODULE_DIR/kubernetes/base/namespace.yaml"
drain=$(kubectl -n "$NAMESPACE" get configmap sandbox-drain --ignore-not-found -o name)
if [[ -z "$drain" ]]; then
  # shellcheck source=../../scripts/sandbox-bootstrap.sh
  source "$UPSTREAM_ROOT/scripts/sandbox-bootstrap.sh"
  require_sandbox_bootstrap
  kubectl -n "$NAMESPACE" create configmap sandbox-drain --from-literal=state=normal:initial
fi

kubectl_apply_if_changed -k "$MODULE_DIR/kubernetes/controller/"
kubectl wait --for=condition=Established --timeout=2m \
  crd/sandboxes.agents.x-k8s.io \
  crd/sandboxtemplates.extensions.agents.x-k8s.io \
  crd/sandboxclaims.extensions.agents.x-k8s.io \
  crd/sandboxwarmpools.extensions.agents.x-k8s.io

# --- Sandbox sizes: defs/ -> generated/ (one template + warm pool per size) ---
# Fails the deploy on a def that is malformed or does not fit its fleet. Applied with the
# base below rather than through kustomize, like the arc-runners and nodepools generated/
# output, so kubernetes/base stays buildable on its own (lint renders it).
echo "[agent-sandbox] Generating sandbox sizes from defs/..."
uv run "$MODULE_DIR/scripts/generate_sizes.py"
SIZES_SHA256=$(shasum -a 256 "$MODULE_DIR/generated/sizes.json" | cut -d' ' -f1)

# --- Apply manifests (substitute both images, region, model, role ARN, API CIDR, DNS) ---
echo "[agent-sandbox] Applying base manifests (task image: ${AGENT_IMAGE}, dispatcher: ${DISPATCHER_IMAGE}, default model: ${BEDROCK_DEFAULT_MODEL_ID})..."
{
  kubectl kustomize "$MODULE_DIR/kubernetes/base/"
  echo "---"
  cat "$MODULE_DIR/generated/sandbox-sizes.yaml"
} \
  | sed -e "s|__AGENT_IMAGE__|${AGENT_IMAGE}|g" \
    -e "s|__DISPATCHER_IMAGE__|${DISPATCHER_IMAGE}|g" \
    -e "s|__AWS_REGION__|${REGION}|g" \
    -e "s|__BEDROCK_DEFAULT_MODEL_ID__|${BEDROCK_DEFAULT_MODEL_ID}|g" \
    -e "s|__SIGV4_ROLE_ARN__|${SIGV4_ROLE_ARN}|g" \
    -e "s|__K8S_API_CIDR__|${K8S_API_CIDR}|g" \
    -e "s|__KUBE_DNS_IP__|${KUBE_DNS_RESOLVER}|g" \
    -e "s|__SANDBOXD_TOKEN_SHA256__|${SANDBOXD_TOKEN_SHA256}|g" \
    -e "s|__SIZES_SHA256__|${SIZES_SHA256}|g" \
    -e "s|__POSTRUN_IMAGE__|${POSTRUN_IMAGE}|g" \
    -e "s|__MCP_GATEWAY_IMAGE__|${MCP_GATEWAY_IMAGE}|g" \
    -e "s|__POSTRUN_ROLE_ARN__|${POSTRUN_ROLE_ARN}|g" \
    -e "s|__CLUSTER_ID__|${CLUSTER}|g" \
    -e "s|__RUNS_BUCKET__|${RUNS_BUCKET}|g" \
    -e "s|__RUNS_BUCKET_REGION__|${RUNS_BUCKET_REGION}|g" \
  | kubectl_apply_if_changed -f -

# Roll git-proxy ONLY when its config actually changed — and right here, before any step
# that can fail the deploy: a restart skipped by a later failure is never retried, since
# a re-run reads the already-applied config as unchanged. git-proxy-config is a plain
# resource, not a configMapGenerator, so it carries no content hash and an allowlist or
# TLS edit leaves the pod template identical — nginx renders the template once at start
# and never re-reads it, so without a restart the ConfigMap applies cleanly, rollout
# status returns immediately, and the running pods keep the old config.
#
# Conditional rather than unconditional: an unconditional restart costs ~90-120s of
# rollout on every deploy of this module, almost always for a config nobody touched.
# The hash is of the rendered template, so a substituted kube-dns address counts as a
# change too.
GIT_PROXY_RESTART_FAILED=""
if ! GIT_PROXY_CONFIG_HASH=$(git_proxy_config_hash); then
  GIT_PROXY_RESTART_FAILED="configmap/git-proxy-config could not be read after the apply, so whether git-proxy needs a restart is unknown; if this deploy changed its config, run \`kubectl rollout restart deployment/git-proxy -n ${NAMESPACE}\` — a re-run of this deploy will not, because it sees the config as unchanged."
  echo "[agent-sandbox] ERROR: ${GIT_PROXY_RESTART_FAILED} (the deploy continues its other steps, then fails)" >&2
elif [[ "$GIT_PROXY_CONFIG_HASH" != "$GIT_PROXY_CONFIG_HASH_BEFORE" ]]; then
  echo "[agent-sandbox] git-proxy config changed — restarting it to pick up the new template"
  # Guarded like the key fetch: a failed restart is recorded and fails the deploy at the
  # end, so it cannot cut short the key fetch, the prune and the IRSA revocation below.
  if ! kubectl rollout restart deployment/git-proxy -n "$NAMESPACE"; then
    GIT_PROXY_RESTART_FAILED="git-proxy config changed but the restart failed, so the running pods keep the old config; run \`kubectl rollout restart deployment/git-proxy -n ${NAMESPACE}\` — a re-run of this deploy will not, because it sees the config as unchanged."
    echo "[agent-sandbox] ERROR: ${GIT_PROXY_RESTART_FAILED} (the deploy continues its other steps, then fails)" >&2
  fi
else
  echo "[agent-sandbox] git-proxy config unchanged — no restart"
fi

# --- Populate the OIDC signing keys now, not at the CronJob's next tick ---
# The ConfigMap carries no keys until a refresh runs, so until this succeeds the
# dispatcher refuses every authenticated request. The CronJob is every 6 hours, which is
# the wrong amount of time to wait after a first deploy. Named per run so repeated
# deploys do not collide. Skipped when oidc-jwks already holds a set the dispatcher loads
# with at least 12h left: the CronJob keeps a healthy set at 18-24h, so less means it
# missed a tick and a refresh is due. Never skipped when this deploy changes the image the
# refresher runs: a broken refresher would otherwise show only once the keys expire.
# JWKS_FORCE_REFRESH=1 always refreshes.
#
# A failed fetch is fatal only when the ConfigMap holds no keys yet (a first deploy):
# with REQUIRE_AUTH on, the dispatcher then answers 401 to every call until some later
# refresh lands, up to 6 hours, and a deploy that reports success in that state is lying.
# On a cluster that already has keys, the old set stays mounted (the dispatcher accepts it
# for 24h from its fetch) and the CronJob retries, so a failure only warns — after checking
# that set is one the dispatcher would still accept for another hour, past the rollout
# waits below (up to 15 min). Both kubectl steps are guarded so that decision is made here
# rather than by `set -e`.
#
# This Job is owned by NOBODY: the CronJob's successfulJobsHistoryLimit only reaps Jobs
# the CronJob itself created, so without the delete below every deploy would leave a Job
# and its Pod in the namespace for good. A ttlSecondsAfterFinished on the CronJob's
# jobTemplate would ride along here and be tidier, but it would also override those
# history limits for the scheduled Jobs — kube-linter rejects exactly that. Deleting only
# on SUCCESS is the better trade anyway: a Job that did not complete is the one whose logs
# you want. Residual: a deploy interrupted between create and delete leaks one Job.
JWKS_CHECK=(uv run --project "$UPSTREAM_ROOT" "$MODULE_DIR/scripts/jwks_check.py")
jwks_failure=""
# The Job's own limit is activeDeadlineSeconds 300 (kubernetes/base/oidc.yaml), retries
# included, so wait past it: a shorter wait could fail a first deploy whose fetch, slowed
# by a cold image pull, completes a minute later.
JWKS_WAIT_S=330
# A key problem does not stop the script where it is found: the prune and IRSA-revocation
# steps below must still run. It is recorded here and fails the deploy at the end.
JWKS_FATAL=""
jwks_refresh="yes"
if [[ "${JWKS_FORCE_REFRESH:-}" == "1" ]]; then
  echo "[agent-sandbox] JWKS_FORCE_REFRESH set; refreshing the signing keys."
elif [[ "$JWKS_IMAGE_BEFORE" != "$DISPATCHER_IMAGE" ]]; then
  echo "[agent-sandbox] The key refresher's image changed; refreshing the signing keys with the new one."
elif ! current_keys=$(kubectl get configmap oidc-jwks -n "$NAMESPACE" -o jsonpath='{.data.jwks\.json}'); then
  echo "[agent-sandbox] oidc-jwks could not be read; refreshing the signing keys."
elif keys_left=$(printf '%s' "$current_keys" | "${JWKS_CHECK[@]}" --min-left-seconds 43200 --require-pyjwt); then
  jwks_refresh=""
  echo "[agent-sandbox] OIDC signing keys in oidc-jwks are good for about ${keys_left} more — no refresh Job."
else
  echo "[agent-sandbox] OIDC signing keys in oidc-jwks need a refresh (${keys_left:-check failed})."
fi
if [[ -n "$jwks_refresh" ]]; then
  JWKS_JOB="jwks-refresher-deploy-$(date +%s)"
  echo "[agent-sandbox] Fetching OIDC signing keys (${JWKS_JOB})..."
  if kubectl create job "$JWKS_JOB" --from=cronjob/jwks-refresher -n "$NAMESPACE"; then
    if kubectl wait --for=condition=complete "job/$JWKS_JOB" -n "$NAMESPACE" --timeout="${JWKS_WAIT_S}s"; then
      kubectl delete job "$JWKS_JOB" -n "$NAMESPACE" --ignore-not-found
    else
      jwks_failure="${JWKS_JOB} did not complete in ${JWKS_WAIT_S}s (kept for inspection; check its logs)"
    fi
  else
    jwks_failure="could not start ${JWKS_JOB}"
  fi
fi
if [[ -n "$jwks_failure" ]]; then
  # A failed read is not "no keys": it fails the deploy with its own message.
  # key_state says what is known about the keys, for the rollback warning below.
  key_state=""
  if ! existing_keys=$(kubectl get configmap oidc-jwks -n "$NAMESPACE" -o jsonpath='{.data.jwks\.json}'); then
    key_state="oidc-jwks could not be read, so whether calls with a token are accepted is unknown"
    JWKS_FATAL="${jwks_failure}, and oidc-jwks could not be read to tell whether signing keys are present."
  elif [[ -z "$existing_keys" ]]; then
    key_state="oidc-jwks holds no signing keys, so calls with a token get 401 until a refresh lands"
    JWKS_FATAL="${jwks_failure}, and oidc-jwks holds no signing keys yet, so the dispatcher refuses every /run and /status call. Fix the fetch and re-run the deploy."
  # Present is not usable: the dispatcher also refuses a malformed document, an empty key
  # set and keys older than 24h (dispatcher/oidc.py). Same checks here, so the warning
  # below is only printed when the old set really is still accepted.
  elif ! keys_left=$(printf '%s' "$existing_keys" | "${JWKS_CHECK[@]}" --min-left-seconds 3600); then
    key_state="the signing keys in oidc-jwks will not carry this deploy (${keys_left}), so calls with a token are refused once they go stale or if they are malformed"
    JWKS_FATAL="${jwks_failure}, and the signing keys in oidc-jwks cannot carry this deploy (${keys_left}): the dispatcher refuses every call once they are stale or if they are malformed. Fix the fetch and re-run the deploy."
  else
    echo "[agent-sandbox] Warning: ${jwks_failure}. The previous signing keys stay in use for about ${keys_left} more; the CronJob retries every 6h."
  fi
  # A rollback deploy (REQUIRE_AUTH "false") still serves callers that send no token, so
  # missing keys refuse only the ones that do: a warning, not a failed deploy. Read from
  # the Deployment just applied; a failed read keeps the failure.
  if [[ -n "$JWKS_FATAL" ]]; then
    require_auth=$(kubectl get deployment sandbox-dispatcher -n "$NAMESPACE" \
      -o jsonpath='{.spec.template.spec.containers[0].env[?(@.name=="REQUIRE_AUTH")].value}') || require_auth="unknown"
    if [[ "$require_auth" == "false" ]]; then
      echo "[agent-sandbox] Warning: ${jwks_failure}, and ${key_state}. REQUIRE_AUTH is false, so calls without a token still work."
      JWKS_FATAL=""
    else
      echo "[agent-sandbox] ERROR: ${JWKS_FATAL} (the deploy continues its cleanup steps, then fails)" >&2
    fi
  fi
fi

# --- Prune objects earlier designs left behind (idempotent) ---
# `kubectl apply` never deletes what the manifests stop containing, so anything dropped
# from kubernetes/base/ keeps running until it is deleted by name. This has already bitten
# once: a Service removed from the manifests survived for two weeks and kept the smoke
# tests green on the one cluster that had it.
#
#   default-deny-ingress   — the IRSA design's deny-all, replaced by `default-deny`.
#   sandbox-agent (Deploy) — the warm serial worker, replaced by one pod per request.
#                            The Service of the same name stays: it now points at the
#                            dispatcher, so callers keep their address.
#   sandbox-agent-egress   — the warm worker's egress, replaced by sandbox-task-egress.
#   jwks-refresh (CronJob) — renamed to jwks-refresher, matching its ServiceAccount and
#                            the rest of its objects. Listed rather than assumed absent:
#                            if any cluster ever applied the old name, `apply` leaves it
#                            running and two CronJobs race for the same ConfigMap.
#   agent-sandbox-task-jobs (policy + binding) — the per-request Job design's admission
#                            policy, replaced by agent-sandbox-task-pods and -claims. The
#                            Pod binding is renamed in place by the apply above, so this
#                            runs after it.
#   (sandbox-task, the single warm pool + template before sandbox sizes, is deleted
#   further down, once the dispatcher has rolled out: until then old replicas still
#   claim from it.)
kubectl delete networkpolicy default-deny-ingress -n "$NAMESPACE" --ignore-not-found
kubectl delete networkpolicy sandbox-agent-egress -n "$NAMESPACE" --ignore-not-found
kubectl delete deployment sandbox-agent -n "$NAMESPACE" --ignore-not-found
kubectl delete cronjob jwks-refresh -n "$NAMESPACE" --ignore-not-found
kubectl delete validatingadmissionpolicybinding agent-sandbox-task-jobs --ignore-not-found
kubectl delete validatingadmissionpolicy agent-sandbox-task-jobs --ignore-not-found

# --- Revoke the sandbox's own AWS identity (idempotent) ---
# A cluster deployed before the proxies existed has an IRSA role annotated on the
# sandbox-agent SA. `kubectl apply` won't remove an annotation it no longer sets, so
# every task pod created with that SA would get an injected web-identity token and the
# whole point of the proxy would be silently lost. No restart to force: task pods are
# created per request and pick up the SA as it stands when the pod is admitted.
if kubectl get sa sandbox-agent -n "$NAMESPACE" \
  -o jsonpath='{.metadata.annotations.eks\.amazonaws\.com/role-arn}' 2>/dev/null | grep -q .; then
  echo "[agent-sandbox] Removing the stale IRSA role from the sandbox-agent SA..."
  kubectl annotate sa sandbox-agent -n "$NAMESPACE" eks.amazonaws.com/role-arn- >/dev/null
fi

# The sigv4-proxy SA carries its IRSA role from the manifest (substituted above), so
# there is nothing to annotate and no restart to force: the webhook injects the token
# when the pod is admitted, and a token-less proxy window cannot open.

# Not `|| true`: these are the only commands that verify the deploy worked, and the step
# above them removes a credential. A crash-looping new pod leaves the old one serving,
# and swallowing the failure tells the operator it succeeded. There is no task rollout to
# wait for — task pods only exist while a request is in flight.
echo "[agent-sandbox] Waiting for rollouts..."
kubectl rollout status deployment/agent-sandbox-controller -n agent-sandbox-system --timeout=5m
kubectl rollout status deployment/sigv4-proxy -n "$NAMESPACE" --timeout=5m
# git-proxy too, and this is also what catches an absent git-proxy-credentials Secret:
# the pod would otherwise sit in CreateContainerConfigError behind a green deploy, and
# the first symptom would be a private clone failing inside a task.
kubectl rollout status deployment/git-proxy -n "$NAMESPACE" --timeout=5m
kubectl rollout status deployment/sandbox-dispatcher -n "$NAMESPACE" --timeout=10m
kubectl rollout status deployment/sandbox-postrun -n "$NAMESPACE" --timeout=5m
kubectl rollout status deployment/github-mcp-server -n "$NAMESPACE" --timeout=5m
kubectl rollout status deployment/clickhouse-mcp-server -n "$NAMESPACE" --timeout=5m
for group in "${GRAFANA_GROUPS[@]}"; do
  kubectl rollout status "deployment/grafana-${group}-mcp-server" -n "$NAMESPACE" --timeout=5m
done
kubectl rollout status deployment/mcp-gateway -n "$NAMESPACE" --timeout=5m

# The single warm pool + template from before sandbox sizes, replaced by one
# sandbox-<size> pair per def. Only now: every dispatcher replica claims from the new
# pools, and a claim already running keeps its Sandbox without the template.
kubectl delete sandboxwarmpool sandbox-task -n "$NAMESPACE" --ignore-not-found
kubectl delete sandboxtemplate sandbox-task -n "$NAMESPACE" --ignore-not-found

# A signing-key problem recorded above fails the deploy only here, after every step that
# changes the cluster: exiting before the git-proxy restart left a config change in this
# deploy unapplied, and the re-run then read that config as unchanged and never restarted.
if [[ -n "$GIT_PROXY_RESTART_FAILED" ]]; then
  echo "[agent-sandbox] ERROR: ${GIT_PROXY_RESTART_FAILED}" >&2
fi
if [[ -n "$JWKS_FATAL" ]]; then
  echo "[agent-sandbox] ERROR: ${JWKS_FATAL}" >&2
fi
if [[ -n "$GIT_PROXY_RESTART_FAILED$JWKS_FATAL" ]]; then
  exit 1
fi

echo "[agent-sandbox] Deployed. The sandbox is callable from arc-runners like buildkitd,"
echo "by a job presenting its GitHub OIDC token under a capability manifest; each call runs"
echo "in its own gVisor pod, up to the namespace quota. See the module README (Use it) or"
echo "the composite action in action/."
