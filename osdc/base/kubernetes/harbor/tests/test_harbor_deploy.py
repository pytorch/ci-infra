"""Unit tests for base/kubernetes/harbor/deploy.sh.

The script runs against a temporary OSDC_UPSTREAM tree (the real
kubectl-apply.sh and pdb.yaml.tpl, stub helm-upgrade.sh, mise-activate.sh and
state-config.sh) with mock kubectl, curl, tofu, aws, uv, just, helm, openssl
and sleep first on PATH. Mocks append their arguments to <name>.calls.
"""

import base64
import os
import shutil
import subprocess
from pathlib import Path

import pytest

OSDC = Path(__file__).resolve().parents[4]
DEPLOY_SH = OSDC / "base" / "kubernetes" / "harbor" / "deploy.sh"
REAL_SLEEP = shutil.which("sleep")

S3_SECRET = "Qm7vTz" * 8
S3_SECRET_B64 = base64.b64encode(S3_SECRET.encode()).decode()
ADMIN_PW = "AdminPw0123456789"
ECR_HOST = "123456789012.dkr.ecr.us-east-1.amazonaws.com"

KUBECTL = r"""
case "$1" in
  get)
    case "$2" in
      namespace) exit 0 ;;
      secret)
        case "$3" in
          harbor-admin-password | harbor-db-password)
            if [[ "$*" == *jsonpath* ]]; then printf '%s' "$ADMIN_PW_B64"; fi
            exit 0
            ;;
          *) exit 1 ;;
        esac
        ;;
      configmap)
        case "$ECR_CM_MODE" in
          value:*) printf '%s' "${ECR_CM_MODE#value:}"; exit 0 ;;
          notfound)
            echo 'Error from server (NotFound): configmaps "registry-mirror-ecr" not found' >&2
            exit 1
            ;;
          *)
            echo 'Unable to connect to the server: dial tcp 10.0.0.1:443: i/o timeout' >&2
            exit 1
            ;;
        esac
        ;;
    esac
    ;;
  diff) exit "${KUBECTL_DIFF_RC:-1}" ;;
  apply)
    manifest=""
    if [[ "$3" == "-" ]]; then manifest=$(cat); else manifest=$(cat "$3"); fi
    printf '%s\n---\n' "$manifest" >>"$0.applied"
    if [[ "$manifest" == *"kind: Secret"* && "${KUBECTL_SECRET_APPLY_FAIL:-}" == 1 ]]; then
      echo "The Secret is invalid: $manifest" >&2
      exit 1
    fi
    exit 0
    ;;
  create)
    if [[ "$*" == *--dry-run=client* ]]; then
      if [[ "$2" == secret ]]; then
        val=""
        for a in "$@"; do
          case "$a" in --from-literal=REGISTRY_STORAGE_S3_SECRETKEY=*) val="${a#*=}"; val="${val#*=}" ;; esac
        done
        printf 'apiVersion: v1\nkind: Secret\nmetadata:\n  name: %s\ndata:\n  SECRETKEY: %s\n' \
          "$4" "$(printf '%s' "$val" | base64 -w0)"
      else
        printf 'apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: %s\n' "$3"
      fi
    fi
    exit 0
    ;;
  port-forward) exec "$REAL_SLEEP" 300 ;;
esac
exit 0
"""

CURL = r"""
if [[ "$*" == *"/api/v2.0/health"* ]]; then exit "${CURL_HEALTH_RC:-0}"; fi
if [[ "$*" == *"-X PUT"* ]]; then printf '%s' "${CURL_PUT_CODE:-401}"; fi
exit 0
"""

TOFU = r"""
if [[ "$1" == output ]]; then
  case "$3" in
    harbor_role_arn) echo "arn:aws:iam::123456789012:role/harbor" ;;
    harbor_s3_bucket) echo "harbor-bucket" ;;
    harbor_s3_access_key_id) echo "AKIAEXAMPLE" ;;
    harbor_s3_secret_access_key) echo "$S3_SECRET" ;;
    aws_region) echo "us-east-1" ;;
  esac
fi
exit 0
"""

UV = r"""
if [[ "$2" == *cluster-config.py ]]; then
  line=$(grep -m1 "^$4=" "$CFG_FILE" || true)
  if [[ -n "$line" ]]; then printf '%s\n' "${line#*=}"; else printf '%s\n' "${5:-}"; fi
  exit 0
fi
exit 0
"""


def write_mock(bin_dir: Path, name: str, body: str) -> None:
    path = bin_dir / name
    path.write_text(f'#!/usr/bin/env bash\necho "$*" >>"$0.calls"\n{body}')
    path.chmod(0o755)


def calls(bin_dir: Path, name: str) -> list[str]:
    log = bin_dir / f"{name}.calls"
    return log.read_text().splitlines() if log.exists() else []


