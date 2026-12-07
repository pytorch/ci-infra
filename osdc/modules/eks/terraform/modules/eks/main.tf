terraform {
  required_version = ">= 1.7"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.23"
    }
    null = {
      source  = "hashicorp/null"
      version = "~> 3.0"
    }
  }
}

# Current AWS account ID — used to construct role ARNs for access entries
data "aws_caller_identity" "current" {}

locals {
  cluster_admin_roles = var.cluster_admin_role_names != "" ? split(",", var.cluster_admin_role_names) : []
}

# Get EKS-optimized AMI for Amazon Linux 2023 (pin version via base_node_ami_version)
data "aws_ami" "eks_optimized_al2023" {
  most_recent = true
  owners      = ["amazon"]

  filter {
    name   = "name"
    values = ["amazon-eks-node-al2023-x86_64-standard-${var.cluster_version}-${var.base_node_ami_version}"]
  }

  filter {
    name   = "architecture"
    values = ["x86_64"]
  }

  filter {
    name   = "virtualization-type"
    values = ["hvm"]
  }
}

# KMS key for EKS secrets envelope encryption at rest
resource "aws_kms_key" "eks_secrets" {
  count = var.enable_secrets_encryption ? 1 : 0

  description             = "KMS key for EKS secrets encryption - ${var.cluster_name}"
  deletion_window_in_days = 30
  enable_key_rotation     = true

  tags = merge(
    var.tags,
    {
      Name = "${var.cluster_name}-eks-secrets"
    }
  )
}

resource "aws_kms_alias" "eks_secrets" {
  count = var.enable_secrets_encryption ? 1 : 0

  name          = "alias/${var.cluster_name}-eks-secrets"
  target_key_id = aws_kms_key.eks_secrets[0].key_id
}

# EKS Cluster
resource "aws_eks_cluster" "this" {
  name     = var.cluster_name
  version  = var.cluster_version
  role_arn = aws_iam_role.cluster.arn

  access_config {
    authentication_mode                         = var.authentication_mode
    bootstrap_cluster_creator_admin_permissions = var.bootstrap_cluster_creator_admin_permissions
  }

  vpc_config {
    subnet_ids              = var.subnet_ids
    endpoint_private_access = var.cluster_endpoint_private_access
    endpoint_public_access  = var.cluster_endpoint_public_access
    public_access_cidrs     = var.cluster_endpoint_public_access_cidrs
  }

  # Pod networking IP family. ipv6 (default): Service CIDR is auto-assigned by
  # EKS to a ULA in fd00:ec2::/108 — not customizable. Pod IPs come from a /80
  # IPv6 prefix per node via VPC CNI prefix delegation. ipFamily is immutable
  # after cluster creation, so pick it up front.
  kubernetes_network_config {
    ip_family = var.ip_family
  }

  # Encrypt Kubernetes secrets at rest using KMS envelope encryption
  dynamic "encryption_config" {
    for_each = var.enable_secrets_encryption ? [1] : []
    content {
      provider {
        key_arn = aws_kms_key.eks_secrets[0].arn
      }
      resources = ["secrets"]
    }
  }

  enabled_cluster_log_types = var.cluster_log_types

  tags = merge(
    var.tags,
    {
      Name = var.cluster_name
    }
  )

  lifecycle {
    ignore_changes = [
      # Karpenter's deploy script adds this tag out-of-band via `aws eks tag-resource`.
      # Without ignoring it, every tofu plan shows drift.
      tags["karpenter.sh/discovery"],
    ]
  }

  depends_on = [
    aws_iam_role_policy_attachment.cluster_policy,
    aws_iam_role_policy_attachment.vpc_resource_controller,
  ]
}

# EKS Cluster IAM Role
resource "aws_iam_role" "cluster" {
  name = "${var.cluster_name}-cluster-role"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Action = "sts:AssumeRole"
        Effect = "Allow"
        Principal = {
          Service = "eks.amazonaws.com"
        }
      }
    ]
  })

  tags = var.tags
}

resource "aws_iam_role_policy_attachment" "cluster_policy" {
  policy_arn = "arn:aws:iam::aws:policy/AmazonEKSClusterPolicy"
  role       = aws_iam_role.cluster.name
}

resource "aws_iam_role_policy_attachment" "vpc_resource_controller" {
  policy_arn = "arn:aws:iam::aws:policy/AmazonEKSVPCResourceController"
  role       = aws_iam_role.cluster.name
}

