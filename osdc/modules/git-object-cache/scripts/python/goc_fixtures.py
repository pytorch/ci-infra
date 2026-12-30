"""Test support: small upstream repositories, and a GitHub stand-in that serves them over HTTPS.

The service never imports this module and its image does not hold it.
"""

from __future__ import annotations

import http.server
import logging
import re
import socket
import ssl
import subprocess
import tempfile
import threading
import time
import zlib
from dataclasses import dataclass
from typing import TYPE_CHECKING

from goc_certs import cert_pem, make_ca, make_leaf
from goc_config import ConfigError, normalize_name
from goc_git import exec_path, git_env, kill_group, run_git

if TYPE_CHECKING:
    from pathlib import Path

log = logging.getLogger("git-object-cache")

IDENTITY = "Fixture <fixture@example.com>"
FIRST_COMMIT_TIME = 1_700_000_000
CHUNK = 64 * 1024
PATH_RE = re.compile(r"/([^/?]+/[^/?]+)/(info/refs\?service=git-upload-pack|git-upload-pack)")
OP_DISCOVERY = "discovery"
OP_LS_REFS = "ls-refs"
OP_UPLOAD_PACK = "upload-pack"


@dataclass(frozen=True)
class ServerTls:
    ca_file: Path
    cert_file: Path
    key_file: Path


def make_tls(directory: Path, *dns_names: str) -> ServerTls:
    """A new CA, and a server certificate for localhost and these names."""
    directory.mkdir(parents=True, exist_ok=True)
    ca = make_ca(time.time())
    leaf = make_leaf(ca, ("localhost", *dns_names), time.time())
    tls = ServerTls(directory / "ca.crt", directory / "tls.crt", directory / "tls.key")
    tls.ca_file.write_bytes(cert_pem(ca.cert))
    tls.cert_file.write_bytes(cert_pem(leaf.cert))
    tls.key_file.write_bytes(leaf.key_pem())
    return tls


def _quoted(path: str) -> bytes:
    escaped = path.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
    return f'"{escaped}"'.encode()


class RepoBuilder:
    """A bare repository at <root>/<owner>/<repo>.git, canonical lower-case name. The same calls give the same oids."""

    def __init__(self, root: Path, name: str):
        self.name = normalize_name(name)
        self.git_dir = root / f"{self.name}.git"
        self._commits = 0
        run_git(None, "init", "--quiet", "--bare", "--template=", "--initial-branch=main", str(self.git_dir))
        for key in ("uploadpack.allowAnySHA1InWant", "uploadpack.allowFilter"):
            run_git(self.git_dir, "config", key, "true")

    def _import(self, ref: str, lines: list[bytes]) -> str:
        run_git(self.git_dir, "fast-import", "--quiet", "--force", stdin=b"\n".join(lines) + b"\n")
        return run_git(self.git_dir, "rev-parse", "--verify", ref).decode().strip()

    def _signature(self, role: str) -> bytes:
        return f"{role} {IDENTITY} {FIRST_COMMIT_TIME + self._commits} +0000".encode()

    def commit(
        self,
        files: dict[str, bytes | tuple[str, bytes] | None],
        ref: str = "refs/heads/main",
        parent: str | None = None,
        submodules: dict[str, tuple[str | None, str]] | None = None,
    ) -> str:
        """Commit these changes on `parent` (default: the ref's tip, if any) and move `ref` there.

        A file is its content, (mode, content) such as ("120000", b"target"), or None to delete it.
        `submodules` maps a path to (url, oid): it adds the gitlinks and writes a .gitmodules that
        lists exactly these, leaving out those whose url is None.
        """
        changes = dict(files)
        links = submodules or {}
        if submodules is not None:
            changes[".gitmodules"] = "".join(
                f'[submodule "{path}"]\n\tpath = {path}\n\turl = {url}\n'
                for path, (url, _) in links.items()
                if url is not None
            ).encode()
        self._commits += 1
        message = f"commit {self._commits}".encode()
        lines = [f"commit {ref}".encode(), self._signature("committer"), b"data %d" % len(message), message]
        parent = parent or self.oid(ref)
        if parent:
            lines.append(f"from {parent}".encode())
        for path, value in changes.items():
            if value is None:
                lines.append(b"D " + _quoted(path))
                continue
            mode, content = value if isinstance(value, tuple) else ("100644", value)
            lines += [f"M {mode} inline ".encode() + _quoted(path), b"data %d" % len(content), content]
        lines += [f"M 160000 {oid} ".encode() + _quoted(path) for path, (_, oid) in links.items()]
        return self._import(ref, lines)

    def tag(self, name: str, oid: str, annotated: bool = True) -> str:
        """Point refs/tags/<name> at `oid`, and return the tag object's oid (lightweight: `oid`)."""
        if not annotated:
            self.set_ref(f"refs/tags/{name}", oid)
            return oid
        message = name.encode()
        lines = [f"tag {name}".encode(), f"from {oid}".encode(), self._signature("tagger")]
        return self._import(f"refs/tags/{name}", [*lines, b"data %d" % len(message), message])

    def oid(self, ref: str) -> str | None:
        return run_git(self.git_dir, "for-each-ref", "--format=%(objectname)", ref).decode().strip() or None

    def set_ref(self, ref: str, oid: str) -> None:
        run_git(self.git_dir, "update-ref", ref, oid)

    def delete_ref(self, ref: str) -> None:
        run_git(self.git_dir, "update-ref", "-d", ref)


