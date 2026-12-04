# Cluster Autoscaler — scales tagged ASGs up (Pending pods) and down (idle nodes).
#
# Replaces the Lambda-based scale_up_spot_asg / scale_down_spot_asg_if_idle with
# the industry-standard k8s solution. Discovers ASGs via the auto-discovery tag
# k8s.io/cluster-autoscaler/<cluster-name>=owned (see eks.tf: spot ASGs, and
# on-demand ASGs with a max_instance_count burst cap).
#
# scale-down-unneeded-time=20m: node must be idle 20 min before removal.
# skip-nodes-with-system-pods=false: scale down even if DaemonSet pods remain.
# Dev pods are bare pods (no controller), so CA never removes a node running one.

locals {
  # prod: grows the on-demand CPU ASGs (max_instance_count) so cold reservations
  # with a persistent disk get a node instead of waiting for one to free up.
  cluster_autoscaler_irsa = terraform.workspace == "prod"

  # The autoscaler's minor version must match the cluster's. Unpinned, helm takes
  # the newest chart (9.61.0 = CA 1.37), which watches resource.k8s.io/v1 objects
  # that a 1.33 cluster doesn't serve, so its main loop never starts.
  # An unlisted cluster version fails the plan instead of guessing.
  cluster_autoscaler_chart_version = {
    "1.33" = "9.51.0" # CA 1.33.0
    "1.35" = "9.57.0" # CA 1.35.0 (what prod-east1 runs)
  }[aws_eks_cluster.gpu_dev_cluster.version]
}

resource "helm_release" "cluster_autoscaler" {
  count = lookup({
    "prod-east1" = 1
    "prod"       = 1
  }, terraform.workspace, 0)
  name            = "cluster-autoscaler"
  repository      = "https://kubernetes.github.io/autoscaler"
  chart           = "cluster-autoscaler"
  version         = local.cluster_autoscaler_chart_version
  namespace       = "kube-system"
  cleanup_on_fail = true

  values = [yamlencode({
    autoDiscovery = {
      clusterName = aws_eks_cluster.gpu_dev_cluster.name
    }
    awsRegion = local.current_config.aws_region
    extraArgs = {
      "scale-down-unneeded-time"         = "20m"
      "scale-down-delay-after-add"       = "60m"
      "scale-down-utilization-threshold" = "0.3"
      "skip-nodes-with-system-pods"      = "false"
      "skip-nodes-with-local-storage"    = "false"
      "expander"                         = "least-waste"
      "balance-similar-node-groups"      = "true"
    }
    rbac = merge({ create = true }, local.cluster_autoscaler_irsa ? {
      serviceAccount = {
        create      = true
        name        = "cluster-autoscaler"
        annotations = { "eks.amazonaws.com/role-arn" = aws_iam_role.cluster_autoscaler[0].arn }
      }
    } : {})
    nodeSelector = { "kubernetes.io/os" = "linux" }
    tolerations = [
      { operator = "Exists" },
    ]
    resources = {
      requests = { cpu = "100m", memory = "300Mi" }
      limits   = { cpu = "200m", memory = "600Mi" }
    }
  })]

  depends_on = [aws_eks_cluster.gpu_dev_cluster]
}

# IRSA role for the autoscaler's service account. It may read ASG/EC2 metadata,
# but only resize or terminate in ASGs tagged as owned by this cluster.
resource "aws_iam_role" "cluster_autoscaler" {
  count = local.cluster_autoscaler_irsa ? 1 : 0
  name  = "${local.workspace_prefix}-cluster-autoscaler"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect = "Allow"
        Principal = {
          Federated = aws_iam_openid_connect_provider.eks.arn
        }
        Action = "sts:AssumeRoleWithWebIdentity"
        Condition = {
          StringEquals = {
            "${replace(aws_iam_openid_connect_provider.eks.url, "https://", "")}:sub" = "system:serviceaccount:kube-system:cluster-autoscaler"
            "${replace(aws_iam_openid_connect_provider.eks.url, "https://", "")}:aud" = "sts.amazonaws.com"
          }
        }
      }
    ]
  })

  tags = {
    Name        = "${local.workspace_prefix}-cluster-autoscaler"
    Environment = local.current_config.environment
  }
}

resource "aws_iam_role_policy" "cluster_autoscaler" {
  count = local.cluster_autoscaler_irsa ? 1 : 0
  name  = "${local.workspace_prefix}-cluster-autoscaler"
  role  = aws_iam_role.cluster_autoscaler[0].id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid    = "Describe"
        Effect = "Allow"
        Action = [
          "autoscaling:DescribeAutoScalingGroups",
          "autoscaling:DescribeAutoScalingInstances",
          "autoscaling:DescribeLaunchConfigurations",
          "autoscaling:DescribeScalingActivities",
          "autoscaling:DescribeTags",
          "ec2:DescribeImages",
          "ec2:DescribeInstanceTypes",
          "ec2:DescribeLaunchTemplateVersions",
          "ec2:GetInstanceTypesFromInstanceRequirements",
          "eks:DescribeNodegroup",
        ]
        Resource = "*"
      },
      {
        Sid    = "ResizeOwnedAsgs"
        Effect = "Allow"
        Action = [
          "autoscaling:SetDesiredCapacity",
          "autoscaling:TerminateInstanceInAutoScalingGroup",
        ]
        Resource = "*"
        Condition = {
          StringEquals = {
            "aws:ResourceTag/k8s.io/cluster-autoscaler/${aws_eks_cluster.gpu_dev_cluster.name}" = "owned"
          }
        }
      },
    ]
  })
}
