"""Unit tests for modules/monitoring/deploy.sh.

Runs the real deploy script, with the real helm-upgrade.sh and kubectl-apply.sh
helpers, against a throwaway upstream tree and mock kubectl/helm/uv binaries on
PATH. The helm mock renders a release as the concatenation of its values files
and arguments and stores it as the live manifest on upgrade, so a second deploy
with identical inputs is a no-op for helm_upgrade_if_changed.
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

USERNAME_B64 = "MTIzNDU2Nzg5MDEyMzQ1Ng=="
PASSWORD_B64 = "Z2xjX3NlbnRpbmVsX3Bhc3N3b3JkX3ZhbHVlX2FiY2RlZg=="  # noqa: S105  (a test fixture)
ROTATED_PASSWORD_B64 = "Z2xjX3JvdGF0ZWRfcGFzc3dvcmRfdmFsdWVfenl4d3Z1"  # noqa: S105  (a test fixture)
GRAFANA_URL = "https://prometheus-test.grafana.net/api/prom/push"

MOCKS = {
    "kubectl": """\
        #!/usr/bin/env bash
        echo "kubectl $*" >> "$MOCK_LOG"
        case "$1 $2" in
          "get namespace")
            if [[ -f "$MOCK_STATE/namespace_missing" ]]; then
              echo 'Error from server (NotFound): namespaces "monitoring" not found' >&2
              exit 1
            fi
            ;;
          "create namespace") rm -f "$MOCK_STATE/namespace_missing" ;;
          "diff -k") exit 0 ;;
          "get secret")
            if [[ ! -f "$MOCK_STATE/secret_present" ]]; then
              echo 'Error from server (NotFound): secrets "grafana-cloud-credentials" not found' >&2
              exit 1
            fi
            [[ "$*" == *'{.data.username}'* && "$*" == *'{.data.password}'* ]] || exit 2
            printf '%s\\n%s' "$(cat "$MOCK_STATE/username")" "$(cat "$MOCK_STATE/password")"
            if [[ -f "$MOCK_STATE/secret_read_error" ]]; then
              cat "$MOCK_STATE/secret_read_error" >&2
              exit 1
            fi
            ;;
          "rollout status") exit "$(cat "$MOCK_STATE/rollout_status_rc")" ;;
        esac
        exit 0
        """,
    "helm": """\
        #!/usr/bin/env bash
        echo "helm $*" >> "$MOCK_LOG"
        render() {
          while [[ $# -gt 0 ]]; do
            case "$1" in
              --namespace | --timeout | --history-max) shift 2; continue ;;
              --install | --wait | --no-hooks) shift; continue ;;
              -f) cat "$2"; shift 2; continue ;;
              *) echo "arg: $1" ;;
            esac
            shift
          done
        }
        case "$1" in
          repo) exit 0 ;;
          status)
            if [[ ! -f "$MOCK_STATE/manifest_$2" ]]; then
              echo "Error: release: not found" >&2
              exit 1
            fi
            echo '{"info": {"status": "deployed"}}'
            ;;
          template) shift 2; render "$@" ;;
          get) cat "$MOCK_STATE/manifest_$3" ;;
          upgrade)
            release="$3"
            shift 3
            render "$@" > "$MOCK_STATE/manifest_$release"
            ;;
        esac
        exit 0
        """,
    "uv": """\
        #!/usr/bin/env bash
        echo "uv $*" >> "$MOCK_LOG"
        case "$2" in
          *yaml-diff.py) cmp -s "$3" "$4" && exit 0 || exit 1 ;;
        esac
        case "$4" in
          monitoring.grafana_cloud_url) echo "$MOCK_GRAFANA_URL" ;;
          *) echo "$5" ;;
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
    for helper in ("kubectl-apply.sh", "helm-upgrade.sh"):
        shutil.copy(OSDC_ROOT / "scripts" / helper, scripts / helper)

    state = tmp_path / "state"
    state.mkdir()
    (state / "secret_present").write_text("")
    (state / "username").write_text(USERNAME_B64)
    (state / "password").write_text(PASSWORD_B64)
    (state / "rollout_status_rc").write_text("0")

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
            "MOCK_GRAFANA_URL": GRAFANA_URL,
            "HELM_READ_RETRY_SLEEP": "0",
        },
    }


def run_deploy(env):
    log = env["log"]
    log.write_text("")
    result = subprocess.run(
        ["bash", str(DEPLOY_SH), "test-cluster", "test-cluster-name", "us-east-1"],
        env=env["env"],
        cwd=env["tmp_path"],
        capture_output=True,
        text=True,
        check=False,
    )
    return result, log.read_text().splitlines()


