"""Unit tests for the Harbor image build steps of the deploy.sh scripts that
build their own image: base/node-compactor, base/kubernetes/image-cache-janitor,
modules/zombie-cleanup, modules/harbor-cache-recovery and modules/actions-cache.

Each test copies the component into a throwaway upstream tree (real
harbor-image.sh, stubbed kubectl-apply.sh and mise-activate.sh) and runs the
copied deploy.sh with mock uv/kubectl/curl/crane/docker first on PATH. Every
mock call is appended to one log. The crane mock answers `manifest` from glob
patterns in the state files `present` and `errors`; anything else is reported
missing with MANIFEST_UNKNOWN.

Each component's `legacy_tag` is the tag pipeline its deploy.sh ran before
the tag moved to hash_files_content, so a tag change shows up as a failure.
"""

import shutil
import subprocess
import textwrap
from pathlib import Path

import pytest

OSDC_ROOT = Path(__file__).resolve().parents[2]

COMPONENTS = {
    "node-compactor": {
        "path": "base/node-compactor",
        "args": ["test-cluster"],
        "applies": 1,
        "per_arch": False,
        "hashes_sources": True,
        "legacy_tag": """\
find "$DIR/docker" "$DIR/scripts/python" \\
  \\( -name '*.py' -o -name 'Dockerfile' -o -name 'pyproject.toml' \\) \\
  ! -name 'test_*' -print0 | sort -z | xargs -0 cat | sha256sum | cut -c1-12
""",
    },
    "image-cache-janitor": {
        "path": "base/kubernetes/image-cache-janitor",
        "args": ["test-cluster"],
        "applies": 1,
        "per_arch": True,
        "hashes_sources": False,
        "legacy_tag": """printf 'v2\\n' | cat - "$DIR/docker/Dockerfile" | sha256sum | cut -c1-12\n""",
    },
    "zombie-cleanup": {
        "path": "modules/zombie-cleanup",
        "args": ["test-cluster", "test-cluster-name", "us-east-1"],
        "applies": 2,
        "per_arch": False,
        "hashes_sources": True,
        "legacy_tag": """\
find "$DIR/docker" "$DIR/scripts/python" \\
  \\( -name '*.py' -o -name 'Dockerfile' -o -name 'pyproject.toml' \\) \\
  ! -name 'test_*' ! -name 'conftest.py' -print0 | sort -z | xargs -0 cat | sha256sum | cut -c1-12
""",
    },
    "harbor-cache-recovery": {
        "path": "modules/harbor-cache-recovery",
        "args": ["test-cluster", "test-cluster-name", "us-east-1"],
        "applies": 2,
        "per_arch": False,
        "hashes_sources": True,
        "legacy_tag": """\
find "$DIR/docker" "$DIR/scripts/python" \\
  \\( -name '*.py' -o -name 'Dockerfile' -o -name 'pyproject.toml' \\) \\
  ! -name 'test_*' -print0 | sort -z | xargs -0 cat | sha256sum | cut -c1-12
""",
    },
    "actions-cache-fetcher": {
        "path": "modules/actions-cache",
        "args": ["test-cluster", "test-cluster-name", "us-east-1"],
        "applies": 2,
        "per_arch": False,
        "hashes_sources": False,
        "legacy_tag": 'python3 "$DIR/scripts/python/image_tag.py" "$DIR"',
    },
}

ROLE_ARN = "arn:aws:iam::123456789012:role/fetcher"

SINGLE_ARCH = [name for name, comp in COMPONENTS.items() if not comp["per_arch"]]

