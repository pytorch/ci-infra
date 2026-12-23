output "bucket_name" {
  description = "This cluster's GitHub Actions archive cache bucket"
  value       = aws_s3_bucket.actions_cache.id
}

output "fetcher_role_arn" {
  description = "IRSA role ARN for the actions-cache-fetcher service account (the only writer)"
  value       = aws_iam_role.fetcher.arn
}
