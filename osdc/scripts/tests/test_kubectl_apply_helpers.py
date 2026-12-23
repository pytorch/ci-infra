"""Unit tests for scripts/kubectl-apply.sh (fixtures in conftest.py)."""

import base64
import shlex

import pytest

SHORT_SENTINEL = "ZqX7" * 5
LONG_SENTINEL = "Wk9vPq" * 10
assert len(SHORT_SENTINEL) == 20
assert len(LONG_SENTINEL) == 60


def b64(value: str) -> str:
    return base64.b64encode(value.encode()).decode()


def kubectl_mock(env, diff_rc: int, apply_rc: int = 0, apply_out: str = "", apply_err: str = ""):
    """kubectl whose diff exits diff_rc and whose apply saves the manifest it read."""
    env.write_mock(
        "kubectl",
        f"""
if [[ "$1" == "diff" ]]; then
  echo "diff output {SHORT_SENTINEL}"
  echo "diff error {LONG_SENTINEL}" >&2
  exit {diff_rc}
fi
if [[ "$1" == "apply" ]]; then
  for ((i = 2; i <= $#; i++)); do
    if [[ "${{!i}}" == "-f" ]]; then
      j=$((i + 1))
      cat "${{!j}}" >"$0.applied"
    fi
  done
  printf '%s' {shlex.quote(apply_out)}
  printf '%s' {shlex.quote(apply_err)} >&2
  exit {apply_rc}
fi
exit 0
""",
    )


@pytest.fixture
def env(kubectl_apply_env):
    return kubectl_apply_env


# ============================================================================
# kubectl_apply_if_changed
# ============================================================================


@pytest.mark.parametrize(
    ("diff_rc", "expected_line"),
    [
        (1, "  Changes detected — applying {m}...\n"),
        (3, "  Diff check failed (rc=3) — applying {m}...\n"),
    ],
)
def test_apply_if_changed_forwards_kubectl_output(env, tmp_path, diff_rc, expected_line):
    manifest = tmp_path / "cm.yaml"
    manifest.write_text("kind: ConfigMap\n")
    kubectl_mock(env, diff_rc, apply_out="configmap/x configured\n", apply_err="warn\n")
    result = env.run(f'kubectl_apply_if_changed -f "{manifest}"')
    assert result.returncode == 0
    assert result.stdout == expected_line.format(m=manifest) + "configmap/x configured\n"
    assert result.stderr == "warn\n"


def test_apply_if_changed_skips_when_unchanged(env, tmp_path):
    manifest = tmp_path / "cm.yaml"
    manifest.write_text("kind: ConfigMap\n")
    kubectl_mock(env, 0)
    result = env.run(f'kubectl_apply_if_changed -f "{manifest}"')
    assert result.returncode == 0
    assert result.stdout == f"  No changes — skipping apply for {manifest}.\n"
    assert result.stderr == ""
    assert [c.split()[0] for c in env.calls("kubectl")] == ["diff"]


def test_apply_if_changed_buffers_stdin_and_returns_apply_rc(env):
    kubectl_mock(env, 1, apply_rc=4, apply_err="boom\n")
    result = env.run("rc=0; kubectl_apply_if_changed -f - || rc=$?; echo rc=$rc", stdin="kind: Namespace\n")
    assert result.stdout == "  Changes detected — applying (stdin)...\nrc=4\n"
    assert result.stderr == "boom\n"
    assert (env.bin / "kubectl.applied").read_text() == "kind: Namespace\n"
    assert env.scratch_left() == []


def test_apply_if_changed_kustomize_label(env, tmp_path):
    kubectl_mock(env, 0)
    result = env.run(f'kubectl_apply_if_changed -k "{tmp_path}/"')
    assert result.stdout == f"  No changes — skipping apply for {tmp_path}/.\n"


# ============================================================================
# kubectl_apply_secret_if_changed
# ============================================================================


def _patch_error(secret: str) -> str:
    return (
        'Error from server (Invalid): error when applying patch:\n{"data":{"key":"'
        + b64(secret)
        + '"}}\nto:\nResource: "/v1, Resource=secrets"\n'
        + f"patchBytes: {secret}\n"
        + f"Original: {b64(secret)}\n"
    )


@pytest.mark.parametrize("secret", [SHORT_SENTINEL, LONG_SENTINEL])
@pytest.mark.parametrize("diff_rc", [1, 2])
def test_secret_apply_failure_redacts_everything(env, secret, diff_rc):
    kubectl_mock(env, diff_rc, apply_rc=1, apply_out=f"secret/s {secret}\n", apply_err=_patch_error(secret))
    manifest = f"apiVersion: v1\nkind: Secret\ndata:\n  key: {b64(secret)}\n"
    result = env.run("rc=0; kubectl_apply_secret_if_changed -f - || rc=$?; echo rc=$rc", stdin=manifest)
    out = result.stdout + result.stderr
    for needle in (secret, b64(secret), SHORT_SENTINEL, LONG_SENTINEL, "patchBytes"):
        assert needle not in out
    assert result.stdout.endswith("rc=1\n")
    assert result.stderr == (
        "ERROR: kubectl apply failed for (stdin) (exit 1); output suppressed to protect Secret data\n"
    )
    assert (env.bin / "kubectl.applied").read_text() == manifest
    assert env.scratch_left() == []