MOCKS = {
    "uv": """\
        echo "uv $*" >>"$MOCK_LOG"
        [[ $# -ge 5 ]] && echo "$5"
        exit 0
        """,
    "kubectl": """\
        echo "kubectl $*" >>"$MOCK_LOG"
        case "$1 $2" in
          "get sa")
            if [[ -f "$MOCK_STATE/sa_error" ]]; then echo "etcd timeout" >&2; exit 1; fi
            cat "$MOCK_STATE/sa_role" 2>/dev/null
            exit 0
            ;;
        esac
        case "$1" in
          get) echo "cGFzcw==" ;;
          kustomize) cat "${2%/}"/*.yaml ;;
        esac
        exit 0
        """,
    "curl": """\
        echo "curl $*" >>"$MOCK_LOG"
        [[ "$*" == *projects* ]] && printf '409'
        exit 0
        """,
    "crane": """\
        echo "crane $*" >>"$MOCK_LOG"
        matches() {
          local pat
          [[ -f "$MOCK_STATE/$1" ]] || return 1
          while IFS= read -r pat; do
            # shellcheck disable=SC2053
            [[ -n "$pat" && "$2" == $pat ]] && return 0
          done <"$MOCK_STATE/$1"
          return 1
        }
        case "$1" in
          manifest)
            if matches errors "$2"; then echo "dial tcp: connection refused" >&2; exit 1; fi
            if matches present "$2"; then exit 0; fi
            echo "MANIFEST_UNKNOWN: manifest unknown" >&2
            exit 1
            ;;
          push) echo "$3" >>"$MOCK_STATE/present" ;;
          index) echo "$4" >>"$MOCK_STATE/present" ;;
          digest) printf 'sha256:%064d\\n' 0 ;;
        esac
        exit 0
        """,
    "docker": """\
        echo "docker $*" >>"$MOCK_LOG"
        if [[ "$1" == "save" ]]; then : >"$4"; fi
        exit 0
        """,
    "tofu": f"""\
        case "$*" in
          *fetcher_role_arn) echo "{ROLE_ARN}" ;;
          *bucket_name) echo "test-bucket" ;;
        esac
        exit 0
        """,
}

KUBECTL_APPLY_STUB = """\
kubectl_apply_if_changed() {
  echo "kubectl_apply_if_changed $*" >>"$MOCK_LOG"
  if [[ "$*" == "-f -" ]]; then cat >>"$MOCK_STATE/applied"; fi
}
"""


def make_env(tmp_path: Path, name: str) -> dict:
    comp = COMPONENTS[name]
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for mock, body in MOCKS.items():
        path = bin_dir / mock
        path.write_text("#!/usr/bin/env bash\n" + textwrap.dedent(body))
        path.chmod(0o755)

    upstream = tmp_path / "upstream"
    scripts = upstream / "scripts"
    scripts.mkdir(parents=True)
    shutil.copy(OSDC_ROOT / "scripts" / "harbor-image.sh", scripts / "harbor-image.sh")
    (scripts / "kubectl-apply.sh").write_text(KUBECTL_APPLY_STUB)
    (scripts / "mise-activate.sh").write_text("")
    (scripts / "state-config.sh").write_text("STATE_REGION=us-west-2\n")
    comp_dir = upstream / comp["path"]
    shutil.copytree(
        OSDC_ROOT / comp["path"],
        comp_dir,
        ignore=shutil.ignore_patterns("tests", "__pycache__", ".pytest_cache"),
    )

    state = tmp_path / "state"
    state.mkdir()
    (tmp_path / "tmp").mkdir()
    return {
        "tmp_path": tmp_path,
        "name": name,
        "comp": comp,
        "dir": comp_dir,
        "state": state,
        "log": tmp_path / "calls.log",
        "env": {
            "PATH": f"{bin_dir}:/usr/bin:/bin",
            "HOME": str(tmp_path),
            "TMPDIR": str(tmp_path / "tmp"),
            "OSDC_ROOT": str(upstream),
            "OSDC_UPSTREAM": str(upstream),
            "MOCK_LOG": str(tmp_path / "calls.log"),
            "MOCK_STATE": str(state),
            "HARBOR_IMAGE_RETRY_SLEEP": "0",
            "LC_ALL": "C",
        },
    }


@pytest.fixture(params=list(COMPONENTS))
def env(request, tmp_path):
    return make_env(tmp_path, request.param)


@pytest.fixture(params=SINGLE_ARCH)
def single_arch_env(request, tmp_path):
    return make_env(tmp_path, request.param)


