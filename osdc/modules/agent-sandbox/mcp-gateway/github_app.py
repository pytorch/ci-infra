"""GitHub App installation tokens for the GitHub MCP service.

The App (ID in `app-id`, key in `private-key`, Secret mcp-gateway-github-app, mounted only
by the gateway) has read access to metadata, contents, issues and pull requests, and is
installed on the repositories tasks may read. For a grant the gateway asks GitHub for an
installation token limited to the grant's repositories and to the permissions its toolsets
need at its access (read), so GitHub itself refuses writes, and reads of private
repositories outside the grant, even if a gateway or server rule were wrong; public
repositories stay readable, as with any token, so the gateway holds each call to the
grant's repositories (gateway.py _outside_repos). A token covers one installation, that is
one owner; the manifest loader holds every grant to one owner
(dispatcher/manifest.py). The installation is found from the grant's own repository, so
installing the App on another organisation makes its repositories grantable with no change
here.

Tokens are cached per set of repositories and permissions, and replaced REFRESH_BEFORE_S
before they expire, so a task that runs longer than a token's hour keeps working. The key is read on each mint,
so a rotated Secret is used without a restart.
"""

from __future__ import annotations

import datetime
import http.client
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
    from gateway_grants import ServiceGrant

APP_DIR = os.environ.get("GITHUB_APP_DIR", "/var/run/secrets/github-app")
API_URL = os.environ.get("GITHUB_API_URL", "https://api.github.com")
# The App permission each toolset's tools need (github-mcp-server's toolsets); every token
# also gets metadata read, which GitHub requires.
TOOLSET_PERMISSIONS = {"issues": "issues", "pull_requests": "pull_requests", "repos": "contents"}
REFRESH_BEFORE_S = 300
# When a refresh fails, the held token is still used while it has this long left.
MIN_LEFT_S = 30
# After a refresh fails, the held token is served without asking GitHub again for this long,
# so a GitHub outage does not make every call wait out a mint behind the lock.
RETRY_AFTER_FAILURE_S = 30
TIMEOUT_S = 10


