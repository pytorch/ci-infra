#!/usr/bin/env bash
set -euo pipefail
#
# HF cache module deploy.  Called by: just deploy-module <cluster> hf-cache
# Args: $1=cluster-id  $2=cluster-name  $3=region
#
# Deploys the hf-cache namespace + ServiceAccount (kustomize), annotates the SA
# with the IRSA role, and rolls out the rclone mount DaemonSet. The per-cluster
# bucket + role are provisioned by terraform (deploy-module phase 1).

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
source "$UPSTREAM_ROOT/scripts/state-config.sh"
: "${STATE_REGION:?state-config.sh did not export STATE_REGION}"
CFG="$UPSTREAM_ROOT/scripts/cluster-config.py"

# --- Read hf_cache config ---
NAMESPACE=$(uv run "$CFG" "$CLUSTER" hf_cache.namespace hf-cache)
RCLONE_IMAGE=$(uv run "$CFG" "$CLUSTER" hf_cache.rclone_image "rclone/rclone:1.69.1")
# amazonlinux:2023 has python3 and pulls reliably at warmup.
TAINT_REMOVER_IMAGE=$(uv run "$CFG" "$CLUSTER" hf_cache.taint_remover_image \
  "public.ecr.aws/amazonlinux/amazonlinux:2023")
VFS_CACHE_MAX_SIZE=$(uv run "$CFG" "$CLUSTER" hf_cache.vfs_cache_max_size "75%")
# Per-socket TCP receive-buffer ceiling for the rclone pod netns; socket memory is what
# OOM-kills the mount (see mount-daemonset.yaml.tpl). 512Ki x ~280 conns keeps sock well
# inside the smallest tier; intra-region S3 BDP needs far less.
TCP_RMEM_MAX=$(uv run "$CFG" "$CLUSTER" hf_cache.tcp_rmem_max "524288")
# rclone RSS scales with job concurrency ~ GPU count, so memory is tiered by
# instance-gpu-count and reserved (request == limit). One DaemonSet per tier; the
# affinity keeps them exclusive. Fields:
#   <ds-name> <affinity-op> <gpu-count-csv> <memory> <buffer-size>
# The "hf-cache-mount" NotIn catch-all covers CPU + any unclassified count, so every
# node that gets the startup taint gets a mount to clear it. Agent sandbox nodes get
# neither (see SANDBOX_FLEET below).
# <buffer-size> is rclone's per-open-file read-ahead; rclone RAM ~= buffer-size x
# concurrent open files. The two tight tiers run 0 (read-ahead off; reads served from
# the vfs-cache-mode full on-disk cache): the packed CPU catch-all (48xl/metal, many
# runner pods on one mount) and the 640Mi 1-GPU tier, where even 1M x ~146 shards
# (~146MB) eats headroom rclone's heap/metadata needs. (1-GPU is 640Mi not 1Gi: 1Gi
# strands the a10g/l4/t4 runners on the 8xl 1-GPU nodes; 640Mi still fits per
# analyze_node_utilization.) The roomier multi-GPU tiers (1-4Gi) keep 4M for prefetch.
# FOLLOW-UP: the GPU-only PR drops CPU (nvidia.com/gpu nodeSelector); then collapse the
# first two rows into "hf-cache-mount NotIn 2,4,8 640Mi" (1-GPU + rest, both 640Mi).
MOUNT_TIERS=(
  "hf-cache-mount NotIn 1,2,4,8 640Mi 0"
  "hf-cache-mount-gpu1 In 1 640Mi 0"
  "hf-cache-mount-gpu2 In 2 1Gi 4M"
  "hf-cache-mount-gpu4 In 4 2Gi 4M"
  "hf-cache-mount-gpu8 In 8 4Gi 4M"
)
BUCKET_CFG=$(uv run "$CFG" "$CLUSTER" state_bucket)
# Bucket is in the cluster's region, so rclone's S3 region is the cluster region.
BUCKET_REGION="$REGION"

# --- Read terraform outputs ---
echo "[hf-cache] Reading terraform outputs..."
cd "$MODULE_DIR/terraform"
tofu init -reconfigure \
  -backend-config="bucket=${BUCKET_CFG}" \
  -backend-config="key=${CLUSTER}/hf-cache/terraform.tfstate" \
  -backend-config="region=${STATE_REGION}" \
  -backend-config="dynamodb_table=ciforge-terraform-locks" \
  >/dev/null 2>&1
ROLE_ARN=$(tofu output -raw role_arn)
BUCKET=$(tofu output -raw hf_cache_bucket)
cd - >/dev/null
echo "[hf-cache] Bucket: ${BUCKET} (${BUCKET_REGION}); role: ${ROLE_ARN}"

