"""fetcher_specs: the entry grammar, grouping per repo, release selection, and the default list."""

import runpy
import shutil
import subprocess
import sys

import fetcher_specs as specs
import pytest
import yaml
from fetcher_specs import BRANCH, PIN, RELEASES, EntrySpec, RepoSpec

SHA = "a" * 40
SHA_2 = "b" * 40


@pytest.mark.parametrize(
    ("text", "entry", "id_"),
    [
        ("pytorch/pytorch:main", EntrySpec("pytorch/pytorch", BRANCH, branch="main"), "pytorch/pytorch:main"),
        ("a/b:release/2.16", EntrySpec("a/b", BRANCH, branch="release/2.16"), "a/b:release/2.16"),
        ("a/b:release/2.7-x", EntrySpec("a/b", BRANCH, branch="release/2.7-x"), "a/b:release/2.7-x"),
        (" a/b:main ", EntrySpec("a/b", BRANCH, branch="main"), "a/b:main"),
        ("a/b:release/*", EntrySpec("a/b", RELEASES, limit=1), "a/b:release/*"),
        ("a/b:release/*:1", EntrySpec("a/b", RELEASES, limit=1), "a/b:release/*"),
        ("a/b:release/*:12", EntrySpec("a/b", RELEASES, limit=12), "a/b:release/*:12"),
        (f"a/b.c_d-e@{SHA}", EntrySpec("a/b.c_d-e", PIN, sha=SHA), f"a/b.c_d-e@{SHA}"),
    ],
)
def test_parse_entry(text, entry, id_):
    parsed = specs.parse_entry(text)
    assert parsed == entry
    assert parsed.id == id_
    assert specs.parse_entry(id_) == entry
    assert parsed.repo_key == entry.repo.replace("/", "_")
    assert parsed.waited is (entry.kind == BRANCH)


@pytest.mark.parametrize(
    "text",
    [
        "",
        "pytorch:main",
        "pytorch/pytorch:",
        "py_torch/pytorch:main",
        "-pytorch/pytorch:main",
        "a" * 40 + "/pytorch:main",
        "pytorch/..:main",
        "pytorch/.:main",
        "pytorch/:main",
        "/pytorch:main",
        "a/b/c:main",
        "pytorch/pytorch.git:main",
        "pytorch/py torch:main",
        "pytorch/pytorch:ma..in",
        "pytorch/pytorch:main.",
        "pytorch/pytorch:main.lock",
        "pytorch/pytorch:-main",
        "pytorch/pytorch:/main",
        "pytorch/pytorch:a//b",
        "pytorch/pytorch:main;rm",
        "pytorch/pytorch:main\nx",
        "pytorch/pytorch:main:2",
        "pytorch/pytorch:" + "a" * 201,
        "pytorch/pytorch:release/*:",
        "pytorch/pytorch:release/*:0",
        "pytorch/pytorch:release/*:01",
        "pytorch/pytorch:release/*:-1",
        "pytorch/pytorch:release/*:x",
        "pytorch/pytorch:release/*:2:3",
        "pytorch/pytorch:release/2.*",
        "pytorch/pytorch:rel/*",
        "pytorch/pytorch:*",
        "pytorch/pytorch@",
        "pytorch/pytorch@v4",
        "pytorch/pytorch@" + "a" * 39,
        "pytorch/pytorch@" + "a" * 41,
        "pytorch/pytorch@" + "A" * 40,
        f"pytorch/pytorch:main@{SHA}",
        f"pytorch@{SHA}",
        f"@{SHA}",
    ],
)
@pytest.mark.parametrize("bare_branch", [None, "main"])
def test_parse_entry_refuses(text, bare_branch):
    with pytest.raises(ValueError, match="bad repo entry"):
        specs.parse_entry(text, bare_branch)


def test_a_bare_repo_means_the_bare_branch_and_nothing_without_one():
    with pytest.raises(ValueError, match="bad repo entry"):
        specs.parse_entry("a/b")
    assert specs.parse_entry("a/b", "main") == EntrySpec("a/b", BRANCH, branch="main")
    assert [e.id for e in specs.parse_entries(f"a/b,a/c@{SHA}", bare_branch="main")] == ["a/b:main", f"a/c@{SHA}"]


def test_parse_entries_takes_a_string_or_a_list():
    ids = ["a/b:main", "a/b:release/*:2", "a/b:release/2.16", f"a/b@{SHA}", f"c/d@{SHA}"]
    assert [e.id for e in specs.parse_entries(", ".join(ids))] == ids
    assert specs.parse_entries(ids) == specs.parse_entries(",".join(ids))


@pytest.mark.parametrize("value", [None, 3, {"a/b:main": 1}, ["a/b:main", 3], ("a/b:main",)])
def test_parse_entries_refuses_other_types(value):
    with pytest.raises(ValueError, match="string or a list"):
        specs.parse_entries(value)


@pytest.mark.parametrize("value", ["", [], "a/b:main,", ["a/b:main", ""]])
def test_parse_entries_refuses_an_empty_entry(value):
    with pytest.raises(ValueError, match="bad repo entry ''"):
        specs.parse_entries(value)


