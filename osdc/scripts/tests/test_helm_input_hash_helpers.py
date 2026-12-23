"""Unit tests for helm_upgrade_by_input_hash and _compute_input_hash in
scripts/helm-upgrade.sh (HelmEnv mocks in conftest.py)."""

import json
import subprocess

import pytest

HASH = "helm_upgrade_by_input_hash"
ARGS = "--wait --timeout 5m --set a=1 repo/chart --version 1.0.0"


@pytest.fixture
def env(helm_env):
    return helm_env


def run_hash(env, extra_env=None):
    return env.call(HASH, extra_env, args=ARGS)


def test_absent_release_installs_and_stores(env):
    env.set("status", [env.NOT_FOUND])
    result = run_hash(env)
    assert result.stdout.endswith("rc=0\n")
    assert "Release 'rel' not found — installing..." in result.stdout
    assert len(env.calls("helm", "upgrade")) == 1
    assert len(env.calls("helm", "status")) == 1
    assert env.stored_hash() == env.compute_hash(ARGS)
    assert env.scratch_left() == []


def test_unchanged_skips(env):
    env.set("cm", [(0, env.compute_hash(ARGS), "")])
    result = run_hash(env)
    assert result.stdout.endswith("rc=0\n")
    assert "No input changes — skipping 'rel' upgrade." in result.stdout
    assert env.calls("helm", "status") == ["status rel -n ns -o json"]
    assert env.calls("helm", "upgrade") == []
    assert env.stored_hash() is None
    assert env.scratch_left() == []


def test_changed_upgrades_and_stores(env):
    env.set("cm", [(0, "0" * 64, "")])
    result = run_hash(env, {"HELM_DIFF_DEBUG": "1"})
    assert result.stdout.endswith("rc=0\n")
    assert "Input changes detected — upgrading 'rel'..." in result.stdout
    assert f"[DEBUG] Input hash changed: {'0' * 64}" in result.stderr
    assert env.calls("helm", "upgrade") == [f"upgrade --install rel --namespace ns {ARGS}"]
    assert env.stored_hash() == env.compute_hash(ARGS)


def test_missing_configmap_upgrades(env):
    result = run_hash(env)
    assert result.stdout.endswith("rc=0\n")
    assert "[DEBUG]" not in result.stderr
    assert len(env.calls("helm", "upgrade")) == 1
    assert len(env.calls("kubectl", "get")) == 1
    assert env.stored_hash() == env.compute_hash(ARGS)


def test_configmap_read_error_fails_without_upgrade(env):
    env.set("cm", [env.API_ERROR])
    result = run_hash(env)
    assert result.stdout.endswith("rc=1\n")
    assert len(env.calls("kubectl", "get")) == 3
    assert env.calls("helm", "upgrade") == []
    assert "could not read configmap/osdc-helm-hash-rel" in result.stderr
    assert "TLS handshake timeout" in result.stderr
    assert env.scratch_left() == []


def test_configmap_transient_error_then_match_skips(env):
    env.set("cm", [env.API_ERROR, (0, env.compute_hash(ARGS), "")])
    result = run_hash(env)
    assert result.stdout.endswith("rc=0\n")
    assert len(env.calls("kubectl", "get")) == 2
    assert env.calls("helm", "upgrade") == []


def test_read_attempts_are_configurable(env):
    env.set("cm", [env.API_ERROR])
    result = run_hash(env, {"HELM_READ_ATTEMPTS": "5"})
    assert result.stdout.endswith("rc=1\n")
    assert len(env.calls("kubectl", "get")) == 5


@pytest.mark.parametrize("status", ["failed", "pending-upgrade", "pending-install"])
def test_non_deployed_release_is_never_skipped(env, status):
    env.set("status", [(0, json.dumps({"info": {"status": status}}), "")])
    env.set("cm", [(0, env.compute_hash(ARGS), "")])
    result = run_hash(env)
    assert result.stdout.endswith("rc=0\n")
    assert f"Release 'rel' status is '{status}' — upgrading..." in result.stdout
    assert len(env.calls("helm", "upgrade")) == 1
    assert env.calls("kubectl", "get") == []
    assert env.stored_hash() == env.compute_hash(ARGS)


def test_status_error_fails_without_upgrade(env):
    env.set("status", [env.API_ERROR])
    result = run_hash(env)
    assert result.stdout.endswith("rc=1\n")
    assert len(env.calls("helm", "status")) == 3
    assert env.calls("helm", "upgrade") == []
    assert "helm status failed for 'rel'" in result.stderr
    assert env.scratch_left() == []


def test_status_transient_error_recovers(env):
    env.set("status", [env.API_ERROR, env.DEPLOYED])
    env.set("cm", [(0, env.compute_hash(ARGS), "")])
    result = run_hash(env)
    assert result.stdout.endswith("rc=0\n")
    assert len(env.calls("helm", "status")) == 2
    assert env.calls("helm", "upgrade") == []


