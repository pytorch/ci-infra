"""Unit tests for sizes: the sandbox sizes the dispatcher reads at startup."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
import sizes

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import generate_sizes


def write_generated(path: Path) -> Path:
    """sizes.json exactly as generate_sizes writes it from the checked-in defs."""
    _objects, sizes_json = generate_sizes.render(generate_sizes.load_defs())
    path.write_text(sizes_json)
    return path


def test_loads_what_the_generator_writes(tmp_path):
    loaded = sizes.load(write_generated(tmp_path / "sizes.json"))
    assert loaded["l-x86iavx512-6-11"] == sizes.Size(
        name="l-x86iavx512-6-11", pool="sandbox-l-x86iavx512-6-11", vcpu=6, memory="11Gi", gpu=0
    )


def test_a_missing_file_is_an_error(tmp_path):
    with pytest.raises(sizes.SizesError, match=r"sizes\.json"):
        sizes.load(tmp_path / "sizes.json")


def test_no_sizes_is_an_error(tmp_path):
    path = tmp_path / "sizes.json"
    path.write_text("{}")
    with pytest.raises(sizes.SizesError, match="no sandbox sizes"):
        sizes.load(path)


@pytest.mark.parametrize(
    "text",
    [
        "not json",
        '["l-x86iavx512-6-11"]',
        '{"l-x86iavx512-6-11": {"vcpu": 2, "memory": "4Gi", "gpu": 0}}',
        '{"l-x86iavx512-6-11": {"pool": "sandbox-other", "vcpu": 2, "memory": "4Gi", "gpu": 0}}',
    ],
)
def test_a_malformed_file_is_an_error(tmp_path, text):
    path = tmp_path / "sizes.json"
    path.write_text(text)
    with pytest.raises(sizes.SizesError):
        sizes.load(path)
