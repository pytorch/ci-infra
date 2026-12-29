"""Unit tests for helm_upgrade_if_changed in scripts/helm-upgrade.sh
(HelmEnv mocks in conftest.py)."""

import json

import pytest

CHANGED = "helm_upgrade_if_changed"


@pytest.fixture
def env(helm_env):
    return helm_env


def test_absent_release_installs(env):
    env.set("status", [env.NOT_FOUND])
    result = env.call(CHANGED)
    assert result.stdout.endswith("rc=0\n")
    assert "Release 'rel' not found — installing..." in result.stdout
    assert len(env.calls("helm", "upgrade")) == 1
    assert env.calls("helm", "template") == []
    assert env.scratch_left() == []


@pytest.mark.parametrize("status", ["failed", "pending-rollback"])
def test_non_deployed_release_upgrades_without_comparing(env, status):
    env.set("status", [(0, json.dumps({"info": {"status": status}}), "")])
    result = env.call(CHANGED)
    assert result.stdout.endswith("rc=0\n")
    assert f"Release 'rel' status is '{status}' — upgrading..." in result.stdout
    assert len(env.calls("helm", "upgrade")) == 1
    assert env.calls("helm", "template") == []


def test_unchanged_skips(env):
    result = env.call(CHANGED)
    assert result.stdout.endswith("rc=0\n")
    assert "No changes detected — skipping 'rel' upgrade." in result.stdout
    assert env.calls("helm", "upgrade") == []
    assert env.calls("helm", "template") == [
        "template rel --namespace ns --no-hooks -f values.yaml repo/chart --version 1.0.0"
    ]
    assert env.calls("helm", "get") == ["get manifest rel -n ns"]
    assert len(env.calls("uv")) == 1
    assert env.scratch_left() == []


def test_reordered_yaml_is_unchanged(env):
    env.set("template", [(0, "# comment\ndata:\n  k: v\nmetadata:\n  name: a\nkind: ConfigMap\napiVersion: v1\n", "")])
    result = env.call(CHANGED)
    assert result.stdout.endswith("rc=0\n")
    assert env.calls("helm", "upgrade") == []


def test_change_upgrades(env):
    env.set("template", [(0, env.MANIFEST_CHANGED, "")])
    result = env.call(CHANGED, {"HELM_DIFF_DEBUG": "1"})
    assert result.stdout.endswith("rc=0\n")
    assert "Changes detected — upgrading 'rel'..." in result.stdout
    assert "[DEBUG] Diff between proposed and current:" in result.stderr
    assert env.calls("helm", "upgrade") == [
        "upgrade --install rel --namespace ns --wait --timeout 5m -f values.yaml repo/chart --version 1.0.0"
    ]
    assert env.scratch_left() == []


def test_change_without_debug_prints_no_diff(env):
    env.set("template", [(0, env.MANIFEST_CHANGED, "")])
    result = env.call(CHANGED)
    assert result.stdout.endswith("rc=0\n")
    assert result.stderr == ""


def test_upgrade_failure_returns_rc(env):
    env.set("template", [(0, env.MANIFEST_CHANGED, "")])
    env.set("upgrade", [(3, "", "Error: UPGRADE FAILED\n")])
    result = env.call(CHANGED)
    assert result.stdout.endswith("rc=3\n")


def test_template_error_fails_without_upgrade(env):
    env.set("template", [(1, "", "Error: failed to download oci://chart\n")])
    result = env.call(CHANGED)
    assert result.stdout.endswith("rc=1\n")
    assert len(env.calls("helm", "template")) == 3
    assert env.calls("helm", "upgrade") == []
    assert "helm template failed for 'rel'" in result.stderr
    assert "failed to download" in result.stderr
    assert env.scratch_left() == []


def test_template_transient_error_recovers(env):
    env.set("template", [(1, "", "Error: i/o timeout\n"), (0, env.MANIFEST, "")])
    result = env.call(CHANGED)
    assert result.stdout.endswith("rc=0\n")
    assert len(env.calls("helm", "template")) == 2
    assert env.calls("helm", "upgrade") == []