# OIDC Provider for IRSA
data "tls_certificate" "cluster" {
  count = var.enable_irsa ? 1 : 0
  url   = aws_eks_cluster.this.identity[0].oidc[0].issuer
}

resource "aws_iam_openid_connect_provider" "cluster" {
  count = var.enable_irsa ? 1 : 0

  client_id_list  = ["sts.amazonaws.com"]
  thumbprint_list = [data.tls_certificate.cluster[0].certificates[0].sha1_fingerprint]
  url             = aws_eks_cluster.this.identity[0].oidc[0].issuer

  tags = var.tags
}

# EKS Addons
resource "aws_eks_addon" "vpc_cni" {
  cluster_name                = aws_eks_cluster.this.name
  addon_name                  = "vpc-cni"
  addon_version               = "v1.21.1-eksbuild.3"
  resolve_conflicts_on_update = "PRESERVE"

  # IPv6 mode: ENABLE_PREFIX_DELEGATION is mandatory (each node gets a /80 IPv6
  # prefix carved into pod IPs); WARM_PREFIX_TARGET=1 suffices as a prefix yields 2^48.
  # ENABLE_V4_EGRESS (pod IPv4 SNAT to IPv4-only services: github.com, ghcr.io, nvcr.io,
  # public.ecr.aws) is the default since aws-vpc-cni v1.15.1, pinned so a default flip
  # cannot silently disable egress.
  # AWS NetworkPolicies do NOT apply to the IPv4-egress secondary interface (a known
  # AWS limitation): https://docs.aws.amazon.com/eks/latest/userguide/cni-network-policy.html
  # IPv6 vs IPv4 mode comes from the cluster's kubernetes_network_config.ip_family. The
  # legacy ENABLE_IPv6 / ENABLE_IPv4 env vars are not in the addon ConfigurationValues
  # JSON schema (verified against v1.21.1-eksbuild.3); passing them fails with
  # InvalidParameterException at addon-create time. enableNetworkPolicy "false"
  # is the addon default; it is set on both the IPv6 and IPv4 branches so the
  # variable is honored regardless of ip_family.
  # enableNetworkPolicy has no effect on Windows nodes: AWS supports the VPC CNI
  # network policy controller on Linux nodes only, so Windows pods are never
  # NetworkPolicy-isolated even when enforcement is on for the cluster.
  configuration_values = var.ip_family == "ipv6" ? jsonencode({
    enableNetworkPolicy = var.vpc_cni_enable_network_policy ? "true" : "false"
    env = {
      ENABLE_V4_EGRESS         = "true"
      ENABLE_PREFIX_DELEGATION = "true"
      WARM_PREFIX_TARGET       = "1"
    }
    }) : jsonencode(merge(
    {
      enableNetworkPolicy = var.vpc_cni_enable_network_policy ? "true" : "false"
    },
    var.enable_windows_node_group ? {
      enableWindowsIpam = "true"
    } : {}
  ))

  tags = var.tags
}

resource "aws_eks_addon" "coredns" {
  cluster_name                = aws_eks_cluster.this.name
  addon_name                  = "coredns"
  addon_version               = "v1.13.2-eksbuild.1"
  resolve_conflicts_on_update = "PRESERVE"

  # CoreDNS pinned topology:
  # - replicaCount: per-cluster from clusters.yaml (default 6, staging 2)
  # - autoScaling explicitly disabled (defensive against addon-version flips)
  # - Hard zone spread (DoNotSchedule, maxSkew=2) + soft hostname spread (ScheduleAnyway, maxSkew=1)
  # - PDB maxUnavailable=1 (matches addon default)
  # - Required so CoreDNS pods land on the CriticalAddonsOnly-tainted base nodes.
  #   Setting tolerations REPLACES (does not merge with) the addon default —
  #   the addon's default tolerations include this one, so we preserve compat.
  # - nodeSelector role=base-infrastructure (hard). Without it the zone spread
  #   counts every zone with a node, including zones that only have tainted
  #   Karpenter nodes (taints are ignored by default), as a zone with zero
  #   CoreDNS pods. Same fix as Harbor (base/helm/harbor/values.yaml).
  configuration_values = jsonencode({
    replicaCount = var.coredns_replicas
    autoScaling = {
      enabled = false
    }
    nodeSelector = {
      role = "base-infrastructure"
    }
    tolerations = [
      {
        key      = "CriticalAddonsOnly"
        operator = "Equal"
        value    = "true"
        effect   = "NoSchedule"
      }
    ]
    topologySpreadConstraints = [
      {
        # maxSkew=2 tolerates AWS subnet placement drift (e.g. 4-2-0 across AZs after
        # AMI rolls) while still preventing catastrophic 6-0-0 single-AZ pinning.
        maxSkew           = 2
        topologyKey       = "topology.kubernetes.io/zone"
        whenUnsatisfiable = "DoNotSchedule"
        labelSelector = {
          matchLabels = {
            "k8s-app" = "kube-dns"
          }
        }
      },
      {
        maxSkew           = 1
        topologyKey       = "kubernetes.io/hostname"
        whenUnsatisfiable = "ScheduleAnyway"
        labelSelector = {
          matchLabels = {
            "k8s-app" = "kube-dns"
          }
        }
      }
    ]
    podDisruptionBudget = {
      maxUnavailable = 1
    }
  })

  tags = var.tags

  depends_on = [aws_eks_node_group.base]
}

