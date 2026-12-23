"""Unit tests for scripts/harbor-image.sh (fixtures in conftest.py)."""

import pytest

# Names whose order differs between byte order and en_US collation.
HASH_FILE_NAMES = ["B.py", "a.py", "_x.py", "a-b.py", "ab.py", "Dockerfile", "a_c.py"]
IMAGE = "localhost:8081/osdc/zombie-cleanup:0123456789ab"


@pytest.fixture
def env(harbor_image_env):
    return harbor_image_env


# ============================================================================
# hash_files_content
# ============================================================================


@pytest.fixture
def hash_tree(tmp_path):
    root = tmp_path / "src"
    root.mkdir()
    for i, name in enumerate(HASH_FILE_NAMES):
        (root / name).write_text(f"content {i} of {name}\n")
    return root


def tag(env, root, lc_all, legacy=False):
    pipe = "sort -z | xargs -0 cat | sha256sum | cut -c1-12" if legacy else "hash_files_content"
    result = env.run(f'find "{root}" -type f -print0 | {pipe}', {"LC_ALL": lc_all})
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def test_hash_matches_legacy_pipeline_under_c_locale(env, hash_tree):
    got = tag(env, hash_tree, "C")
    assert got == tag(env, hash_tree, "C", legacy=True)
    assert len(got) == 12
    assert all(c in "0123456789abcdef" for c in got)


def test_hash_is_locale_independent(env, hash_tree, utf8_locale):
    if utf8_locale is None:
        pytest.skip("no en_US/en_GB UTF-8 locale installed to compare against")
    c_tag = tag(env, hash_tree, "C")
    assert tag(env, hash_tree, utf8_locale) == c_tag
    assert tag(env, hash_tree, utf8_locale, legacy=True) != c_tag, "locale does not reorder: test proves nothing"


def test_hash_of_empty_input_matches_legacy(env):
    result = env.run("printf '' | hash_files_content")
    assert result.stdout.strip() == "e3b0c44298fc"


def test_hash_changes_with_content(env, hash_tree):
    before = tag(env, hash_tree, "C")
    (hash_tree / "a.py").write_text("changed\n")
    assert tag(env, hash_tree, "C") != before


def test_hash_missing_file_fails(env, tmp_path):
    result = env.run(f'printf "%s\\0" "{tmp_path}/missing" | hash_files_content\necho after')
    assert result.returncode != 0
    assert "after" not in result.stdout


# ============================================================================
# harbor_image_exists
# ============================================================================


def crane_mock(env, responses):
    env.write_mock("crane", env.responder("crane"))
    env.set("crane", responses)


def exists(env):
    return env.run(f'rc=0; harbor_image_exists "{IMAGE}" || rc=$?; echo "rc=$rc"')


def test_image_present(env):
    crane_mock(env, [(0, '{"schemaVersion":2}', "")])
    result = exists(env)
    assert result.stdout == "rc=0\n"
    assert env.calls("crane") == [f"manifest {IMAGE} --insecure"]


@pytest.mark.parametrize(
    "err",
    [
        "GET https://localhost:8081/v2/osdc/x/manifests/t: MANIFEST_UNKNOWN: manifest unknown; unknown tag=t\n",
        "GET https://localhost:8081/v2/osdc/x/manifests/t: NAME_UNKNOWN: repository name not known to registry\n",
        "GET https://localhost:8081/v2/osdc/x/manifests/t: NOT_FOUND: artifact osdc/x:t not found\n",
        "HEAD https://localhost:8081/v2/osdc/x/manifests/t: unexpected status code 404 Not Found (HEAD responses have no body)\n",
    ],
)
def test_image_confirmed_missing(env, err):
    crane_mock(env, [(1, "", err)])
    result = exists(env)
    assert result.stdout == "rc=1\n"
    assert len(env.calls("crane")) == 1
    assert result.stderr == ""


def test_image_transient_then_present(env):
    crane_mock(env, [(1, "", "dial tcp 127.0.0.1:8081: connect: connection refused\n"), (0, "", "")])
    result = exists(env)
    assert result.stdout == "rc=0\n"
    assert len(env.calls("crane")) == 2


def test_image_transient_then_missing(env):
    crane_mock(env, [(1, "", "net/http: TLS handshake timeout\n"), (1, "", "MANIFEST_UNKNOWN: manifest unknown\n")])
    result = exists(env)
    assert result.stdout == "rc=1\n"
    assert len(env.calls("crane")) == 2


def test_image_persistent_failure_returns_2(env):
    err = "GET http://localhost:8081/v2/: unexpected status code 503 Service Unavailable sha a404b 10.4.0.4\n"
    crane_mock(env, [(1, "", err)])
    result = exists(env)
    assert result.stdout == "rc=2\n"
    assert len(env.calls("crane")) == 3
    assert f"crane manifest {IMAGE} failed after 3 attempts (exit 1)" in result.stderr
    assert "503 Service Unavailable" in result.stderr


def test_image_persistent_failure_aborts_set_e_caller(env):
    crane_mock(env, [(1, "", "connection reset by peer\n")])
    result = env.run(f'harbor_image_exists "{IMAGE}"\necho after')
    assert result.returncode == 2
    assert "after" not in result.stdout
