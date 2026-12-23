"""Tests for image_tag.py (the fetcher image's content tag)."""

from __future__ import annotations

import hashlib
import re
import runpy
from pathlib import Path

import image_tag
import pytest

MODULE_DIR = Path(__file__).resolve().parents[2]


def _module(tmp_path: Path, files: dict[str, bytes]) -> Path:
    for rel, data in files.items():
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
    return tmp_path


BASE = {
    "docker/Dockerfile": b"FROM scratch\n",
    "scripts/python/fetcher.py": b"print('a')\n",
    "scripts/python/fetcher_git.py": b"print('b')\n",
}


def test_tag_is_12_lowercase_hex(tmp_path: Path) -> None:
    assert re.fullmatch(r"[0-9a-f]{12}", image_tag.image_tag(_module(tmp_path, BASE)))


def test_tag_matches_documented_formula(tmp_path: Path) -> None:
    d = _module(tmp_path, BASE)
    h = hashlib.sha256()
    for rel in sorted(BASE):
        h.update(f"{len(rel)}:{rel}".encode())
        h.update(f"{len(BASE[rel])}:".encode() + BASE[rel])
    assert image_tag.image_tag(d) == h.hexdigest()[:12]


def test_tag_is_deterministic_across_directories(tmp_path: Path) -> None:
    a = _module(tmp_path / "a", BASE)
    b = _module(tmp_path / "b", BASE)
    assert image_tag.image_tag(a) == image_tag.image_tag(b)


def test_files_are_sorted_by_python_order(tmp_path: Path) -> None:
    d = _module(tmp_path, {**BASE, "scripts/python/fetcher_Z.py": b"z", "scripts/python/fetcher_a.py": b"a"})
    files = image_tag.image_files(d)
    assert files == sorted(files)
    assert files[0] == "docker/Dockerfile"
    assert files.index("scripts/python/fetcher_Z.py") < files.index("scripts/python/fetcher_a.py")


@pytest.mark.parametrize(
    "extra",
    [
        "scripts/python/test_fetcher.py",
        "scripts/python/sync.py",
        "scripts/python/image_tag.py",
        "scripts/python/conftest.py",
        "README.md",
        "kubernetes/fetcher-deployment.yaml.tpl",
    ],
)
def test_files_outside_the_image_do_not_change_the_tag(tmp_path: Path, extra: str) -> None:
    before = image_tag.image_tag(_module(tmp_path / "x", BASE))
    after = image_tag.image_tag(_module(tmp_path / "y", {**BASE, extra: b"anything"}))
    assert before == after


def test_test_prefixed_fetcher_glob_match_is_excluded(tmp_path: Path) -> None:
    d = _module(tmp_path, BASE)
    (d / "scripts/python/fetcher_dir.py").mkdir()
    assert "scripts/python/fetcher_dir.py" not in image_tag.image_files(d)


@pytest.mark.parametrize(
    ("rel", "data"),
    [
        ("docker/Dockerfile", b"FROM scratch\nUSER 1000\n"),
        ("scripts/python/fetcher.py", b"print('changed')\n"),
        ("scripts/python/fetcher_new.py", b""),
    ],
)
def test_content_changes_change_the_tag(tmp_path: Path, rel: str, data: bytes) -> None:
    before = image_tag.image_tag(_module(tmp_path / "x", BASE))
    after = image_tag.image_tag(_module(tmp_path / "y", {**BASE, rel: data}))
    assert before != after


def test_renaming_a_file_changes_the_tag(tmp_path: Path) -> None:
    renamed = {k.replace("fetcher_git", "fetcher_vcs"): v for k, v in BASE.items()}
    assert image_tag.image_tag(_module(tmp_path / "x", BASE)) != image_tag.image_tag(_module(tmp_path / "y", renamed))


def test_moving_bytes_between_files_changes_the_tag(tmp_path: Path) -> None:
    a = {**BASE, "scripts/python/fetcher.py": b"ab", "scripts/python/fetcher_git.py": b"c"}
    b = {**BASE, "scripts/python/fetcher.py": b"a", "scripts/python/fetcher_git.py": b"bc"}
    assert image_tag.image_tag(_module(tmp_path / "x", a)) != image_tag.image_tag(_module(tmp_path / "y", b))


def test_missing_dockerfile_is_an_error(tmp_path: Path) -> None:
    d = _module(tmp_path, {k: v for k, v in BASE.items() if k != "docker/Dockerfile"})
    with pytest.raises(image_tag.ImageTagError, match="Dockerfile"):
        image_tag.image_tag(d)


def test_no_fetcher_sources_is_an_error(tmp_path: Path) -> None:
    d = _module(tmp_path, {"docker/Dockerfile": b"FROM scratch\n", "scripts/python/test_fetcher.py": b""})
    with pytest.raises(image_tag.ImageTagError, match="fetcher"):
        image_tag.image_tag(d)


def test_real_module_has_a_tag() -> None:
    files = image_tag.image_files(MODULE_DIR)
    assert "docker/Dockerfile" in files
    assert all(not Path(f).name.startswith("test_") for f in files)
    assert re.fullmatch(r"[0-9a-f]{12}", image_tag.image_tag(MODULE_DIR))


def test_main_prints_the_tag(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    d = _module(tmp_path, BASE)
    assert image_tag.main(["image_tag.py", str(d)]) == 0
    assert capsys.readouterr().out == f"{image_tag.image_tag(d)}\n"


def test_main_usage_error(capsys: pytest.CaptureFixture[str]) -> None:
    assert image_tag.main(["image_tag.py"]) == 2
    assert "usage" in capsys.readouterr().err


def test_main_reports_missing_sources(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert image_tag.main(["image_tag.py", str(tmp_path)]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "Dockerfile" in captured.err


def test_main_reports_unreadable_source(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    d = _module(tmp_path, BASE)

    def _denied(self: Path) -> bytes:
        raise PermissionError(13, "Permission denied", str(self))

    monkeypatch.setattr(Path, "read_bytes", _denied)
    assert image_tag.main(["image_tag.py", str(d)]) == 1
    assert "Permission denied" in capsys.readouterr().err


def test_entry_point_exits_with_main_status(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("sys.argv", ["image_tag.py", str(_module(tmp_path, BASE))])
    with pytest.raises(SystemExit) as exc:
        runpy.run_path(str(Path(image_tag.__file__)), run_name="__main__")
    assert exc.value.code == 0
