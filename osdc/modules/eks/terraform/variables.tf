# All variables are passed via -var flags from the justfile,
# which reads values from clusters.yaml.

variable "cluster_name" {
  description = "EKS cluster name (e.g. meta-staging-aws-ue1)"
  type        = string
}

variable "aws_region" {
  description = "AWS region for the cluster"
  type        = string
}

variable "vpc_cidr" {
  description = "VPC CIDR block"
  type        = string
  default     = "10.0.0.0/16"
}

# --- Explicit AZ list (clusters.yaml base.availability_zones) ---
# Empty = the first three AZs the region lists. Append only: each AZ's subnet
# CIDRs follow from its position, and positions index count-based VPC
# resources, so reordering or removing one would replace subnets, NAT gateways
# and their EIPs. The subnet guard in main.tf fails the plan instead.

variable "availability_zone_ids" {
  description = "Comma-separated AZ IDs (e.g. use1-az6,use1-az1), in order. The first three are the EKS cluster's AZs."
  type        = string
  default     = ""

  validation {
    condition     = contains([0, 2, 3, 4, 5, 6], length(compact(split(",", var.availability_zone_ids))))
    error_message = "availability_zone_ids must be empty or list 2 to 6 AZs (EKS needs 2; the subnet layout fits 6)."
  }

  validation {
    condition     = length(distinct(compact(split(",", var.availability_zone_ids)))) == length(compact(split(",", var.availability_zone_ids)))
    error_message = "availability_zone_ids lists the same AZ twice."
  }
}

variable "single_nat_gateway" {
  description = "Use a single NAT gateway (cost saving) vs one per AZ (HA)"
  type        = bool
  default     = false
}

variable "nat_gateway_mode" {
  description = "Private subnet egress: 'zonal' (one NAT gateway per AZ, or one with single_nat_gateway) or 'regional' (one regional NAT gateway with nat_eips_per_az EIPs in each AZ). Per-cluster via clusters.yaml (base.nat_gateway_mode)."
  type        = string
  default     = "zonal"

  validation {
    condition     = contains(["zonal", "regional"], var.nat_gateway_mode)
    error_message = "nat_gateway_mode must be 'zonal' or 'regional'."
  }
}

variable "nat_eips_per_az" {
  description = "EIPs the regional NAT gateway uses in each AZ. Per-cluster via clusters.yaml (base.nat_eips_per_az)."
  type        = number
  default     = 32

  validation {
    condition     = floor(var.nat_eips_per_az) == var.nat_eips_per_az && var.nat_eips_per_az >= 1 && var.nat_eips_per_az <= 32
    error_message = "nat_eips_per_az must be a whole number between 1 and 32 (AWS caps a regional NAT gateway at 32 IPv4 addresses per AZ)."
  }
}

variable "nat_gateway_retain_previous" {
  description = "Keep the NAT gateways and EIPs of the other mode while private routes switch to nat_gateway_mode. Set it for the apply that switches modes, then remove it so the next apply destroys the unused gateways. Per-cluster via clusters.yaml (base.nat_gateway_retain_previous)."
  type        = bool
  default     = false
}

variable "base_node_count" {
  description = "Number of base infrastructure nodes (fixed, tainted CriticalAddonsOnly)"
  type        = number
  default     = 3
}

variable "coredns_replicas" {
  description = "Number of CoreDNS replicas (pinned; autoscaling disabled). Per-cluster via clusters.yaml."
  type        = number
  default     = 6

  validation {
    condition     = var.coredns_replicas >= 2
    error_message = "coredns_replicas must be >= 2 (single-replica CoreDNS deadlocks the PDB; zero replicas means no DNS)."
  }
}

variable "vpc_cni_enable_network_policy" {
  description = "Enforce Kubernetes NetworkPolicies with the VPC CNI node agent. Per-cluster via clusters.yaml (vpc_cni.enable_network_policy)."
  type        = bool
  default     = false
}

variable "base_node_instance_type" {
  description = "Instance type for base infrastructure nodes"
  type        = string
  default     = "m5.xlarge"
}

variable "base_node_max_unavailable_percentage" {
  description = "Max unavailable percentage during node group updates"
  type        = number
  default     = 33
}

variable "base_node_ami_version" {
  description = "EKS-optimized AMI version suffix (e.g. 'v20260318'). Use 'v*' for latest (not recommended)."
  type        = string
  default     = "v*"
}

variable "eks_version" {
  description = "EKS Kubernetes version"
  type        = string
  default     = "1.35"
}

variable "ip_family" {
  description = "EKS pod networking IP family: 'ipv4' or 'ipv6'. Default ipv6 preserves existing OSDC behavior."
  type        = string
  default     = "ipv6"

  validation {
    condition     = contains(["ipv4", "ipv6"], var.ip_family)
    error_message = "ip_family must be 'ipv4' or 'ipv6'."
  }
}

variable "enable_windows_support" {
  description = "Enable Windows node support: the Windows node IAM role + EC2_WINDOWS access entry and enableWindowsIpam (requires ip_family = 'ipv4')."
  type        = bool
  default     = false
}

variable "authentication_mode" {
  description = "EKS cluster authentication mode (API, API_AND_CONFIG_MAP, or CONFIG_MAP)"
  type        = string
  default     = "CONFIG_MAP"
}

variable "cluster_admin_role_names" {
  description = "Comma-separated IAM role names to grant EKS cluster admin access via access entries"
  type        = string
  default     = ""
}

variable "cluster_viewer_role_names" {
  description = "Comma-separated IAM role names to grant read-only EKS access (AmazonEKSViewPolicy plus the osdc-readonly Kubernetes group) via access entries"
  type        = string
  default     = ""
}

# --- Cost knobs for small (dev) clusters. Defaults reproduce the prod shape. ---

variable "nat_secondary_eip_count" {
  description = "Secondary EIPs attached to each NAT gateway (SNAT port capacity at prod scale). 0 for small clusters."
  type        = number
  default     = 7

  validation {
    condition     = var.nat_secondary_eip_count >= 0 && var.nat_secondary_eip_count <= 7
    error_message = "nat_secondary_eip_count must be between 0 and 7 (AWS caps a zonal NAT gateway at 8 IPv4 addresses)."
  }
}

variable "cluster_log_types" {
  description = "Comma-separated EKS control-plane log types shipped to CloudWatch. Empty string disables control-plane logging."
  type        = string
  default     = "api,audit,authenticator,controllerManager,scheduler"
}

variable "base_node_subnet_count" {
  description = "Pin the base node group to the first N private subnets (AZs). 0 = all EKS subnets (at most the first three AZs). 1 keeps a single base node and its zonal EBS PVCs (Harbor) in one AZ."
  type        = number
  default     = 0

  validation {
    condition     = var.base_node_subnet_count >= 0
    error_message = "base_node_subnet_count must be >= 0."
  }
}