class GitHubApp:
    def __init__(self, app_dir: str = APP_DIR, api: str = API_URL) -> None:
        self.app_dir = app_dir
        self.api = api.rstrip("/")
        # Guards the two tables only; never held across a call to GitHub.
        self._lock = threading.Lock()
        # Keyed by repositories and permissions: tasks granted the same of both share a
        # token, and a read-only task is never handed one minted with more.
        self._tokens: dict[tuple[frozenset[str], frozenset], tuple[str, float]] = {}
        # One lock per key: a slow mint holds up only its own grant.
        self._minting: dict[tuple[frozenset[str], frozenset], threading.Lock] = {}
        # Key -> when its last refresh failed.
        self._failed_at: dict[tuple[frozenset[str], frozenset], float] = {}

    def prepare(self, task_id: str, grant: ServiceGrant) -> None:  # noqa: ARG002 (Credentials protocol)
        """Mint (or reuse) the grant's token now, at the task's check, so a grant GitHub
        would refuse fails before the harness runs, with GitHub's reason."""
        self._token(grant)

    def header(self, grant: ServiceGrant) -> str:
        return f"Bearer {self._token(grant)}"

    def permissions(self, grant: ServiceGrant) -> dict[str, str]:
        """The permissions a grant's token is minted with: metadata read, and the grant's
        access to what each granted toolset needs. Refused for a toolset with no mapping."""
        unknown = sorted(set(grant.toolsets) - TOOLSET_PERMISSIONS.keys())
        if unknown:
            raise Refused(f"no GitHub permission is known for toolsets {unknown}")
        return {"metadata": "read"} | {TOOLSET_PERMISSIONS[t]: grant.access for t in grant.toolsets}

    def _token(self, grant: ServiceGrant) -> str:
        permissions = self.permissions(grant)
        key = (frozenset(grant.repos), frozenset(permissions.items()))
        with self._lock:
            held = self._tokens.get(key)
            minting = self._minting.setdefault(key, threading.Lock())
        if self._still_good(key, held):
            return held[0]
        with minting:
            with self._lock:
                held = self._tokens.get(key)
            if self._still_good(key, held):
                return held[0]  # another caller refreshed it, or just failed to, while this one waited
            try:
                token, expires_at = self._mint(grant.repos, permissions)
            except (Refused, NotConfigured) as exc:
                # A refresh is due 5 minutes early; until the held token is nearly gone,
                # a failed one costs nothing but this line, and is not retried for
                # RETRY_AFTER_FAILURE_S.
                if held is not None and held[1] - time.time() > MIN_LEFT_S:
                    with self._lock:
                        self._failed_at[key] = time.time()
                    print(
                        f"[mcp-gateway] token refresh failed for {sorted(key[0])}, using the held one: {exc}",
                        flush=True,
                    )
                    return held[0]
                raise
            with self._lock:
                self._tokens[key] = (token, expires_at)
                self._failed_at.pop(key, None)
            return token

    def _still_good(self, key, held) -> bool:
        """Whether the held token serves without a refresh: not yet due, or due but a
        refresh failed moments ago and it is not nearly gone."""
        if held is None:
            return False
        now, left = time.time(), held[1] - time.time()
        if left > REFRESH_BEFORE_S:
            return True
        with self._lock:
            failed_at = self._failed_at.get(key)
        return left > MIN_LEFT_S and failed_at is not None and now - failed_at < RETRY_AFTER_FAILURE_S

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
        # (status, the answer as a JSON object, {} when it is not one: _mint refuses what it
        # cannot read), or Refused when no whole answer arrives: never another exception,
        # which would skip the held-token fallback and the reason a task is told.
        try:
            try:
                resp = urllib.request.urlopen(request, timeout=TIMEOUT_S)  # noqa: S310
            except urllib.error.HTTPError as exc:
                resp = exc  # an error status, whose body still says why
            with resp:
                status, raw = resp.status, resp.read()
        except (OSError, http.client.HTTPException) as exc:  # unreachable, timed out, cut short
            raise Refused(f"GitHub unreachable: {getattr(exc, 'reason', None) or type(exc).__name__}") from None
        try:
            doc = json.loads(raw or b"{}")
        except ValueError:
            return status, {}
        return status, doc if isinstance(doc, dict) else {}

    def _mint(self, repos: tuple[str, ...], permissions: dict[str, str]) -> tuple[str, float]:
        app_id, key = self._credential()
        app_jwt = self._app_jwt(app_id, key)
        owner, name = repos[0].split("/", 1)
        status, doc = self._request("GET", f"/repos/{owner}/{name}/installation", app_jwt)
        if status == 404:
            raise Refused(f"the GitHub App is not installed on {repos[0]}")
        if status != 200:
            raise Refused(f"GitHub answered {status} looking up the App's installation: {doc.get('message', '')}")
        try:
            installation = doc["id"]
        except (KeyError, TypeError):
            raise Refused("GitHub's answer looking up the App's installation was not understood") from None
        status, doc = self._request(
            "POST",
            f"/app/installations/{installation}/access_tokens",
            app_jwt,
            {"repositories": [r.split("/", 1)[1] for r in repos], "permissions": permissions},
        )
        if status != 201:
            raise Refused(f"GitHub refused a token for {', '.join(repos)}: {doc.get('message', status)}")
        try:
            expires_at = datetime.datetime.strptime(doc["expires_at"], "%Y-%m-%dT%H:%M:%SZ")
            return doc["token"], expires_at.replace(tzinfo=datetime.UTC).timestamp()
        except (KeyError, TypeError, ValueError):
            raise Refused(f"GitHub's token answer for {', '.join(repos)} was not understood") from None