@dataclass
class Exchange:
    """One request that reached the fake. Byte counts are of bodies, without their framing."""

    method: str
    name: str
    op: str
    headers: dict[str, str]
    bytes_in: int
    status: int = 0
    bytes_out: int = 0


@dataclass
class Fault:
    status: int | None
    headers: dict[str, str]
    op: str | None
    times: int | None
    hang_s: float | None
    cut_after: int | None


class Gate(threading.Event):
    """Holds the upload-packs of one repository until set. `arrived` is set once one is held."""

    def __init__(self) -> None:
        super().__init__()
        self.arrived = threading.Event()


def loopback() -> str:
    """The address clients of `localhost` try first: on another one, the port could be another program's."""
    return socket.getaddrinfo("localhost", None)[0][4][0]


class LoopbackServer(http.server.ThreadingHTTPServer):
    """An HTTPS server on a free port, for clients of `localhost` on this host alone."""

    daemon_threads = True
    request_queue_size = 128

    def __init__(self, handler: type[http.server.BaseHTTPRequestHandler], tls: ServerTls):
        host = loopback()
        self.address_family = socket.AF_INET6 if ":" in host else socket.AF_INET
        super().__init__((host, 0), handler)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(tls.cert_file, tls.key_file)
        self.socket = context.wrap_socket(self.socket, server_side=True, do_handshake_on_connect=False)


class FakeGitHub(LoopbackServer):
    """Serves the repositories under `root` as github.com does: anonymous reads, any-case names,
    an optional .git suffix, exact-oid wants, and 401 for a repository that is missing or private.

    `requests` holds every exchange in arrival order; `framing` is how bodies end: chunked, length or close.
    """

    def __init__(self, root: Path, tls: ServerTls):
        super().__init__(_GitHubHandler, tls)
        self.root = root
        self.ca_file = tls.ca_file
        self.origin = f"https://localhost:{self.server_port}"
        self.framing = "chunked"
        self.requests: list[Exchange] = []
        self.closing = threading.Event()
        self._lock = threading.Lock()
        self._faults: dict[str, list[Fault]] = {}
        self._gates: dict[str, Gate] = {}
        self._thread = threading.Thread(target=self.serve_forever, args=(0.05,), daemon=True)

    def start(self) -> None:
        self._thread.start()

    def close(self) -> None:
        self.closing.set()
        for gate in self._gates.values():
            gate.set()
        self.shutdown()
        self.server_close()
        self._thread.join()

    def count(self, name: str, op: str) -> int:
        """How many requests of this kind reached the repository."""
        return sum(1 for r in self.requests if r.name == normalize_name(name) and r.op == op)

    def fail(
        self,
        name: str,
        status: int | None = None,
        headers: dict[str, str] | None = None,
        op: str | None = None,
        times: int | None = None,
        hang_s: float | None = None,
        cut_after: int | None = None,
    ) -> None:
        """Script a fault, for `op` only or for all, `times` times or until recover().

        `status` answers with it. `cut_after` drops the connection after that many body bytes.
        `hang_s` waits first: before the response, or with `cut_after` before the drop.
        """
        fault = Fault(status, headers or {}, op, times, hang_s, cut_after)
        with self._lock:
            self._faults.setdefault(normalize_name(name), []).append(fault)

    def recover(self, name: str) -> None:
        with self._lock:
            self._faults.pop(normalize_name(name), None)

    def gate(self, name: str) -> Gate:
        gate = Gate()
        self._gates[normalize_name(name)] = gate
        return gate

    def take_fault(self, name: str, op: str) -> Fault | None:
        with self._lock:
            for fault in self._faults.get(name, []):
                if fault.op in (None, op) and fault.times != 0:
                    if fault.times is not None:
                        fault.times -= 1
                    return fault
        return None

    def hold(self, exchange: Exchange) -> None:
        gate = self._gates.get(exchange.name)
        if gate is not None and exchange.op == OP_UPLOAD_PACK:
            gate.arrived.set()
            gate.wait()

    def handle_error(self, *_connection) -> None:
        log.debug("fake GitHub: connection ended", exc_info=True)


