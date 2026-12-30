"""Tests of goc_deps.py: which submodules a commit gives, and how far the walk over them goes."""

from __future__ import annotations

import logging

import pytest
from goc_config import Limits
from goc_deps import Submodule, submodules, walk
from goc_fixtures import RepoBuilder
from goc_git import GitError, run_git

A, B, C = "a" * 40, "b" * 40, "c" * 40
LIMITS = Limits()
PARENT = "pytorch/pytorch"


@pytest.fixture
def repo(tmp_path):
    return RepoBuilder(tmp_path, PARENT)


def found(repo, commit, limits=LIMITS):
    return submodules(repo.git_dir, commit, PARENT, limits)


def test_each_gitlink_gets_its_url(repo):
    commit = repo.commit(
        {"third_party/README": b"x"},
        submodules={
            "third_party/googletest": ("https://github.com/Google/GoogleTest.git", A),
            "third_party/again": ("https://github.com/google/googletest", B),
            "deep/er/fmt": ("HTTPS://GitHub.com/fmtlib/fmt.GIT/", C),
            "sibling": ("../Kineto.git", A),
            "cousin": ("../../Other/Thing", B),
            "dotted.name": (".././kineto", C),
        },
    )
    assert set(found(repo, commit)) == {
        Submodule("third_party/googletest", "google/googletest", "Google/GoogleTest", A),
        Submodule("third_party/again", "google/googletest", "google/googletest", B),
        Submodule("deep/er/fmt", "fmtlib/fmt", "fmtlib/fmt", C),
        Submodule("sibling", "pytorch/kineto", "pytorch/Kineto", A),
        Submodule("cousin", "other/thing", "Other/Thing", B),
        Submodule("dotted.name", "pytorch/kineto", "pytorch/kineto", C),
    }


@pytest.mark.parametrize(
    "url",
    [
        "http://github.com/a/b",
        "ssh://git@github.com/a/b",
        "git@github.com:a/b.git",
        "file:///etc/passwd",
        "https://user:hunter2@github.com/a/b",
        "https://github.com@evil.example/a/b",
        "https://github.com.evil.example/a/b",
        "https://github.com:443/a/b",
        "https://www.github.com/a/b",
        "https://gitlab.com/a/b",
        "https://github.com//a/b",
        "https://github.com/a/b/c",
        "https://github.com/a",
        "https://github.com/a/..",
        "https://github.com/../b",
        "https://github.com/a/b?ref=x",
        "https://github.com/a/b#x",
        "https://github.com/a/b%2ec",
        "https://github.com/a/.git",
        "https://github.com/a/b\\n",
        "https://github.com/a/b\\nurl = https://github.com/c/d",
        " https://github.com/a/b",
        "-oProxyCommand=x",
        "",
        "..",
        "../",
        "./x",
        "../../x",
        "../../../../x",
        "../../../github.com/a/b",
        "../x/../y",
        "/a/b",
    ],
)
def test_other_urls_are_skipped_without_logging_them(repo, caplog, url):
    text = f'[submodule "bad"]\npath = bad\nurl = "{url}"\n[submodule "ok"]\npath = ok\nurl = https://github.com/a/ok\n'
    links = {"bad": (None, A), "ok": (None, B)}
    commit = repo.commit({}, submodules=links)
    commit = repo.commit({".gitmodules": text.encode()})
    assert [sub.path for sub in found(repo, commit)] == ["ok"]
    (record,) = caplog.records
    assert "skipped 1 of 2" in record.message
    assert "hunter2" not in caplog.text


def test_a_nul_in_a_url_reaches_no_other_repo(repo):
    text = b'[submodule "s"]\npath = s\nurl = https://github.com/a/b\0/../evil\n'
    repo.commit({}, submodules={"s": (None, A)})
    commit = repo.commit({".gitmodules": text})
    assert [sub.name for sub in found(repo, commit)] in ([], ["a/b"])


def test_gitlinks_and_urls_that_do_not_pair_up(repo, caplog):
    repo.commit({}, submodules={"linked": (None, A), "valueless": (None, B)})
    text = (
        b'[submodule "gone"]\npath = gone\nurl = https://github.com/a/b\n'
        b'[submodule "valueless"]\npath = valueless\nurl\n[submodule "pathless"]\nurl = ../x\n'
        b"[submodule]\npath = linked\nurl = https://github.com/a/b\n[core]\npath = linked\nurl = ../x\n"
    )
    assert found(repo, repo.commit({".gitmodules": text})) == []
    assert "'linked' (no URL)" in caplog.text
    assert "skipped 2 of 2" in caplog.text


