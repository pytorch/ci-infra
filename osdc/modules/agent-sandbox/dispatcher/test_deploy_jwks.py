"""deploy.sh's signing-key fetch: skipped while the keys are fresh, fatal only when the
cluster has no keys to fall back on.

Runs the real block from deploy.sh under bash, with a fake `kubectl` on PATH and a fake
`uv` that runs scripts/jwks_check.py with this interpreter.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt.algorithms import RSAAlgorithm

DEPLOY_SH = Path(__file__).resolve().parent.parent / "deploy.sh"

FAKE_KUBECTL = """#!/usr/bin/env bash
case "$1 $2" in
  "create job") echo "$*" >> "$FAKE_CREATE_LOG"; exit "${FAKE_CREATE:-0}" ;;
  "wait --for=condition=complete") echo "$*" >> "${FAKE_WAIT_LOG:-/dev/null}"; exit "${FAKE_WAIT:-0}" ;;
  "delete job") exit 0 ;;
  "get configmap")
    [[ "${FAKE_GET:-0}" == 0 ]] || exit "$FAKE_GET"
    printf '%s' "${FAKE_KEYS:-}" ;;
  "get deployment")
    [[ "${FAKE_GET_DEPLOYMENT:-0}" == 0 ]] || exit "$FAKE_GET_DEPLOYMENT"
    printf '%s' "${FAKE_REQUIRE_AUTH:-true}" ;;
esac
"""

FAKE_UV = f"""#!/usr/bin/env bash
[[ "$1" == run ]] && shift
[[ "$1" == --project ]] && shift 2
exec {sys.executable} "$@"
"""

HOUR = 3600
_PUBLIC_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048).public_key()
RSA_JWK = {**RSAAlgorithm.to_jwk(_PUBLIC_KEY, as_dict=True), "kid": "k1", "use": "sig", "alg": "RS256"}


def keys(age_s: float = HOUR, key_list=None) -> str:
    """A refresher-shaped document, holding a real RSA key unless told otherwise."""
    key_list = [RSA_JWK] if key_list is None else list(key_list)
    return json.dumps({"fetched_at": time.time() - age_s, "jwks": {"keys": key_list}})


def _jwks_block() -> str:
    text = DEPLOY_SH.read_text()
    start = text.index("JWKS_CHECK=(")
    end = text.index("# --- Prune objects")
    return text[start:end]


def _fakes(tmp_path) -> dict:
    for name, body in (("kubectl", FAKE_KUBECTL), ("uv", FAKE_UV)):
        path = tmp_path / name
        path.write_text(body)
        path.chmod(0o755)
    return {
        **os.environ,
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "FAKE_CREATE_LOG": str(tmp_path / "create.log"),
    }


def _prelude() -> str:
    return (
        f"set -euo pipefail\nNAMESPACE=ai-sandbox\nMODULE_DIR={DEPLOY_SH.parent}\nUPSTREAM_ROOT=/unused\n"
        'DISPATCHER_IMAGE=dispatcher:new\nJWKS_IMAGE_BEFORE="${FAKE_IMAGE_BEFORE-dispatcher:new}"\n'
    )


def run_block(tmp_path, **fake) -> subprocess.CompletedProcess:
    # The block records a fatal key problem in JWKS_FATAL; the end of deploy.sh (tested
    # separately) turns it into the failing exit.
    script = _prelude() + _jwks_block() + '[[ -z "$JWKS_FATAL" ]] || exit 1\necho REACHED_END\n'
    env = {**_fakes(tmp_path), **{k.upper(): v for k, v in fake.items()}}
    return subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True, timeout=60, check=False)


def job_created(tmp_path) -> bool:
    log = tmp_path / "create.log"
    return log.exists() and "jwks-refresher-deploy-" in log.read_text()


def test_a_successful_fetch_continues(tmp_path):
    done = run_block(tmp_path)
    assert done.returncode == 0
    assert job_created(tmp_path)
    assert "REACHED_END" in done.stdout


def test_fresh_valid_keys_skip_the_refresh_job(tmp_path):
    done = run_block(tmp_path, fake_keys=keys(age_s=HOUR))
    assert done.returncode == 0, done.stderr
    assert not job_created(tmp_path)
    assert "no refresh Job" in done.stdout
    assert "REACHED_END" in done.stdout


@pytest.mark.parametrize(
    ("fake", "why"),
    [
        ({"fake_image_before": "dispatcher:old"}, "image changed"),
        ({"fake_image_before": ""}, "image changed"),
        ({"jwks_force_refresh": "1"}, "JWKS_FORCE_REFRESH set"),
    ],
    ids=["new-image", "image-unknown", "forced"],
)
def test_fresh_keys_are_still_refreshed_when_the_refresher_must_be_exercised(tmp_path, fake, why):
    done = run_block(tmp_path, fake_keys=keys(age_s=HOUR), **fake)
    assert done.returncode == 0, done.stderr
    assert job_created(tmp_path)
    assert why in done.stdout


def test_a_broken_new_refresher_is_reported_while_the_old_keys_still_serve(tmp_path):
    done = run_block(tmp_path, fake_keys=keys(age_s=HOUR), fake_image_before="dispatcher:old", fake_wait="1")
    assert done.returncode == 0, done.stderr
    assert "did not complete" in done.stdout
    assert "The previous signing keys stay in use" in done.stdout


def test_the_refreshers_image_is_read_before_the_apply_replaces_it():
    text = DEPLOY_SH.read_text()
    assert text.index("JWKS_IMAGE_BEFORE=$(kubectl get cronjob jwks-refresher") < text.index(
        "| kubectl_apply_if_changed -f -"
    )


@pytest.mark.parametrize(
    "existing",
    [
        keys(key_list=[{}]),
        keys(key_list=[{"kty": "RSA", "kid": "k"}]),
        keys(key_list=[{"kty": "oct", "k": "c2VjcmV0", "kid": "h"}]),
        keys(key_list=[{k: v for k, v in RSA_JWK.items() if k != "kid"}]),
        keys(age_s=13 * HOUR),
        "",
    ],
    ids=["malformed", "rsa-without-material", "oct", "rsa-without-kid", "under-12h-left", "no-keys"],
)
def test_keys_the_dispatcher_cannot_rely_on_run_the_refresh_job(tmp_path, existing):
    done = run_block(tmp_path, fake_keys=existing)
    assert done.returncode == 0, done.stderr
    assert job_created(tmp_path)
    assert "need a refresh" in done.stdout
    assert "REACHED_END" in done.stdout


def test_an_unreadable_configmap_runs_the_refresh_job(tmp_path):
    done = run_block(tmp_path, fake_get="1")
    assert done.returncode == 0, done.stderr
    assert job_created(tmp_path)
    assert "could not be read; refreshing" in done.stdout


def test_a_failed_check_command_runs_the_refresh_job(tmp_path):
    """No PyJWT, or uv itself failing, must not count as "fresh"."""
    script = _prelude() + _jwks_block() + "echo REACHED_END\n"
    env = {**_fakes(tmp_path), "FAKE_KEYS": keys(age_s=HOUR)}
    (tmp_path / "uv").write_text("#!/usr/bin/env bash\nexit 2\n")
    done = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True, timeout=60, check=False)
    assert done.returncode == 0, done.stderr
    assert job_created(tmp_path)
    assert "need a refresh (check failed)" in done.stdout


@pytest.mark.parametrize("failure", [{"fake_create": "1"}, {"fake_wait": "1"}], ids=["create", "wait"])
def test_a_failed_fetch_with_keys_in_place_warns_and_continues(tmp_path, failure):
    """Past the skip threshold (12h left) but with more than the fallback's hour."""
    done = run_block(tmp_path, fake_keys=keys(age_s=13 * HOUR), **failure)
    assert done.returncode == 0
    assert job_created(tmp_path)
    assert "Warning" in done.stdout
    assert "stay in use for about 660 min" in done.stdout or "stay in use for about 659 min" in done.stdout
    assert "REACHED_END" in done.stdout