@pytest.fixture
def env(tmp_path):
    upstream = tmp_path / "osdc"
    (upstream / "scripts" / "python").mkdir(parents=True)
    (upstream / "modules" / "eks" / "terraform").mkdir(parents=True)
    (upstream / "base" / "helm" / "harbor").mkdir(parents=True)
    (upstream / "base" / "kubernetes" / "harbor").mkdir(parents=True)
    shutil.copy(OSDC / "scripts" / "kubectl-apply.sh", upstream / "scripts")
    shutil.copy(OSDC / "base" / "kubernetes" / "harbor" / "pdb.yaml.tpl", upstream / "base" / "kubernetes" / "harbor")
    (upstream / "scripts" / "mise-activate.sh").write_text("")
    (upstream / "scripts" / "state-config.sh").write_text('export STATE_REGION="us-west-2"\n')
    (upstream / "scripts" / "helm-upgrade.sh").write_text(
        'helm_upgrade_by_input_hash() { echo "$*" >>"$HELM_HASH_LOG"; }\n'
    )
    (upstream / "base" / "helm" / "harbor" / "values.yaml").write_text("")

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    write_mock(bin_dir, "kubectl", KUBECTL)
    write_mock(bin_dir, "curl", CURL)
    write_mock(bin_dir, "tofu", TOFU)
    write_mock(bin_dir, "uv", UV)
    write_mock(bin_dir, "aws", "echo 123456789012\n")
    write_mock(bin_dir, "openssl", "echo generatedpassword\n")
    for name in ("just", "helm", "sleep"):
        write_mock(bin_dir, name, "exit 0\n")

    cfg = tmp_path / "cfg.txt"
    cfg.write_text("state_bucket=state-bucket\n")
    (tmp_path / "tmp").mkdir()
    return {
        "tmp": tmp_path,
        "bin": bin_dir,
        "cfg": cfg,
        "upstream": upstream,
        "vars": {
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "HOME": str(tmp_path),
            "TMPDIR": str(tmp_path / "tmp"),
            "OSDC_UPSTREAM": str(upstream),
            "OSDC_ROOT": str(upstream),
            "CFG_FILE": str(cfg),
            "HELM_HASH_LOG": str(tmp_path / "helm_hash.log"),
            "REAL_SLEEP": REAL_SLEEP,
            "ADMIN_PW_B64": base64.b64encode(ADMIN_PW.encode()).decode(),
            "S3_SECRET": S3_SECRET,
            "ECR_CM_MODE": "notfound",
        },
    }


def run(env, *args, pullthrough=False, **extra):
    if pullthrough:
        env["cfg"].write_text(
            f"state_bucket=state-bucket\nharbor.ecr_pullthrough=true\nharbor.ecr_pullthrough_registry={ECR_HOST}\n"
        )
    result = subprocess.run(
        ["bash", str(DEPLOY_SH), *(args or ("test-cluster",))],
        capture_output=True,
        text=True,
        env={**env["vars"], **extra},
        cwd=env["tmp"],
        timeout=60,
        check=False,
    )
    return result, result.stdout + result.stderr


def kubectl_calls(env, prefix: str) -> list[str]:
    return [c for c in calls(env["bin"], "kubectl") if c.startswith(prefix)]


def configure_calls(env) -> list[str]:
    return [c for c in calls(env["bin"], "uv") if "configure_harbor_projects.py" in c]


# ============================================================================
# Port-forward and password migration
# ============================================================================


def test_full_deploy_opens_one_port_forward_shared_by_migration_and_projects(env):
    result, out = run(env)
    assert result.returncode == 0, out
    pf = kubectl_calls(env, "port-forward")
    assert pf == ["port-forward --address 127.0.0.1 -n harbor-system svc/harbor 8080:80"]
    puts = [c for c in calls(env["bin"], "curl") if "-X PUT" in c]
    assert len(puts) == 1
    assert "http://localhost:8080/api/v2.0/users/1/password" in puts[0]
    health = [c for c in calls(env["bin"], "curl") if "/health" in c]
    assert len(health) == 1
    configure = configure_calls(env)
    assert len(configure) == 1
    assert "--harbor-url http://localhost:8080" in configure[0]
    assert f"--admin-password {ADMIN_PW}" in configure[0]
    assert "Harbor deployed." in out


def test_password_401_means_already_up_to_date(env):
    result, out = run(env, CURL_PUT_CODE="401")
    assert result.returncode == 0, out
    assert "Password already up to date" in out


def test_password_200_means_migrated(env):
    result, out = run(env, CURL_PUT_CODE="200")
    assert result.returncode == 0, out
    assert "Admin password migrated from default" in out


