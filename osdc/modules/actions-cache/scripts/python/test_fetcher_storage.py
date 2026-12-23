"""fetcher_storage: repo config, git commands, the mirror, archive builds and validation, and the S3 store.

git and pigz are fakes; archives are real small .tar.gz files. boto3 is a fake module, since
the test env has none and the image gets it from apt.
"""

import io
import subprocess
import sys
import tarfile
import types

import fetcher_storage as fs
import pytest

SHA = "a" * 40
REPO = fs.Repo("pytorch", "pytorch", "main")
TOP = REPO.top_dir(SHA)


def make_tgz(path, names, payload=b"x"):
    with tarfile.open(path, "w:gz") as tar:
        for name in names:
            info = tarfile.TarInfo(name)
            info.size = len(payload)
            tar.addfile(info, io.BytesIO(payload))
    return path


def tgz_bytes(tmp_path, names):
    return make_tgz(tmp_path / "src.tgz", names).read_bytes()


class FakeRun:
    """subprocess.run for git: `handler(sub, cmd)` returns (rc, stdout, stderr) or raises."""

    def __init__(self, handler=None):
        self.calls = []
        self.handler = handler or (lambda sub, cmd: (0, "", ""))

    def __call__(self, cmd, **kw):
        self.calls.append((cmd, kw))
        sub = cmd[3] if cmd[1] == "-C" else cmd[1]
        rc, out, err = self.handler(sub, cmd)
        return subprocess.CompletedProcess(cmd, rc, out, err)

    def subs(self):
        return [cmd[3] if cmd[1] == "-C" else cmd[1] for cmd, _ in self.calls]


def test_repo_names():
    repo = fs.Repo("pytorch", "test-infra", "main")
    assert (repo.full, repo.key, repo.ref) == ("pytorch/test-infra", "pytorch_test-infra", "refs/heads/main")
    assert repo.url == "https://github.com/pytorch/test-infra.git"
    assert repo.top_dir(SHA) == f"pytorch-test-infra-{SHA}"


def test_parse_repos():
    repos = fs.parse_repos("pytorch/pytorch:main, pytorch/test-infra:release/2.9")
    assert repos == [fs.Repo("pytorch", "pytorch", "main"), fs.Repo("pytorch", "test-infra", "release/2.9")]


@pytest.mark.parametrize(
    "value",
    [
        "",
        "pytorch/pytorch",
        "pytorch:main",
        "pytorch/pytorch:",
        "py_torch/pytorch:main",
        "-pytorch/pytorch:main",
        "pytorch/..:main",
        "pytorch/pytorch.git:main",
        "pytorch/py torch:main",
        "pytorch/pytorch:ma..in",
        "pytorch/pytorch:main.lock",
        "pytorch/pytorch:-main",
        "pytorch/pytorch:/main",
        "pytorch/pytorch:a//b",
        "pytorch/pytorch:main;rm",
        "pytorch/pytorch:" + "a" * 201,
        "pytorch/pytorch:main,pytorch/PyTorch:main",
        "pytorch/pytorch:main,",
    ],
)
def test_parse_repos_refuses(value):
    with pytest.raises(ValueError, match="repo"):
        fs.parse_repos(value)


def test_run_git_passes_env_and_timeout():
    run = FakeRun(lambda sub, cmd: (0, "out", ""))
    assert fs.run_git(["status"], 12, run) == "out"
    cmd, kw = run.calls[0]
    assert cmd == ["git", "status"]
    assert kw["timeout"] == 12
    assert kw["env"]["GIT_TERMINAL_PROMPT"] == "0"


def test_run_git_failure_and_timeout():
    with pytest.raises(fs.GitError, match="exited 128: fatal: nope"):
        fs.run_git(["fetch"], 1, FakeRun(lambda sub, cmd: (128, "", "fatal: nope\n")))

    def hang(sub, cmd):
        raise subprocess.TimeoutExpired(cmd, 1)

    with pytest.raises(fs.GitError, match="timed out"):
        fs.run_git(["fetch"], 1, FakeRun(hang))


def test_ls_remote():
    run = FakeRun(lambda sub, cmd: (0, f"{'b' * 40}\trefs/heads/main-x\n{SHA}\trefs/heads/main\n", ""))
    assert fs.ls_remote(REPO, run) == SHA
    assert run.calls[0][0] == ["git", "ls-remote", REPO.url, "refs/heads/main"]
    assert run.calls[0][1]["timeout"] == fs.LS_REMOTE_TIMEOUT_S


@pytest.mark.parametrize(("out", "match"), [("", "not found"), ("zz\trefs/heads/main\n", "not a 40-hex")])
def test_ls_remote_bad_answers(out, match):
    with pytest.raises(fs.GitError, match=match):
        fs.ls_remote(REPO, FakeRun(lambda sub, cmd: (0, out, "")))


def git_world(rev=SHA):
    def handler(sub, cmd):
        if sub == "init":
            path = cmd[-1]
            (fs.Path(path)).mkdir(parents=True)
            (fs.Path(path) / "config").write_text("")
        if sub == "rev-parse":
            return 0, rev + "\n", ""
        return 0, "", ""

    return FakeRun(handler)


