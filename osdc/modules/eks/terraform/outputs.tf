# Outputs consumed by the justfile and downstream modules.
# Downstream modules can read these via:
#   tofu output -raw <name> (after init with the base state key)

output "cluster_name" {
  value = var.cluster_name
}

output "cluster_endpoint" {
  value = module.eks.cluster_endpoint
}

output "aws_region" {
  value = var.aws_region
}

output "vpc_id" {
  value = module.vpc.vpc_id
}

output "vpc_ipv6_cidr_block" {
  value = module.vpc.vpc_ipv6_cidr_block
}

output "s3_vpc_endpoint_id" {
  description = "S3 Gateway VPC Endpoint — keeps in-region S3 traffic off the NAT gateways"
  value       = module.vpc.s3_vpc_endpoint_id
}

output "private_subnet_ids" {
  value = module.vpc.private_subnet_ids
}

output "private_subnets_by_az" {
  description = "Map of availability zone name to private subnet ID"
  value       = module.vpc.private_subnets_by_az
}

output "nat_gateway_ids" {
  description = "IDs of the NAT gateways private subnets route through: the regional NAT gateway, or the zonal ones"
  value       = module.vpc.nat_gateway_ids
}

output "nat_gateway_public_ips" {
  description = "Public IPv4 addresses private subnets egress from. Regional: map of AZ name to its EIPs. Zonal: map of nat-1..N to each NAT gateway's EIPs."
  value       = module.vpc.nat_gateway_public_ips
}

output "cluster_security_group_id" {
  value = module.eks.cluster_security_group_id
}

output "oidc_provider_arn" {
  value = module.eks.oidc_provider_arn
}

output "oidc_provider" {
  value = module.eks.oidc_provider
}

output "node_instance_role_arn" {
  value = module.eks.node_instance_role_arn
}

output "windows_node_role_arn" {
  value = module.eks.windows_node_role_arn
}

output "windows_node_role_name" {
  value = module.eks.windows_node_role_name
}

# Harbor
output "harbor_s3_bucket" {
  value = module.harbor.s3_bucket_name
}

output "harbor_role_arn" {
  value = module.harbor.role_arn
}

output "harbor_s3_access_key_id" {
  value     = module.harbor.s3_access_key_id
  sensitive = true
}

output "harbor_s3_secret_access_key" {
  value     = module.harbor.s3_secret_access_key
  sensitive = true
}
