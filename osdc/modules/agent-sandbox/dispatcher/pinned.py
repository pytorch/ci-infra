"""Pinned manifests: a capability manifest read from the caller's own repository.

A delegating manifest (manifest.Delegation) lets a client keep the manifest for a
workflow beside the workflow: a request for `<delegation>/<name>` is judged against
`<delegate.path>/<name>.yaml` in the client repository, at the token's job_workflow_sha —
the commit of the workflow file the calling job is defined in. A workflow and its
manifest are therefore versioned together, and a branch can try a manifest change through
workflow_dispatch without merging it. Such a request is authorized by a file anyone, or
any token, with write access to the client repository can write, not by review of this
repository; the README says so.

The dispatcher has no internet egress (networkpolicy.yaml, sandbox-dispatcher-egress), so
the file comes through git-proxy, which serves exactly this on a port only the dispatcher
reaches — one file under .github/agent-sandbox/ of a repository on its contents
allowlist, at a full commit sha — with the credential it already holds for private clones. Content at a commit never
changes, so a parsed manifest is cached by (repository, sha, path, name); failures are not
cached, so a transient fetch error does not stick, and a blip (a dropped connection, a
timeout, a 5xx) is retried before it becomes the caller's 502.

Every failure is an error the caller sees. There is no fallback to another manifest.
"""

from __future__ import annotations

import http.client
import os
import threading
import time
import traceback
import urllib.error
import urllib.request
from collections import OrderedDict

import manifest

# host:port of git-proxy's contents server (:8081), which task pods cannot reach.
GIT_PROXY_CONTENTS = os.environ.get("GIT_PROXY_CONTENTS", "")
# A manifest is a few hundred bytes. Read past this and the file is refused, not truncated.
MAX_BYTES = 64 * 1024
# The request waits on this, and the caller's /run waits on the request.
FETCH_TIMEOUT_S = 10
# Waits before the second and third attempts after a blip. A refusal (any other 4xx) is a
# decision, not a blip, and is not retried. Worst case: three timeouts plus these, ~34 s.
RETRY_DELAYS_S = (1, 3)
CACHE_ENTRIES = 128


class Unavailable(RuntimeError):
    """The file could not be fetched: git-proxy or GitHub failed or refused. 502."""


class _Blip(Unavailable):
    """A failure the same request may not meet again: the connection dropped, timed out or
    was cut short, or git-proxy or GitHub answered 5xx."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    # git-proxy answers for itself. A redirect would point somewhere the dispatcher has no
    # business reaching, so it is a failure rather than a hop.
    def redirect_request(self, *_args, **_kwargs):
        return None


_LOCK = threading.Lock()
_CACHE: OrderedDict[tuple[str, str, str, str], manifest.Manifest] = OrderedDict()


def fetch_file(repo: str, sha: str, path: str) -> bytes | None:
    """The file's bytes, or None when GitHub answered 404. Raises Unavailable, or
    ManifestError for a file over MAX_BYTES. A blip is retried, len(RETRY_DELAYS_S) times."""
    for delay in RETRY_DELAYS_S:
        try:
            return _fetch_once(repo, sha, path)
        except _Blip as exc:
            print(f"pinned: {exc}; retrying in {delay}s", flush=True)
            time.sleep(delay)
    return _fetch_once(repo, sha, path)


def _fetch_once(repo: str, sha: str, path: str) -> bytes | None:
    if not GIT_PROXY_CONTENTS:
        raise Unavailable("pinned manifests need git-proxy, and GIT_PROXY_CONTENTS is not set")
    url = f"http://{GIT_PROXY_CONTENTS}/contents/{repo}/{sha}/{path}"
    # Built per call, with no proxies: an HTTP(S)_PROXY in the environment must not
    # reroute this.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)
    try:
        with opener.open(url, timeout=FETCH_TIMEOUT_S) as response:
            declared = response.headers.get("Content-Length")
            chunked = response.headers.get("Transfer-Encoding", "").lower() == "chunked"
            data = response.read(MAX_BYTES + 1)
    except urllib.error.HTTPError as exc:
        with exc:
            if exc.code == 404:
                return None
            try:
                detail = exc.read(200).decode("utf-8", "replace").strip()
            except (OSError, http.client.HTTPException):
                detail = ""
        failure = _Blip if exc.code >= 500 else Unavailable
        raise failure(f"git-proxy answered HTTP {exc.code} for {path} at {sha}: {detail}") from None
    except (OSError, http.client.HTTPException) as exc:  # URLError is an OSError
        raise _Blip(f"could not read {path} at {sha} from git-proxy: {exc!r}") from None
    if len(data) > MAX_BYTES:
        raise manifest.ManifestError(f"{path} at {sha} is larger than {MAX_BYTES} bytes")
    # A connection cut short under a Content-Length returns what arrived, without an error,
    # and a truncated manifest can still parse with a restriction missing. A cut chunked
    # body raises IncompleteRead above; a body delimited only by the connection closing
    # cannot be checked at all, so it is refused (nginx sends one of the other two).
    if declared is None:
        if not chunked:
            raise Unavailable(f"{path} at {sha} arrived with no length to check it against")
    elif declared != str(len(data)):
        raise _Blip(f"{path} at {sha} arrived with {len(data)} bytes, Content-Length {declared[:20]!r}")
    return data


def _describe(exc: BaseException) -> str:
    """The exception's type and the start of its text. Formatting can itself raise (an
    int too long to print) and can be huge (a 60 KB scalar), so both are bounded."""
    try:
        text = str(exc)
    except Exception:
        text = ""
    return f"{type(exc).__name__}: {text[:200]}"


def load(repo: str, sha: str, path: str, name: str) -> manifest.Manifest:
    """The manifest at `path` in `repo` at commit `sha`, parsed under the name `name`.

    Raises manifest.ManifestError when the file is missing, malformed, or itself a
    delegation, and Unavailable when it cannot be fetched.
    """
    key = (repo, sha, path, name)
    with _LOCK:
        if key in _CACHE:
            _CACHE.move_to_end(key)
            return _CACHE[key]
    data = fetch_file(repo, sha, path)
    if data is None:
        raise manifest.ManifestError(
            f"GitHub answered 404 for {path} at {sha} in {repo}: no such file or commit, "
            "or git-proxy's token cannot read the repository"
        )
    try:
        parsed = manifest.parse(manifest.load_document(data.decode("utf-8"), f"{path} at {sha}"), name)
    except manifest.ManifestError:
        raise
    # The file is caller-written, so whatever it makes PyYAML or the schema raise (a
    # KeyError from `!!bool maybe`, an OverflowError from a huge sexagesimal float,
    # RecursionError from deep nesting, a bad UTF-8 byte) is a bad document: a 403
    # naming it, never a crash. A deployed manifest stays strict, and fails the deploy.
    # Logged with its traceback, so a dispatcher bug that surfaces here is still visible.
    except Exception as exc:
        traceback.print_exc()
        raise manifest.ManifestError(f"{path} at {sha} is not a valid manifest: {_describe(exc)}") from None
    if isinstance(parsed, manifest.Delegation):
        raise manifest.ManifestError(f"{path} at {sha} delegates again; a pinned manifest must grant")
    with _LOCK:
        _CACHE[key] = parsed
        while len(_CACHE) > CACHE_ENTRIES:
            _CACHE.popitem(last=False)
    return parsed