# --- Namespace + ServiceAccount + RBAC, IRSA annotation ---
echo "[hf-cache] Applying base resources..."
kubectl_apply_if_changed -k "$MODULE_DIR/kubernetes/"
kubectl annotate sa hf-cache-mount -n "$NAMESPACE" \
  eks.amazonaws.com/role-arn="$ROLE_ARN" --overwrite

# --- taint-remover library ConfigMap ---
# ConfigMaps are namespaced, so render the shared base taint_remover.py into this
# namespace for the taint-remover sidecar.
echo "[hf-cache] Rendering node-taint-remover-lib ConfigMap..."
TAINT_LIB="$UPSTREAM_ROOT/base/kubernetes/node-taint-remover/lib/taint_remover.py"
[[ -f "$TAINT_LIB" ]] || {
  echo "[hf-cache] ERROR: missing $TAINT_LIB" >&2
  exit 1
}
kubectl create configmap node-taint-remover-lib \
  --from-file="taint_remover.py=$TAINT_LIB" \
  -n "$NAMESPACE" --dry-run=client -o yaml \
  | kubectl_apply_if_changed -f -

# Agent sandbox nodes never mount the cache, and their nodepool skips the startup taint,
# so the mount skips them. The node-fleet term is rendered only on clusters that run the
# sandbox fleet: anywhere else it would change the pod template, and so restart every
# mount, for nothing.
if uv run "$CFG" "$CLUSTER" modules | grep -qx nodepools-agent-sandbox; then
  SANDBOX_FLEET=(-e '/__SANDBOX_FLEET_BEGIN__/d' -e '/__SANDBOX_FLEET_END__/d')
else
  SANDBOX_FLEET=(-e '/__SANDBOX_FLEET_BEGIN__/,/__SANDBOX_FLEET_END__/d')
fi

# ARC runner-pod nodes (the c7i-runner fleet) never mount the cache, and generate_nodepools.py
# no longer gives their nodepools the startup taint, so the mount skips them too. But this
# module deploys before nodepools (clusters.yaml order): stopping the mount there while the
# live c7i-runner NodePools still carry the taint would leave every new runner node with a
# taint nothing removes, and no runner pod could schedule. So the node-fleet term is
# rendered only once no live c7i-runner NodePool carries node-init.osdc.io/hf-cache — on an
# upgrade that is the deploy after nodepools has rolled out; on a fresh cluster (no
# NodePools yet) it is the first one. If the NodePools can't be read, keep the mount there.
RUNNER_FLEET_TAINTED=$(
  kubectl get nodepools.karpenter.sh \
    -o jsonpath='{range .items[*]}{.spec.template.metadata.labels.node-fleet}{" "}{.spec.template.spec.startupTaints[*].key}{"\n"}{end}' \
    2>/dev/null \
    | awk '$1 == "c7i-runner" && / node-init\.osdc\.io\/hf-cache( |$)/ { n++ } END { print n + 0 }'
) || RUNNER_FLEET_TAINTED=unknown
if [ "$RUNNER_FLEET_TAINTED" != 0 ]; then
  echo "[hf-cache] c7i-runner NodePools still carry the hf-cache taint (or are unreadable: $RUNNER_FLEET_TAINTED); keeping the mount on runner-pod nodes until a later deploy"
  RUNNER_FLEET=(-e '/__RUNNER_FLEET_BEGIN__/,/__RUNNER_FLEET_END__/d')
else
  RUNNER_FLEET=(-e '/__RUNNER_FLEET_BEGIN__/d' -e '/__RUNNER_FLEET_END__/d')
fi

# --- Render + apply the mount DaemonSets (one per GPU-count tier) ---
render_mount_ds() {
  # $1 = DaemonSet name, $2 = affinity operator, $3 = gpu-count CSV,
  # $4 = rclone memory (rendered as both request and limit → reserved),
  # $5 = rclone --buffer-size (per-open-file read-ahead; 0 = off)
  local values="[\"${3//,/\",\"}\"]"
  # GOMEMLIMIT ~= 90% of the reserved limit, in Go's byte-suffix format (MiB/GiB — Go
  # rejects k8s's Mi/Gi). rclone is a Go binary that OOMs from lazy GC, not real need;
  # a soft heap ceiling below the cgroup limit makes the GC run before the kernel kills
  # the mount. Computed here (bash) so it renders to a literal — no runtime arithmetic.
  local mib
  case "$4" in
    *Gi) mib=$((${4%Gi} * 1024)) ;;
    *Mi) mib=${4%Mi} ;;
    *) mib=0 ;;
  esac
  local gomemlimit="$((mib * 90 / 100))MiB"
  sed -e "s|__NAMESPACE__|${NAMESPACE}|g" \
    -e "s|__BUCKET__|${BUCKET}|g" \
    -e "s|__REGION__|${BUCKET_REGION}|g" \
    -e "s|__RCLONE_IMAGE__|${RCLONE_IMAGE}|g" \
    -e "s|__VFS_CACHE_MAX_SIZE__|${VFS_CACHE_MAX_SIZE}|g" \
    -e "s|__TAINT_REMOVER_IMAGE__|${TAINT_REMOVER_IMAGE}|g" \
    -e "s|__DS_NAME__|${1}|g" \
    -e "s|__GPU_OP__|${2}|g" \
    -e "s|__MULTI_GPU_COUNTS__|${values}|g" \
    -e "s|__RCLONE_MEMORY_LIMIT__|${4}|g" \
    -e "s|__GOMEMLIMIT__|${gomemlimit}|g" \
    -e "s|__BUFFER_SIZE__|${5}|g" \
    -e "s|__TCP_RMEM_MAX__|${TCP_RMEM_MAX}|g" \
    "${SANDBOX_FLEET[@]}" \
    "${RUNNER_FLEET[@]}" \
    "$MODULE_DIR/kubernetes/mount-daemonset.yaml.tpl"
}

