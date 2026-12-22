"""Unit tests for modules/karpenter/deploy.sh.

Runs the real deploy script against a throwaway upstream tree and mock
kubectl/helm/uv/tofu/aws binaries on PATH. Every mock call is appended to a
single log so the tests can check which writes happen, and in what order.
"""

import shutil
import stat
import subprocess
import textwrap
from pathlib import Path

import pytest

MODULE_DIR = Path(__file__).resolve().parents[2]
DEPLOY_SH = MODULE_DIR / "deploy.sh"
OSDC_ROOT = MODULE_DIR.parents[1]


def _read_version() -> str:
    for line in DEPLOY_SH.read_text().splitlines():
        if line.startswith("KARPENTER_VERSION="):
            return line.split("=", 1)[1].strip('"')
    raise AssertionError("KARPENTER_VERSION not found in deploy.sh")


KARPENTER_VERSION = _read_version()

CRDS = [
    "customresourcedefinition.apiextensions.k8s.io/ec2nodeclasses.karpenter.k8s.aws",
    "customresourcedefinition.apiextensions.k8s.io/nodeclaims.karpenter.sh",
    "customresourcedefinition.apiextensions.k8s.io/nodepools.karpenter.sh",
]

MOCKS = {
    "kubectl": """\
        #!/usr/bin/env bash
        echo "kubectl $*" >> "$MOCK_LOG"
        if [[ "$1" == "get" && "$2" == "crds" ]]; then
          cat "$MOCK_STATE/crds"
        fi
        exit 0
        """,
    "helm": """\
        #!/usr/bin/env bash
        echo "helm $*" >> "$MOCK_LOG"
        case "$1" in
          registry) cat >/dev/null ;;
          list)
            if [[ -s "$MOCK_STATE/crd_chart" ]]; then
              echo "- app_version: x"
              echo "  chart: $(cat "$MOCK_STATE/crd_chart")"
              echo "  name: karpenter-crd"
            else
              echo "[]"
            fi
            ;;
        esac
        exit 0
        """,
    "uv": """\
        #!/usr/bin/env bash
        echo "uv $*" >> "$MOCK_LOG"
        case "$4" in
          state_bucket) echo "test-bucket" ;;
          has-module) exit 1 ;;
          *) [[ $# -ge 5 ]] && echo "$5" ;;
        esac
        exit 0
        """,
    "tofu": """\
        #!/usr/bin/env bash
        echo "tofu $*" >> "$MOCK_LOG"
        [[ "$1" == "output" ]] && echo "tf-$3"
        exit 0
        """,
    "aws": """\
        #!/usr/bin/env bash
        echo "aws $*" >> "$MOCK_LOG"
        echo "token"
        """,
}


@pytest.fixture
def env(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in MOCKS.items():
        path = bin_dir / name
        path.write_text(textwrap.dedent(body))
        path.chmod(path.stat().st_mode | stat.S_IEXEC)

    upstream = tmp_path / "upstream"
    scripts = upstream / "scripts"
    scripts.mkdir(parents=True)
    (scripts / "mise-activate.sh").write_text("")
    shutil.copy(OSDC_ROOT / "scripts" / "state-config.sh", scripts / "state-config.sh")
    (scripts / "helm-upgrade.sh").write_text(
        'helm_upgrade_if_changed() { echo "helm_upgrade_if_changed $*" >> "$MOCK_LOG"; }\n'
    )
    (upstream / "modules" / "eks" / "terraform").mkdir(parents=True)

    state = tmp_path / "state"
    state.mkdir()
    (state / "crds").write_text(
        "\n".join([*CRDS, "customresourcedefinition.apiextensions.k8s.io/other.example.com"]) + "\n"
    )
    (state / "crd_chart").write_text("")

    return {
        "tmp_path": tmp_path,
        "state": state,
        "log": tmp_path / "calls.log",
        "env": {
            "PATH": f"{bin_dir}:/usr/bin:/bin",
            "HOME": str(tmp_path),
            "OSDC_ROOT": str(upstream),
            "OSDC_UPSTREAM": str(upstream),
            "MOCK_LOG": str(tmp_path / "calls.log"),
            "MOCK_STATE": str(state),
        },
    }


def run_deploy(env, *, crd_chart="", force=False):
    (env["state"] / "crd_chart").write_text(crd_chart)
    run_env = dict(env["env"])
    if force:
        run_env["HELM_FORCE_UPGRADE"] = "1"
    result = subprocess.run(
        ["bash", str(DEPLOY_SH), "test-cluster", "test-cluster-name", "us-east-1"],
        env=run_env,
        cwd=env["tmp_path"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    calls = env["log"].read_text().splitlines()
    return result, calls


def _index(calls, prefix):
    return next(i for i, c in enumerate(calls) if c.startswith(prefix))


def _adoption_calls(calls):
    return [c for c in calls if c.startswith(("kubectl label", "kubectl annotate"))]


def test_current_crd_chart_skips_adoption_and_crd_upgrade(env):
    result, calls = run_deploy(env, crd_chart=f"karpenter-crd-{KARPENTER_VERSION}")
    assert _adoption_calls(calls) == []
    assert not any(c.startswith("kubectl get crds") for c in calls)
    assert not any(c.startswith("helm upgrade --install karpenter-crd") for c in calls)
    assert f"Karpenter CRDs already at v{KARPENTER_VERSION}. Skipping." in result.stdout
    assert any(c.startswith("helm_upgrade_if_changed karpenter karpenter") for c in calls)


@pytest.mark.parametrize(
    ("crd_chart", "force"),
    [
        pytest.param("", False, id="absent"),
        pytest.param("karpenter-crd-0.0.1", False, id="outdated"),
        pytest.param(f"karpenter-crd-{KARPENTER_VERSION}", True, id="forced"),
    ],
)
def test_crd_chart_install_adopts_karpenter_crds_first(env, crd_chart, force):
    _, calls = run_deploy(env, crd_chart=crd_chart, force=force)
    adoption = _adoption_calls(calls)
    expected = []
    for crd in CRDS:
        expected.append(f"kubectl label {crd} app.kubernetes.io/managed-by=Helm --overwrite")
        expected.append(
            f"kubectl annotate {crd} meta.helm.sh/release-name=karpenter-crd "
            "meta.helm.sh/release-namespace=karpenter --overwrite"
        )
    assert adoption == expected
    upgrade = _index(calls, "helm upgrade --install karpenter-crd")
    assert all(calls.index(c) < upgrade for c in adoption)
    assert f"--version {KARPENTER_VERSION}" in calls[upgrade]


def test_crd_chart_install_without_existing_crds(env):
    (env["state"] / "crds").write_text("")
    _, calls = run_deploy(env)
    assert _adoption_calls(calls) == []
    assert any(c.startswith("helm upgrade --install karpenter-crd") for c in calls)
