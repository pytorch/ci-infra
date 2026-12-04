#!/bin/bash
set -e
# ami-baker.tf watches the console for this line and skips the AMI on failure
trap 'echo "[AMI-BAKER] FAILED at line $LINENO"' ERR
echo "[AMI-BAKER] Starting GPU AMI build..."

# Install NVIDIA driver (compiles kernel modules — the 13-min step we're eliminating)
echo "[AMI-BAKER] Installing NVIDIA drivers..."
echo "options nvidia NVreg_RestrictProfilingToAdminUsers=0" > /etc/modprobe.d/nvprof.conf
dnf config-manager --add-repo https://developer.download.nvidia.com/compute/cuda/repos/amzn2023/x86_64/cuda-amzn2023.repo
# Pin the driver branch. The default stream (open-dkms) moves to each new driver
# before NVIDIA publishes the matching nvidia-fabricmanager, and H100/H200/B200
# cannot initialise CUDA without it (cuInit hangs, then fails).
dnf module enable -y nvidia-driver:615-open
dnf install -y nvidia-driver nvidia-driver-cuda
echo "[AMI-BAKER] NVIDIA driver installed"

# Install fabricmanager + infiniband tools (won't start without NVSwitch but binaries are on disk)
echo "[AMI-BAKER] Installing fabricmanager and infiniband tools..."
# Ask for the driver's exact version: a bare "nvidia-fabricmanager" resolves to the
# unrelated nvidia-fabricmanager-direct package.
DRIVER_VERSION=$(rpm -q --qf '%%{VERSION}' nvidia-driver)
dnf install -y "nvidia-fabricmanager-$DRIVER_VERSION" nvlsm infiniband-diags
FM_VERSION=$(rpm -q --qf '%%{VERSION}' nvidia-fabricmanager)
if [ "$DRIVER_VERSION" != "$FM_VERSION" ]; then
  echo "[AMI-BAKER] FAILED: nvidia-fabricmanager $FM_VERSION does not match driver $DRIVER_VERSION"
  exit 1
fi
systemctl enable nvidia-fabricmanager 2>/dev/null || true
echo "[AMI-BAKER] fabricmanager $FM_VERSION installed"

# Load NVIDIA modules (creates device files needed by containerd)
modprobe nvidia 2>/dev/null || echo "nvidia module load skipped (no GPU — expected during AMI build)"
modprobe nvidia_uvm 2>/dev/null || echo "nvidia_uvm load skipped"

# Pull the Docker image into containerd cache
echo "[AMI-BAKER] Pulling Docker image into containerd cache..."
IMAGE_URI="${image_uri}"
ECR_REGION=$(echo "$IMAGE_URI" | cut -d. -f4)

# Wait for containerd to be ready
for i in $(seq 1 30); do
  ctr version >/dev/null 2>&1 && break
  echo "[AMI-BAKER] Waiting for containerd..."
  sleep 2
done

# Get ECR auth token and pull
ECR_TOKEN=$(aws ecr get-login-password --region "$ECR_REGION" 2>/dev/null || echo "")
if [ -n "$ECR_TOKEN" ]; then
  ctr -n k8s.io images pull --user "AWS:$ECR_TOKEN" "$IMAGE_URI" 2>&1 || echo "[AMI-BAKER] Image pull failed (non-fatal — will pull at boot)"
  echo "[AMI-BAKER] Docker image cached"
else
  echo "[AMI-BAKER] No ECR token — skipping image cache"
fi

# GPU Operator images are pre-pulled in user-data (after nodeadm), not here.
# Baker's containerd lacks the registry config that nodeadm sets up.

# Signal completion
echo "[AMI-BAKER] Build complete" > /tmp/ami-baker-done
echo "[AMI-BAKER] AMI build complete"
