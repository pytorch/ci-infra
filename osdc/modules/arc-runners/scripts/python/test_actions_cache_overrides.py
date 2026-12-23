"""Unit tests for actions_cache_overrides.py."""

import pytest
from actions_cache_overrides import (
    DEFAULT_CACHE_DIR,
    DEFAULT_FETCHER_URL,
    ActionsCacheOverrides,
    parse_overrides,
)


@pytest.mark.parametrize("raw", [None, {}])
def test_defaults(raw):
    assert parse_overrides(raw, "d.yaml") == ActionsCacheOverrides(DEFAULT_FETCHER_URL, DEFAULT_CACHE_DIR, False)


def test_every_key_can_be_set():
    raw = {"fetcher_url": "http://f.ns.svc:9/v1/state", "cache_dir": "/mnt/actions-cache-test", "colocate": True}
    assert parse_overrides(raw, "d.yaml") == ActionsCacheOverrides(**raw)


@pytest.mark.parametrize(
    ("raw", "problem"),
    [
        ("on", "must be a mapping"),
        ({"cache-dir": "/mnt/actions-cache-x"}, r"unknown actions_cache keys \['cache-dir'\]"),
        ({"cache_dir": "/mnt/hf_cache"}, "cache_dir"),
        ({"cache_dir": "/mnt/actions-cache/../hf_cache"}, "cache_dir"),
        ({"cache_dir": "/mnt/actions-cache-x/y"}, "cache_dir"),
        ({"cache_dir": "/mnt/actions-cache-x\n"}, "cache_dir"),
        ({"cache_dir": None}, "cache_dir"),
        ({"fetcher_url": 'http://f:9/"x'}, "fetcher_url"),
        ({"fetcher_url": "https://f:9/"}, "fetcher_url"),
        ({"fetcher_url": "http://f:9/ x"}, "fetcher_url"),
        ({"fetcher_url": 9}, "fetcher_url"),
        ({"colocate": "yes"}, "colocate"),
    ],
)
def test_invalid_values_name_the_file(raw, problem):
    with pytest.raises(ValueError, match=rf"d\.yaml: .*{problem}"):
        parse_overrides(raw, "d.yaml")