class _GitHubHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: FakeGitHub

    def log_message(self, format: str, *args) -> None:
        log.debug("fake GitHub: " + format, *args)

    def do_GET(self) -> None:
        self._serve(b"")

    def do_POST(self) -> None:
        if self.headers.get("Transfer-Encoding", "").lower() != "chunked":
            self._serve(self.rfile.read(int(self.headers["Content-Length"])))
            return
        body = b""
        while size := int(self.rfile.readline(), 16):
            body += self.rfile.read(size)
            self.rfile.readline()
        self.rfile.readline()
        self._serve(body)

    def _serve(self, body: bytes) -> None:
        match = PATH_RE.fullmatch(self.path)
        if not match or (match[2] == "git-upload-pack") != (self.command == "POST"):
            self._answer(404, {}, b"")
            return
        plain = zlib.decompress(body, 31) if self.headers.get("Content-Encoding") == "gzip" else body
        post_op = OP_LS_REFS if b"command=ls-refs" in plain[:64] else OP_UPLOAD_PACK
        try:
            name = normalize_name(match[1])
        except ConfigError:
            self._answer(404, {}, b"")
            return
        op = post_op if self.command == "POST" else OP_DISCOVERY
        self.exchange = Exchange(self.command, name, op, dict(self.headers.items()), len(body))
        self.server.requests.append(self.exchange)
        self.server.hold(self.exchange)
        fault = self.server.take_fault(name, op)
        if fault and fault.hang_s and fault.cut_after is None:
            self.server.closing.wait(fault.hang_s)
        if fault and fault.status:
            self._answer(fault.status, fault.headers, b"scripted fault\n")
        elif not (self.server.root / f"{name}.git").is_dir():
            self._answer(401, {"WWW-Authenticate": 'Basic realm="GitHub"'}, b"Repository not found.\n")
        else:
            self._backend(body, fault if fault and fault.cut_after is not None else None)

    def _answer(self, status: int, headers: dict[str, str], body: bytes) -> None:
        if hasattr(self, "exchange"):
            self.exchange.status, self.exchange.bytes_out = status, len(body)
        self.send_response(status)
        for key, value in {**headers, "Content-Length": str(len(body))}.items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def _backend(self, body: bytes, cut: Fault | None) -> None:
        path, _, query = self.path.partition("?")
        operation = path.split("/", 3)[3]
        env = git_env(
            GIT_PROJECT_ROOT=str(self.server.root),
            GIT_HTTP_EXPORT_ALL="1",
            PATH_INFO=f"/{self.exchange.name}.git/{operation}",
            REQUEST_METHOD=self.command,
            QUERY_STRING=query,
            CONTENT_TYPE=self.headers.get("Content-Type", ""),
            CONTENT_LENGTH=str(len(body)),
            HTTP_CONTENT_ENCODING=self.headers.get("Content-Encoding", ""),
            GIT_PROTOCOL=self.headers.get("Git-Protocol", ""),
            REMOTE_ADDR="127.0.0.1",
        )
        with tempfile.TemporaryFile() as stdin:
            stdin.write(body)
            stdin.seek(0)
            proc = subprocess.Popen(
                [str(exec_path() / "git-http-backend")],
                stdin=stdin,
                stdout=subprocess.PIPE,
                env=env,
                start_new_session=True,
            )
            try:
                self._relay(proc.stdout, cut)
            finally:
                proc.stdout.close()
                kill_group(proc)

    def _relay(self, output, cut: Fault | None) -> None:
        headers = {}
        while line := output.readline().strip().decode():
            key, _, value = line.partition(": ")
            headers[key] = value
        self.exchange.status = int(headers.pop("Status", "200").split()[0])
        chunks = iter(lambda: output.read1(CHUNK), b"")
        framing = self.server.framing
        if framing == "length":
            whole = b"".join(chunks)
            headers["Content-Length"] = str(len(whole))
            chunks = iter([whole])
        elif framing == "chunked":
            headers["Transfer-Encoding"] = "chunked"
        else:
            headers["Connection"] = "close"
        self.send_response(self.exchange.status)
        for key, value in headers.items():
            self.send_header(key, value)
        self.end_headers()
        for chunk in chunks:
            if cut and self.exchange.bytes_out + len(chunk) >= cut.cut_after:
                self._write(chunk[: cut.cut_after - self.exchange.bytes_out], framing)
                self.server.closing.wait(cut.hang_s or 0)
                self.close_connection = True
                return
            self._write(chunk, framing)
        if framing == "chunked":
            self.wfile.write(b"0\r\n\r\n")
        elif framing == "close":
            self.connection.unwrap()

    def _write(self, chunk: bytes, framing: str) -> None:
        # Counted before the write: a client that has the last byte may read the count at once.
        self.exchange.bytes_out += len(chunk)
        if not chunk:
            return
        self.wfile.write(b"%x\r\n%b\r\n" % (len(chunk), chunk) if framing == "chunked" else chunk)
