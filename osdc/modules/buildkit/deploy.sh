#!/usr/bin/env bash
set -euo pipefail
#
# BuildKit module deploy script.
# Called by: just deploy-module <cluster> buildkit
# Args: $1=cluster-id  $2=cluster-name  $3=region
#
# Deploys:
#   1. Generates Deployment + NodePool YAMLs via Python (pod sizes computed from instance type)
#   2. Applies Karpenter NodePools (with cluster name substitution)
#   3. Applies static k8s resources (namespace, configmap, services, networkpolicy)
#   4. Applies each arch's generated Deployment only if it changed
#   5. Waits for the rollout of each applied Deployment

CLUSTER="$1"
CNAME="$2"
export REGION="$3"
MODULE_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_ROOT="${OSDC_ROOT:-$(cd "$MODULE_DIR/../.." && pwd)}"
UPSTREAM_ROOT="${OSDC_UPSTREAM:-$REPO_ROOT}"
# shellcheck source=/dev/null
source "$UPSTREAM_ROOT/scripts/mise-activate.sh"
# shellcheck source=/dev/null
source "$UPSTREAM_ROOT/scripts/kubectl-apply.sh"
CFG="$UPSTREAM_ROOT/scripts/cluster-config.py"

# Read per-installation config. {amd64,arm64}_instance_types map an instance
# type to its pods-per-node; several sizes give Karpenter a capacity fallback.
# pods_per_node stays the default for any entry that omits its count.
REPLICAS=$(uv run "$CFG" "$CLUSTER" buildkit.replicas_per_arch 4)
# No inline fallback: defaults.buildkit in clusters.yaml always supplies these,
# and a missing value should abort rather than silently deploy a guess.
ARM64_INSTANCE=$(uv run "$CFG" "$CLUSTER" buildkit.arm64_instance_types)
AMD64_INSTANCE=$(uv run "$CFG" "$CLUSTER" buildkit.amd64_instance_types)
PODS_PER_NODE=$(uv run "$CFG" "$CLUSTER" buildkit.pods_per_node 2)
AMD64_REPLICAS=$(uv run "$CFG" "$CLUSTER" buildkit.amd64_replicas "$REPLICAS")
ARM64_REPLICAS=$(uv run "$CFG" "$CLUSTER" buildkit.arm64_replicas "$REPLICAS")
# Lowercase via tr (not ${VAR,,}) — deploy.sh runs under macOS bash 3.2 too.
AUTOSCALING=$(uv run "$CFG" "$CLUSTER" buildkit.autoscaling.enabled false | tr '[:upper:]' '[:lower:]')

GENERATED_DIR="$MODULE_DIR/generated"

# --- Generate manifests ---

echo "Generating BuildKit manifests..."
GEN_ARGS=(
  --arm64-instance-type "$ARM64_INSTANCE"
  --amd64-instance-type "$AMD64_INSTANCE"
  --replicas "$REPLICAS"
  --pods-per-node "$PODS_PER_NODE"
  --amd64-replicas "$AMD64_REPLICAS"
  --arm64-replicas "$ARM64_REPLICAS"
  --output-dir "$GENERATED_DIR"
)
if [[ "$AUTOSCALING" == "true" ]]; then
  AMD64_MIN=$(uv run "$CFG" "$CLUSTER" buildkit.autoscaling.amd64_min 2)
  AMD64_MAX=$(uv run "$CFG" "$CLUSTER" buildkit.autoscaling.amd64_max 8)
  ARM64_MIN=$(uv run "$CFG" "$CLUSTER" buildkit.autoscaling.arm64_min 4)
  ARM64_MAX=$(uv run "$CFG" "$CLUSTER" buildkit.autoscaling.arm64_max 8)
  # Fallback replicas if KEDA can't read the scale metric (0 = no fallback).
  AMD64_FALLBACK=$(uv run "$CFG" "$CLUSTER" buildkit.autoscaling.amd64_fallback 0)
  ARM64_FALLBACK=$(uv run "$CFG" "$CLUSTER" buildkit.autoscaling.arm64_fallback 0)
  GEN_ARGS+=(
    --autoscaling
    --amd64-min "$AMD64_MIN"
    --amd64-max "$AMD64_MAX"
    --arm64-min "$ARM64_MIN"
    --arm64-max "$ARM64_MAX"
    --amd64-fallback "$AMD64_FALLBACK"
    --arm64-fallback "$ARM64_FALLBACK"
  )
fi
uv run "$MODULE_DIR/scripts/python/generate_buildkit.py" "${GEN_ARGS[@]}"

# --- Apply NodePools (with cluster name substitution) ---

echo "Applying BuildKit Karpenter NodePools..."
sed "s/CLUSTER_NAME_PLACEHOLDER/$CNAME/g" "$GENERATED_DIR/nodepools.yaml" | kubectl_apply_if_changed -f -

