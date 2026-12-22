# --- Read-only EKS access entries (requires API or API_AND_CONFIG_MAP authentication mode) ---
#
# AmazonEKSViewPolicy covers namespaced reads but not nodes or the OSDC CRDs;
# the osdc-readonly group gets those from the ClusterRole in
# base/kubernetes/osdc-readonly-rbac.yaml. Neither grants Secrets.

locals {
  cluster_viewer_roles = compact(split(",", var.cluster_viewer_role_names))
}

resource "aws_eks_access_entry" "cluster_viewer" {
  for_each = toset(local.cluster_viewer_roles)

  cluster_name      = aws_eks_cluster.this.name
  principal_arn     = "arn:aws:iam::${data.aws_caller_identity.current.account_id}:role/${each.value}"
  kubernetes_groups = ["osdc-readonly"]
  type              = "STANDARD"

  tags = var.tags
}

resource "aws_eks_access_policy_association" "cluster_viewer" {
  for_each = toset(local.cluster_viewer_roles)

  cluster_name  = aws_eks_cluster.this.name
  policy_arn    = "arn:aws:eks::aws:cluster-access-policy/AmazonEKSViewPolicy"
  principal_arn = aws_eks_access_entry.cluster_viewer[each.key].principal_arn

  access_scope {
    type = "cluster"
  }
}
