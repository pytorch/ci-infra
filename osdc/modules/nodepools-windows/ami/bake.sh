#!/usr/bin/env bash
set -euo pipefail
#
# Bake a Windows Server 2022 GPU AMI: launch a temp g4dn instance from the
# EKS-optimized Windows AMI, install the NVIDIA WDDM 595.97 driver, remove
# Windows Defender, reboot, snapshot, and terminate.
#
# Usage:
#   bake.sh <region> [--dry-run]
#
# --dry-run only does the (read-only) lookups and prints what it would launch.
#
# Bakes into the account of the current AWS credentials, so one AMI serves every
# Windows cluster in that account and region. The EKS version is the default
# from clusters.yaml. The temp instance runs in the account's default VPC with
# an SSM-only instance profile (osdc-windows-ami-bake, created on first use).
# Prints the AMI ID last.

REGION="${1:?usage: bake.sh <region> [--dry-run]}"
DRY_RUN="${2:-}"

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
CLUSTERS_YAML="${CLUSTERS_YAML:-$SCRIPT_DIR/../../../clusters.yaml}"

EKS_VERSION=$(uv run --no-project --with pyyaml python3 -c \
  'import sys, yaml; print(yaml.safe_load(open(sys.argv[1]))["defaults"]["eks_version"])' "$CLUSTERS_YAML")
# The snapshot's filesystem is baked at this size, so the node's C: drive is
# sized correctly on first boot (a 50GB default leaves ~10GB free and evicts pods).
ROOT_VOLUME_GB=200
export AWS_REGION="$REGION" AWS_DEFAULT_REGION="$REGION"
PROFILE=osdc-windows-ami-bake

BASE_AMI=$(aws ssm get-parameter --query Parameter.Value --output text \
  --name "/aws/service/ami-windows-latest/Windows_Server-2022-English-Full-EKS_Optimized-${EKS_VERSION}/image_id")

VPC_ID=$(aws ec2 describe-vpcs --filters Name=is-default,Values=true \
  --query 'Vpcs[0].VpcId' --output text)
if [ "$VPC_ID" = "None" ]; then
  echo "ERROR: no default VPC in $REGION" >&2
  exit 1
fi
SG_ID=$(aws ec2 describe-security-groups \
  --filters "Name=vpc-id,Values=$VPC_ID" Name=group-name,Values=default \
  --query 'SecurityGroups[0].GroupId' --output text)
# g4dn isn't offered in every AZ.
# shellcheck disable=SC2016 # backticks are a JMESPath literal
G4DN_AZS=$(aws ec2 describe-instance-type-offerings --location-type availability-zone \
  --filters Name=instance-type,Values=g4dn.xlarge --query 'join(`,`, InstanceTypeOfferings[].Location)' --output text)
SUBNET_ID=$(aws ec2 describe-subnets \
  --filters "Name=vpc-id,Values=$VPC_ID" "Name=availability-zone,Values=$G4DN_AZS" \
  Name=map-public-ip-on-launch,Values=true \
  --query 'Subnets[0].SubnetId' --output text)
if [ "$SUBNET_ID" = "None" ]; then
  echo "ERROR: no public default-VPC subnet in a g4dn AZ in $REGION" >&2
  exit 1
fi

echo "region=$REGION eks=$EKS_VERSION base_ami=$BASE_AMI subnet=$SUBNET_ID sg=$SG_ID root_gb=$ROOT_VOLUME_GB"
if [ "$DRY_RUN" = "--dry-run" ]; then
  echo "dry run: not launching anything"
  exit 0
fi

if ! aws iam get-instance-profile --instance-profile-name "$PROFILE" >/dev/null 2>&1; then
  echo "==> creating instance profile $PROFILE"
  aws iam create-role --role-name "$PROFILE" --assume-role-policy-document \
    '{"Version":"2012-10-17","Statement":[{"Effect":"Allow","Principal":{"Service":"ec2.amazonaws.com"},"Action":"sts:AssumeRole"}]}' >/dev/null
  aws iam attach-role-policy --role-name "$PROFILE" \
    --policy-arn arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore
  aws iam create-instance-profile --instance-profile-name "$PROFILE" >/dev/null
  aws iam add-role-to-instance-profile --instance-profile-name "$PROFILE" --role-name "$PROFILE"
fi

INSTANCE_ID=""
cleanup() {
  if [ -n "$INSTANCE_ID" ]; then
    echo "==> terminating temp instance $INSTANCE_ID"
    aws ec2 terminate-instances --instance-ids "$INSTANCE_ID" >/dev/null || true
  fi
}
trap cleanup EXIT

