"""Tell users when a newer gpu-dev is on PyPI. Best effort: never slows or breaks a command."""
import importlib.metadata
import json
import os
import sys
import threading
import time
from pathlib import Path
from typing import Optional, Tuple

import requests
from rich.console import Console

from . import __version__

PYPI_URL = "https://pypi.org/pypi/gpu-dev/json"
CACHE_FILE = Path.home() / ".config" / "gpu-dev" / "update-check.json"
CACHE_TTL_SECONDS = 86400
# requests' timeout is per connect attempt and per address (and excludes DNS), so a
# blackholed network could stall far longer; this caps the total wait.
FETCH_DEADLINE_SECONDS = 2


def parse_version(v: str) -> Optional[Tuple[int, int, int]]:
    parts = str(v).split(".")
    if len(parts) != 3 or not all(p.isdigit() for p in parts):
        return None
    return tuple(int(p) for p in parts)


def _stderr_is_tty() -> bool:
    return sys.stderr.isatty()


def _is_direct_url_install() -> bool:
    # direct_url.json exists for editable, git and local-path installs, not for PyPI wheels.
    return importlib.metadata.distribution("gpu-dev").read_text("direct_url.json") is not None


def should_check(installed: str) -> bool:
    if os.environ.get("GPU_DEV_NO_UPDATE_CHECK") == "1" or os.environ.get("GPU_DEV_USER_ID"):
        return False  # opted out, or inside a gpu-dev pod (CLI comes from the image)
    if installed == "0.0.0-dev" or not _stderr_is_tty():
        return False
    return not _is_direct_url_install()


def get_latest_version(now: float, cache_file: Path = CACHE_FILE) -> Optional[str]:
    try:
        cached = json.loads(cache_file.read_text())
        if now - float(cached["checked_at"]) < CACHE_TTL_SECONDS:
            return cached.get("latest")
    except Exception:
        pass
    result = {}

    def fetch():
        try:
            resp = requests.get(PYPI_URL, timeout=2)
            if resp.status_code == 200:
                result["latest"] = str(resp.json()["info"]["version"])
        except Exception:
            pass

    worker = threading.Thread(target=fetch, daemon=True)
    worker.start()
    worker.join(FETCH_DEADLINE_SECONDS)
    latest = result.get("latest")
    try:
        cache_file.parent.mkdir(parents=True, exist_ok=True)
        cache_file.write_text(json.dumps({"checked_at": now, "latest": latest}))
    except Exception:
        pass
    return latest


def maybe_notify(installed: Optional[str] = None) -> None:
    try:
        installed = installed or __version__
        if not should_check(installed):
            return
        latest = get_latest_version(time.time(), CACHE_FILE)
        latest_v, installed_v = parse_version(latest or ""), parse_version(installed)
        if latest_v and installed_v and latest_v > installed_v:
            Console(stderr=True).print(
                f"⬆️  gpu-dev {latest} is available (you have {installed}). "
                "Upgrade: pip install -U gpu-dev",
                style="yellow", highlight=False, soft_wrap=True,
            )
    except Exception:
        pass
