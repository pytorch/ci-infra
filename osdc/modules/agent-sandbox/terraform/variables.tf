variable "cluster_name" {
  description = "EKS cluster name"
  type        = string
}

variable "aws_region" {
  description = "AWS region"
  type        = string
}

variable "state_bucket" {
  description = "S3 bucket for terraform state (used to read base outputs)"
  type        = string
}

variable "cluster_id" {
  description = "Cluster identifier in clusters.yaml (e.g. meta-staging-aws-ue1)"
  type        = string
}

variable "runs_retention_days" {
  description = "Days before S3 expires a run record; an expired or overwritten version is deleted this many days later"
  type        = number
  default     = 90
}