def test_mirror_fetch_creates_then_reuses(tmp_path):
    run = git_world()
    mirror = fs.Mirror(REPO, tmp_path, run)
    assert mirror.fetch() == SHA
    assert mirror.fetch() == SHA
    assert run.subs() == ["init", "remote", "fetch", "rev-parse", "fetch", "rev-parse"]
    fetch = run.calls[2][0]
    assert fetch[:3] == ["git", "-C", str(tmp_path / "mirrors" / "pytorch_pytorch.git")]
    assert fetch[3:] == [
        "fetch",
        "--quiet",
        "--depth",
        "1",
        "--no-tags",
        "--force",
        "origin",
        "+refs/heads/main:refs/heads/main",
    ]
    assert run.calls[2][1]["timeout"] == fs.FETCH_TIMEOUT_S
    assert run.calls[1][0][3:] == ["remote", "add", "origin", REPO.url]


def test_mirror_partial_dir_is_recreated_and_bad_rev_refused(tmp_path):
    mirror = fs.Mirror(REPO, tmp_path, git_world(rev="nope"))
    mirror.path.mkdir(parents=True)
    (mirror.path / "junk").write_text("x")
    with pytest.raises(fs.GitError, match="not a 40-hex"):
        mirror.fetch()
    assert not (mirror.path / "junk").exists()


def test_mirror_gc_and_remove(tmp_path):
    run = git_world()
    mirror = fs.Mirror(REPO, tmp_path, run)
    mirror.gc()
    assert run.calls == []
    mirror.ensure()
    mirror.gc()
    assert run.subs()[-1] == "gc"
    mirror.remove()
    assert not mirror.path.exists()
    mirror.remove()


class FakeProc:
    def __init__(self, rc=0, hang=False):
        self.rc, self.hang, self.killed = rc, hang, False
        self.stdout = io.BytesIO()

    def wait(self, timeout=None):
        if self.hang and not self.killed:
            raise subprocess.TimeoutExpired("pigz", timeout)
        return self.rc

    def kill(self):
        self.killed = True


def fake_popen(payload, git_rc=0, comp_rc=0, hang=False):
    procs = []

    def popen(cmd, stdin=None, stdout=None, env=None):
        if cmd[0] == "git":
            proc = FakeProc(git_rc)
            assert env["GIT_TERMINAL_PROMPT"] == "0"
        else:
            assert cmd == list(fs.COMPRESS_CMD)
            stdout.write(payload)
            proc = FakeProc(comp_rc, hang)
        procs.append((cmd, proc))
        return proc

    popen.procs = procs
    return popen


def test_build_archive(tmp_path):
    popen = fake_popen(tgz_bytes(tmp_path, [f"{TOP}/a", f"{TOP}/d/b"]))
    mirror = fs.Mirror(REPO, tmp_path, git_world(), popen)
    out = mirror.build_archive(SHA)
    assert out == tmp_path / "tmp" / f"pytorch_pytorch-{SHA}.tar.gz.tmp"
    assert out.is_file()
    git_cmd = popen.procs[0][0]
    assert git_cmd[3:] == ["archive", "--format=tar", f"--prefix={TOP}/", SHA]
    assert popen.procs[0][1].stdout.closed


@pytest.mark.parametrize(("git_rc", "comp_rc"), [(128, 0), (0, 1)])
def test_build_archive_command_failure_leaves_no_file(tmp_path, git_rc, comp_rc):
    popen = fake_popen(tgz_bytes(tmp_path, [f"{TOP}/a"]), git_rc=git_rc, comp_rc=comp_rc)
    mirror = fs.Mirror(REPO, tmp_path, git_world(), popen)
    with pytest.raises(fs.GitError, match="exited"):
        mirror.build_archive(SHA)
    assert list((tmp_path / "tmp").iterdir()) == []


def test_build_archive_timeout_kills_both(tmp_path):
    popen = fake_popen(b"", hang=True)
    with pytest.raises(fs.GitError, match="timed out"):
        fs.Mirror(REPO, tmp_path, git_world(), popen).build_archive(SHA)
    assert all(proc.killed for _, proc in popen.procs)
    assert list((tmp_path / "tmp").iterdir()) == []


def test_build_archive_invalid_content_leaves_no_file(tmp_path):
    popen = fake_popen(tgz_bytes(tmp_path, ["other-top/a"]))
    with pytest.raises(fs.GitError, match="outside"):
        fs.Mirror(REPO, tmp_path, git_world(), popen).build_archive(SHA)
    assert list((tmp_path / "tmp").iterdir()) == []


def test_validate_accepts_one_top_dir(tmp_path):
    fs.validate_archive(make_tgz(tmp_path / "a.tgz", [f"{TOP}/", f"{TOP}/a", f"{TOP}/d/b"]), TOP)


