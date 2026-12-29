"""fetcher_storage: git commands, the mirror, archive builds and validation, and the S3 store.

git and pigz are fakes, but for the tests of real refs and garbage collection; archives are real small .tar.gz files. boto3 is a fake module, since
the test env has none and the image gets it from apt.
"""

import io
import logging
import subprocess
import sys
import tarfile
import types

import fetcher_storage as fs
import pytest
from fetcher_specs import group_by_repo, parse_entries

SHA = "a" * 40
REPO = group_by_repo(parse_entries("pytorch/pytorch:main"))[0]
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


def repo_of(entries):
    return group_by_repo(parse_entries(entries))[0]


def test_ls_remote():
    out = f"{'b' * 40}\trefs/heads/main-x\n{'b' * 40}\trefs/x/refs/heads/main\n{SHA}\trefs/heads/main\n"
    run = FakeRun(lambda sub, cmd: (0, out, ""))
    assert fs.ls_remote(REPO, run) == {"main": SHA}
    assert run.calls[0][0] == ["git", "ls-remote", REPO.url, "refs/heads/main"]
    assert run.calls[0][1]["timeout"] == fs.LS_REMOTE_TIMEOUT_S


def test_ls_remote_asks_once_for_every_branch_and_the_releases():
    repo = repo_of("pytorch/pytorch:main,pytorch/pytorch:release/*:2,pytorch/pytorch:viable/strict")
    names = ["main", "viable/strict", "release/2.16", "release/2.16.1", "release/2.7-torchcodec", "release/x/2.1"]
    out = "".join(f"{SHA}\trefs/heads/{name}\n" for name in names)
    run = FakeRun(lambda sub, cmd: (0, out, ""))
    assert set(fs.ls_remote(repo, run)) == {"main", "viable/strict", "release/2.16", "release/2.16.1"}
    assert [cmd for cmd, _ in run.calls] == [
        ["git", "ls-remote", repo.url, "refs/heads/main", "refs/heads/viable/strict", "refs/heads/release/*"]
    ]


def test_ls_remote_reports_a_missing_branch_and_keeps_the_others(caplog):
    repo = repo_of("pytorch/pytorch:gone,pytorch/pytorch:main")
    with caplog.at_level(logging.ERROR, logger="fetcher"):
        assert fs.ls_remote(repo, FakeRun(lambda sub, cmd: (0, f"{SHA}\trefs/heads/main\n", ""))) == {"main": SHA}
    assert "found no branch gone" in caplog.text


@pytest.mark.parametrize(
    ("result", "match"), [((0, "zz\trefs/heads/main\n", ""), "not a 40-hex"), ((128, "", "fatal: no"), "exited 128")]
)
def test_ls_remote_bad_answers(result, match):
    with pytest.raises(fs.GitError, match=match):
        fs.ls_remote(REPO, FakeRun(lambda sub, cmd: result))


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
    assert mirror.fetch_branch("main") == SHA
    assert mirror.fetch_branch("main") == SHA
    assert run.subs() == ["init", "config", "fetch", "rev-parse", "fetch", "rev-parse"]
    fetch = run.calls[2][0]
    assert fetch[:3] == ["git", "-C", str(tmp_path / "mirrors" / "pytorch_pytorch.git")]
    assert fetch[3:] == [
        "fetch",
        "--quiet",
        "--depth",
        "1",
        "--no-tags",
        "--force",
        "--refmap=",
        "origin",
        "+refs/heads/main:refs/heads/main",
    ]
    assert run.calls[2][1]["timeout"] == fs.FETCH_TIMEOUT_S
    assert run.calls[1][0][3:] == ["config", "remote.origin.url", REPO.url]


def test_mirror_partial_dir_is_recreated_and_bad_rev_refused(tmp_path):
    mirror = fs.Mirror(REPO, tmp_path, git_world(rev="nope"))
    mirror.path.mkdir(parents=True)
    (mirror.path / "junk").write_text("x")
    with pytest.raises(fs.GitError, match="not a 40-hex"):
        mirror.fetch_branch("main")
    assert not (mirror.path / "junk").exists()


def test_mirror_gc_and_remove(tmp_path):
    run = git_world()
    mirror = fs.Mirror(REPO, tmp_path, run)
    mirror.gc({"refs/heads/main"})
    assert run.calls == []
    mirror.ensure()
    mirror.gc({"refs/heads/main"})
    assert run.subs()[-1] == "gc"
    assert run.calls[-1][1]["timeout"] == fs.GC_TIMEOUT_S
    mirror.remove()
    assert not mirror.path.exists()
    mirror.remove()


def test_fetch_pin_command(tmp_path):
    run = git_world()
    run.handler = lambda sub, cmd, real=run.handler: (0, "", "") if sub == "rev-list" else real(sub, cmd)
    assert fs.Mirror(REPO, tmp_path, run).fetch_pin(SHA) == SHA
    assert run.subs() == ["init", "config", "rev-list", "fetch", "rev-parse"]
    assert run.calls[3][0][-3:] == ["--refmap=", "origin", f"+{SHA}:refs/actions-cache/pins/{SHA}"]
    assert run.calls[3][1]["timeout"] == fs.PIN_FETCH_TIMEOUT_S


