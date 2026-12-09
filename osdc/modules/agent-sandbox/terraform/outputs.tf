output "sigv4_proxy_role_arn" {
  description = "IRSA role ARN for the sigv4-proxy service account (read-only AWS + Bedrock invoke)"
  value       = aws_iam_role.sigv4_proxy.arn
}

output "postrun_role_arn" {
  description = "IRSA role ARN for the post-run service account (PutObject under this cluster's prefix of the run-record bucket)"
  value       = aws_iam_role.postrun.arn
}

output "runs_bucket" {
  description = "This cluster's run-record bucket"
  value       = aws_s3_bucket.runs.id
}

output "runs_bucket_region" {
  description = "Region of this cluster's run-record bucket: the cluster's own"
  value       = var.aws_region
}
