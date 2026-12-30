"""Tests of goc_kube against a real HTTPS server."""

import contextlib
import datetime
import ipaddress
import json
import socket
import ssl
import threading
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import goc_kube
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from goc_kube import KubeClient, KubeConflict, KubeError, KubeNotFound

KEY_DATA = "c2VjcmV0LWtleQ"
BODY = {"kind": "Secret", "data": {"tls.key": KEY_DATA}}


def self_signed(directory, name):
    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    now = datetime.datetime.now(datetime.UTC)
    addresses = [x509.IPAddress(ipaddress.ip_address(ip)) for ip in ("127.0.0.1", "::1")]
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(hours=1))
        .not_valid_after(now + datetime.timedelta(hours=1))
        .add_extension(x509.SubjectAlternativeName(addresses), critical=False)
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    cert_file, key_file = directory / f"{name}.crt", directory / f"{name}.key"
    cert_file.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_file.write_bytes(
        key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    )
    return cert_file, key_file


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def handle_one_request(self):
        try:
            super().handle_one_request()
        except OSError:
            self.close_connection = True

    def _serve(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self.server.seen.append((self.command, self.path, dict(self.headers), body, self.client_address))
        self.server.respond(self)

    do_GET = do_PUT = do_POST = do_DELETE = _serve

    def answer(self, status, document, headers=()):
        self.raw(status, json.dumps(document).encode(), headers)

    def raw(self, status, data, headers=()):
        self.send_response(status)
        self.send_header("Content-Length", str(len(data)))
        for name, value in headers:
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


class Api(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 64

    def __init__(self, host, cert_file, key_file):
        self.address_family = socket.AF_INET6 if ":" in host else socket.AF_INET
        super().__init__((host, 0), Handler)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cert_file, key_file)
        self.socket = context.wrap_socket(self.socket, server_side=True)
        self.seen = []
        self.respond = lambda handler: handler.answer(200, {"ok": True})

    @property
    def connections(self):
        return len({entry[4] for entry in self.seen})

    def handle_error(self, request, client_address):
        pass


@pytest.fixture(scope="session")
def certs(tmp_path_factory):
    directory = tmp_path_factory.mktemp("certs")
    return {name: self_signed(directory, name) for name in ("api", "other")}


@pytest.fixture
def serve(certs):
    servers = []

    def start(host="127.0.0.1"):
        server = Api(host, *certs["api"])
        servers.append(server)
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
        return server

    yield start
    for server in servers:
        server.shutdown()
        server.server_close()


@pytest.fixture
def api(serve):
    return serve()


@pytest.fixture
def token(tmp_path):
    path = tmp_path / "token"
    path.write_text("first-token\n")
    return path


@pytest.fixture
def client(api, token, certs):
    return KubeClient(f"https://127.0.0.1:{api.server_port}", token, certs["api"][0], timeout_s=20)


def failure(client, *args) -> KubeError:
    with pytest.raises(KubeError) as caught:
        client.request(*args)
    trace = "".join(traceback.format_exception(caught.type, caught.value, caught.tb))
    assert KEY_DATA not in trace
    assert "first-token" not in trace
    return caught.value


def test_a_request_carries_the_token_and_the_json_body(api, client):
    assert client.request("PUT", "/api/v1/x", BODY) == {"ok": True}
    method, path, headers, body, _ = api.seen[0]
    assert (method, path, json.loads(body)) == ("PUT", "/api/v1/x", BODY)
    assert headers["Authorization"] == "Bearer first-token"
    assert headers["Content-Type"] == "application/json"
    client.request("GET", "/api/v1/x")
    assert "Content-Type" not in api.seen[1][2]
    assert api.seen[1][3] == b""


def test_the_token_is_read_again_on_every_request(api, client, token):
    client.request("GET", "/x")
    token.write_text("rotated")
    client.request("GET", "/x")
    assert [entry[2]["Authorization"] for entry in api.seen] == ["Bearer first-token", "Bearer rotated"]


@pytest.mark.parametrize("content", ["", "\n", "first-token\nInjected: 1", "first-token é"])
def test_an_unusable_token_is_not_sent_nor_quoted(api, client, token, content):
    token.write_text(content)
    error = failure(client, "GET", "/x")
    assert "holds no usable token" in str(error)
    assert error.status is None
    assert api.seen == []


def test_a_missing_token_file_is_an_error_without_status(client, token):
    token.unlink()
    assert failure(client, "GET", "/x").status is None


def test_proxy_variables_are_ignored(api, client, monkeypatch):
    for name in ("https_proxy", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.setenv(name, "http://127.0.0.1:1")
    assert client.request("GET", "/x") == {"ok": True}


@pytest.mark.parametrize(
    ("status", "kind"), [(404, KubeNotFound), (409, KubeConflict), (403, KubeError), (500, KubeError)]
)
def test_an_http_error_has_its_status_and_reason(api, client, status, kind):
    api.respond = lambda handler: handler.answer(status, {"kind": "Status", "reason": "Because", "message": "of this"})
    error = failure(client, "GET", "/x")
    assert (type(error), error.status) == (kind, status)
    assert str(error) == f"GET /x: HTTP {status}: of this"
    assert api.connections == 1


def test_the_error_of_a_request_with_a_body_never_quotes_the_answer(api, client):
    for reason, text in [
        ("Invalid", "PUT /x: HTTP 422 Invalid"),
        (f"data: {KEY_DATA}", "PUT /x: HTTP 422"),
        (7, "PUT /x: HTTP 422"),
    ]:
        api.respond = lambda handler, reason=reason: handler.answer(
            422, {"reason": reason, "message": f"bad {KEY_DATA}"}
        )
        assert str(failure(client, "PUT", "/x", BODY)) == text


@pytest.mark.parametrize("data", [b"<html>", b"[]", b"", b"\xff", b'{"cut":'])
def test_an_answer_that_is_not_a_json_object_is_an_error(api, client, data):
    api.respond = lambda handler: handler.raw(200, data)
    assert failure(client, "GET", "/x").status is None
    api.respond = lambda handler: handler.raw(503, data)
    error = failure(client, "GET", "/x")
    assert (error.status, str(error)) == (503, "GET /x: HTTP 503")


def test_a_redirect_is_an_error_and_is_not_followed(api, client):
    api.respond = lambda handler: handler.answer(302, {}, [("Location", "/y")])
    assert failure(client, "GET", "/x").status == 302
    assert len(api.seen) == 1


def test_an_oversized_answer_is_refused_and_its_connection_dropped(api, client, monkeypatch):
    monkeypatch.setattr(goc_kube, "MAX_RESPONSE_BYTES", 100)
    api.respond = lambda handler: handler.answer(200, {"x": "y" * 5000})
    error = failure(client, "GET", "/x")
    assert "over 100 bytes" in str(error)
    assert error.status is None
    api.respond = lambda handler: handler.answer(200, {"ok": 1})
    assert client.request("GET", "/x") == {"ok": 1}
    assert api.connections == 2


def test_connections_are_kept_and_reused(api, client):
    for _ in range(5):
        client.request("PUT", "/x", BODY)
    assert api.connections == 1


def test_a_connection_the_server_announces_it_closes_is_not_reused(api, client):
    api.respond = lambda handler: handler.answer(200, {}, [("Connection", "close")])
    client.request("GET", "/x")
    client.request("GET", "/x")
    assert api.connections == 2


def test_concurrent_requests_each_get_their_own_answer(api, client):
    together = threading.Barrier(12, timeout=20)

    def respond(handler):
        together.wait()
        handler.answer(200, {"path": handler.path})

    api.respond = respond
    answers = {}

    def ask(path):
        answers[path] = client.request("GET", path)["path"]

    paths = [f"/{i}" for i in range(12)]
    threads = [threading.Thread(target=ask, args=(path,)) for path in paths]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(20)
    assert answers == {path: path for path in paths}
    assert len(client._idle) == goc_kube.MAX_IDLE_CONNECTIONS


def hang_up(clean):
    """Answer, then close a connection the client believes is kept alive."""

    def respond(handler):
        handler.answer(200, {"ok": True})
        handler.close_connection = True
        if clean:
            # Without waiting for the client's own close-notify, which only its next request can bring.
            handler.connection.settimeout(0)
            with contextlib.suppress(ssl.SSLWantReadError):
                handler.connection.unwrap()
        handler.server.hung_up.set()

    return respond


@pytest.mark.parametrize("clean", [True, False], ids=["close-notify", "bare-close"])
def test_a_kept_connection_that_died_is_replaced_once(api, client, clean):
    api.hung_up = threading.Event()
    api.respond = hang_up(clean)
    client.request("GET", "/x")
    assert api.hung_up.wait(20)
    api.respond = lambda handler: handler.answer(200, {"second": True})
    assert client.request("PUT", "/x", BODY) == {"second": True}
    assert [entry[0] for entry in api.seen] == ["GET", "PUT"]


def drop(handler):
    handler.close_connection = True


def test_a_new_connection_that_dies_is_not_retried(api, client):
    api.respond = drop
    assert failure(client, "PUT", "/x", BODY).status is None
    assert len(api.seen) == 1


def test_a_kept_connection_that_dies_is_retried_only_once(api, client):
    client.request("GET", "/x")
    api.respond = drop
    assert failure(client, "PUT", "/x", BODY).status is None
    assert len(api.seen) == 3


def test_a_timeout_is_not_retried_even_on_a_kept_connection(api, client, token, certs):
    client = KubeClient(f"https://127.0.0.1:{api.server_port}", token, certs["api"][0], timeout_s=0.5)
    client.request("GET", "/x")
    release = threading.Event()
    api.respond = lambda handler: release.wait(20)
    error = failure(client, "PUT", "/x", BODY)
    release.set()
    assert "TimeoutError" in str(error)
    assert error.status is None
    assert len(api.seen) == 2


def test_an_answer_cut_short_is_an_error_and_not_retried(api, client):
    client.request("GET", "/x")

    def cut(handler):
        handler.send_response(200)
        handler.send_header("Transfer-Encoding", "chunked")
        handler.end_headers()
        handler.wfile.write(b'5\r\n{"a":')
        handler.close_connection = True

    api.respond = cut
    assert failure(client, "GET", "/x").status is None
    assert len(api.seen) == 2
    assert client._idle == []


def test_a_server_of_another_ca_is_refused(api, token, certs):
    client = KubeClient(f"https://127.0.0.1:{api.server_port}", token, certs["other"][0])
    assert "CERTIFICATE_VERIFY_FAILED" in str(failure(client, "GET", "/x"))
    assert api.seen == []


def test_nothing_listening_is_an_error_without_status(token, certs):
    with socket.socket() as unused:
        unused.bind(("127.0.0.1", 0))
        client = KubeClient(f"https://127.0.0.1:{unused.getsockname()[1]}", token, certs["api"][0])
        assert failure(client, "GET", "/x").status is None


@pytest.mark.parametrize("host", ["127.0.0.1", "::1"])
def test_in_cluster_uses_the_service_account(serve, certs, tmp_path, monkeypatch, host):
    try:
        server = serve(host)
    except OSError:
        pytest.skip(f"cannot listen on {host}")
    (tmp_path / "token").write_text("pod-token")
    (tmp_path / "ca.crt").write_bytes(certs["api"][0].read_bytes())
    monkeypatch.setattr(goc_kube, "SERVICE_ACCOUNT_DIR", tmp_path)
    monkeypatch.setenv("KUBERNETES_SERVICE_HOST", host)
    monkeypatch.setenv("KUBERNETES_SERVICE_PORT", str(server.server_port))
    assert KubeClient.in_cluster().request("GET", "/x") == {"ok": True}
    assert server.seen[0][2]["Authorization"] == "Bearer pod-token"