echo "==> launching temp g4dn instance from $BASE_AMI in $SUBNET_ID"
# A new instance profile takes a few seconds to become usable by EC2.
for attempt in 1 2 3 4 5 6; do
  if INSTANCE_ID=$(aws ec2 run-instances \
    --image-id "$BASE_AMI" \
    --instance-type g4dn.xlarge \
    --subnet-id "$SUBNET_ID" \
    --security-group-ids "$SG_ID" \
    --iam-instance-profile "Name=$PROFILE" \
    --block-device-mappings "[{\"DeviceName\":\"/dev/sda1\",\"Ebs\":{\"VolumeSize\":${ROOT_VOLUME_GB},\"VolumeType\":\"gp3\"}}]" \
    --tag-specifications "ResourceType=instance,Tags=[{Key=Name,Value=osdc-windows-gpu-ami-bake},{Key=osdc-bake-run,Value=${GITHUB_RUN_ID:-local}}]" \
    --count 1 \
    --query 'Instances[0].InstanceId' --output text); then
    break
  fi
  INSTANCE_ID=""
  [ "$attempt" = 6 ] && exit 1
  sleep 10
done
echo "    instance: $INSTANCE_ID"

echo "==> waiting for instance running"
aws ec2 wait instance-running --instance-ids "$INSTANCE_ID"

ssm_ping() {
  aws ssm describe-instance-information --filters "Key=InstanceIds,Values=$INSTANCE_ID" \
    --query 'InstanceInformationList[0].PingStatus' --output text 2>/dev/null || true
}

wait_ssm_online() {
  for _ in $(seq 1 60); do
    if [ "$(ssm_ping)" = "Online" ]; then
      return 0
    fi
    sleep 10
  done
  echo "ERROR: $INSTANCE_ID not online in SSM (check instance profile + outbound internet)" >&2
  exit 1
}

# Run a PowerShell script on the instance via SSM and print its output.
run_ps1() {
  uv run --no-project --with boto3 python3 - "$INSTANCE_ID" "$1" <<'PYEOF'
import boto3, sys, time
inst, ps1_path = sys.argv[1], sys.argv[2]
with open(ps1_path) as f:
    script = f.read()
ssm = boto3.client('ssm')  # region from AWS_REGION
r = ssm.send_command(InstanceIds=[inst], DocumentName='AWS-RunPowerShellScript',
                     Parameters={'commands': [script]}, TimeoutSeconds=900)
cid = r['Command']['CommandId']
inv = {}
for _ in range(120):
    time.sleep(10)
    try:
        inv = ssm.get_command_invocation(CommandId=cid, InstanceId=inst)
    except ssm.exceptions.InvocationDoesNotExist:
        continue
    if inv['Status'] in ('Success', 'Failed', 'Cancelled', 'TimedOut'):
        break
print(inv.get('StandardOutputContent', ''))
print(inv.get('StandardErrorContent', ''), file=sys.stderr)
if inv.get('Status') != 'Success':
    sys.exit(1)
PYEOF
}

echo "==> waiting for SSM online"
wait_ssm_online

echo "==> installing NVIDIA driver, removing Windows Defender"
run_ps1 "$SCRIPT_DIR/scripts/provision.ps1"

echo "==> rebooting to activate the driver and finish removing Defender"
aws ec2 reboot-instances --instance-ids "$INSTANCE_ID"
# SSM queues the next command until the agent is back. The finalize step fails
# if it runs before the reboot (Defender is still UninstallPending then).
sleep 60
wait_ssm_online

echo "==> checking driver + Defender, resetting EC2Launch state"
run_ps1 "$SCRIPT_DIR/scripts/finalize.ps1"

echo "==> creating AMI"
AMI_NAME="osdc-windows-gpu-eks${EKS_VERSION}-$(date +%Y%m%d%H%M%S)"
AMI_ID=$(aws ec2 create-image \
  --instance-id "$INSTANCE_ID" \
  --name "$AMI_NAME" \
  --description "EKS Windows Server 2022 + NVIDIA WDDM 595.97, no Defender (from $BASE_AMI)" \
  --query 'ImageId' --output text)
echo "    AMI: $AMI_ID"

echo "==> waiting for AMI available"
# The built-in `aws ec2 wait image-available` gives up after ~10m, which is too
# short for a 200GB Windows root-volume snapshot (~12m in LF, ~34m in Meta).
# Poll manually for up to 90m. Longer would outlast the workflow's 2h role
# session (the deploy role's max).
AMI_AVAILABLE=false
for _ in $(seq 1 180); do
  STATE=$(aws ec2 describe-images --image-ids "$AMI_ID" \
    --query 'Images[0].State' --output text 2>/dev/null || echo "pending")
  if [ "$STATE" = "available" ]; then
    AMI_AVAILABLE=true
    echo "    AMI available"
    break
  fi
  echo "    AMI state: $STATE (waiting)"
  sleep 30
done
if [ "$AMI_AVAILABLE" != "true" ]; then
  echo "ERROR: AMI $AMI_ID did not become available within 90m" >&2
  exit 1
fi

cleanup
INSTANCE_ID=""

echo "==> DONE"
echo "$AMI_ID"
