variable "name" {
  description = "Name prefix for VPC resources"
  type        = string
}

variable "cidr" {
  description = "CIDR block for VPC"
  type        = string
  default     = "10.0.0.0/16"
}

variable "region" {
  description = "AWS region — used to build the S3 gateway endpoint service name"
  type        = string
}

variable "azs" {
  description = "Availability zones"
  type        = list(string)
}

variable "private_subnets" {
  description = "CIDR blocks for private subnets"
  type        = list(string)
}

variable "public_subnets" {
  description = "CIDR blocks for public subnets"
  type        = list(string)
}

variable "enable_nat_gateway" {
  description = "Enable NAT gateway for private subnets"
  type        = bool
  default     = true
}

variable "single_nat_gateway" {
  description = "Use a single NAT gateway for all private subnets"
  type        = bool
  default     = false
}

variable "nat_secondary_eip_count" {
  description = "Secondary EIPs attached to each NAT gateway"
  type        = number
  default     = 7
}

variable "nat_gateway_mode" {
  description = "Private subnet egress: 'zonal' (one NAT gateway per AZ, or one with single_nat_gateway) or 'regional' (one regional NAT gateway with nat_eips_per_az EIPs in each AZ)"
  type        = string
  default     = "zonal"

  validation {
    condition     = contains(["zonal", "regional"], var.nat_gateway_mode)
    error_message = "nat_gateway_mode must be 'zonal' or 'regional'."
  }
}

variable "nat_eips_per_az" {
  description = "EIPs the regional NAT gateway uses in each AZ"
  type        = number
  default     = 32

  validation {
    condition     = floor(var.nat_eips_per_az) == var.nat_eips_per_az && var.nat_eips_per_az >= 1 && var.nat_eips_per_az <= 32
    error_message = "nat_eips_per_az must be a whole number between 1 and 32 (AWS caps a regional NAT gateway at 32 IPv4 addresses per AZ)."
  }
}

variable "nat_gateway_retain_previous" {
  description = "Keep the NAT gateways and EIPs of the mode nat_gateway_mode is not, so private routes switch modes in one apply and the old gateways are destroyed in a later one"
  type        = bool
  default     = false
}

variable "enable_dns_hostnames" {
  description = "Enable DNS hostnames in the VPC"
  type        = bool
  default     = true
}

variable "enable_dns_support" {
  description = "Enable DNS support in the VPC"
  type        = bool
  default     = true
}

variable "tags" {
  description = "Tags to apply to all resources"
  type        = map(string)
  default     = {}
}

variable "private_subnet_tags" {
  description = "Additional tags to apply to private subnets"
  type        = map(string)
  default     = {}
}