def test_status_unparseable_fails_without_upgrade(env):
    env.set("status", [(0, "not json", "")])
    result = run_hash(env)
    assert result.stdout.endswith("rc=1\n")
    assert "could not parse helm status output for 'rel'" in result.stderr
    assert env.calls("helm", "upgrade") == []


def test_force_upgrade_stores_hash(env):
    result = run_hash(env, {"HELM_FORCE_UPGRADE": "1"})
    assert result.stdout.endswith("rc=0\n")
    assert "HELM_FORCE_UPGRADE set — upgrading 'rel'..." in result.stdout
    assert env.calls("helm", "status") == []
    assert len(env.calls("helm", "upgrade")) == 1
    assert env.stored_hash() == env.compute_hash(ARGS)


def test_force_upgrade_failure_does_not_store(env):
    env.set("upgrade", [(6, "", "Error: UPGRADE FAILED\n")])
    result = run_hash(env, {"HELM_FORCE_UPGRADE": "1"})
    assert result.stdout.endswith("rc=6\n")
    assert env.stored_hash() is None


@pytest.mark.parametrize("status", ["absent", "failed"])
def test_install_failure_returns_rc_without_store(env, status):
    env.set("status", [env.NOT_FOUND if status == "absent" else (0, json.dumps({"info": {"status": status}}), "")])
    env.set("upgrade", [(5, "", "Error: INSTALLATION FAILED\n")])
    result = run_hash(env)
    assert result.stdout.endswith("rc=5\n")
    assert env.stored_hash() is None


def test_upgrade_failure_returns_rc_without_store(env):
    env.set("upgrade", [(4, "", "Error: UPGRADE FAILED: timed out\n")])
    result = run_hash(env)
    assert result.stdout.endswith("rc=4\n")
    assert "UPGRADE FAILED" in result.stderr
    assert env.stored_hash() is None


def test_store_failure_only_warns(env):
    env.write_mock("kubectl", 'if [[ "$1" == "get" ]]; then echo "NotFound" >&2; fi\nexit 1\n')
    result = run_hash(env)
    assert result.stdout.endswith("rc=0\n")
    assert "failed to store input hash for 'rel'" in result.stderr


def test_failure_inside_if_retry_loop(env):
    env.set("cm", [env.API_ERROR])
    script = f"""
for attempt in 1 2; do
  if {HASH} rel ns {ARGS}; then
    echo "ok $attempt"
    break
  fi
  echo "failed $attempt"
done
"""
    result = env.run(script)
    assert result.returncode == 0
    assert "failed 1\n" in result.stdout
    assert "failed 2\n" in result.stdout
    assert env.calls("helm", "upgrade") == []


def test_failure_aborts_set_e_caller(env):
    env.set("status", [env.API_ERROR])
    result = env.run(f"{HASH} rel ns {ARGS}\necho after")
    assert result.returncode == 1
    assert "after" not in result.stdout


# ============================================================================
# _compute_input_hash
# ============================================================================

HARBOR_ARGS = (
    "--set persistence.imageChartStorage.s3.bucket=harbor-bucket "
    "--set persistence.imageChartStorage.s3.region=us-east-1 "
    "--set persistence.imageChartStorage.s3.regionendpoint=https://s3.dualstack.us-east-1.amazonaws.com "
    "--set persistence.imageChartStorage.s3.existingSecret=harbor-s3-credentials "
    "--set core.replicas=2 harbor/harbor --version 1.18.2"
)


def test_input_hash_is_locale_independent(env, utf8_locale):
    if utf8_locale is None:
        pytest.skip("no en_US/en_GB UTF-8 locale installed to compare against")
    lines = (
        "set:persistence.imageChartStorage.s3.region=us-east-1\n"
        "set:persistence.imageChartStorage.s3.regionendpoint=https://s3.dualstack.us-east-1.amazonaws.com\n"
    )
    by_locale = {
        lc: subprocess.run(["sort"], input=lines, capture_output=True, text=True, env={"LC_ALL": lc}).stdout
        for lc in ("C", utf8_locale)
    }
    if by_locale["C"] == by_locale[utf8_locale]:
        pytest.skip(f"{utf8_locale} collates these args like C on this host, so it cannot tell the hashes apart")
    assert env.compute_hash(HARBOR_ARGS, "C") == env.compute_hash(HARBOR_ARGS, utf8_locale)


def test_input_hash_ignores_set_order_and_upgrade_only_flags(env):
    a = env.compute_hash("--set a=1 --set b=2 chart --version 1")
    b = env.compute_hash("--wait --timeout 3m --create-namespace --set b=2 --set a=1 chart --version 1")
    assert a == b
    assert a != env.compute_hash("--set a=1 --set b=3 chart --version 1")
    assert len(a) == 64


def test_input_hash_tracks_values_file_content(env, tmp_path):
    values = tmp_path / "values.yaml"
    values.write_text("a: 1\n")
    before = env.compute_hash(f"-f {values} chart")
    values.write_text("a: 2\n")
    assert env.compute_hash(f"-f {values} chart") != before