@pytest.fixture
def janitor(tmp_path):
    return make_env(tmp_path, "image-cache-janitor")


def set_state(env, *, present=(), errors=()):
    (env["state"] / "present").write_text("".join(f"{p}\n" for p in present))
    (env["state"] / "errors").write_text("".join(f"{p}\n" for p in errors))


def run_deploy(env, *, lc_all="C"):
    result = subprocess.run(
        ["bash", str(env["dir"] / "deploy.sh"), *env["comp"]["args"]],
        env={**env["env"], "LC_ALL": lc_all},
        cwd=env["tmp_path"],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    calls = env["log"].read_text().splitlines() if env["log"].exists() else []
    return result, calls


def deployed_tag(env, result):
    marker = f"Using harbor:30002/osdc/{env['name']}:"
    lines = [line for line in result.stdout.splitlines() if marker in line]
    assert len(lines) == 1, result.stdout + result.stderr
    return lines[0].split(marker)[1].split("@")[0]


def legacy_tag(env, lc_all="C"):
    out = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", env["comp"]["legacy_tag"]],
        env={"PATH": "/usr/bin:/bin", "LC_ALL": lc_all, "DIR": str(env["dir"])},
        capture_output=True,
        text=True,
        check=True,
    )
    return out.stdout.strip()


def ref(env, tag):
    return f"localhost:8081/osdc/{env['name']}:{tag}"


def builds(calls):
    return [c for c in calls if c.startswith("docker build")]


def pushes(calls):
    return [c.split()[3] for c in calls if c.startswith("crane push")]


def applies(calls):
    return [c for c in calls if c.startswith("kubectl_apply_if_changed")]


# ============================================================================
# Every component
# ============================================================================


def test_present_image_skips_build(env):
    set_state(env, present=["*"])
    result, calls = run_deploy(env)
    assert result.returncode == 0, result.stdout + result.stderr
    tag = deployed_tag(env, result)
    assert builds(calls) == []
    assert pushes(calls) == []
    assert not any(c.startswith("crane index") for c in calls)
    assert f"Image osdc/{env['name']}:{tag} already exists — skipping build." in result.stdout
    assert [c for c in calls if c.startswith("crane manifest")] == [f"crane manifest {ref(env, tag)} --insecure"]
    assert len(applies(calls)) == env["comp"]["applies"]
    assert f"harbor:30002/osdc/{env['name']}:{tag}" in (env["state"] / "applied").read_text()


def test_missing_image_builds_and_pushes(single_arch_env):
    env = single_arch_env
    set_state(env)
    result, calls = run_deploy(env)
    assert result.returncode == 0, result.stdout + result.stderr
    tag = deployed_tag(env, result)
    assert len(builds(calls)) == 1
    assert f"-t {env['name']}:{tag}" in builds(calls)[0]
    assert pushes(calls) == [ref(env, tag)]
    assert len(applies(calls)) == env["comp"]["applies"]


def test_lookup_error_fails_without_building(env):
    set_state(env, errors=["*"])
    result, calls = run_deploy(env)
    assert result.returncode != 0
    assert builds(calls) == []
    assert pushes(calls) == []
    assert applies(calls) == []
    assert f"ERROR: could not check whether osdc/{env['name']}:" in result.stderr
    assert "connection refused" in result.stderr
    assert len([c for c in calls if c.startswith("crane manifest")]) == 3


def test_tag_matches_legacy_pipeline(env):
    set_state(env, present=["*"])
    result, _ = run_deploy(env)
    assert result.returncode == 0, result.stdout + result.stderr
    assert deployed_tag(env, result) == legacy_tag(env)