def expected_digest(first, second):
    """The digest deploy.sh computes, taken with sha256sum as the script does."""
    out = subprocess.run(
        ["sha256sum"],
        input=f"username={first}\npassword={second}\n",
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    return out[:12]


def alloy_manifest(env):
    return (env["state"] / "manifest_alloy").read_text()


def alloy_upgrades(calls):
    return [c for c in calls if c.startswith("helm upgrade --install alloy ")]


def assert_no_secret_leak(env, result):
    texts = [result.stdout, result.stderr, env["log"].read_text()]
    manifest = env["state"] / "manifest_alloy"
    if manifest.exists():
        texts.append(manifest.read_text())
    for secret in (USERNAME_B64, PASSWORD_B64, ROTATED_PASSWORD_B64, "1234567890123456", "glc_"):
        for text in texts:
            assert secret not in text


def test_first_deploy_installs_alloy_with_digest_annotation(env):
    result, calls = run_deploy(env)

    assert result.returncode == 0, result.stderr
    assert len(alloy_upgrades(calls)) == 1
    digest = expected_digest(USERNAME_B64, PASSWORD_B64)
    assert f'osdc.io/credentials-sha256: "{digest}"' in alloy_manifest(env)
    assert "podAnnotations:" in alloy_manifest(env)
    assert not any("rollout restart" in c for c in calls)
    assert "kubectl rollout status deployment/alloy -n monitoring --timeout=3m" in calls
    assert_no_secret_leak(env, result)


def test_unchanged_redeploy_skips_upgrade_and_restart(env):
    first, _ = run_deploy(env)
    assert first.returncode == 0, first.stderr
    manifest_before = alloy_manifest(env)

    result, calls = run_deploy(env)

    assert result.returncode == 0, result.stderr
    assert not any(c.startswith("helm upgrade") for c in calls)
    assert not any("rollout restart" in c for c in calls)
    assert "kubectl rollout status deployment/alloy -n monitoring --timeout=3m" in calls
    assert "No changes detected — skipping 'alloy' upgrade." in result.stdout
    assert alloy_manifest(env) == manifest_before
    assert_no_secret_leak(env, result)


def test_password_rotation_upgrades_alloy_with_new_digest(env):
    first, _ = run_deploy(env)
    assert first.returncode == 0, first.stderr
    old_digest = expected_digest(USERNAME_B64, PASSWORD_B64)
    (env["state"] / "password").write_text(ROTATED_PASSWORD_B64)

    result, calls = run_deploy(env)

    assert result.returncode == 0, result.stderr
    new_digest = expected_digest(USERNAME_B64, ROTATED_PASSWORD_B64)
    assert new_digest != old_digest
    assert len(alloy_upgrades(calls)) == 1
    assert not any(c.startswith("helm upgrade --install kube-prometheus-stack") for c in calls)
    assert f'osdc.io/credentials-sha256: "{new_digest}"' in alloy_manifest(env)
    assert old_digest not in alloy_manifest(env)
    assert not any("rollout restart" in c for c in calls)
    assert "kubectl rollout status deployment/alloy -n monitoring --timeout=3m" in calls
    assert_no_secret_leak(env, result)


def test_digest_keeps_username_and_password_apart(env):
    assert expected_digest("ab", "c") != expected_digest("a", "bc")
    (env["state"] / "username").write_text("ab")
    (env["state"] / "password").write_text("c")
    first, _ = run_deploy(env)
    assert first.returncode == 0, first.stderr
    (env["state"] / "username").write_text("a")
    (env["state"] / "password").write_text("bc")

    result, calls = run_deploy(env)

    assert result.returncode == 0, result.stderr
    assert len(alloy_upgrades(calls)) == 1
    assert f'osdc.io/credentials-sha256: "{expected_digest("a", "bc")}"' in alloy_manifest(env)


def secret_reads(calls):
    return [c for c in calls if c.startswith("kubectl get secret grafana-cloud-credentials ")]


def test_healthy_deploy_reads_secret_once(env):
    result, calls = run_deploy(env)

    assert result.returncode == 0, result.stderr
    assert len(secret_reads(calls)) == 1
    assert len(alloy_upgrades(calls)) == 1


def test_no_secret_skips_alloy(env):
    (env["state"] / "secret_present").unlink()

    result, calls = run_deploy(env)

    assert result.returncode == 0, result.stderr
    assert "No grafana-cloud-credentials secret found, skipping Alloy" in result.stdout
    assert "ERROR" not in result.stderr
    assert not any("alloy" in c for c in calls if c.startswith(("helm", "kubectl rollout")))
    assert len(secret_reads(calls)) == 1


@pytest.mark.parametrize(
    "error",
    [
        "Error from server: etcdserver: request timed out",
        'Error from server (Forbidden): secrets "grafana-cloud-credentials" is forbidden: '
        'User "deployer" cannot get resource "secrets" in API group "" in the namespace "monitoring"',
        "The connection to the server localhost:8080 was refused - did you specify the right host or port?",
    ],
)
def test_secret_read_error_fails_deploy(env, error):
    (env["state"] / "secret_read_error").write_text(error)

    result, calls = run_deploy(env)

    assert result.returncode != 0
    assert "failed to read secret grafana-cloud-credentials in 'monitoring' (exit 1):" in result.stderr
    assert error in result.stderr
    assert "skipping Alloy" not in result.stdout
    assert not alloy_upgrades(calls)
    assert not any(c.startswith("kubectl rollout") for c in calls)
    assert "Monitoring module deployed." not in result.stdout
    assert_no_secret_leak(env, result)


@pytest.mark.parametrize("missing", ["username", "password"])
def test_secret_missing_key_fails_deploy(env, missing):
    (env["state"] / missing).write_text("")

    result, calls = run_deploy(env)

    assert result.returncode != 0
    assert "lacks a non-empty 'username' or 'password' key" in result.stderr
    assert not alloy_upgrades(calls)
    assert_no_secret_leak(env, result)


def test_unfinished_rollout_fails_deploy(env):
    first, _ = run_deploy(env)
    assert first.returncode == 0, first.stderr
    (env["state"] / "rollout_status_rc").write_text("1")

    result, calls = run_deploy(env)

    assert result.returncode != 0
    assert not alloy_upgrades(calls)
    assert "kubectl rollout status deployment/alloy -n monitoring --timeout=3m" in calls
    assert "Alloy installed" not in result.stdout


def test_existing_namespace_is_not_recreated(env):
    result, calls = run_deploy(env)

    assert result.returncode == 0, result.stderr
    assert "kubectl get namespace monitoring" in calls
    assert not any(c.startswith("kubectl create namespace") for c in calls)


def test_missing_namespace_is_created(env):
    (env["state"] / "namespace_missing").write_text("")

    result, calls = run_deploy(env)

    assert result.returncode == 0, result.stderr
    assert "kubectl create namespace monitoring" in calls