@pytest.mark.parametrize(
    ("existing", "why"),
    [
        (keys(age_s=25 * 3600), "past the 24h limit"),
        (keys(age_s=23.5 * 3600), "expiring within the hour"),
        (keys(age_s=-3600), "in the future"),
        (keys(key_list=()), "no keys"),
        (json.dumps({"jwks": {"keys": [{"kid": "k"}]}}), "no fetched_at"),
        (json.dumps({"fetched_at": True, "jwks": {"keys": [{"kid": "k"}]}}), "no fetched_at"),
        ("[1]", "not a JSON object"),
        ("{not json", "not valid JSON"),
    ],
    ids=["stale", "nearly-stale", "future", "empty-set", "no-timestamp", "bool-timestamp", "list", "garbage"],
)
def test_a_failed_fetch_with_unusable_keys_stops_the_deploy(tmp_path, existing, why):
    done = run_block(tmp_path, fake_wait="1", fake_keys=existing)
    assert done.returncode == 1
    assert "cannot carry this deploy" in done.stderr
    assert why in done.stderr
    assert "REACHED_END" not in done.stdout


@pytest.mark.parametrize("failure", [{"fake_create": "1"}, {"fake_wait": "1"}], ids=["create", "wait"])
def test_a_failed_fetch_on_a_first_deploy_stops_the_deploy(tmp_path, failure):
    done = run_block(tmp_path, **failure)
    assert done.returncode == 1
    assert "holds no signing keys" in done.stderr
    assert "REACHED_END" not in done.stdout


def test_an_unreadable_configmap_is_not_mistaken_for_either_case(tmp_path):
    done = run_block(tmp_path, fake_wait="1", fake_get="1")
    assert done.returncode == 1
    assert "could not be read" in done.stderr


