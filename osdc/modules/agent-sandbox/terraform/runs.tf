# This cluster's run-record bucket (pytorch-agent-sandbox-runs-<cluster_id>, in the
# cluster's region), and the write-only role the post-run service uses. Created in the
# cluster's own state, like hf-cache's bucket, so `just deploy-module <cluster>
# agent-sandbox` provisions it and records never cross regions or leave through NAT.
#
# After a task finishes, the dispatcher hands its record (the response envelope) and its
# output files — the agent's transcript among them — to the post-run service, which
# writes them here. The post-run role can only PUT objects under this cluster's prefix:
# no read, list or delete. Keys still start with the cluster id, so a key names its
# cluster wherever it is copied.

locals {
  postrun_service_account = "sandbox-postrun"

  runs_bucket      = "pytorch-agent-sandbox-runs-${var.cluster_id}"
  runs_bucket_arn  = "arn:aws:s3:::${local.runs_bucket}"
  runs_objects_arn = "arn:aws:s3:::${local.runs_bucket}/*"

  # The only principals that may read a record's contents (the bucket policy below denies
  # everyone else, whatever their IAM policies allow): the account's SSO view-only and
  # admin roles, which already hold S3 read through IAM. A role that needs to read records
  # (e.g. from a sandbox) goes here, and needs its own IAM grant as well.
  runs_readers = [
    "arn:aws:iam::${local.account_id}:role/SSOViewOnly",
    "arn:aws:iam::${local.account_id}:role/SSOAdmin",
  ]
}

# force_destroy, as for hf-cache's bucket, so `just remove-module` deletes it with the
# rest of the module instead of failing on a non-empty bucket. That deletes this
# cluster's records: copy them out first if they are still wanted.
resource "aws_s3_bucket" "runs" {
  bucket = local.runs_bucket

  force_destroy = true

  tags = local.tags
}

resource "aws_s3_bucket_public_access_block" "runs" {
  bucket = aws_s3_bucket.runs.id

  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_server_side_encryption_configuration" "runs" {
  bucket = aws_s3_bucket.runs.id

  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

# Versioned, so a PUT over an existing key (the post-run role cannot delete, but can
# overwrite) leaves the earlier record recoverable until the lifecycle rule expires it.
resource "aws_s3_bucket_versioning" "runs" {
  bucket = aws_s3_bucket.runs.id

  versioning_configuration {
    status = "Enabled"
  }
}

resource "aws_s3_bucket_lifecycle_configuration" "runs" {
  bucket = aws_s3_bucket.runs.id

  rule {
    id     = "expire-run-records"
    status = "Enabled"

    filter {}

    expiration {
      days = var.runs_retention_days
    }

    noncurrent_version_expiration {
      noncurrent_days = var.runs_retention_days
    }

    abort_incomplete_multipart_upload {
      days_after_initiation = 7
    }
  }

  depends_on = [aws_s3_bucket_versioning.runs]
}

# Reads of record contents are limited to local.runs_readers. Listing is not: deploys
# check the bucket exists with HeadBucket, which needs s3:ListBucket, and keys name only
# the cluster, manifest, repo, date, task id and file names.
resource "aws_s3_bucket_policy" "runs" {
  bucket = aws_s3_bucket.runs.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid       = "DenyInsecureTransport"
        Effect    = "Deny"
        Principal = "*"
        Action    = "s3:*"
        Resource  = [local.runs_bucket_arn, local.runs_objects_arn]
        Condition = {
          Bool = { "aws:SecureTransport" = "false" }
        }
      },
      {
        Sid       = "ReadOnlyByNamedRoles"
        Effect    = "Deny"
        Principal = "*"
        Action = [
          "s3:GetObject",
          "s3:GetObjectVersion",
          "s3:GetObjectAttributes",
          "s3:GetObjectVersionAttributes",
        ]
        Resource = [local.runs_objects_arn]
        Condition = {
          ArnNotLike = { "aws:PrincipalArn" = local.runs_readers }
        }
      },
    ]
  })

  # S3 rejects concurrent configuration changes to one bucket.
  depends_on = [aws_s3_bucket_public_access_block.runs]
}

resource "aws_iam_role" "postrun" {
  name = "${var.cluster_name}-agent-sandbox-postrun"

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
          "${local.oidc_provider}:sub" = "system:serviceaccount:${local.namespace}:${local.postrun_service_account}"
        }
      }
    }]
  })

  tags = local.tags
}

resource "aws_iam_policy" "postrun" {
  name = "${var.cluster_name}-agent-sandbox-postrun"

  # The account condition ties the grant to this account's bucket: S3 ARNs carry no
  # account id, so without it the grant follows the bucket name wherever it lives.
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid      = "PutRunRecords"
      Effect   = "Allow"
      Action   = ["s3:PutObject"]
      Resource = ["${aws_s3_bucket.runs.arn}/${var.cluster_id}/*"]
      Condition = {
        StringEquals = { "s3:ResourceAccount" = local.account_id }
      }
    }]
  })

  tags = local.tags
}

resource "aws_iam_role_policy_attachment" "postrun" {
  policy_arn = aws_iam_policy.postrun.arn
  role       = aws_iam_role.postrun.name
}