def test_secret_apply_success_prints_only_status_lines(env):
    kubectl_mock(env, 1, apply_out=f"secret/s configured {LONG_SENTINEL}\n", apply_err=f"{SHORT_SENTINEL}\n")
    result = env.run("kubectl_apply_secret_if_changed -f -", stdin="kind: Secret\n")
    assert result.returncode == 0
    assert result.stdout == "  Changes detected — applying (stdin)...\n"
    assert result.stderr == ""


def test_secret_apply_unchanged_skips(env):
    kubectl_mock(env, 0)
    result = env.run("kubectl_apply_secret_if_changed -f -", stdin="kind: Secret\n")
    assert result.returncode == 0
    assert result.stdout == "  No changes — skipping apply for (stdin).\n"
    assert result.stderr == ""
    assert [c.split()[0] for c in env.calls("kubectl")] == ["diff"]


def test_secret_apply_failure_inside_if_returns_nonzero(env):
    kubectl_mock(env, 1, apply_rc=7)
    script = "if kubectl_apply_secret_if_changed -f -; then echo ok; else echo failed=$?; fi"
    result = env.run(script, stdin="kind: Secret\n")
    assert result.stdout.endswith("failed=7\n")


def test_secret_apply_failure_aborts_set_e_caller(env):
    kubectl_mock(env, 1, apply_rc=1)
    result = env.run("kubectl_apply_secret_if_changed -f -\necho after", stdin="kind: Secret\n")
    assert result.returncode == 1
    assert "after" not in result.stdout


# ============================================================================
# kubectl_ensure_namespace
# ============================================================================

NS_NOT_FOUND = 'Error from server (NotFound): namespaces "m" not found\n'


def ns_mock(env, get_rc: int, get_err: str, create_rc: int = 0, create_err: str = ""):
    env.write_mock(
        "kubectl",
        f"""
if [[ "$1" == "get" ]]; then
  [[ {get_rc} -eq 0 ]] && echo "namespace/$3 Active"
  printf '%s' {shlex.quote(get_err)} >&2
  exit {get_rc}
fi
if [[ "$1" == "create" ]]; then
  [[ {create_rc} -eq 0 ]] && echo "namespace/$3 created"
  printf '%s' {shlex.quote(create_err)} >&2
  exit {create_rc}
fi
exit 99
""",
    )


def ensure(env):
    return env.run("if kubectl_ensure_namespace m; then echo ok; else echo failed=$?; fi")


def test_ensure_namespace_present(env):
    ns_mock(env, 0, "")
    result = ensure(env)
    assert result.stdout == "ok\n"
    assert env.calls("kubectl") == ["get namespace m"]


def test_ensure_namespace_notfound_creates(env):
    ns_mock(env, 1, NS_NOT_FOUND)
    result = ensure(env)
    assert result.stdout == "  Created namespace m.\nok\n"
    assert env.calls("kubectl") == ["get namespace m", "create namespace m"]


def test_ensure_namespace_tolerates_alreadyexists_race(env):
    race = 'Error from server (AlreadyExists): namespaces "m" already exists\n'
    ns_mock(env, 1, NS_NOT_FOUND, create_rc=1, create_err=race)
    result = ensure(env)
    assert result.stdout == "ok\n"
    assert result.stderr == ""


def test_ensure_namespace_read_error_never_creates(env):
    ns_mock(env, 1, "Unable to connect to the server: dial tcp: i/o timeout\n")
    result = ensure(env)
    assert result.stdout == "failed=1\n"
    assert "failed to read namespace 'm' (exit 1)" in result.stderr
    assert "i/o timeout" in result.stderr
    assert env.calls("kubectl") == ["get namespace m"]


def test_ensure_namespace_create_error_fails(env):
    forbidden = "Error from server (Forbidden): namespaces is forbidden\n"
    ns_mock(env, 1, NS_NOT_FOUND, create_rc=1, create_err=forbidden)
    result = ensure(env)
    assert result.stdout == "failed=1\n"
    assert "failed to create namespace 'm' (exit 1)" in result.stderr
    assert "Forbidden" in result.stderr


def test_ensure_namespace_failure_aborts_set_e_caller(env):
    ns_mock(env, 1, "connection refused\n")
    result = env.run("kubectl_ensure_namespace m\necho after")
    assert result.returncode == 1
    assert "after" not in result.stdout


@pytest.mark.parametrize("helper", ["kubectl_apply_if_changed", "kubectl_apply_secret_if_changed"])
def test_failed_apply_fires_the_callers_err_trap(env, helper):
    kubectl_mock(env, diff_rc=1, apply_rc=1)
    manifest = env.tmp / "m.yaml"
    manifest.write_text("kind: ConfigMap\n")
    result = env.run(f"trap 'echo recorded-failure' ERR\n{helper} -f {manifest}\necho not-reached")
    assert result.returncode == 1
    assert result.stdout.count("recorded-failure") == 1
    assert "not-reached" not in result.stdout


@pytest.mark.parametrize("helper", ["kubectl_apply_if_changed", "kubectl_apply_secret_if_changed"])
@pytest.mark.parametrize("broken", ["mktemp", "cat"])
def test_unbuffered_stdin_never_reaches_kubectl(env, helper, broken):
    kubectl_mock(env, diff_rc=0)
    env.write_mock(broken, "exit 1\n")
    result = env.run(f"trap 'echo recorded-failure' ERR\n{helper} -f -\necho not-reached", stdin="kind: ConfigMap\n")
    assert result.returncode == 1
    assert result.stdout == "recorded-failure\n"
    assert env.calls("kubectl") == []
    assert env.scratch_left() == []
