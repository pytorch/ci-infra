# Per-cluster private S3 bucket (pytorch-actions-cache-<cluster_id>, in the cluster's
# region) for GitHub Actions archives, and the fetcher's IRSA role: the only principal
# that may write it. Runner pods have no AWS identity for it at all; they read through
# presigned GET URLs the fetcher signs, which grant nothing beyond that one GET.
# Created in the cluster's own state, so `just deploy-module <cluster> actions-cache`
# provisions it.

terraform {
  required_version = ">= 1.7"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 5.0"
    }
  }
}

provider "aws" {
  region = var.aws_region
}

data "terraform_remote_state" "base" {
  backend = "s3"

  config = {
    bucket         = var.state_bucket
    key            = "${var.cluster_id}/base/terraform.tfstate"
    region         = "us-west-2"
    dynamodb_table = "ciforge-terraform-locks"
  }
}

locals {
  oidc_provider_arn = data.terraform_remote_state.base.outputs.oidc_provider_arn
  oidc_provider     = data.terraform_remote_state.base.outputs.oidc_provider

  namespace       = "actions-cache"
  service_account = "actions-cache-fetcher"

  bucket      = "pytorch-actions-cache-${var.cluster_id}"
  bucket_arn  = "arn:aws:s3:::${local.bucket}"
  objects_arn = "arn:aws:s3:::${local.bucket}/*"

  tags = {
    Cluster = var.cluster_name
    Project = "ciforge"
  }
}

# force_destroy: every archive is rebuilt from GitHub in under a minute, so teardown
# drops a non-empty bucket instead of failing on it.
resource "aws_s3_bucket" "actions_cache" {
  bucket = local.bucket

  force_destroy = true

  tags = local.tags
}

resource "aws_s3_bucket_public_access_block" "actions_cache" {
  bucket = aws_s3_bucket.actions_cache.id

  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_server_side_encryption_configuration" "actions_cache" {
  bucket = aws_s3_bucket.actions_cache.id

  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

# The fetcher prunes archives after retention_hours; expiry is the backstop for a
# fetcher that stops pruning.
resource "aws_s3_bucket_lifecycle_configuration" "actions_cache" {
  bucket = aws_s3_bucket.actions_cache.id

  rule {
    id     = "expire-archives"
    status = "Enabled"

    filter {}

    expiration {
      days = 30
    }

    abort_incomplete_multipart_upload {
      days_after_initiation = 1
    }
  }
}

# Runners execute the archives they get, so the bucket refuses writes from every
# principal but the fetcher role, whatever their IAM policies allow. Destroy removes
# this policy before the bucket, so force_destroy can still empty it.
resource "aws_s3_bucket_policy" "actions_cache" {
  bucket = aws_s3_bucket.actions_cache.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid       = "DenyInsecureTransport"
        Effect    = "Deny"
        Principal = "*"
        Action    = "s3:*"
        Resource  = [local.bucket_arn, local.objects_arn]
        Condition = {
          Bool = { "aws:SecureTransport" = "false" }
        }
      },
      {
        Sid       = "DenyNonFetcherWrites"
        Effect    = "Deny"
        Principal = "*"
        Action = [
          "s3:PutObject",
          "s3:DeleteObject",
          "s3:DeleteObjectVersion",
          "s3:PutObjectAcl",
          "s3:PutObjectTagging",
          "s3:AbortMultipartUpload",
        ]
        Resource = [local.objects_arn]
        Condition = {
          ArnNotEquals = { "aws:PrincipalArn" = aws_iam_role.fetcher.arn }
        }
      },
    ]
  })

  # S3 rejects concurrent configuration changes to one bucket.
  depends_on = [aws_s3_bucket_public_access_block.actions_cache]
}

resource "aws_iam_role" "fetcher" {
  name = "${var.cluster_name}-actions-cache-fetcher"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Action = "sts:AssumeRoleWithWebIdentity"
      Effect = "Allow"
      Principal = {
        Federated = local.oidc_provider_arn
      }
      Condition = {
        StringEquals = {
          "${local.oidc_provider}:aud" = "sts.amazonaws.com"
          "${local.oidc_provider}:sub" = "system:serviceaccount:${local.namespace}:${local.service_account}"
        }
      }
    }]
  })

  tags = local.tags
}

resource "aws_iam_policy" "fetcher" {
  name = "${var.cluster_name}-actions-cache-fetcher-s3"

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect   = "Allow"
        Action   = ["s3:ListBucket"]
        Resource = [local.bucket_arn]
      },
      {
        Effect = "Allow"
        Action = [
          "s3:GetObject",
          "s3:PutObject",
          "s3:DeleteObject",
          "s3:AbortMultipartUpload",
        ]
        Resource = [local.objects_arn]
      },
    ]
  })

  tags = local.tags
}

resource "aws_iam_role_policy_attachment" "fetcher" {
  policy_arn = aws_iam_policy.fetcher.arn
  role       = aws_iam_role.fetcher.name
}
