"""Offline tests for base/kubernetes/osdc-readonly-rbac.yaml.

The osdc-readonly group is what cluster_viewer_role_names maps a view-only IAM
role to. It must stay read-only and must never reach Secrets or a subresource
that runs code or opens a connection inside a pod or node.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

_KUBERNETES = Path(__file__).resolve().parents[2]
_MANIFEST = _KUBERNETES / "osdc-readonly-rbac.yaml"
_KUSTOMIZATION = _KUBERNETES / "kustomization.yaml"

READ_VERBS = {"get", "list", "watch"}
FORBIDDEN_RESOURCES = {
    "secrets",
    "pods/exec",
    "pods/attach",
    "pods/portforward",
    "pods/proxy",
    "services/proxy",
    "nodes/proxy",
    "serviceaccounts/token",
}
REQUIRED = {
    ("", "nodes"),
    ("karpenter.sh", "nodepools"),
    ("karpenter.sh", "nodeclaims"),
    ("karpenter.k8s.aws", "ec2nodeclasses"),
    ("actions.github.com", "autoscalingrunnersets"),
    ("actions.github.com", "autoscalinglisteners"),
    ("actions.github.com", "ephemeralrunners"),
    ("actions.github.com", "ephemeralrunnersets"),
    ("metrics.k8s.io", "nodes"),
    ("metrics.k8s.io", "pods"),
    ("monitoring.coreos.com", "prometheusrules"),
}


def _docs() -> list[dict]:
    return [d for d in yaml.safe_load_all(_MANIFEST.read_text()) if d]


def _one(kind: str) -> dict:
    matches = [d for d in _docs() if d["kind"] == kind]
    assert len(matches) == 1, f"expected one {kind}, found {len(matches)}"
    return matches[0]


def _rules() -> list[dict]:
    return _one("ClusterRole")["rules"]


def test_listed_in_base_kustomization():
    assert "osdc-readonly-rbac.yaml" in yaml.safe_load(_KUSTOMIZATION.read_text())["resources"]


def test_only_a_clusterrole_and_its_binding():
    assert sorted(d["kind"] for d in _docs()) == ["ClusterRole", "ClusterRoleBinding"]


def test_binding_maps_the_group_to_the_role():
    binding = _one("ClusterRoleBinding")
    assert binding["metadata"]["name"] == "osdc-readonly"
    assert binding["roleRef"] == {
        "apiGroup": "rbac.authorization.k8s.io",
        "kind": "ClusterRole",
        "name": _one("ClusterRole")["metadata"]["name"],
    }
    assert binding["subjects"] == [{"apiGroup": "rbac.authorization.k8s.io", "kind": "Group", "name": "osdc-readonly"}]


@pytest.mark.parametrize("rule", _rules(), ids=lambda r: ",".join(r["apiGroups"]) or "core")
def test_rule_is_read_only_and_explicit(rule):
    assert set(rule) == {"apiGroups", "resources", "verbs"}, "no resourceNames or nonResourceURLs"
    assert rule["verbs"]
    assert set(rule["verbs"]) <= READ_VERBS
    for field in ("apiGroups", "resources", "verbs"):
        assert "*" not in rule[field]
    for resource in rule["resources"]:
        assert resource not in FORBIDDEN_RESOURCES
        assert "/" not in resource, f"subresource {resource} is not allowed"
        assert "*" not in resource


def test_no_impersonation_escalation_or_bind():
    verbs = {v for rule in _rules() for v in rule["verbs"]}
    assert not verbs & {"impersonate", "escalate", "bind", "create", "update", "patch", "delete", "deletecollection"}


def test_rollout_check_resources_are_granted():
    granted = {(group, resource) for rule in _rules() for group in rule["apiGroups"] for resource in rule["resources"]}
    assert granted >= REQUIRED, f"missing {sorted(REQUIRED - granted)}"
