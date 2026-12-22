"""Unit tests for modules/arc/deploy.sh.

Runs the real deploy script, with the real kubectl-apply.sh helper, against a
throwaway upstream tree and mock kubectl/curl/uv binaries on PATH. Every mock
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

IMAGE_REPO = "registry.example.com/arc-controller"
IMAGE_TAG = "new"
DEPLOYED_IMAGE = f"{IMAGE_REPO}:{IMAGE_TAG}"
OLD_IMAGE = f"{IMAGE_REPO}:old"

MOCKS = {
    "kubectl": """\
        #!/usr/bin/env bash
        echo "kubectl $*" >> "$MOCK_LOG"
        case "$1 $2" in
          "get secret") printf 'cHc=' ;;
          "get autoscalinglisteners")
            if [[ -f "$MOCK_STATE/listeners_error" ]]; then
              echo "error: the server is currently unable to handle the request" >&2
              exit 1
            fi
            cat "$MOCK_STATE/listeners"
            ;;
          diff*) exit "$(cat "$MOCK_STATE/diff_rc")" ;;
        esac
        exit 0
        """,
    "curl": """\
        #!/usr/bin/env bash
        echo "curl $*" >> "$MOCK_LOG"
        [[ " $* " == *" -X POST "* ]] && printf '409'
        exit 0
        """,
    "uv": """\
        #!/usr/bin/env bash
        echo "uv $*" >> "$MOCK_LOG"
        case "$4" in
          arc.image_repository) echo "$MOCK_IMAGE_REPO" ;;
          arc.image_tag) echo "$MOCK_IMAGE_TAG" ;;
          *) [[ $# -ge 5 ]] && echo "$5" ;;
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

    scripts = tmp_path / "upstream" / "scripts"
    scripts.mkdir(parents=True)
    (scripts / "mise-activate.sh").write_text("")
    shutil.copy(OSDC_ROOT / "scripts" / "kubectl-apply.sh", scripts / "kubectl-apply.sh")
    (scripts / "helm-upgrade.sh").write_text(
        'helm_upgrade_if_changed() { echo "helm_upgrade_if_changed $*" >> "$MOCK_LOG"; }\n'
    )

    state = tmp_path / "state"
    state.mkdir()
    (state / "diff_rc").write_text("0")
    (state / "listeners").write_text("")

    return {
        "tmp_path": tmp_path,
        "state": state,
        "log": tmp_path / "calls.log",
        "env": {
            "PATH": f"{bin_dir}:/usr/bin:/bin",
            "HOME": str(tmp_path),
            "OSDC_ROOT": str(tmp_path / "upstream"),
            "OSDC_UPSTREAM": str(tmp_path / "upstream"),
            "MOCK_LOG": str(tmp_path / "calls.log"),
            "MOCK_STATE": str(state),
            "MOCK_IMAGE_REPO": IMAGE_REPO,
            "MOCK_IMAGE_TAG": IMAGE_TAG,
        },
    }


def run_deploy(env, *, restart=None, stdin="", diff_rc=0, listeners=(), listeners_error=False):
    (env["state"] / "diff_rc").write_text(str(diff_rc))
    (env["state"] / "listeners").write_text("".join(f"{name}\t{image}\n" for name, image in listeners))
    if listeners_error:
        (env["state"] / "listeners_error").write_text("")
    run_env = dict(env["env"])
    if restart is not None:
        run_env["ARC_RESTART_LISTENERS"] = restart
    result = subprocess.run(
        ["bash", str(DEPLOY_SH), "test-cluster", "test-cluster-name", "us-east-1"],
        env=run_env,
        cwd=env["tmp_path"],
        input=stdin,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return result, env["log"].read_text().splitlines()


def _calls(calls, prefix):
    return [c for c in calls if c.startswith(prefix)]


MIXED_FLEET = [
    ("listener-a", OLD_IMAGE),
    ("listener-b", DEPLOYED_IMAGE),
    ("listener-c", f"{IMAGE_REPO}:older"),
    ("listener-d", DEPLOYED_IMAGE),
]
STALE_DELETE = "kubectl delete autoscalinglisteners -n arc-systems --ignore-not-found listener-a listener-c"


def test_unchanged_static_manifests_are_not_applied(env):
    _, calls = run_deploy(env, diff_rc=0)
    diffs = _calls(calls, "kubectl diff")
    assert [d.rsplit("/", 1)[-1] for d in diffs] == ["priority-classes.yaml", "capacity-monitor-rbac.yaml"]
    assert _calls(calls, "kubectl apply") == []


@pytest.mark.parametrize("diff_rc", [1, 2])
def test_changed_or_undiffable_static_manifests_are_applied(env, diff_rc):
    _, calls = run_deploy(env, diff_rc=diff_rc)
    applies = _calls(calls, "kubectl apply")
    assert [a.rsplit("/", 1)[-1] for a in applies] == ["priority-classes.yaml", "capacity-monitor-rbac.yaml"]


@pytest.mark.parametrize("restart", ["yes", "true", "TRUE"])
def test_restart_deletes_only_stale_listeners(env, restart):
    result, calls = run_deploy(env, restart=restart, listeners=MIXED_FLEET)
    assert _calls(calls, "kubectl delete") == [STALE_DELETE]
    assert "Deleting 2 stale listener(s)" in result.stdout


@pytest.mark.parametrize("restart", ["yes", "no", None])
def test_no_stale_listeners_deletes_nothing(env, restart):
    fleet = [("listener-a", DEPLOYED_IMAGE), ("listener-b", DEPLOYED_IMAGE)]
    result, calls = run_deploy(env, restart=restart, listeners=fleet, stdin="y\n")
    assert _calls(calls, "kubectl delete") == []
    assert "STALE" not in result.stdout


def test_no_listeners_deletes_nothing(env):
    _, calls = run_deploy(env, restart="yes")
    assert _calls(calls, "kubectl delete") == []


def test_restart_disabled_warns_with_targeted_command(env):
    result, calls = run_deploy(env, restart="no", listeners=MIXED_FLEET)
    assert _calls(calls, "kubectl delete") == []
    assert "STALE LISTENER IMAGE DETECTED" in result.stdout
    assert "kubectl delete autoscalinglisteners -n arc-systems listener-a listener-c" in result.stdout
    assert "--all" not in result.stdout


def test_ask_confirmed_deletes_only_stale_listeners(env):
    _, calls = run_deploy(env, listeners=MIXED_FLEET, stdin="y\n")
    assert _calls(calls, "kubectl delete") == [STALE_DELETE]


def test_ask_declined_deletes_nothing_and_prints_targeted_command(env):
    result, calls = run_deploy(env, listeners=MIXED_FLEET, stdin="n\n")
    assert _calls(calls, "kubectl delete") == []
    assert "kubectl delete autoscalinglisteners -n arc-systems listener-a listener-c" in result.stdout


def test_listener_read_failure_warns_and_deletes_nothing(env):
    result, calls = run_deploy(env, restart="yes", listeners=MIXED_FLEET, listeners_error=True)
    assert _calls(calls, "kubectl delete") == []
    assert "could not list AutoscalingListeners" in result.stderr
    assert "unable to handle the request" in result.stderr