# Retire the pre-tier -largegpu DaemonSet first: the gpu8 tier supersedes it and
# both would otherwise select 8-GPU nodes and double-mount /mnt/hf_cache.
kubectl delete daemonset hf-cache-mount-largegpu -n "$NAMESPACE" --ignore-not-found

echo "[hf-cache] Applying mount DaemonSets (per GPU-count tier)..."
{
  first=1
  for tier in "${MOUNT_TIERS[@]}"; do
    read -r _name _op _counts _mem _buf <<<"$tier"
    [ "$first" = 1 ] || echo "---"
    first=0
    render_mount_ds "$_name" "$_op" "$_counts" "$_mem" "$_buf"
  done
} | kubectl_apply_if_changed -f -

# Gate on the rollout being *applied* to every targeted node, not on every pod being
# Available. `kubectl rollout status` waits for numberAvailable == desiredNumberScheduled;
# these DaemonSets run on the github-runner fleet, where nodes churn continuously and each
# fresh node's pod needs ~30-60s to warm its rclone mount, so numberAvailable trails desired
# indefinitely and the status command rides its full timeout on every deploy. Once
# updatedNumberScheduled == desiredNumberScheduled (controller having observed the current
# generation), the current pod template is on every node it targets — that is the rollout
# done; not-yet-Ready pods on brand-new nodes are normal steady-state churn.
wait_ds_rollout() {
  local name="$1" ns="$2" timeout="${3:-300}"
  local deadline=$((SECONDS + timeout))
  local gen obs desired updated out num='^[0-9]+$'
  while :; do
    out=$(kubectl get daemonset "$name" -n "$ns" \
      -o jsonpath='{.metadata.generation} {.status.observedGeneration} {.status.desiredNumberScheduled} {.status.updatedNumberScheduled}' \
      2>/dev/null) || out=""
    read -r gen obs desired updated <<<"$out" || true
    # observedGeneration and updatedNumberScheduled are omitempty — absent from the JSON
    # (so read as empty) when 0 — hence the defaults; desiredNumberScheduled is always
    # serialized. gen is left undefaulted: a failed query leaves it empty, which fails the
    # numeric check below, so the rollout is never misread as done (a live DaemonSet has
    # generation >= 1).
    obs=${obs:-0}
    desired=${desired:-0}
    updated=${updated:-0}
    # Compare only once all four are plain integers. (( )) evaluates its operands in
    # arithmetic context, where a non-numeric token — stray stdout, or a field-shifted
    # read — is treated as a variable name and aborts the script under `set -u`,
    # uncatchable by the caller's `||`. Anything non-numeric ⇒ keep polling.
    if [[ "$gen" =~ $num && "$obs" =~ $num && "$desired" =~ $num && "$updated" =~ $num ]]; then
      if ((obs >= gen && updated >= desired)); then
        echo "[hf-cache] $name rollout applied ($updated/$desired nodes on current spec)"
        return 0
      fi
    fi
    if ((SECONDS >= deadline)); then
      echo "[hf-cache] WARNING: $name rollout not fully applied within ${timeout}s (${updated:-?}/${desired:-?} on current spec)"
      return 1
    fi
    sleep 5
  done
}

echo "[hf-cache] Waiting for mount DaemonSet rollouts..."
for tier in "${MOUNT_TIERS[@]}"; do
  read -r _name _rest <<<"$tier"
  wait_ds_rollout "$_name" "$NAMESPACE" 300 || {
    echo "[hf-cache] Check: kubectl get pods -n $NAMESPACE -l app=$_name"
  }
done

echo "[hf-cache] Deployed — rclone read-only mount serving /mnt/hf_cache on runner nodes."
echo "[hf-cache] Cache is populated by ci-refresh-hf-cache runs (GitHub OIDC write role)."