class Upstream:
    """A real repo that `git` finds under REPO's GitHub URL."""

    def __init__(self, base, monkeypatch):
        self.path = base / "pytorch" / "pytorch.git"
        self.git("init", "--quiet", "--initial-branch=main", str(self.path), at=base)
        monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
        monkeypatch.setenv("GIT_CONFIG_KEY_0", f"url.file://{base}/.insteadOf")
        monkeypatch.setenv("GIT_CONFIG_VALUE_0", "https://github.com/")

    def git(self, *args, at=None):
        identity = ["-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false"]
        cmd = ["git", "-C", str(at or self.path), *identity, *args]
        return subprocess.run(cmd, check=True, capture_output=True, text=True).stdout.strip()

    def commit(self, branch, text):
        self.git("checkout", "--quiet", "-B", branch)
        (self.path / "file").write_text(text)
        self.git("add", "file")
        self.git("commit", "--quiet", "-m", text)
        return self.git("rev-parse", "HEAD")


@pytest.fixture
def upstream(tmp_path, monkeypatch):
    base = tmp_path / "remote"
    base.mkdir()
    return Upstream(base, monkeypatch)


def refs(mirror):
    out = fs.run_git(["-C", str(mirror.path), "for-each-ref", "--format=%(refname) %(objectname)"], 30)
    return dict(line.split() for line in out.splitlines())


def has(mirror, sha):
    cmd = ["git", "-C", str(mirror.path), "cat-file", "-e", sha]
    return subprocess.run(cmd, check=False, capture_output=True).returncode == 0


def test_real_ls_remote_lists_branches_and_releases(upstream):
    want = {name: upstream.commit(name, name) for name in ("main", "release/2.16")}
    upstream.commit("other", "other")
    upstream.commit("release/2.7-x", "suffixed")
    assert fs.ls_remote(repo_of("pytorch/pytorch:main,pytorch/pytorch:release/*")) == want


def test_real_fetches_leave_only_the_refs_asked_for(upstream, tmp_path):
    mirror = fs.Mirror(REPO, tmp_path)
    first = upstream.commit("main", "one")
    assert mirror.fetch_branch("main") == first
    second = upstream.commit("main", "two")
    assert mirror.fetch_branch("main") == second
    pin = upstream.commit("other", "three")
    upstream.commit("other", "four")
    assert mirror.fetch_pin(pin) == pin
    assert refs(mirror) == {"refs/heads/main": second, f"refs/actions-cache/pins/{pin}": pin}


def test_real_gc_drops_a_release_that_is_no_longer_kept(upstream, tmp_path):
    mirror = fs.Mirror(REPO, tmp_path)
    main, old = upstream.commit("main", "one"), upstream.commit("release/2.15", "old")
    mirror.fetch_branch("main")
    mirror.fetch_branch("release/2.15")
    mirror.gc({"refs/heads/main", "refs/heads/release/2.15"})
    assert (has(mirror, main), has(mirror, old)) == (True, True)
    mirror.gc({"refs/heads/main"})
    assert (has(mirror, main), has(mirror, old)) == (True, False)
    assert refs(mirror) == {"refs/heads/main": main}


@pytest.mark.parametrize("asked_for", [True, False])
def test_real_gc_keeps_a_pin_that_a_branch_brought(upstream, tmp_path, asked_for):
    calls = []

    def run(cmd, **kw):
        calls.append(cmd[3] if cmd[1] == "-C" else cmd[1])
        return subprocess.run(cmd, **kw)

    mirror = fs.Mirror(REPO, tmp_path, run)
    pin = upstream.commit("main", "one")
    mirror.fetch_branch("main")
    if asked_for:
        mirror.fetch_pin(pin)
    assert calls.count("fetch") == 1
    keep = {"refs/heads/main", f"refs/actions-cache/pins/{pin}"}
    if not asked_for:
        mirror.gc(keep)
    moved = upstream.commit("main", "two")
    mirror.fetch_branch("main")
    mirror.gc(keep)
    assert (has(mirror, pin), has(mirror, moved)) == (True, True)


def test_real_gc_skips_a_pin_the_mirror_does_not_have(upstream, tmp_path):
    mirror = fs.Mirror(REPO, tmp_path)
    main = upstream.commit("main", "one")
    mirror.fetch_branch("main")
    mirror.gc({"refs/heads/main", f"refs/actions-cache/pins/{SHA}"})
    assert refs(mirror) == {"refs/heads/main": main}


def test_real_fetch_pin_refuses_what_is_not_there_or_not_a_commit(upstream, tmp_path):
    mirror = fs.Mirror(REPO, tmp_path)
    upstream.commit("main", "one")
    upstream.git("tag", "-a", "v1", "-m", "v1")
    with pytest.raises(fs.GitError, match="git -C exited 128"):
        mirror.fetch_pin(SHA)
    with pytest.raises(fs.GitError, match="is not a commit"):
        mirror.fetch_pin(upstream.git("rev-parse", "v1"))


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

    def copy_object(self, **kw):
        self.calls.append(("copy", kw))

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


def test_store_renew_copies_the_object_onto_itself_unless_it_changed():
    client = FakeClient()
    metadata = {"archive-sha256": "f" * 64, "commit-sha": SHA}
    client.head_result = {"ETag": '"etag-1"', "ContentType": "application/gzip", "Metadata": metadata}
    fs.Store(client, "b").renew("k")
    assert client.calls == [
        ("head", {"Bucket": "b", "Key": "k"}),
        (
            "copy",
            {
                "Bucket": "b",
                "Key": "k",
                "CopySource": {"Bucket": "b", "Key": "k"},
                "CopySourceIfMatch": '"etag-1"',
                "MetadataDirective": "REPLACE",
                "Metadata": metadata,
                "ContentType": "application/gzip",
            },
        ),
    ]


def test_store_renew_of_a_missing_object_raises():
    client = FakeClient()
    client.head_result = ClientError("404")
    with pytest.raises(ClientError):
        fs.Store(client, "b").renew("k")
    assert [c[0] for c in client.calls] == ["head"]
