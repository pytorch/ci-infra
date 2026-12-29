"""deploy.sh's change checks: image tags, the Harbor lookup and the git-proxy config hash.

Each runs the real function or block from deploy.sh under bash with fakes on PATH, so an
unchanged tree rebuilds nothing and an unreadable state never passes for a change.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

DEPLOY_SH = Path(__file__).resolve().parent.parent / "deploy.sh"
HARBOR_IMAGE_SH = DEPLOY_SH.parents[2] / "scripts" / "harbor-image.sh"
# git commands here act on throwaway repos: an inherited GIT_DIR or GIT_INDEX_FILE (a git
# hook, or `git rebase -x`) would point them at the checkout running the tests instead.
CLEAN_ENV = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
LEGACY_FIND = (
    "find \"$1\" -type f ! -name 'test_*' ! -name 'conftest.py' ! -path '*/__pycache__/*' ! -path '*/testdata/*'"
    " -print0 | sort -z | xargs -0 cat | sha256sum | cut -c1-12"
)


def _function(name: str) -> str:
    text = DEPLOY_SH.read_text()
    match = re.search(rf"^{name}\(\) {{\n.*?^}}\n", text, re.S | re.M)
    assert match, name
    return match.group(0)


TAG_FUNCTIONS = _function("_image_files") + '_hash_dir() { _image_files "$1" | hash_files_content; }\n'


def _bash(script: str, env: dict | None = None, cwd: Path | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", "-c", script],
        env={**CLEAN_ENV, **(env or {})},
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


# --- image tags ---


def _populate(root: Path) -> None:
    files = {
        "Dockerfile": "FROM scratch\n",
        "a.py": "a\n",
        "B.py": "B\n",
        "_c.py": "c\n",
        "a-b.txt": "dash\n",
        "a_b.txt": "underscore\n",
        "pi/package-lock.json": "{}\n",
        "pi/SOURCE.md": "source\n",
        "test_dir/kept.py": "a file in a directory named test_*\n",
        "test_skipped.py": "test\n",
        "conftest.py": "conftest\n",
        "__pycache__/a.cpython-312.pyc": "bytecode\n",
        "testdata/fixture.json": "{}\n",
    }
    for rel, body in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body)
    (root / "link.py").symlink_to("a.py")


def hash_dir(directory: Path, locale: str = "C") -> str:
    script = f'set -euo pipefail\nsource "{HARBOR_IMAGE_SH}"\n{TAG_FUNCTIONS}_hash_dir "$1"\n'
    done = subprocess.run(
        ["bash", "-c", script, "bash", str(directory)],
        env={**CLEAN_ENV, "LC_ALL": locale},
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


def legacy_hash(directory: Path) -> str:
    """The tag the deploy computed before, under the C locale CI deploys with."""
    done = subprocess.run(
        ["bash", "-c", f"set -euo pipefail\n{LEGACY_FIND}\n", "bash", str(directory)],
        env={**CLEAN_ENV, "LC_ALL": "C"},
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], env=CLEAN_ENV, check=True, capture_output=True, timeout=60)


def _tracked_image(tmp_path: Path) -> Path:
    """An image directory below the root of a git work tree, as the module's are (at the
    root, find would also hash .git/)."""
    repo = tmp_path / "repo"
    image = repo / "module" / "image"
    _populate(image)
    _git(repo, "init", "-q")
    _git(repo, "add", "-A")
    return image


def test_outside_git_the_tag_is_the_legacy_one(tmp_path):
    image = tmp_path / "image"
    _populate(image)
    assert hash_dir(image) == legacy_hash(image)
    assert re.fullmatch(r"[0-9a-f]{12}", hash_dir(image))


def test_a_clean_checkout_keeps_the_legacy_tag_and_untracked_files_do_not_count(tmp_path):
    image = _tracked_image(tmp_path)
    clean = legacy_hash(image)
    assert hash_dir(image) == clean

    for junk in (".DS_Store", ".coverage", "node_modules/pkg/index.js", "pi/node_modules/x.js", "stray.py"):
        path = image / junk
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("local junk\n")
    assert legacy_hash(image) != clean, "the junk would have changed the legacy tag"
    assert hash_dir(image) == clean


def test_a_tracked_file_deleted_locally_drops_out_as_with_find(tmp_path):
    image = _tracked_image(tmp_path)
    (image / "a.py").unlink()
    assert hash_dir(image) == legacy_hash(image)


def test_a_tracked_edit_changes_the_tag(tmp_path):
    image = _tracked_image(tmp_path)
    before = hash_dir(image)
    (image / "pi" / "package-lock.json").write_text('{"changed": true}\n')
    assert hash_dir(image) != before


def test_a_directory_git_does_not_track_is_tagged_by_its_files_not_as_empty(tmp_path):
    image = tmp_path / "repo" / "vendored" / "image"
    _populate(image)
    _git(tmp_path / "repo", "init", "-q")
    assert hash_dir(image) == legacy_hash(image)


def test_the_deploy_tags_with_the_file_list_it_builds_from():
    text = DEPLOY_SH.read_text()
    assert '\n_hash_dir() { _image_files "$1" | hash_files_content; }\n' in text
    assert '_image_files "$dir" |' in _function("build_and_push")


def _has_locale(name: str) -> bool:
    if shutil.which("locale") is None:
        return False
    listed = subprocess.run(["locale", "-a"], capture_output=True, text=True, timeout=30, check=False).stdout
    return name.lower().replace("-", "") in {line.lower().replace("-", "") for line in listed.split()}


@pytest.mark.skipif(not _has_locale("en_US.utf8"), reason="en_US.UTF-8 locale not installed")
@pytest.mark.parametrize("in_git", [False, True], ids=["find", "git"])
def test_the_tag_does_not_depend_on_the_locale(tmp_path, in_git):
    if in_git:
        image = _tracked_image(tmp_path)
    else:
        image = tmp_path / "image"
        _populate(image)
    assert hash_dir(image, "en_US.UTF-8") == hash_dir(image, "C") == legacy_hash(image)


# --- build_and_push ---


def run_build_and_push(lookup_rc: int, directory: Path = Path("/ctx")) -> subprocess.CompletedProcess:
    script = (
        "set -euo pipefail\nIMAGE_TAR=''\nBUILD_CONTEXT=''\n"
        f'harbor_image_exists() {{ echo "lookup $*"; return {lookup_rc}; }}\n'
        'docker() { echo "docker $*"; [[ "$1" != build ]] || (cd "${!#}" && find . -type f | LC_ALL=C sort); }\n'
        'crane() { echo "crane $*"; }\n'
        + _function("_image_files")
        + _function("build_and_push")
        + f'build_and_push ci-agent-sandbox abc123 "{directory}"\necho "REACHED_END context=[$BUILD_CONTEXT]"\n'
    )
    return _bash(script)


def test_an_image_already_in_harbor_is_not_rebuilt():
    done = run_build_and_push(0)
    assert done.returncode == 0, done.stderr
    assert "lookup localhost:8081/osdc/ci-agent-sandbox:abc123" in done.stdout
    assert "already exists" in done.stdout
    assert "docker" not in done.stdout
    assert "crane push" not in done.stdout


def test_a_confirmed_missing_image_is_built_and_pushed(tmp_path):
    done = run_build_and_push(1, _tracked_image(tmp_path))
    assert done.returncode == 0, done.stderr
    assert "docker build --platform linux/amd64 -t ci-agent-sandbox:abc123 " in done.stdout
    assert "crane push" in done.stdout
    assert "localhost:8081/osdc/ci-agent-sandbox:abc123 --insecure" in done.stdout
    assert "REACHED_END context=[]" in done.stdout


def test_the_build_context_holds_only_the_files_the_tag_covers(tmp_path):
    image = _tracked_image(tmp_path)
    (image / "pi" / ".npmrc").write_text("local settings\n")
    done = run_build_and_push(1, image)
    assert done.returncode == 0, done.stderr
    assert [line for line in done.stdout.splitlines() if line.startswith("./")] == [
        "./B.py",
        "./Dockerfile",
        "./_c.py",
        "./a-b.txt",
        "./a.py",
        "./a_b.txt",
        "./pi/SOURCE.md",
        "./pi/package-lock.json",
        "./test_dir/kept.py",
    ]


@pytest.mark.parametrize("lookup_rc", [2, 3])
def test_a_failed_lookup_fails_the_deploy_instead_of_rebuilding(lookup_rc):
    done = run_build_and_push(lookup_rc)
    assert done.returncode != 0
    assert "could not tell whether osdc/ci-agent-sandbox:abc123 is in Harbor" in done.stderr
    assert "docker" not in done.stdout
    assert "REACHED_END" not in done.stdout


def test_the_lookup_goes_through_the_shared_helper():
    text = DEPLOY_SH.read_text()
    assert 'source "$UPSTREAM_ROOT/scripts/harbor-image.sh"' in text
    assert "crane manifest" not in text


# --- git-proxy config hash ---

FAKE_KUBECTL = """#!/usr/bin/env bash
case "$1 $2" in
  "get configmap")
    n=$(( $(cat "$STATE/reads" 2>/dev/null || echo 0) + 1 ))
    echo "$n" > "$STATE/reads"
    mode=$FAKE_BEFORE; [[ $n -ge 2 ]] && mode=$FAKE_AFTER
    case "$mode" in
      absent)
        [[ " $* " == *" --ignore-not-found "* ]] && exit 0
        echo 'Error from server (NotFound): configmaps "git-proxy-config" not found' >&2; exit 1 ;;
      error) echo 'Unable to connect to the server: i/o timeout' >&2; exit 1 ;;
      *) printf 'git-proxy-config\\n%s' "$mode" ;;
    esac ;;
  "rollout restart") echo restarted >> "$STATE/restarts" ;;