def module(name, *lines):
    return "\n".join([f'[submodule "{name}"]', *lines, ""])


@pytest.mark.parametrize(
    ("text", "kept"),
    [
        (module("s", "path = s", "url = ../old") + module("s", "url = ../new"), []),
        (module("s", "path = s", "path = t", "url = ../x"), []),
        (module("1", "path = s", "url = ../x") + module("2", "path = s", "url = ../y"), []),
        (module("1", "path = s", "url = ../x") * 2 + module("2", "path = s", "url = ../y") * 2, []),
        (module("1", "path = s", "path = t", "url = ../x") + module("2", "path = t", "url = ../x"), []),
        (module("s", "path = s", "url = ../x") * 2, ["s"]),
        (module("1", "path = s", "url = ../x") + module("2", "path = s", "url = ../x"), ["s"]),
        (module("1", "path = s", "url = ../x") + module("2", "path = s"), ["s"]),
    ],
    ids=["urls", "paths", "modules", "sticks", "one-of-two", "repeat", "same-url", "no-url"],
)
def test_an_ambiguous_submodule_is_skipped(repo, caplog, text, kept):
    repo.commit({}, submodules={"s": (None, A), "t": (None, B), "ok": (None, C)})
    commit = repo.commit({".gitmodules": (text + module("ok", "path = ok", "url = ../ok")).encode()})
    assert [sub.path for sub in found(repo, commit)] == ["ok", *kept]
    (record,) = caplog.records
    assert ("'s' (ambiguous URL)" in record.message) == (not kept)


def test_paths_that_are_not_utf8_match_only_themselves(repo, caplog):
    blob = b'[submodule "a\xfc"]\npath = lib\xfc\nurl = ../one\n[submodule "b"]\npath = lib\xfe\nurl = ../two\n'
    entries = run_git(repo.git_dir, "ls-tree", "-z", repo.commit({".gitmodules": blob}))
    for path, oid in ((b"lib\xfc", A), (b"lib\xfd", B), (b"lib\xfe", C)):
        entries += b"160000 commit %b\t%b\0" % (oid.encode(), path)
    tree = run_git(repo.git_dir, "mktree", "-z", "--missing", stdin=entries).decode().strip()
    assert [(sub.path, sub.name, sub.oid) for sub in found(repo, tree)] == [
        ("lib\udcfc", "pytorch/one", A),
        ("lib\udcfe", "pytorch/two", C),
    ]
    (record,) = caplog.records
    assert record.message.encode()
    assert "skipped 1 of 3" in record.message


def test_a_commit_without_submodules(repo, caplog):
    assert found(repo, repo.commit({"a": b"1"})) == []
    assert found(repo, repo.commit({".gitmodules": b"not [ config"})) == []
    assert caplog.records == []


GITMODULES = b'[submodule "s"]\npath = s\nurl = ../x\n'


@pytest.mark.parametrize(
    ("entry", "usable"),
    [
        (("100644", GITMODULES), True),
        (("100755", GITMODULES), True),
        (("100644", b"[broken\n"), False),
        (("100644", GITMODULES + b"#" * 200), False),
        (None, False),
    ],
)
def test_which_gitmodules_files_are_read(repo, caplog, entry, usable):
    repo.commit({"elsewhere": GITMODULES}, submodules={"s": (None, A)})
    commit = repo.commit({".gitmodules": entry})
    assert bool(found(repo, commit, Limits(max_gitmodules_bytes=200))) is usable
    assert len(caplog.records) == (not usable)


def test_a_symlink_to_a_gitmodules_file_is_not_read(repo, caplog):
    regular = repo.commit({}, submodules={"s": ("../x", A)})
    # fast-import refuses to write this entry; a hostile repository can still hold it.
    entries = run_git(repo.git_dir, "ls-tree", regular).replace(b"100644 blob", b"120000 blob")
    tree = run_git(repo.git_dir, "mktree", "--missing", stdin=entries).decode().strip()
    assert found(repo, regular)
    assert found(repo, tree) == []
    assert "mode 120000" in caplog.text