def test_a_recorded_key_problem_fails_the_deploy_after_every_cluster_change():
    """The exit comes after the prune, the IRSA revocation, the git-proxy restart and the
    rollout checks: an earlier exit skipped the restart, and a re-run then read the new
    config as unchanged and never restarted git-proxy."""
    text = DEPLOY_SH.read_text()
    exit_at = text.index('if [[ -n "$GIT_PROXY_RESTART_FAILED$JWKS_FATAL" ]]; then\n  exit 1')
    assert text.index("# --- Prune objects") < exit_at
    assert text.index("# --- Revoke the sandbox's own AWS identity") < exit_at
    assert text.index("kubectl rollout restart deployment/git-proxy") < exit_at
    assert text.rindex("kubectl rollout status") < exit_at < text.index('"[agent-sandbox] Deployed.')


def test_the_git_proxy_restart_runs_before_anything_that_can_fail_the_deploy():
    """A restart skipped by a later failure (the key fetch, a rollout) is never retried:
    the re-run reads the already-applied config as unchanged. So it follows the apply."""
    text = DEPLOY_SH.read_text()
    restart = text.index("kubectl rollout restart deployment/git-proxy")
    assert text.index("| kubectl_apply_if_changed -f -") < restart
    assert restart < text.index("# --- Populate the OIDC signing keys")
    assert restart < text.index("kubectl rollout status")


def test_the_block_itself_never_exits(tmp_path):
    """Cleanup below must run even when the keys are unusable."""
    script = _prelude() + _jwks_block() + 'echo "FATAL=[$JWKS_FATAL]"\n'
    env = {**_fakes(tmp_path), "FAKE_WAIT": "1"}
    done = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True, timeout=60, check=False)
    assert done.returncode == 0
    assert "holds no signing keys" in done.stdout


def test_the_wait_outlasts_the_fetch_jobs_own_deadline(tmp_path):
    """The refresher Job may run 300 s (activeDeadlineSeconds, retries included)."""
    log = tmp_path / "wait.log"
    run_block(tmp_path, fake_wait_log=str(log))
    timeout = int(log.read_text().split("--timeout=")[1].split("s")[0])
    oidc = (DEPLOY_SH.parent / "kubernetes/base/oidc.yaml").read_text()
    deadline = int(oidc.split("activeDeadlineSeconds:")[1].split()[0])
    assert timeout > deadline


def test_a_rollback_deploy_without_keys_warns_instead_of_failing(tmp_path):
    """REQUIRE_AUTH "false" still serves tokenless callers, so no keys is not an outage."""
    done = run_block(tmp_path, fake_wait="1", fake_keys="", fake_require_auth="false")
    assert done.returncode == 0, done.stderr
    assert "REACHED_END" in done.stdout
    assert "REQUIRE_AUTH is false" in done.stdout
    assert "refuses every" not in done.stdout, "the warning does not also say every call is refused"


def test_an_unreadable_deployment_keeps_the_failure(tmp_path):
    """Not knowing whether auth is off is not a reason to pass: fail closed."""
    done = run_block(tmp_path, fake_wait="1", fake_keys="", fake_get_deployment="1", fake_require_auth="false")
    assert done.returncode == 1
    assert "holds no signing keys" in done.stderr


def test_a_rollback_warning_says_when_the_key_state_is_unknown(tmp_path):
    """An unreadable ConfigMap is not "no keys": the warning must not claim calls with a
    token are already refused."""
    done = run_block(tmp_path, fake_wait="1", fake_get="1", fake_require_auth="false")
    assert done.returncode == 0, done.stderr
    assert "could not be read" in done.stdout
    assert "holds no signing keys" not in done.stdout


def _restart_block() -> str:
    text = DEPLOY_SH.read_text()
    start = text.index('GIT_PROXY_RESTART_FAILED=""')
    end = text.index("git-proxy config unchanged — no restart")
    return text[start : text.index("fi\n", end) + 3]


def test_a_failed_git_proxy_restart_is_recorded_not_fatal_on_the_spot(tmp_path):
    """Under set -e an unguarded restart failure would skip the key fetch, the prune and
    the IRSA revocation that follow it; it is recorded and fails the deploy at the end."""
    kubectl = tmp_path / "kubectl"
    kubectl.write_text('#!/usr/bin/env bash\n[[ "$1 $2" == "rollout restart" ]] && exit 1\nexit 0\n')
    kubectl.chmod(0o755)
    script = (
        "set -euo pipefail\nNAMESPACE=ai-sandbox\nGIT_PROXY_CONFIG_HASH_BEFORE=old\n"
        "git_proxy_config_hash() { echo new; }\n" + _restart_block() + 'echo "RECORDED=[$GIT_PROXY_RESTART_FAILED]"\n'
    )
    env = {**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"}
    done = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True, timeout=30, check=False)
    assert done.returncode == 0, done.stderr
    assert "RECORDED=[git-proxy config changed but the restart failed" in done.stdout