# Pool names are derived from {amd64,arm64}_instance_types, so dropping or
# renaming an entry leaves its NodePool behind. An orphan is not inert: the pod
# selects on workload-type and arch only, so a stale pool keeps provisioning
# nodes of a size no longer configured. Apply never deletes, so sweep by label.
_kind_names() { # kind -> names of that kind in the generated manifest
  awk -v kind="$1" '
    $0 == "kind: " kind { want = 1; next }
    want && /^  name: / { print $2; want = 0 }
  ' "$GENERATED_DIR/nodepools.yaml"
}

_prune_stale() { # resource, kind
  local resource="$1" kind="$2" expected deployed
  expected=$(_kind_names "$kind")
  # Never prune off an empty expected set — that would delete the whole module.
  if [[ -z "$expected" ]]; then
    echo "  WARNING: no $kind found in generated manifest; skipping stale sweep"
    return 0
  fi
  deployed=$(kubectl get "$resource" -l "osdc.io/module=buildkit" \
    -o jsonpath='{.items[*].metadata.name}' 2>/dev/null || echo "")
  for name in $deployed; do
    if ! grep -qxF "$name" <<<"$expected"; then
      echo "  Deleting stale $kind: $name"
      kubectl delete "$resource" "$name" --wait=false 2>/dev/null \
        || echo "    WARNING: failed to delete $kind $name (continuing)"
    fi
  done
}

echo "Checking for stale BuildKit NodePools..."
_prune_stale nodepools.karpenter.sh NodePool
_prune_stale ec2nodeclasses.karpenter.k8s.aws EC2NodeClass

# --- Apply static k8s resources ---

echo "Applying BuildKit static manifests..."
# Stamp the buildkitd-lb pod template with a hash of haproxy.yaml. HAProxy reads
# its config only at container start, and nothing else restarts the LB, so
# without this a ConfigMap change (maxconn, timeouts, backends) would silently
# not take effect until the pod happened to be recreated. Changing the hash
# rolls the Deployment whenever the config changes.
HAPROXY_SUM=$(shasum -a 256 "$MODULE_DIR/kubernetes/base/haproxy.yaml" | cut -c1-12)
kubectl kustomize "$MODULE_DIR/kubernetes/base/" \
  | sed "s/__HAPROXY_CFG_CHECKSUM__/$HAPROXY_SUM/" \
  | kubectl_apply_if_changed -f -

# --- Apply generated Deployments, one arch at a time ---
# Each arch's Deployment is diffed and applied on its own, so a change to one
# arch never touches the other arch's pods.

# deployment.yaml must hold exactly the two Deployments split out below;
# anything else in it would otherwise never be applied.
DEPLOYMENT_KINDS=$(awk '/^kind: /' "$GENERATED_DIR/deployment.yaml" | sort | tr '\n' ' ')
if [[ "$DEPLOYMENT_KINDS" != "kind: Deployment kind: Deployment " ]]; then
  echo "ERROR: $GENERATED_DIR/deployment.yaml holds unexpected resources: ${DEPLOYMENT_KINDS}" >&2
  exit 1
fi

_split_arch_manifest() { # arch -> writes that arch's Deployment to its own file
  local arch="$1" out="$GENERATED_DIR/deployment-$1.yaml"
  awk -v want="  name: buildkitd-${arch}" '
    /^---$/ { if (found) exit; doc = ""; next }
    { doc = doc $0 "\n"; if ($0 == want) found = 1 }
    END { if (found) printf "%s", doc }
  ' "$GENERATED_DIR/deployment.yaml" >"$out"
  if ! grep -qx 'kind: Deployment' "$out"; then
    echo "ERROR: no buildkitd-${arch} Deployment in $GENERATED_DIR/deployment.yaml" >&2
    exit 1
  fi
}

# placement: what decides where a pod fits (node selection and requested size).
# revision: the Deployment's current revision, once its controller has caught
#   up with the latest spec; empty until then.
# new-hash: pod-template-hash of the Deployment's ReplicaSet at that revision.
BUILDKIT_PY='
import json
import sys

mode, doc = sys.argv[1], json.load(sys.stdin)
REVISION = "deployment.kubernetes.io/revision"
if mode == "placement":
    pod = doc["spec"]["template"]["spec"]
    requests = {c["name"]: c.get("resources", {}).get("requests", {}) for c in pod.get("containers", [])}
    keys = ("nodeSelector", "affinity", "tolerations")
    print(json.dumps({**{k: pod.get(k) for k in keys}, "requests": requests}, sort_keys=True))
elif mode == "revision":
    meta, status = doc["metadata"], doc.get("status", {})
    if status.get("observedGeneration", 0) >= meta.get("generation", 1):
        print(meta.get("annotations", {}).get(REVISION, ""))
elif mode == "new-hash":
    owner, revision = sys.argv[2], sys.argv[3]
    for rs in doc.get("items", []):
        meta = rs["metadata"]
        owners = [o.get("name") for o in meta.get("ownerReferences", []) if o.get("kind") == "Deployment"]
        if owner in owners and meta.get("annotations", {}).get(REVISION) == revision:
            print(meta.get("labels", {}).get("pod-template-hash", ""))
            break
