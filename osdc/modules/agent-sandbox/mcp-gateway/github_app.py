"""GitHub App installation tokens for the GitHub MCP service.

The App (ID in `app-id`, key in `private-key`, Secret mcp-gateway-github-app, mounted only
by the gateway) has four read permissions and is installed on the repositories tasks may
read. For a grant the gateway asks GitHub for an installation token limited to the grant's
repositories and those permissions, so GitHub itself refuses writes and anything outside
the grant even if a gateway or server rule were wrong. A token covers one installation,
that is one owner; the manifest loader holds every grant to one owner
(dispatcher/manifest.py). The installation is found from the grant's own repository, so
installing the App on another organisation makes its repositories grantable with no change
here.

Tokens are cached per set of repositories and replaced REFRESH_BEFORE_S before they expire,
so a task that runs longer than a token's hour keeps working. The key is read on each mint,
so a rotated Secret is used without a restart.
"""

from __future__ import annotations

import datetime
import json
import os
import threading
import time
import urllib.error
import urllib.request
from typing import TYPE_CHECKING

import jwt
from gateway_credentials import NotConfigured, Refused

if TYPE_CHECKING:  # pragma: no cover (imports for annotations only)
    from gateway_registry import ServiceGrant

APP_DIR = os.environ.get("GITHUB_APP_DIR", "/var/run/secrets/github-app")
API_URL = os.environ.get("GITHUB_API_URL", "https://api.github.com")
PERMISSIONS = {"metadata": "read", "contents": "read", "issues": "read", "pull_requests": "read"}
REFRESH_BEFORE_S = 300
# When a refresh fails, the held token is still used while it has this long left.
MIN_LEFT_S = 30
TIMEOUT_S = 10


class GitHubApp:
    def __init__(self, app_dir: str = APP_DIR, api: str = API_URL) -> None:
        self.app_dir = app_dir
        self.api = api.rstrip("/")
        # Guards the two tables only; never held across a call to GitHub.
        self._lock = threading.Lock()
        self._tokens: dict[frozenset[str], tuple[str, float]] = {}
        # One lock per set of repositories: a slow mint holds up only its own grant.
        self._minting: dict[frozenset[str], threading.Lock] = {}

    def prepare(self, task_id: str, grant: ServiceGrant) -> None:  # noqa: ARG002 (Credentials protocol)
        """Mint (or reuse) the grant's token now, so a registration GitHub would refuse
        fails before the task runs, with GitHub's reason."""
        self._token(grant)

    def header(self, grant: ServiceGrant) -> str:
        return f"Bearer {self._token(grant)}"

    def _token(self, grant: ServiceGrant) -> str:
        key = frozenset(grant.repos)
        with self._lock:
            held = self._tokens.get(key)
            minting = self._minting.setdefault(key, threading.Lock())
        if held is not None and held[1] - time.time() > REFRESH_BEFORE_S:
            return held[0]
        with minting:
            with self._lock:
                held = self._tokens.get(key)
            if held is not None and held[1] - time.time() > REFRESH_BEFORE_S:
                return held[0]  # another caller refreshed it while this one waited
            try:
                token, expires_at = self._mint(grant.repos)
            except (Refused, NotConfigured) as exc:
                # A refresh is due 5 minutes early; until the held token is nearly gone,
                # a failed one costs nothing but this line.
                if held is not None and held[1] - time.time() > MIN_LEFT_S:
                    print(
                        f"[mcp-gateway] token refresh failed for {sorted(key)}, using the held one: {exc}", flush=True
                    )
                    return held[0]
                raise
            with self._lock:
                self._tokens[key] = (token, expires_at)
            return token

    def _credential(self) -> tuple[str, bytes]:
        try:
            with open(os.path.join(self.app_dir, "app-id")) as f:
                app_id = f.read().strip()
            with open(os.path.join(self.app_dir, "private-key"), "rb") as f:
                key = f.read()
        except OSError:
            raise NotConfigured(
                f"GitHub App credential not configured (no app-id/private-key in {self.app_dir})"
            ) from None
        return app_id, key

    def _app_jwt(self, app_id: str, key: bytes) -> str:
        """The App's own short-lived token, which only asks GitHub for installation tokens.
        Issued a minute in the past for clock drift; GitHub allows at most ten minutes."""
        now = int(time.time())
        try:
            return jwt.encode({"iat": now - 60, "exp": now + 540, "iss": app_id}, key, algorithm="RS256")
        except (ValueError, TypeError, jwt.PyJWTError):
            raise NotConfigured("the GitHub App private key is unreadable") from None

    def _request(self, method: str, path: str, app_jwt: str, body: dict | None = None) -> tuple[int, dict]:
        request = urllib.request.Request(  # noqa: S310 (a fixed https API URL)
            f"{self.api}{path}",
            data=json.dumps(body).encode() if body is not None else None,
            method=method,
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {app_jwt}",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "osdc-mcp-gateway",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=TIMEOUT_S) as resp:  # noqa: S310
                return resp.status, json.loads(resp.read() or b"{}")
        except urllib.error.HTTPError as exc:
            try:
                return exc.code, json.loads(exc.read() or b"{}")
            except ValueError:
                return exc.code, {}
        except OSError as exc:  # URLError, a refused connection, a timeout
            raise Refused(f"GitHub unreachable: {getattr(exc, 'reason', exc)}") from None

    def _mint(self, repos: tuple[str, ...]) -> tuple[str, float]:
        app_id, key = self._credential()
        app_jwt = self._app_jwt(app_id, key)
        owner, name = repos[0].split("/", 1)
        status, doc = self._request("GET", f"/repos/{owner}/{name}/installation", app_jwt)
        if status == 404:
            raise Refused(f"the GitHub App is not installed on {repos[0]}")
        if status != 200:
            raise Refused(f"GitHub answered {status} looking up the App's installation: {doc.get('message', '')}")
        status, doc = self._request(
            "POST",
            f"/app/installations/{doc['id']}/access_tokens",
            app_jwt,
            {"repositories": [r.split("/", 1)[1] for r in repos], "permissions": PERMISSIONS},
        )
        if status != 201:
            raise Refused(f"GitHub refused a token for {', '.join(repos)}: {doc.get('message', status)}")
        expires_at = datetime.datetime.strptime(doc["expires_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.UTC)
        return doc["token"], expires_at.timestamp()
