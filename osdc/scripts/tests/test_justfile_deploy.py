"""Static checks on the justfile's deploy recipes.

Parses the justfile text into recipes (a header at column 0, then the
indented body) and checks how they apply manifests and delegate Harbor.
"""

import os
import re
from pathlib import Path

import pytest

OSDC = Path(__file__).resolve().parents[2]
JUSTFILE = OSDC / "justfile"
HARBOR_DEPLOY_SH = OSDC / "base" / "kubernetes" / "harbor" / "deploy.sh"

HEADER = re.compile(r"^(@?[A-Za-z_][A-Za-z0-9_-]*)(?:\s[^:]*)?:(?!=)")


def parse_recipes(text: str) -> dict[str, str]:
    recipes: dict[str, list[str]] = {}
    current = None
    for line in text.splitlines():
        if line and not line[0].isspace():
            match = HEADER.match(line)
            current = match.group(1).lstrip("@") if match else None
            if current:
                recipes[current] = []
            continue
        if current is not None:
            recipes[current].append(line)
    return {name: "\n".join(body) for name, body in recipes.items()}


@pytest.fixture(scope="module")
def recipes() -> dict[str, str]:
    return parse_recipes(JUSTFILE.read_text())


@pytest.mark.parametrize(
    ("recipe", "target"),
    [
        ("deploy-base", "{{UPSTREAM}}/base/kubernetes/"),
        ("deploy-module", '"$MODULE_DIR/kubernetes/"'),
    ],
)
def test_kustomize_apply_skips_unchanged(recipes, recipe, target):
    body = recipes[recipe]
    assert 'source "{{UPSTREAM}}/scripts/kubectl-apply.sh"' in body
    assert f"kubectl_apply_if_changed -k {target}" in body
    assert not re.search(r"\bkubectl apply\b", body)


def test_deploy_harbor_delegates_to_script(recipes):
    body = recipes["_deploy-harbor"]
    assert 'exec "{{UPSTREAM}}/base/kubernetes/harbor/deploy.sh" "{{cluster}}"' in body
    assert 'export OSDC_UPSTREAM="{{UPSTREAM}}"' in body
    assert "kubectl" not in body
    assert "helm" not in body


def test_configure_harbor_projects_delegates_to_script(recipes):
    body = recipes["_configure-harbor-projects"]
    assert 'exec "{{UPSTREAM}}/base/kubernetes/harbor/deploy.sh" --configure-projects-only' in body
    assert "port-forward" not in body


def test_deploy_base_still_calls_deploy_harbor(recipes):
    assert 'just _deploy-harbor "$CLUSTER"' in recipes["deploy-base"]


def test_harbor_deploy_script_is_executable():
    assert HARBOR_DEPLOY_SH.is_file()
    assert os.access(HARBOR_DEPLOY_SH, os.X_OK)
