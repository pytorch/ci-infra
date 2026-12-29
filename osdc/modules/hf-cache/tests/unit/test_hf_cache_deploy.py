"""Unit tests for modules/hf-cache/deploy.sh.

Runs the real deploy script, with the real kubectl-apply.sh helper, against a
throwaway upstream tree and mock kubectl/uv/tofu binaries on PATH. Every mock
call is appended to a single log so the tests can check which writes happen.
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

ROLE_ARN = "arn:aws:iam::123456789012:role/hf-cache-mount"
OTHER_ARN = "arn:aws:iam::123456789012:role/previous"
TIERS = ["hf-cache-mount", "hf-cache-mount-gpu1", "hf-cache-mount-gpu2", "hf-cache-mount-gpu4", "hf-cache-mount-gpu8"]

MOCKS = {
    "kubectl": """\
        #!/usr/bin/env bash
        echo "kubectl $*" >> "$MOCK_LOG"
        case "$1 $2" in
          "get sa")
            if [[ -f "$MOCK_STATE/sa_error" ]]; then
              cat "$MOCK_STATE/sa_error" >&2
              exit 1
            fi
            printf '%s' "$(cat "$MOCK_STATE/sa_arn")"
            ;;
          "get daemonset") printf '3 3 5 5' ;;
          "annotate sa") exit "$(cat "$MOCK_STATE/annotate_rc")" ;;
          "create configmap") printf 'apiVersion: v1\\nkind: ConfigMap\\n' ;;
        esac
        exit 0
        """,
    "uv": """\
        #!/usr/bin/env bash
        echo "uv $*" >> "$MOCK_LOG"
        case "$4" in
          state_bucket) echo "test-bucket" ;;
          modules) echo "hf-cache" ;;
          *) [[ $# -ge 5 ]] && echo "$5" ;;
        esac
        exit 0
        """,
    "tofu": """\
        #!/usr/bin/env bash
        echo "tofu $*" >> "$MOCK_LOG"
        case "$3" in
          role_arn) echo "$MOCK_ROLE_ARN" ;;
          hf_cache_bucket) echo "hf-cache-bucket" ;;
        esac
        exit 0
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
    shutil.copy(OSDC_ROOT / "scripts" / "kubectl-apply.sh", scripts / "kubectl-apply.sh")
    shutil.copy(OSDC_ROOT / "scripts" / "state-config.sh", scripts / "state-config.sh")
    lib = upstream / "base" / "kubernetes" / "node-taint-remover" / "lib"
    lib.mkdir(parents=True)
    (lib / "taint_remover.py").write_text("")

    state = tmp_path / "state"
    state.mkdir()
    (state / "annotate_rc").write_text("0")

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
            "MOCK_ROLE_ARN": ROLE_ARN,
        },
    }


def run_deploy(env, *, sa_arn="", sa_error=None, annotate_rc=0):
    (env["state"] / "sa_arn").write_text(sa_arn)
    if sa_error is not None:
        (env["state"] / "sa_error").write_text(sa_error)
    (env["state"] / "annotate_rc").write_text(str(annotate_rc))
    result = subprocess.run(
        ["bash", str(DEPLOY_SH), "test-cluster", "test-cluster-name", "us-east-1"],
        env=env["env"],
        cwd=env["tmp_path"],
        capture_output=True,
        text=True,
        check=False,
    )
    return result, env["log"].read_text().splitlines()


ANNOTATE = f"kubectl annotate sa hf-cache-mount -n hf-cache eks.amazonaws.com/role-arn={ROLE_ARN} --overwrite"


def _calls(calls, prefix):
    return [c for c in calls if c.startswith(prefix)]


def _rollout_waits(calls):
    return [c.split()[3] for c in _calls(calls, "kubectl get daemonset")]


def test_matching_annotation_skips_annotate_and_still_waits_for_rollout(env):
    result, calls = run_deploy(env, sa_arn=ROLE_ARN)
    assert result.returncode == 0, result.stdout + result.stderr
    assert _calls(calls, "kubectl annotate") == []
    assert "already annotated" in result.stdout
    assert _rollout_waits(calls) == TIERS


@pytest.mark.parametrize("sa_arn", [OTHER_ARN, ""], ids=["changed", "absent"])
def test_changed_or_absent_annotation_is_written(env, sa_arn):
    result, calls = run_deploy(env, sa_arn=sa_arn)
    assert result.returncode == 0, result.stdout + result.stderr
    assert _calls(calls, "kubectl annotate") == [ANNOTATE]
    assert _rollout_waits(calls) == TIERS


def test_annotation_read_is_after_base_apply(env):
    _, calls = run_deploy(env, sa_arn=OTHER_ARN)
    kustomize = next(i for i, c in enumerate(calls) if c.startswith("kubectl diff -k"))
    read = next(i for i, c in enumerate(calls) if c.startswith("kubectl get sa hf-cache-mount"))
    assert kustomize < read < calls.index(ANNOTATE)


def test_read_error_is_reported_and_annotates(env):
    result, calls = run_deploy(env, sa_error="Error from server (InternalError): etcdserver: request timed out")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "could not read the hf-cache-mount ServiceAccount" in result.stderr
    assert "etcdserver: request timed out" in result.stderr
    assert _calls(calls, "kubectl annotate") == [ANNOTATE]


def test_missing_service_account_fails_the_deploy(env):
    result, calls = run_deploy(
        env,
        sa_error='Error from server (NotFound): serviceaccounts "hf-cache-mount" not found',
        annotate_rc=1,
    )
    assert result.returncode != 0
    assert _calls(calls, "kubectl annotate") == [ANNOTATE]
    assert _calls(calls, "kubectl get daemonset") == []