resource "aws_eks_addon" "kube_proxy" {
  cluster_name                = aws_eks_cluster.this.name
  addon_name                  = "kube-proxy"
  addon_version               = "v1.35.0-eksbuild.2"
  resolve_conflicts_on_update = "PRESERVE"

  tags = var.tags
}

# EBS CSI Driver IAM Role (IRSA)
data "aws_iam_policy_document" "ebs_csi_assume_role" {
  count = var.enable_irsa ? 1 : 0

  statement {
    actions = ["sts:AssumeRoleWithWebIdentity"]
    effect  = "Allow"

    principals {
      type        = "Federated"
      identifiers = [aws_iam_openid_connect_provider.cluster[0].arn]
    }

    condition {
      test     = "StringEquals"
      variable = "${replace(aws_eks_cluster.this.identity[0].oidc[0].issuer, "https://", "")}:sub"
      values   = ["system:serviceaccount:kube-system:ebs-csi-controller-sa"]
    }

    condition {
      test     = "StringEquals"
      variable = "${replace(aws_eks_cluster.this.identity[0].oidc[0].issuer, "https://", "")}:aud"
      values   = ["sts.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "ebs_csi_driver" {
  count = var.enable_irsa ? 1 : 0

  name               = "${var.cluster_name}-ebs-csi-driver-role"
  assume_role_policy = data.aws_iam_policy_document.ebs_csi_assume_role[0].json

  tags = var.tags
}

resource "aws_iam_role_policy_attachment" "ebs_csi_driver" {
  count = var.enable_irsa ? 1 : 0

  policy_arn = "arn:aws:iam::aws:policy/service-role/AmazonEBSCSIDriverPolicy"
  role       = aws_iam_role.ebs_csi_driver[0].name
}

resource "aws_eks_addon" "ebs_csi_driver" {
  cluster_name = aws_eks_cluster.this.name
  addon_name   = "aws-ebs-csi-driver"
  # Omit addon_version to use AWS-recommended default version
  resolve_conflicts_on_create = "OVERWRITE"
  resolve_conflicts_on_update = "PRESERVE"

  service_account_role_arn = var.enable_irsa ? aws_iam_role.ebs_csi_driver[0].arn : null

  tags = var.tags

  depends_on = [
    aws_eks_node_group.base,
    aws_iam_role_policy_attachment.ebs_csi_driver,
  ]
}

# Base Infrastructure Node Group (Fixed Size)
# These nodes run critical cluster components only (ARC, Karpenter, CoreDNS, etc.)
# Tainted to prevent runner workloads from scheduling here
resource "aws_eks_node_group" "base" {
  cluster_name    = aws_eks_cluster.this.name
  node_group_name = "${var.cluster_name}-base-nodes"
  node_role_arn   = aws_iam_role.node.arn
  # base_node_subnet_count > 0 pins the group to the first N subnets (AZs), so a
  # replaced node lands in the AZ its zonal EBS PVCs (Harbor DB/Redis) live in.
  subnet_ids = var.base_node_subnet_count > 0 ? slice(var.subnet_ids, 0, min(var.base_node_subnet_count, length(var.subnet_ids))) : var.subnet_ids

  # Fixed size - no auto-scaling
  scaling_config {
    desired_size = var.base_node_count
    max_size     = var.base_node_count
    min_size     = var.base_node_count
  }

  # AGGRESSIVE UPDATE STRATEGY: Replace all nodes immediately
  # No pod drainage, no waiting - maximum speed for infrastructure changes
  update_config {
    max_unavailable_percentage = var.base_node_max_unavailable_percentage
  }

  # Force immediate update without waiting for nodes to be ready
  force_update_version = true

  instance_types = [var.base_node_instance_type]
  capacity_type  = "ON_DEMAND"

  labels = {
    role                           = "base-infrastructure"
    "node.kubernetes.io/lifecycle" = "on-demand"
  }

  # Taint to prevent runner workloads from landing here
  # Only system components with matching tolerations can schedule
  taint {
    key    = "CriticalAddonsOnly"
    value  = "true"
    effect = "NO_SCHEDULE"
  }

  # Use launch template for bootstrap script
  launch_template {
    id      = aws_launch_template.base.id
    version = aws_launch_template.base.latest_version
  }

  # Force immediate updates - no grace period
  lifecycle {
    create_before_destroy = false # Destroy old nodes immediately, don't wait
  }

  # Reduced timeouts for faster feedback
  timeouts {
    create = "15m" # Reduced from 30m
    update = "15m" # Reduced from 30m
    delete = "10m" # Reduced from 30m
  }

  tags = merge(
    var.tags,
    {
      Name = "${var.cluster_name}-base-nodes"
      Type = "base-infrastructure"
    }
  )

  depends_on = [
    aws_iam_role_policy_attachment.node_policy,
    aws_iam_role_policy_attachment.cni_policy,
    aws_iam_role_policy_attachment.ecr_policy,
    aws_iam_role_policy_attachment.ssm_policy,
    aws_iam_role_policy.node_cni_ipv6,
  ]
}

# Launch template for base infrastructure nodes
resource "aws_launch_template" "base" {
  name_prefix = "${var.cluster_name}-base-"
  image_id    = data.aws_ami.eks_optimized_al2023.id
  # instance_type removed - specified in node group instead

  # User data for AL2023 with nodeadm configuration
  user_data = base64encode(templatefile("${path.module}/user-data-base.sh.tpl", {
    cluster_name          = aws_eks_cluster.this.name
    cluster_endpoint      = aws_eks_cluster.this.endpoint
    cluster_ca_data       = aws_eks_cluster.this.certificate_authority[0].data
    service_cidr          = var.ip_family == "ipv6" ? aws_eks_cluster.this.kubernetes_network_config[0].service_ipv6_cidr : aws_eks_cluster.this.kubernetes_network_config[0].service_ipv4_cidr
    pre_nodeadm_script    = file("${path.root}/../../../base/scripts/bootstrap/eks-base-pre-nodeadm-az-label.sh")
    post_bootstrap_script = file("${path.root}/../../../base/scripts/bootstrap/eks-base-bootstrap.sh")
  }))

  block_device_mappings {
    device_name = "/dev/xvda"

    ebs {
      volume_size           = 100
      volume_type           = "gp3"
      iops                  = 3000
      throughput            = 125
      delete_on_termination = true
      encrypted             = true
    }
  }

  metadata_options {
    http_endpoint               = "enabled"
    http_protocol_ipv6          = "enabled"
    http_tokens                 = "required"
    http_put_response_hop_limit = 1
  }

  tag_specifications {
    resource_type = "instance"
    tags = merge(
      var.tags,
      {
        Name = "${var.cluster_name}-base-node"
        Type = "base-infrastructure"
      }
    )
  }

  tags = var.tags

  lifecycle {
    precondition {
      condition     = var.ip_family != "ipv6" || aws_eks_cluster.this.kubernetes_network_config[0].service_ipv6_cidr != ""
      error_message = "EKS cluster service_ipv6_cidr is empty — cluster IPv6 networking not yet initialized. Re-run apply."
    }
  }
}

# EKS Node IAM Role
resource "aws_iam_role" "node" {
  name = "${var.cluster_name}-node-role"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Action = "sts:AssumeRole"
        Effect = "Allow"
        Principal = {
          Service = "ec2.amazonaws.com"
        }
      }
    ]
  })

  tags = var.tags
}