@pytest.mark.parametrize(
    ("value", "match"),
    [
        ("a/b:main,a/b:main", "listed twice"),
        (f"a/b@{SHA},a/b@{SHA}", "listed twice"),
        ("a/b:release/*,a/b:release/*:3", "listed twice"),
        ("a/b:main,A/b:main", "also spelled a/b"),
        (f"a/b:main,a/B@{SHA}", "also spelled a/b"),
    ],
)
def test_parse_entries_refuses_repeats(value, match):
    with pytest.raises(ValueError, match=match):
        specs.parse_entries(value)
    assert len(specs.parse_entries("a/b:main,a/b:Main")) == 2


def test_group_by_repo():
    value = f"a/b:main,c/d@{SHA},a/b@{SHA_2},a/b:release/*:2,a/b:viable,a/b@{SHA}"
    grouped = specs.group_by_repo(specs.parse_entries(value))
    assert grouped == (
        RepoSpec("a", "b", ("main", "viable"), 2, (SHA_2, SHA)),
        RepoSpec("c", "d", pins=(SHA,)),
    )
    assert [r.polled for r in grouped] == [True, False]
    assert RepoSpec("a", "b", release_limit=1).polled is True


def test_repo_names():
    repo = RepoSpec("pytorch", "test-infra", ("main",))
    assert (repo.full, repo.key) == ("pytorch/test-infra", "pytorch_test-infra")
    assert repo.url == "https://github.com/pytorch/test-infra.git"
    assert repo.top_dir(SHA) == f"pytorch-test-infra-{SHA}"


@pytest.mark.parametrize(
    ("limit", "want"),
    [
        (0, []),
        (1, ["release/2.16.1"]),
        (3, ["release/2.16.1", "release/2.16", "release/2.9"]),
        (9, ["release/2.16.1", "release/2.16", "release/2.9", "release/1.13"]),
    ],
)
def test_newest_releases(limit, want):
    names = ["release/2.9", "main", "release/2.16", "release/1.13", "release/2.16.1", "release/2.17-rc", "xrelease/3.0"]
    names += ["release/2.7-torchcodec", "release/3", "release/2.16.1.4", "release/3.0/x", f"release/{'9' * 5000}.1"]
    assert specs.newest_releases(names, limit) == want


def test_default_repos_is_the_yaml_list():
    expected = yaml.safe_load(specs.DEFAULT_REPOS_FILE.read_text())
    assert expected
    assert specs.default_repos() == ",".join(expected)


def test_default_repos_skips_comments_and_blank_lines(tmp_path):
    path = tmp_path / "repos.yaml"
    path.write_text(f"---\n# why\n\n- a/b:release/*:2  # two\n  # more\n- c/d@{SHA}\n")
    assert specs.default_repos(path) == f"a/b:release/*:2,c/d@{SHA}"
    assert specs.default_repos(path) == ",".join(yaml.safe_load(path.read_text()))


@pytest.mark.parametrize(
    ("text", "match"),
    [
        ("repos:\n- a/b:main\n", r"repos.yaml:1: want '- <entry>'"),
        ("- a/b:main\na/c:main\n", r"repos.yaml:2: want"),
        ("- 'a/b:main'\n", "bad repo entry"),
        ("- a/b:main\n- a/b:main\n", "listed twice"),
        ("# nothing\n", "bad repo entry"),
    ],
)
def test_default_repos_refuses_a_malformed_file(tmp_path, text, match):
    path = tmp_path / "repos.yaml"
    path.write_text(text)
    with pytest.raises(ValueError, match=match):
        specs.default_repos(path)


def test_main_prints_the_entries(tmp_path, capsys):
    path = tmp_path / "repos.yaml"
    path.write_text("- a/b:main\n- a/b:release/*\n")
    assert specs.main(["x", "--default-repos", str(path)]) == 0
    assert capsys.readouterr().out == "a/b:main,a/b:release/*\n"


@pytest.mark.parametrize("args", [[], ["--default-repos"], ["--other", "f"], ["--default-repos", "f", "g"]])
def test_main_usage(args, capsys):
    assert specs.main(["x", *args]) == 2
    assert "usage" in capsys.readouterr().err


def test_main_reports_a_missing_or_malformed_file(tmp_path, capsys):
    path = tmp_path / "repos.yaml"
    assert specs.main(["x", "--default-repos", str(path)]) == 1
    path.write_text("nope\n")
    assert specs.main(["x", "--default-repos", str(path)]) == 1
    out, err = capsys.readouterr()
    assert out == ""
    assert err.count("fetcher_specs.py: ") == 2


def test_runs_as_a_script_with_the_standard_library_alone():
    cmd = [sys.executable, "-I", "-S", specs.__file__, "--default-repos", str(specs.DEFAULT_REPOS_FILE)]
    assert subprocess.run(cmd, check=True, capture_output=True, text=True).stdout == specs.default_repos() + "\n"


def test_loads_from_a_directory_at_the_root_as_in_the_image(tmp_path, monkeypatch):
    copy = tmp_path / "fetcher_specs.py"
    shutil.copy(specs.__file__, copy)
    monkeypatch.setattr(specs.Path, "resolve", lambda self: specs.Path("/app/fetcher_specs.py"))
    assert runpy.run_path(str(copy))["DEFAULT_REPOS_FILE"] == specs.Path("/repos.yaml")
