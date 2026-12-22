output "vpc_id" {
  description = "The ID of the VPC"
  value       = aws_vpc.this.id
}

output "vpc_cidr_block" {
  description = "The CIDR block of the VPC"
  value       = aws_vpc.this.cidr_block
}

output "vpc_ipv6_cidr_block" {
  description = "The IPv6 CIDR block of the VPC"
  value       = aws_vpc.this.ipv6_cidr_block
}

output "private_subnet_ids" {
  description = "List of IDs of private subnets"
  value       = aws_subnet.private[*].id
}

output "private_subnets_by_az" {
  description = "Map of availability zone name to private subnet ID"
  value       = { for i, s in aws_subnet.private : var.azs[i] => s.id }
}

output "public_subnet_ids" {
  description = "List of IDs of public subnets"
  value       = aws_subnet.public[*].id
}

output "nat_gateway_ids" {
  description = "IDs of the NAT gateways private subnets route through: the regional NAT gateway, or the zonal ones"
  value       = local.route_to_regional ? aws_nat_gateway.regional[*].id : aws_nat_gateway.this[*].id
}

output "nat_gateway_public_ips" {
  description = "Public IPv4 addresses private subnets egress from. Regional: map of AZ name to its EIPs, in slot order. Zonal: map of nat-1..N to the NAT gateway's EIPs, primary first, then secondaries."
  value = local.route_to_regional ? {
    for az in var.azs : az => [
      for key, eip in local.regional_nat_eips : aws_eip.nat_regional[key].public_ip
      if eip.az == az
    ]
    } : {
    for nat_idx in range(local.nat_gateway_count) :
    "nat-${nat_idx + 1}" => concat(
      [aws_eip.nat[nat_idx].public_ip],
      [for sec_key, sec in local.nat_secondary_eips :
        aws_eip.nat_secondary[sec_key].public_ip
      if sec.nat_idx == nat_idx]
    )
  }
}

output "internet_gateway_id" {
  description = "The ID of the Internet Gateway"
  value       = aws_internet_gateway.this.id
}

output "egress_only_internet_gateway_id" {
  description = "The ID of the Egress-Only Internet Gateway (IPv6 outbound from private subnets)"
  value       = aws_egress_only_internet_gateway.this.id
}

output "s3_vpc_endpoint_id" {
  description = "The ID of the S3 Gateway VPC Endpoint (keeps in-region S3 traffic off the NAT gateways)"
  value       = aws_vpc_endpoint.s3.id
}