resource "aws_iam_role_policy_attachment" "node_policy" {
  policy_arn = "arn:aws:iam::aws:policy/AmazonEKSWorkerNodePolicy"
  role       = aws_iam_role.node.name
}

resource "aws_iam_role_policy_attachment" "cni_policy" {
  policy_arn = "arn:aws:iam::aws:policy/AmazonEKS_CNI_Policy"
  role       = aws_iam_role.node.name
}

# IPv6-mode permissions for the VPC CNI plugin. AmazonEKS_CNI_Policy covers
# IPv4 ENI/secondary-IP management; IPv6 needs AssignIpv6Addresses and
# CreateTags on ENIs. UnassignIpv6Addresses is intentionally omitted —
# the canonical AWS IPv6 IAM doc does not list it; IPv6 unassignment is
# implicit on ENI detach. See:
# https://docs.aws.amazon.com/eks/latest/userguide/cni-iam-role.html
# Describe* duplicates AmazonEKS_CNI_Policy by design (IAM merges the
# union — no conflict).
resource "aws_iam_role_policy" "node_cni_ipv6" {
  name = "${var.cluster_name}-node-cni-ipv6"
  role = aws_iam_role.node.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect = "Allow"
        Action = [
          "ec2:AssignIpv6Addresses",
          "ec2:DescribeNetworkInterfaces",
          "ec2:DescribeInstances",
          "ec2:DescribeInstanceTypes",
          "ec2:DescribeTags",
        ]
        Resource = "*"
      },
      {
        Effect   = "Allow"
        Action   = "ec2:CreateTags"
        Resource = "arn:aws:ec2:*:*:network-interface/*"
      },
    ]
  })
}

