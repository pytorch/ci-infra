"""Unit tests for base/kubernetes/nodelocaldns/deploy.sh: when it restarts node-local-dns.

The real script runs in a throwaway upstream tree with mock kubectl/uv/sleep first on
PATH. The kubectl mock answers the kube-dns-upstream read from $UPSTREAM_SVC: "absent",
"error", or the k8s-app selector the Service carries.
"""

import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

NLD_DIR = Path(__file__).resolve().parent.parent
RESTART = "kubectl rollout restart ds node-local-dns -n kube-system"

MOCKS = {
    "kubectl": """\
        echo "kubectl $*" >>"$MOCK_LOG"
        case "$*" in
          "get svc kube-dns-upstream"*)
            case "$UPSTREAM_SVC" in
              error) echo "Error from server: etcdserver: request timed out" >&2; exit 1 ;;
              absent)
                [[ "$*" == *--ignore-not-found* ]] && exit 0
                echo "Error from server (NotFound): services not found" >&2
                exit 1
                ;;
              *) printf 'kube-dns-upstream/%s' "$UPSTREAM_SVC" ;;
            esac
            ;;
          "get svc kube-dns "*) printf 'fd12::a' ;;
          kustomize*) printf 'kind: Service\\n---\\nkind: DaemonSet\\nip: __KUBE_DNS_CLUSTER_IP__\\n' ;;
        esac
        exit 0
        """,
    "uv": f"""\
        if [[ "$2" == "--with" ]]; then shift 4; exec "{sys.executable}" "$@"; fi
        echo "$5"
        """,
    "sleep": "exit 0\n",
}

KUBECTL_APPLY_STUB = """\
kubectl_apply_if_changed() { echo "apply $(basename "$2")" >>"$MOCK_LOG"; }
"""


@pytest.fixture
def deploy(tmp_path):
    bin_dir = tmp_path / "bin"
    scripts = tmp_path / "upstream" / "scripts"
    for path in (bin_dir, scripts, tmp_path / "tmp"):
        path.mkdir(parents=True)
    for name, body in MOCKS.items():
        mock = bin_dir / name
        mock.write_text("#!/usr/bin/env bash\n" + textwrap.dedent(body))
        mock.chmod(0o755)
    (scripts / "mise-activate.sh").write_text("")
    (scripts / "kubectl-apply.sh").write_text(KUBECTL_APPLY_STUB)
    script = shutil.copy(NLD_DIR / "deploy.sh", tmp_path / "deploy.sh")
    log = tmp_path / "calls.log"

    def run(upstream_svc):
        result = subprocess.run(
            ["bash", str(script), "test-cluster"],
            env={
                "PATH": f"{bin_dir}:/usr/bin:/bin",
                "TMPDIR": str(tmp_path / "tmp"),
                "OSDC_UPSTREAM": str(tmp_path / "upstream"),
                "MOCK_LOG": str(log),
                "UPSTREAM_SVC": upstream_svc,
            },
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        return result, log.read_text().splitlines()

    return run


def applies(calls):
    return [c for c in calls if c.startswith("apply ")]


def test_existing_service_does_not_restart_dns(deploy):
    result, calls = deploy("kube-dns")
    assert result.returncode == 0, result.stdout + result.stderr
    assert applies(calls) == ["apply services.yaml", "apply rest.yaml"]
    assert RESTART not in calls


def test_absent_service_restarts_dns_after_the_applies(deploy):
    result, calls = deploy("absent")
    assert result.returncode == 0, result.stdout + result.stderr
    assert applies(calls) == ["apply services.yaml", "apply rest.yaml"]
    assert calls[-1] == RESTART


def test_unreadable_service_fails_without_applying_or_restarting(deploy):
    result, calls = deploy("error")
    assert result.returncode != 0
    assert "could not read Service kube-system/kube-dns-upstream" in result.stderr
    assert "request timed out" in result.stderr
    assert applies(calls) == []
    assert RESTART not in calls


@pytest.mark.parametrize("selector", ["coredns", ""])
def test_foreign_service_is_refused(deploy, selector):
    result, calls = deploy(selector)
    assert result.returncode != 0
    assert "Refusing to overwrite" in result.stderr
    assert applies(calls) == []
    assert RESTART not in calls