else:
    sys.exit(f"unknown mode: {mode}")
'

# The Deployments roll with maxSurge 0 / maxUnavailable 1 onto nodes sized for
# a fixed number of pods. When placement or pod size changes (e.g. c7gd ->
# m8gd), the new pods can sit Pending while old pods hold the only nodes, and
# the rollout never finishes. Break that by deleting the old ReplicaSet's
# Running pods so Karpenter can provision the right nodes; pods of the new
# ReplicaSet are never deleted. Any doubt (unreadable state, no Pending new
# pod within the wait) leaves every pod alone.
_unblock_rollout() { # arch, placement before the apply
  local arch="$1" before="$2" deploy="buildkitd-$1" attempt dep_json rs_json revision new_hash pending
  for attempt in 1 2 3 4 5 6 7 8 9 10 11 12; do
    [[ $attempt -gt 1 ]] && sleep 5
    if ! dep_json=$(kubectl get deployment "$deploy" -n buildkit -o json); then
      echo "  WARNING: could not read deployment/${deploy}; retrying" >&2
      continue
    fi
    if [[ "$(python3 -c "$BUILDKIT_PY" placement <<<"$dep_json")" == "$before" ]]; then
      echo "  ${deploy}: placement and pod size unchanged — leaving pods alone"
      return 0
    fi
    revision=$(python3 -c "$BUILDKIT_PY" revision <<<"$dep_json")
    [[ -n "$revision" ]] || continue
    if ! rs_json=$(kubectl get replicasets -n buildkit -l "app=buildkitd,arch=${arch}" -o json); then
      echo "  WARNING: could not list ReplicaSets of ${deploy}; retrying" >&2
      continue
    fi
    new_hash=$(python3 -c "$BUILDKIT_PY" new-hash "$deploy" "$revision" <<<"$rs_json")
    [[ -n "$new_hash" ]] || continue
    if ! pending=$(kubectl get pods -n buildkit -l "app=buildkitd,arch=${arch},pod-template-hash=${new_hash}" \
      --field-selector=status.phase=Pending -o name); then
      echo "  WARNING: could not list Pending pods of ${deploy}; retrying" >&2
      continue
    fi
    if [[ -n "$pending" ]]; then
      echo "  ${deploy} changed placement or pod size and has Pending new pod(s) — deleting old ReplicaSet's Running pods to unblock rollout"
      kubectl delete pods -n buildkit -l "app=buildkitd,arch=${arch},pod-template-hash!=${new_hash}" \
        --field-selector=status.phase=Running --wait=false \
        || echo "  WARNING: failed to delete old pods of ${deploy}; the rollout may stall" >&2
      return 0
    fi
  done
  echo "  ${deploy}: no Pending pod of the new ReplicaSet seen — leaving pods alone"
}

ROLLOUT_ARCHES=()
for arch in arm64 amd64; do
  _split_arch_manifest "$arch"
  manifest="$GENERATED_DIR/deployment-${arch}.yaml"
  diff_rc=0
  kubectl diff -f "$manifest" >/dev/null 2>&1 || diff_rc=$?
  if [[ $diff_rc -eq 0 ]]; then
    echo "buildkitd-${arch} unchanged — skipping apply"
    continue
  fi
  ROLLOUT_ARCHES+=("$arch")
  if [[ $diff_rc -gt 1 ]]; then
    # The diff itself failed, so whether placement changed is unknown: apply,
    # but never delete pods on a guess.
    echo "Diff check for buildkitd-${arch} failed (rc=${diff_rc}) — applying without unblocking"
    kubectl apply -f "$manifest"
    continue
  fi
  if ! live=$(kubectl get deployment "buildkitd-${arch}" -n buildkit --ignore-not-found -o json); then
    echo "ERROR: could not read deployment/buildkitd-${arch}" >&2
    exit 1
  fi
  echo "Applying buildkitd-${arch}..."
  if [[ -z "$live" ]]; then
    kubectl apply -f "$manifest"
    continue
  fi
  before=$(python3 -c "$BUILDKIT_PY" placement <<<"$live")
  kubectl apply -f "$manifest"
  _unblock_rollout "$arch" "$before"
done

# The +-expansion keeps an empty array safe under set -u on macOS bash 3.2.
for arch in ${ROLLOUT_ARCHES[@]+"${ROLLOUT_ARCHES[@]}"}; do
  echo "Waiting for buildkitd-${arch} rollout..."
  kubectl rollout status "deployment/buildkitd-${arch}" -n buildkit --timeout=15m
done

# --- KEDA autoscaling (optional) ---
# Scales on the in-cluster buildkit LB metrics; no external metrics backend.

if [[ "$AUTOSCALING" == "true" ]]; then
  echo "Applying KEDA autoscaling manifests..."
  kubectl_apply_if_changed -f "$GENERATED_DIR/autoscaling.yaml"
fi

echo "BuildKit deployed."
kubectl get pods -n buildkit -o wide