resource "aws_iam_role_policy_attachment" "ecr_policy" {
  policy_arn = "arn:aws:iam::aws:policy/AmazonEC2ContainerRegistryReadOnly"
  role       = aws_iam_role.node.name
}

resource "aws_iam_role_policy_attachment" "ssm_policy" {
  policy_arn = "arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore"
  role       = aws_iam_role.node.name
}

# --- EKS Access Entries (requires API or API_AND_CONFIG_MAP authentication mode) ---

resource "aws_eks_access_entry" "cluster_admin" {
  for_each = toset(local.cluster_admin_roles)

  cluster_name  = aws_eks_cluster.this.name
  principal_arn = "arn:aws:iam::${data.aws_caller_identity.current.account_id}:role/${each.value}"
  type          = "STANDARD"

  tags = var.tags
}

resource "aws_eks_access_policy_association" "cluster_admin" {
  for_each = toset(local.cluster_admin_roles)

  cluster_name  = aws_eks_cluster.this.name
  policy_arn    = "arn:aws:eks::aws:cluster-access-policy/AmazonEKSClusterAdminPolicy"
  principal_arn = "arn:aws:iam::${data.aws_caller_identity.current.account_id}:role/${each.value}"

  access_scope {
    type = "cluster"
  }

  depends_on = [aws_eks_access_entry.cluster_admin]
}

# --- Windows GPU node group (optional, requires ip_family = "ipv4") ---

# Windows nodes need their own IAM role. A role can have only one EKS access
# entry, and the shared node role is EC2_LINUX — which lacks the
# eks:kube-proxy-windows group that the Windows kube-proxy needs to program
# Service (and DNS) rules. EC2_WINDOWS grants it. Gated so non-Windows
# clusters are unaffected.
resource "aws_iam_role" "windows_node" {
  count = var.enable_windows_node_group ? 1 : 0

  name = "${var.cluster_name}-windows-node-role"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Action    = "sts:AssumeRole"
        Effect    = "Allow"
        Principal = { Service = "ec2.amazonaws.com" }
      }
    ]
  })

  tags = var.tags
}

resource "aws_iam_role_policy_attachment" "windows_node_policy" {
  count      = var.enable_windows_node_group ? 1 : 0
  policy_arn = "arn:aws:iam::aws:policy/AmazonEKSWorkerNodePolicy"
  role       = aws_iam_role.windows_node[0].name
}

resource "aws_iam_role_policy_attachment" "windows_cni_policy" {
  count      = var.enable_windows_node_group ? 1 : 0
  policy_arn = "arn:aws:iam::aws:policy/AmazonEKS_CNI_Policy"
  role       = aws_iam_role.windows_node[0].name
}

resource "aws_iam_role_policy_attachment" "windows_ecr_policy" {
  count      = var.enable_windows_node_group ? 1 : 0
  policy_arn = "arn:aws:iam::aws:policy/AmazonEC2ContainerRegistryReadOnly"
  role       = aws_iam_role.windows_node[0].name
}

resource "aws_iam_role_policy_attachment" "windows_ssm_policy" {
  count      = var.enable_windows_node_group ? 1 : 0
  policy_arn = "arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore"
  role       = aws_iam_role.windows_node[0].name
}

