#!/usr/bin/env bash
set -euo pipefail
#
# Windows node module deploy script (CPU + GPU runners).
# Called by: just deploy-module <cluster> nodepools-windows
# Args: $1=cluster-id  $2=cluster-name  $3=region
#
# Applies every manifest in kubernetes/: the shared Karpenter EC2NodeClass, the
# GPU and CPU NodePools (plus the directx NodeOverlay), the WDDM device plugin
# DaemonSet, and the Windows containerd registry-mirror DaemonSet. Substitutes
# the cluster name, pre-baked AMI ID, amiFamily, and node role from the cluster
# config. Both NodePools scale to zero when idle via WhenEmpty.

CLUSTER="$1"
CNAME="$2"
export REGION="$3"
MODULE_DIR="$(cd "$(dirname "$0")" && pwd)"
UPSTREAM_ROOT="${OSDC_UPSTREAM:-$(cd "$MODULE_DIR/../.." && pwd)}"
# shellcheck source=/dev/null
source "$UPSTREAM_ROOT/scripts/mise-activate.sh"
# shellcheck source=/dev/null
source "$UPSTREAM_ROOT/scripts/kubectl-apply.sh"
# shellcheck source=/dev/null
source "$UPSTREAM_ROOT/scripts/state-config.sh"
: "${STATE_REGION:?state-config.sh did not export STATE_REGION}"

CFG="$UPSTREAM_ROOT/scripts/cluster-config.py"

# The Windows AMI must be pre-baked with the NVIDIA WDDM driver (produced
# out-of-band) and referenced per-cluster via windows.ami_id.
AMI_ID=$(uv run "$CFG" "$CLUSTER" windows.ami_id "")
if [ -z "$AMI_ID" ]; then
  echo "ERROR: windows.ami_id is not set for cluster '$CLUSTER'." >&2
  echo "Set windows.ami_id in clusters.yaml to a pre-baked Windows GPU AMI." >&2
  exit 1
fi

# Karpenter EC2NodeClass amiFamily (Windows2022), set explicitly in
# clusters.yaml. cluster-config.py validates it against the supported family,
# so a bad/missing value fails here rather than deep in the kubectl apply.
AMI_FAMILY=$(uv run "$CFG" "$CLUSTER" windows.ami_family)

# Windows nodes use their own IAM role (EC2_WINDOWS access entry so kube-proxy
# can program Service/DNS rules); the shared node role is EC2_LINUX.
# Read it from the terraform state so the EC2NodeClass role: matches what the
# eks module created (single source of truth, no hand-duplicated literal).
BUCKET=$(uv run "$CFG" "$CLUSTER" state_bucket)
cd "$UPSTREAM_ROOT/modules/eks/terraform"
tofu init -reconfigure \
  -backend-config="bucket=${BUCKET}" \
  -backend-config="key=${CLUSTER}/base/terraform.tfstate" \
  -backend-config="region=${STATE_REGION}" \
  -backend-config="dynamodb_table=ciforge-terraform-locks" \
  >/dev/null 2>&1
ROLE_NAME=$(tofu output -raw windows_node_role_name)
cd - >/dev/null

echo "Deploying Windows NodePools (cpu+gpu) for ${CNAME} (AMI ${AMI_ID}, ${AMI_FAMILY})"

for f in "$MODULE_DIR"/kubernetes/*.yaml; do
  sed -e "s/__CLUSTER_NAME__/${CNAME}/g" \
    -e "s/__AMI_ID__/${AMI_ID}/g" \
    -e "s/__AMI_FAMILY__/${AMI_FAMILY}/g" \
    -e "s/__ROLE_NAME__/${ROLE_NAME}/g" \
    "$f" | kubectl_apply_if_changed -f -
done

echo "Windows node module deployed (CPU/GPU NodePools, device plugin, registry mirror)."
