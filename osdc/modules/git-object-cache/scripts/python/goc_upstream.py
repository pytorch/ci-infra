"""Anonymous reads from the upstream Git host: its refs, and exact commits."""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import TYPE_CHECKING

from goc_config import OID_RE, UPLOAD_PACK_TYPE
from goc_git import GitError, git_version, run_git
from goc_metrics import repo_label
from goc_observer import INVALID, OK, OP_DISCOVERY, TRANSIENT, Exchange, Observer

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from pathlib import Path

    from goc_config import ServiceConfig
    from goc_metrics import Metrics

NOT_FOUND = "not_found"
# With the refresh interval, less than the time main counts as fresh.
LS_REFS_TIMEOUT_S = 25
LS_REFS_MAX_BYTES = 64 * 1024**2
FETCH_CONFIG = {
    "core.hooksPath": "/dev/null",
    "credential.helper": "",
    "fetch.fsckObjects": "true",
    "fetch.unpackLimit": "1",
    "gc.auto": "0",
    "http.followRedirects": "false",
    "protocol.version": "2",
}


class UpstreamError(RuntimeError):
    """`kind` is withdrawn, throttled, transient or not_found, or invalid when upstream did its part
    and git failed here, such as on objects it refuses. `retry_at` is upstream's own deadline."""

    def __init__(self, kind: str, message: str = "", retry_at: float | None = None):
        super().__init__(message or kind)
        self.kind = kind
        self.retry_at = retry_at


@dataclass(frozen=True)
class RefSnapshot:
    head: str | None
    refs: dict[str, str]
    peeled: dict[str, str]


def _pkts(*lines: str) -> bytes:
    return b"".join(b"%04x%b\n" % (len(line) + 5, line) for line in map(str.encode, lines))


def _parse_refs(body: bytes, prefixes: Sequence[str]) -> RefSnapshot:
    """The answer to ls-refs. Raises ValueError unless it is whole and well formed."""
    head, refs, peeled = None, {}, {}
    at = 0
    while size := int(body[at : at + 4], 16):
        line = body[at + 4 : at + size]
        if size < 4 or len(line) != size - 4:
            raise ValueError("a cut or malformed pkt-line")
        at += size
        oid, name, *attributes = line.decode(errors="surrogateescape").removesuffix("\n").split(" ")
        values = dict(attribute.partition(":")[::2] for attribute in attributes)
        if not all(OID_RE.fullmatch(value) for value in (oid, values.get("peeled", oid))):
            raise ValueError(f"not a ref line: {line[:80]!r}")
        if name == "HEAD":
            head = values.get("symref-target")
            name = head or name
        elif not name.startswith(tuple(prefixes)):
            continue
        if name != "HEAD":
            refs[name] = oid
        if "peeled" in values:
            peeled[name] = values["peeled"]
    if at + 4 != len(body):
        raise ValueError("data after the flush packet")
    return RefSnapshot(head, refs, peeled)


class Upstream:
    def __init__(
        self,
        config: ServiceConfig,
        metrics: Metrics,
        origin: str = "https://github.com",
        ca_file: Path | None = None,
        clock: Callable[[], float] = time.time,
    ):
        self._config = config
        self._observer = Observer(metrics, origin, ca_file, clock)

    def start(self) -> None:
        self._observer.start()

    def close(self) -> None:
        self._observer.close()

    def ls_refs(self, repo_id: str, name: str, prefixes: Sequence[str]) -> RefSnapshot:
        """The refs that start with these prefixes. With HEAD among them, its target too."""
        agent = f"git/{git_version().split()[2]}"
        command = _pkts("command=ls-refs", f"agent={agent}", "object-format=sha1")
        arguments = _pkts("peel", "symrefs", *(f"ref-prefix {prefix}" for prefix in prefixes))
        request = command + b"0001" + arguments + b"0000"
        headers = {
            "Accept": "application/x-git-upload-pack-result",
            "Content-Type": UPLOAD_PACK_TYPE,
            "Content-Length": str(len(request)),
            "Git-Protocol": "version=2",
            "User-Agent": agent,
        }
        label = repo_label(self._config, repo_id)
        body = bytearray()
        with self._observer.call(label, name, LS_REFS_MAX_BYTES, LS_REFS_TIMEOUT_S) as (_, call):
            path = f"/{name}.git/git-upload-pack"
            self._observer.exchange(call, OP_DISCOVERY, "POST", path, headers, [request], lambda _response: body.extend)
        if call.exchanges[0].outcome != OK:
            raise _http_error(name, call.exchanges[0])
        try:
            return _parse_refs(bytes(body), prefixes)
        except ValueError as exc:
            raise UpstreamError(TRANSIENT, f"{name}: unusable ls-refs answer: {exc}") from exc

    def fetch(
        self,
        repo_id: str,
        name: str,
        git_dir: Path,
        wants: Sequence[str],
        has_room: Callable[[], bool] = lambda: True,
    ) -> None:
        """Fetch these exact oids, and what they reach, into the bare repository `git_dir`. The
        transfer is cut, a transient failure, once `has_room` says no."""
        limits = self._config.limits
        label = repo_label(self._config, repo_id)
        refspecs = "".join(f"{oid}:refs/new/{n}\n" for n, oid in enumerate(wants))
        try:
            with self._observer.call(label, name, limits.max_fetch_bytes, limits.fill_timeout_s, has_room) as (
                token,
                call,
            ):
                run_git(
                    git_dir,
                    *("fetch", "--no-tags", "--no-write-fetch-head", "--no-recurse-submodules", "--stdin"),
                    self._observer.url(token, call),
                    stdin=refspecs.encode(),
                    timeout=limits.fill_timeout_s,
                    config=FETCH_CONFIG,
                    env={"GIT_ALLOW_PROTOCOL": "http"},
                )
        except GitError as exc:
            failed = next((e for e in call.exchanges if e.outcome != OK), None)
            if failed and failed.outcome != TRANSIENT:
                raise _http_error(name, failed) from exc
            if any(f"not our ref {oid}" in exc.stderr for oid in wants):
                raise UpstreamError(NOT_FOUND, f"{name}: upstream does not have the commit") from exc
            raise UpstreamError(TRANSIENT if failed else INVALID, f"{name}: {exc}") from exc


def _http_error(name: str, exchange: Exchange) -> UpstreamError:
    what = f"HTTP {exchange.status}" if exchange.status else "no answer"
    return UpstreamError(exchange.outcome, f"{name}: {exchange.outcome}: {what}", exchange.retry_at)