def test_tag_is_locale_independent(env, utf8_locale):
    if utf8_locale is None:
        pytest.skip("no en_US/en_GB UTF-8 locale installed (locale -a)")
    py_dir = env["dir"] / "scripts" / "python"
    (py_dir / "Zeta.py").write_text("zeta = 1\n")
    (py_dir / "alpha.py").write_text("alpha = 2\n")
    set_state(env, present=["*"])
    result_c, _ = run_deploy(env, lc_all="C")
    result_utf8, _ = run_deploy(env, lc_all=utf8_locale)
    assert result_c.returncode == 0, result_c.stdout + result_c.stderr
    assert result_utf8.returncode == 0, result_utf8.stdout + result_utf8.stderr
    assert deployed_tag(env, result_c) == deployed_tag(env, result_utf8) == legacy_tag(env, "C")
    if env["comp"]["hashes_sources"]:
        assert legacy_tag(env, utf8_locale) != legacy_tag(env, "C")


# ============================================================================
# image-cache-janitor per-arch images
# ============================================================================


def built_arches(calls):
    return [c.split("--platform linux/")[1].split()[0] for c in builds(calls)]


def index_calls(calls):
    return [c for c in calls if c.startswith("crane index append")]


@pytest.mark.parametrize(
    ("present", "expected_arches"),
    [
        pytest.param([], ["amd64", "arm64"], id="none-present"),
        pytest.param(["*-amd64"], ["arm64"], id="amd64-present"),
        pytest.param(["*-arm64"], ["amd64"], id="arm64-present"),
        pytest.param(["*-amd64", "*-arm64"], [], id="both-arches-present"),
    ],
)
def test_janitor_builds_only_missing_arches(janitor, present, expected_arches):
    set_state(janitor, present=present)
    result, calls = run_deploy(janitor)
    assert result.returncode == 0, result.stdout + result.stderr
    tag = deployed_tag(janitor, result)
    assert built_arches(calls) == expected_arches
    assert pushes(calls) == [ref(janitor, f"{tag}-{arch}") for arch in expected_arches]
    for arch in {"amd64", "arm64"} - set(expected_arches):
        assert f"osdc/image-cache-janitor:{tag}-{arch} already exists — reusing it." in result.stdout
    assert index_calls(calls) == [
        f"crane index append -t {ref(janitor, tag)} -m {ref(janitor, tag + '-amd64')} "
        f"-m {ref(janitor, tag + '-arm64')} --insecure"
    ]
    last_push = max((i for i, c in enumerate(calls) if c.startswith("crane push")), default=-1)
    assert calls.index(index_calls(calls)[0]) > last_push
    assert applies(calls)


@pytest.mark.parametrize("failing_arch", ["amd64", "arm64"])
def test_janitor_arch_lookup_error_fails_before_any_build(janitor, failing_arch):
    set_state(janitor, errors=[f"*-{failing_arch}"])
    result, calls = run_deploy(janitor)
    assert result.returncode != 0
    assert builds(calls) == []
    assert pushes(calls) == []
    assert index_calls(calls) == []
    assert not applies(calls)
    assert f"-{failing_arch} exists in Harbor; not rebuilding it." in result.stderr


# ============================================================================
# actions-cache IRSA annotation
# ============================================================================


@pytest.mark.parametrize(
    ("state_file", "content", "annotated"),
    [
        pytest.param("sa_role", ROLE_ARN, False, id="current"),
        pytest.param("sa_role", "arn:aws:iam::123456789012:role/old", True, id="changed"),
        pytest.param("sa_role", "", True, id="absent"),
        pytest.param("sa_error", "", True, id="read-error"),
    ],
)
def test_actions_cache_annotates_service_account_only_when_needed(tmp_path, state_file, content, annotated):
    env = make_env(tmp_path, "actions-cache-fetcher")
    set_state(env, present=["*"])
    (env["state"] / state_file).write_text(content)
    result, calls = run_deploy(env)
    assert result.returncode == 0, result.stdout + result.stderr
    annotate = (
        f"kubectl annotate sa actions-cache-fetcher -n actions-cache eks.amazonaws.com/role-arn={ROLE_ARN} --overwrite"
    )
    assert [c for c in calls if c.startswith("kubectl annotate")] == ([annotate] if annotated else [])
    assert ("WARNING: could not read" in result.stderr) == (state_file == "sa_error")