# EC2_WINDOWS access entry — maps the node role to the eks:kube-proxy-windows
# group, which the Windows kube-proxy requires to program Service/DNS rules.
resource "aws_eks_access_entry" "windows_node" {
  count = var.enable_windows_node_group ? 1 : 0

  cluster_name  = aws_eks_cluster.this.name
  principal_arn = aws_iam_role.windows_node[0].arn
  type          = "EC2_WINDOWS"

  tags = var.tags
}

# Stock-AMI fallback user data: install the driver at first boot. The baked-AMI
# path (windows_ami_id set) skips this entirely — the driver is already in the AMI.
locals {
  windows_driver_user_data = base64encode(<<-EOT
    <powershell>
    $ErrorActionPreference = 'Stop'
    curl.exe -L -o C:\driver59597.exe "https://ec2-windows-nvidia-drivers.s3.us-east-1.amazonaws.com/grid-20.0/595.97_grid_win10_win11_server2022_server2025_64bit_dch_international_aws_swl.exe"
    Start-Process -FilePath C:\driver59597.exe -ArgumentList '-s','-noreboot' -Wait
    </powershell>
  EOT
  )
}

# Windows GPU node launch template.
# - Baked AMI (windows_ami_id set): the AMI already has the NVIDIA WDDM 595.97
#   driver installed, but with ami_type = "CUSTOM" EKS no longer injects the
#   bootstrap script, so user data must call Start-EKSBootstrap.ps1 explicitly.
# - Stock AMI (windows_ami_id empty): EKS injects the bootstrap itself; user data
#   only installs the driver (the ~700MB download this baked-AMI path avoids).
resource "aws_launch_template" "windows" {
  count = var.enable_windows_node_group ? 1 : 0

  name_prefix = "${var.cluster_name}-windows-"
  image_id    = var.windows_ami_id != "" ? var.windows_ami_id : null
  user_data = var.windows_ami_id != "" ? base64encode(templatefile("${path.module}/user-data-windows.ps1.tpl", {
    cluster_name     = aws_eks_cluster.this.name
    cluster_endpoint = aws_eks_cluster.this.endpoint
    cluster_ca       = aws_eks_cluster.this.certificate_authority[0].data
    dns_cluster_ip   = cidrhost(aws_eks_cluster.this.kubernetes_network_config[0].service_ipv4_cidr, 10)
  })) : local.windows_driver_user_data

  block_device_mappings {
    device_name = "/dev/sda1"

    ebs {
      volume_size           = var.windows_volume_size
      volume_type           = "gp3"
      delete_on_termination = true
      encrypted             = true
    }
  }

  # Windows containers reach IMDSv2 from inside the container, which needs a
  # hop limit of at least 2 (host + container = 2 hops).
  metadata_options {
    http_tokens                 = "required"
    http_put_response_hop_limit = 2
  }

  tag_specifications {
    resource_type = "instance"
    tags = merge(
      var.tags,
      {
        Name = "${var.cluster_name}-windows-node"
        Type = "windows-gpu"
      }
    )
  }

  tags = var.tags
}

resource "aws_eks_node_group" "windows" {
  count = var.enable_windows_node_group ? 1 : 0

  cluster_name    = aws_eks_cluster.this.name
  node_group_name = "${var.cluster_name}-windows-gpu"
  node_role_arn   = aws_iam_role.windows_node[0].arn
  subnet_ids      = var.subnet_ids

  # A custom AMI (windows_ami_id set) requires ami_type = "CUSTOM" — EKS rejects
  # an image_id in the launch template while ami_type points at an EKS-optimized
  # AMI. When windows_ami_id is empty, fall back to the EKS-optimized Windows AMI.
  ami_type       = var.windows_ami_id != "" ? "CUSTOM" : var.windows_ami_type
  instance_types = [var.windows_instance_type]
  capacity_type  = "ON_DEMAND"

  scaling_config {
    desired_size = var.windows_node_count
    min_size     = 0
    max_size     = max(var.windows_node_count, 1)
  }

  # No custom labels: kubelet already sets node.kubernetes.io/windows-build,
  # which is what the device-plugin nodeSelector keys off.

  launch_template {
    id      = aws_launch_template.windows[0].id
    version = aws_launch_template.windows[0].latest_version
  }

  tags = merge(
    var.tags,
    {
      Name = "${var.cluster_name}-windows-gpu"
      Type = "windows-gpu"
    }
  )
}