def test_get_manifest_error_fails_without_upgrade(env):
    env.set("manifest", [env.API_ERROR])
    result = env.call(CHANGED)
    assert result.stdout.endswith("rc=1\n")
    assert len(env.calls("helm", "get")) == 3
    assert env.calls("helm", "upgrade") == []
    assert "helm get manifest failed for 'rel'" in result.stderr


def test_get_manifest_transient_error_recovers(env):
    env.set("manifest", [env.API_ERROR, (0, env.MANIFEST, "")])
    result = env.call(CHANGED)
    assert result.stdout.endswith("rc=0\n")
    assert len(env.calls("helm", "get")) == 2
    assert env.calls("helm", "upgrade") == []


def test_yaml_diff_error_fails_without_upgrade(env):
    env.set("template", [(0, "key: [unclosed\n", "")])
    result = env.call(CHANGED)
    assert result.stdout.endswith("rc=1\n")
    assert env.calls("helm", "upgrade") == []
    assert "yaml-diff.py failed for 'rel' (exit 2)" in result.stderr
    assert "Invalid YAML" in result.stderr
    assert env.scratch_left() == []


def test_uv_failure_fails_without_upgrade(env):
    env.write_mock("uv", 'echo "error: failed to resolve" >&2\nexit 5\n')
    result = env.call(CHANGED)
    assert result.stdout.endswith("rc=1\n")
    assert env.calls("helm", "upgrade") == []
    assert "yaml-diff.py failed for 'rel' (exit 5)" in result.stderr


def test_status_error_fails_without_upgrade(env):
    env.set("status", [env.API_ERROR])
    result = env.call(CHANGED)
    assert result.stdout.endswith("rc=1\n")
    assert env.calls("helm", "upgrade") == []
    assert env.calls("helm", "template") == []


def test_force_upgrade_skips_checks(env):
    result = env.call(CHANGED, {"HELM_FORCE_UPGRADE": "1"})
    assert result.stdout.endswith("rc=0\n")
    assert "HELM_FORCE_UPGRADE set — upgrading 'rel'..." in result.stdout
    assert env.calls("helm", "status") == []
    assert len(env.calls("helm", "upgrade")) == 1
    assert env.stored_hash() is None


def test_template_args_strip_upgrade_only_flags(env):
    args = (
        "--create-namespace --history-max 3 --timeout=1m --history-max=2 "
        "--burst-limit 9 --qps=5 --qps 4 --burst-limit=1 --wait chart --set x=1"
    )
    result = env.call(CHANGED, args=args)
    assert result.stdout.endswith("rc=0\n")
    assert env.calls("helm", "template") == ["template rel --namespace ns --no-hooks chart --set x=1"]
    assert env.calls("helm", "upgrade") == []


def test_failure_inside_if_returns_nonzero(env):
    env.set("manifest", [env.API_ERROR])
    result = env.run(f"if {CHANGED} rel ns chart; then echo ok; else echo failed=$?; fi")
    assert result.stdout.endswith("failed=1\n")
    assert env.calls("helm", "upgrade") == []


def test_failure_aborts_set_e_caller(env):
    env.set("template", [(1, "", "Error: boom\n")])
    result = env.run(f"{CHANGED} rel ns chart\necho after")
    assert result.returncode == 1
    assert "after" not in result.stdout


@pytest.mark.parametrize("helper", [CHANGED, "helm_upgrade_by_input_hash"])
def test_failed_upgrade_fires_the_callers_err_trap(env, helper):
    env.set("template", [(0, env.MANIFEST_CHANGED, "")])
    env.set("upgrade", [(1, "", "Error: UPGRADE FAILED\n")])
    result = env.run(f"trap 'echo recorded-failure' ERR\n{helper} rel ns {env.DEFAULT_ARGS}\necho not-reached")
    assert result.returncode == 1
    assert result.stdout.count("recorded-failure") == 1
    assert "not-reached" not in result.stdout