def test_a_gitmodules_directory_is_not_read(repo):
    repo.commit({}, submodules={"s": (None, A)})
    assert found(repo, repo.commit({".gitmodules": None, ".gitmodules/x": GITMODULES})) == []


def test_includes_are_not_followed(repo, tmp_path):
    (tmp_path / "included").write_bytes(GITMODULES)
    repo.commit({}, submodules={"s": (None, A)})
    text = f'[include]\npath = {tmp_path}/included\n[includeIf "gitdir:/"]\npath = {tmp_path}/included\n'
    assert found(repo, repo.commit({".gitmodules": text.encode()})) == []


def test_a_commit_that_is_not_there_is_an_error(repo):
    with pytest.raises(GitError):
        found(repo, A)


# walk


@pytest.fixture
def world(tmp_path):
    """Repositories by name, and an `ensure` that finds them and notes what it was asked."""

    class World:
        def __init__(self):
            self.repos = {}
            self.asked = []

        def commit(self, name, submodules):
            repo = self.repos.setdefault(name, None) or RepoBuilder(tmp_path, name)
            self.repos[name] = repo
            return repo.commit({}, submodules={f"s{i}": pair for i, pair in enumerate(submodules)})

        def ensure(self, sub):
            self.asked.append((sub.name, sub.oid))
            repo = self.repos.get(sub.name)
            return repo.git_dir if repo else None

        def walk(self, name, commit, **limits):
            subs = walk(name, commit, self.repos[name].git_dir, self.ensure, Limits(**limits))
            return [(sub.name, sub.oid) for sub in subs]

    return World()


def test_the_walk_is_breadth_first_and_resolves_each_level_against_its_own_parent(world):
    leaf = world.commit("deep/leaf", [])
    mid = world.commit("deep/mid", [("../Leaf.git", leaf)])
    side = world.commit("root/side", [])
    top = world.commit("root/top", [("https://github.com/Deep/Mid.git", mid), ("../side", side)])
    assert world.walk("root/top", top) == [("deep/mid", mid), ("root/side", side), ("deep/leaf", leaf)]


def test_a_pin_reached_twice_is_admitted_once_and_two_pins_of_a_repo_both(world):
    old = world.commit("a/lib", [])
    new = world.commit("a/lib", [])
    mid = world.commit("a/mid", [("../lib", old)])
    top = world.commit("a/top", [("../lib", old), ("../LIB.git", old), ("../lib", new), ("../mid", mid)])
    assert world.walk("a/top", top) == [("a/lib", old), ("a/lib", new), ("a/mid", mid)]
    assert len(world.asked) == 3


def test_an_unavailable_submodule_is_left_out_and_asked_for_once(world):
    mid = world.commit("a/mid", [("../private", A)])
    top = world.commit("a/top", [("../private", A), ("../mid", mid)])
    assert world.walk("a/top", top) == [("a/mid", mid)]
    assert world.asked == [("a/private", A), ("a/mid", mid)]


def test_repos_that_name_each_other_end(world):
    first = world.commit("a/one", [])
    two = world.commit("a/two", [("../one", first)])
    top = world.commit("a/one", [("../two", two), ("../one", first)])
    assert world.walk("a/one", top) == [("a/two", two), ("a/one", first)]


def test_the_walk_stops_at_its_depth(world):
    oid = world.commit("a/r0", [])
    for i in range(1, 5):
        oid = world.commit(f"a/r{i}", [(f"../r{i - 1}", oid)])
    assert [name for name, _ in world.walk("a/r4", oid, max_recursion_depth=2)] == ["a/r3", "a/r2"]


def test_the_walk_bounds_repos_and_pins(world, caplog):
    caplog.set_level(logging.WARNING)
    pins = [world.commit("a/lib", []) for _ in range(3)]
    other, third = world.commit("a/other", []), world.commit("a/third", [])
    top = world.commit("a/top", [*(("../lib", pin) for pin in pins), ("../other", other), ("../third", third)])
    assert world.walk("a/top", top, max_pins_per_dep=2, max_deps_per_root=2) == [
        ("a/lib", pins[0]),
        ("a/lib", pins[1]),
        ("a/other", other),
    ]
    assert "2 submodules past the limits" in caplog.text
