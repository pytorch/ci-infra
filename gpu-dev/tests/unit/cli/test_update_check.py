"""Tests for the "new gpu-dev version available" notice (spec gpu-dev-cli-update-notice)."""
import json
import threading
import time
from unittest.mock import MagicMock, patch

import pytest
import requests

from gpu_dev_cli import update_check
from gpu_dev_cli.cli import main


def _resp(version="0.7.19", status=200, bad_json=False):
    r = MagicMock(status_code=status)
    if bad_json:
        r.json.side_effect = ValueError("bad json")
    else:
        r.json.return_value = {"info": {"version": version}}
    return r


@pytest.fixture
def env(monkeypatch, tmp_path):
    """Notice-eligible environment: TTY, PyPI install, not in a pod, temp cache."""
    monkeypatch.delenv("GPU_DEV_USER_ID", raising=False)
    monkeypatch.delenv("GPU_DEV_NO_UPDATE_CHECK", raising=False)
    monkeypatch.setattr(update_check, "_stderr_is_tty", lambda: True)
    monkeypatch.setattr(update_check, "_is_direct_url_install", lambda: False)
    cache = tmp_path / "update-check.json"
    monkeypatch.setattr(update_check, "CACHE_FILE", cache)
    get = MagicMock(return_value=_resp())
    monkeypatch.setattr(update_check.requests, "get", get)
    return {"get": get, "cache": cache}


def test_notice_when_outdated(env, capsys):
    update_check.maybe_notify("0.7.17")
    err = capsys.readouterr().err
    assert "0.7.19" in err and "0.7.17" in err and "pip install -U gpu-dev" in err
    env["get"].assert_called_once()
    assert env["get"].call_args.kwargs["timeout"] == 2


@pytest.mark.parametrize("installed", ["0.7.19", "0.8.0"])
def test_no_notice_when_equal_or_newer(env, capsys, installed):
    update_check.maybe_notify(installed)
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize("latest,installed", [
    ("0.8.0rc1", "0.7.17"), ("1.0", "0.7.17"), ("0.7.19", "0.0.0-dev")])
def test_unparsable_versions_no_notice(env, capsys, latest, installed):
    env["get"].return_value = _resp(latest)
    update_check.maybe_notify(installed)
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize("make", [
    lambda g: setattr(g, "side_effect", requests.ConnectionError("down")),
    lambda g: setattr(g, "return_value", _resp(status=500)),
    lambda g: setattr(g, "return_value", _resp(bad_json=True)),
])
def test_fetch_failures_no_notice(env, capsys, make):
    make(env["get"])
    update_check.maybe_notify("0.7.17")
    assert capsys.readouterr().err == ""


def test_fresh_cache_no_request(env):
    now = time.time()
    env["cache"].write_text(json.dumps({"checked_at": now - 3600, "latest": "0.7.19"}))
    assert update_check.get_latest_version(now, env["cache"]) == "0.7.19"
    env["get"].assert_not_called()


def test_stale_cache_refetches(env):
    now = time.time()
    env["cache"].write_text(json.dumps({"checked_at": now - 86400, "latest": "0.7.18"}))
    assert update_check.get_latest_version(now, env["cache"]) == "0.7.19"
    env["get"].assert_called_once()
    assert json.loads(env["cache"].read_text())["checked_at"] == now


def test_failed_fetch_is_cached(env):
    now = time.time()
    env["get"].side_effect = requests.Timeout("slow")
    assert update_check.get_latest_version(now, env["cache"]) is None
    assert json.loads(env["cache"].read_text()) == {"checked_at": now, "latest": None}
    assert update_check.get_latest_version(now + 60, env["cache"]) is None
    env["get"].assert_called_once()


@pytest.mark.parametrize("content", ["not json", json.dumps({"checked_at": "x"})])
def test_corrupt_cache_refetches(env, content):
    env["cache"].write_text(content)
    assert update_check.get_latest_version(time.time(), env["cache"]) == "0.7.19"
    env["get"].assert_called_once()


def test_hung_fetch_is_cut_off_at_deadline(env, monkeypatch):
    # requests' timeout is per connect attempt / per address and excludes DNS, so a
    # blackholed network can stall far longer than 2s; the overall wait must be capped.
    release = threading.Event()
    env["get"].side_effect = lambda *a, **kw: release.wait(10)
    monkeypatch.setattr(update_check, "FETCH_DEADLINE_SECONDS", 0.2)
    now = time.time()
    start = time.monotonic()
    try:
        assert update_check.get_latest_version(now, env["cache"]) is None
        assert time.monotonic() - start < 1
        assert json.loads(env["cache"].read_text()) == {"checked_at": now, "latest": None}
    finally:
        release.set()


def test_unwritable_cache_still_notifies(env, tmp_path):
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("")
    assert update_check.get_latest_version(time.time(), blocker / "update-check.json") == "0.7.19"


@pytest.mark.parametrize("setup,installed", [
    (lambda mp: mp.setenv("GPU_DEV_NO_UPDATE_CHECK", "1"), "0.7.17"),
    (lambda mp: mp.setenv("GPU_DEV_USER_ID", "x"), "0.7.17"),
    (lambda mp: mp.setattr(update_check, "_is_direct_url_install", lambda: True), "0.7.17"),
    (lambda mp: None, "0.0.0-dev"),
    (lambda mp: mp.setattr(update_check, "_stderr_is_tty", lambda: False), "0.7.17"),
])
def test_skip_conditions(env, capsys, monkeypatch, setup, installed):
    setup(monkeypatch)
    update_check.maybe_notify(installed)
    env["get"].assert_not_called()
    assert not env["cache"].exists()
    assert capsys.readouterr().err == ""


# --- CLI hook -------------------------------------------------------------------
@pytest.fixture
def outdated(env, monkeypatch):
    monkeypatch.setattr(update_check, "__version__", "0.7.17")
    return env


def test_hook_prints_after_command(cli_runner, outdated):
    with patch("gpu_dev_cli.cli.load_config", return_value=MagicMock()):
        r = cli_runner.invoke(main, ["config", "show"])
    assert r.exit_code == 0
    assert "gpu-dev 0.7.19 is available (you have 0.7.17)" in r.stderr


def test_hook_preserves_exit_code(cli_runner, outdated, monkeypatch):
    r = cli_runner.invoke(main, ["config", "show", "--bogus"])
    assert r.exit_code == 2
    assert "pip install -U gpu-dev" in r.stderr
    monkeypatch.setenv("GPU_DEV_NO_UPDATE_CHECK", "1")
    assert cli_runner.invoke(main, ["config", "show", "--bogus"]).exit_code == 2


@pytest.mark.parametrize("args", [["--help"], ["--version"]])
def test_help_makes_no_request(cli_runner, outdated, args):
    assert cli_runner.invoke(main, args).exit_code == 0
    outdated["get"].assert_not_called()