@pytest.mark.parametrize(
    "names",
    [
        [f"{TOP}/a", "second-top/b"],
        [f"{TOP}/../escape"],
        [f"{TOP}/d/../../escape"],
        [f"/{TOP}/abs"],
        ["/etc/passwd"],
        [f"{TOP}x/a"],
    ],
)
def test_validate_refuses_members_outside_the_top_dir(tmp_path, names):
    with pytest.raises(fs.GitError, match="outside"):
        fs.validate_archive(make_tgz(tmp_path / "a.tgz", names), TOP)


def test_validate_refuses_truncated_corrupt_empty_and_non_gzip(tmp_path):
    good = make_tgz(tmp_path / "good.tgz", [f"{TOP}/a"], payload=bytes(range(256)) * 400).read_bytes()
    cases = {
        "truncated": good[: len(good) // 2],
        "crc": good[:-8] + bytes(8),
        "notgz": b"plain text, not gzip",
    }
    for name, data in cases.items():
        path = tmp_path / f"{name}.tgz"
        path.write_bytes(data)
        with pytest.raises(fs.GitError, match="corrupt"):
            fs.validate_archive(path, TOP)
    with pytest.raises(fs.GitError, match="empty"):
        fs.validate_archive(make_tgz(tmp_path / "empty.tgz", []), TOP)


def test_file_sha256(tmp_path):
    path = tmp_path / "f"
    path.write_bytes(b"abc")
    assert fs.file_sha256(path) == "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"


def test_make_s3_client_uses_the_regional_virtual_host(monkeypatch):
    calls = {}

    def client(service, **kwargs):
        calls["client"] = (service, kwargs)
        return "client"

    monkeypatch.setitem(sys.modules, "boto3", types.SimpleNamespace(client=client))
    config_mod = types.SimpleNamespace(Config=lambda **kw: kw)
    monkeypatch.setitem(sys.modules, "botocore", types.SimpleNamespace(config=config_mod))
    monkeypatch.setitem(sys.modules, "botocore.config", config_mod)
    assert fs.make_s3_client("us-east-1") == "client"
    service, kwargs = calls["client"]
    assert service == "s3"
    assert kwargs == {
        "region_name": "us-east-1",
        "endpoint_url": "https://s3.us-east-1.amazonaws.com",
        "config": {"signature_version": "s3v4", "s3": {"addressing_style": "virtual"}},
    }


class ClientError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.response = {"Error": {"Code": code}}


class FakeClient:
    def __init__(self):
        self.calls = []
        self.head_result = None

    def head_object(self, **kw):
        self.calls.append(("head", kw))
        if isinstance(self.head_result, Exception):
            raise self.head_result
        return self.head_result

    def upload_file(self, *args, **kw):
        self.calls.append(("upload", args, kw))

    def generate_presigned_url(self, *args, **kw):
        self.calls.append(("presign", args, kw))
        return "https://signed"

    def get_paginator(self, name):
        assert name == "list_objects_v2"
        pages = [
            {"Contents": [{"Key": "k/1", "LastModified": 1}]},
            {},
            {"Contents": [{"Key": "k/2", "LastModified": 2}]},
        ]
        return types.SimpleNamespace(paginate=lambda **kw: self.calls.append(("list", kw)) or pages)

    def delete_object(self, **kw):
        self.calls.append(("delete", kw))


@pytest.mark.parametrize("code", ["404", "NoSuchKey", "NotFound"])
def test_store_head_missing(code):
    client = FakeClient()
    client.head_result = ClientError(code)
    assert fs.Store(client, "b").head("k") is None
    assert client.calls == [("head", {"Bucket": "b", "Key": "k"})]


def test_store_head_other_errors_raise():
    client = FakeClient()
    client.head_result = ClientError("403")
    with pytest.raises(ClientError):
        fs.Store(client, "b").head("k")
    client.head_result = RuntimeError("network")
    with pytest.raises(RuntimeError):
        fs.Store(client, "b").head("k")


def test_store_head_metadata():
    client = FakeClient()
    store = fs.Store(client, "b")
    client.head_result = {"ContentLength": 5, "Metadata": {"archive-sha256": "f" * 64}}
    assert store.head("k") == ("f" * 64, 5)
    client.head_result = {"ContentLength": 5, "Metadata": {"archive-sha256": "F" * 64}}
    assert store.head("k") is None
    client.head_result = {"ContentLength": 5}
    assert store.head("k") is None


def test_store_upload_presign_list_delete(tmp_path):
    client = FakeClient()
    store = fs.Store(client, "b")
    store.upload(tmp_path / "f", "k", "f" * 64, SHA)
    assert store.presign("k") == "https://signed"
    assert store.list("pytorch_pytorch/") == [("k/1", 1), ("k/2", 2)]
    store.delete("k/1")
    assert client.calls == [
        (
            "upload",
            (str(tmp_path / "f"), "b", "k"),
            {
                "ExtraArgs": {
                    "ContentType": "application/gzip",
                    "Metadata": {"archive-sha256": "f" * 64, "commit-sha": SHA},
                }
            },
        ),
        ("presign", ("get_object",), {"Params": {"Bucket": "b", "Key": "k"}, "ExpiresIn": 600}),
        ("list", {"Bucket": "b", "Prefix": "pytorch_pytorch/"}),
        ("delete", {"Bucket": "b", "Key": "k/1"}),
    ]