def test_password_other_code_warns_and_deploy_continues(env):
    result, out = run(env, CURL_PUT_CODE="500")
    assert result.returncode == 0, out
    assert "Warning: password migration returned HTTP 500" in out
    assert len(configure_calls(env)) == 1
    assert "Harbor deployed." in out


def test_harbor_api_unreachable_fails_and_kills_port_forward(env):
    result, out = run(env, CURL_HEALTH_RC="7")
    assert result.returncode != 0
    assert "Harbor API not reachable after 12 attempts" in out
    assert len([c for c in calls(env["bin"], "curl") if "/health" in c]) == 12
    assert not configure_calls(env)


def test_configure_projects_only_mode(env):
    result, out = run(env, "--configure-projects-only")
    assert result.returncode == 0, out
    assert len(kubectl_calls(env, "port-forward")) == 1
    assert not [c for c in calls(env["bin"], "curl") if "-X PUT" in c]
    assert not calls(env["bin"], "tofu")
    configure = configure_calls(env)
    assert len(configure) == 1
    assert "--harbor-url http://localhost:8080" in configure[0]
    assert "--ecr-registry-url" not in configure[0]


# ============================================================================
# registry-mirror-ecr ConfigMap
# ============================================================================


def test_ecr_configmap_read_error_fails_without_restart(env):
    result, out = run(env, pullthrough=True, ECR_CM_MODE="error")
    assert result.returncode != 0
    assert "failed to read ConfigMap kube-system/registry-mirror-ecr" in out
    assert "i/o timeout" in out
    assert not kubectl_calls(env, "rollout restart")
    assert not kubectl_calls(env, "create configmap")
    assert not configure_calls(env)


def test_ecr_configmap_absent_with_pullthrough_creates_and_restarts(env):
    result, out = run(env, pullthrough=True, ECR_CM_MODE="notfound")
    assert result.returncode == 0, out
    create = kubectl_calls(env, "create configmap registry-mirror-ecr")
    assert len(create) == 1
    assert f"--from-literal=registry={ECR_HOST}" in create[0]
    assert kubectl_calls(env, "rollout restart") == ["rollout restart daemonset/registry-mirror-config -n kube-system"]
    configure = configure_calls(env)
    assert f"--ecr-registry-url https://{ECR_HOST}" in configure[0]
    assert f"--ecr-secret-key {S3_SECRET}" in configure[0]


def test_ecr_configmap_unchanged_does_not_restart(env):
    result, out = run(env, pullthrough=True, ECR_CM_MODE=f"value:{ECR_HOST}")
    assert result.returncode == 0, out
    assert not kubectl_calls(env, "rollout restart")
    assert not kubectl_calls(env, "create configmap")


def test_ecr_configmap_absent_without_pullthrough_does_not_restart(env):
    result, out = run(env, ECR_CM_MODE="notfound")
    assert result.returncode == 0, out
    assert not kubectl_calls(env, "rollout restart")
    assert not kubectl_calls(env, "delete configmap")


def test_ecr_configmap_present_without_pullthrough_deletes_and_restarts(env):
    result, out = run(env, ECR_CM_MODE=f"value:{ECR_HOST}")
    assert result.returncode == 0, out
    assert len(kubectl_calls(env, "delete configmap registry-mirror-ecr")) == 1
    assert len(kubectl_calls(env, "rollout restart")) == 1


# ============================================================================
# Namespace, ServiceAccount and S3 Secret
# ============================================================================


def test_existing_namespace_is_not_recreated(env):
    result, out = run(env)
    assert result.returncode == 0, out
    assert kubectl_calls(env, "get namespace harbor-system")
    assert not kubectl_calls(env, "create namespace")


def test_unchanged_manifests_are_not_applied(env):
    result, out = run(env, KUBECTL_DIFF_RC="0")
    assert result.returncode == 0, out
    assert not kubectl_calls(env, "apply")
    assert len(kubectl_calls(env, "diff")) == 3


def test_changed_service_account_is_applied(env):
    result, out = run(env)
    assert result.returncode == 0, out
    applied = (env["bin"] / "kubectl.applied").read_text()
    assert "kind: ServiceAccount" in applied
    assert 'eks.amazonaws.com/role-arn: "arn:aws:iam::123456789012:role/harbor"' in applied


def test_s3_secret_never_printed_on_success(env):
    result, out = run(env)
    assert result.returncode == 0, out
    assert "kind: Secret" in (env["bin"] / "kubectl.applied").read_text()
    assert S3_SECRET not in out
    assert S3_SECRET_B64 not in out


def test_s3_secret_never_printed_when_apply_fails(env):
    result, out = run(env, KUBECTL_SECRET_APPLY_FAIL="1")
    assert result.returncode != 0
    assert "output suppressed to protect Secret data" in out
    assert S3_SECRET not in out
    assert S3_SECRET_B64 not in out
    assert not kubectl_calls(env, "port-forward")