esac
"""


def _git_proxy_blocks() -> tuple[str, str]:
    text = DEPLOY_SH.read_text()
    before = text[text.index("git_proxy_config_hash() {") : text.index("# --- The agent-sandbox controller")]
    start = text.index('GIT_PROXY_RESTART_FAILED=""')
    end = text.index("git-proxy config unchanged — no restart")
    return before, text[start : text.index("fi\n", end) + 3]


def run_git_proxy(tmp_path, before: str, after: str) -> tuple[subprocess.CompletedProcess, bool]:
    kubectl = tmp_path / "kubectl"
    kubectl.write_text(FAKE_KUBECTL)
    kubectl.chmod(0o755)
    hash_block, restart_block = _git_proxy_blocks()
    script = (
        "set -euo pipefail\nNAMESPACE=ai-sandbox\n"
        + hash_block
        + "echo APPLIED\n"
        + restart_block
        + 'echo "RECORDED=[$GIT_PROXY_RESTART_FAILED]"\n'
    )
    env = {
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "STATE": str(tmp_path),
        "FAKE_BEFORE": before,
        "FAKE_AFTER": after,
    }
    done = _bash(script, env)
    return done, (tmp_path / "restarts").exists()


def test_a_first_deploy_restarts_git_proxy(tmp_path):
    done, restarted = run_git_proxy(tmp_path, "absent", "server { }")
    assert done.returncode == 0, done.stderr
    assert restarted
    assert "RECORDED=[]" in done.stdout


def test_an_unchanged_config_does_not_restart(tmp_path):
    done, restarted = run_git_proxy(tmp_path, "server { }", "server { }")
    assert done.returncode == 0, done.stderr
    assert not restarted
    assert "no restart" in done.stdout


def test_a_changed_config_restarts(tmp_path):
    done, restarted = run_git_proxy(tmp_path, "server { a }", "server { b }")
    assert done.returncode == 0, done.stderr
    assert restarted


def test_a_read_error_before_the_apply_stops_the_deploy_without_restarting(tmp_path):
    """Nothing is applied yet, so stopping here leaves nothing for a re-run to miss."""
    done, restarted = run_git_proxy(tmp_path, "error", "server { }")
    assert done.returncode == 1
    assert not restarted
    assert "APPLIED" not in done.stdout
    assert "could not read configmap/git-proxy-config" in done.stderr


def test_a_read_error_after_the_apply_is_recorded_not_restarted(tmp_path):
    """Unknown is not "changed": no restart, and the deploy fails at its end, after the
    steps that follow, with the manual restart to run if the config did change."""
    done, restarted = run_git_proxy(tmp_path, "server { }", "error")
    assert done.returncode == 0, done.stderr
    assert not restarted
    assert "RECORDED=[configmap/git-proxy-config could not be read after the apply" in done.stdout
    assert "kubectl rollout restart deployment/git-proxy -n ai-sandbox" in done.stdout


def test_a_present_config_never_hashes_like_an_absent_one(tmp_path):
    """An empty template is still a present ConfigMap, so a first apply of one restarts."""
    done, restarted = run_git_proxy(tmp_path, "absent", "")
    assert done.returncode == 0, done.stderr
    assert restarted
