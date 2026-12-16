"""Tests for the gateway's GitHub App credentials, against a fake GitHub API on ::1."""

import datetime
import json
import threading
import time
from http.server import BaseHTTPRequestHandler
from typing import ClassVar

import gateway
import github_app
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from gateway_grants import ServiceGrant

APP_ID = "6179748"
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
PEM = KEY.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
GRANT = ServiceGrant(("pytorch/pytorch", "pytorch/vision"), ("issues",))


def iso(seconds_from_now: int) -> str:
    when = datetime.datetime.now(datetime.UTC) + datetime.timedelta(seconds=seconds_from_now)
    return when.strftime("%Y-%m-%dT%H:%M:%SZ")


class FakeGitHub(BaseHTTPRequestHandler):
    seen: ClassVar[list] = []
    installed: ClassVar[set] = {"pytorch"}
    refuse = False
    malformed = False
    # (status, raw body) to answer the installation lookup with instead, or None.
    installation_answer: ClassVar[tuple | None] = None
    # A raw body for the token request's 201 instead of JSON, or None.
    token_body: ClassVar[bytes | None] = None
    lifetime = 3600
    minted = 0
    slow_repos: ClassVar[set] = set()
    # For raw answers: promise this many bytes more than are sent, then wait this long
    # before closing: a truncated body, or one that stalls.
    short_by = 0
    stall_s = 0.0

    def _json(self, code, doc):
        body = json.dumps(doc).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _claims(self):
        token = self.headers.get("Authorization", "").removeprefix("Bearer ")
        return jwt.decode(token, KEY.public_key(), algorithms=["RS256"], options={"verify_iat": False})

    def _raw(self, code, body):
        self.send_response(code)
        self.send_header("Content-Length", str(len(body) + FakeGitHub.short_by))
        self.end_headers()
        self.wfile.write(body)
        self.wfile.flush()
        time.sleep(FakeGitHub.stall_s)

    def do_GET(self):
        FakeGitHub.seen.append(("GET", self.path, self._claims(), None))
        if FakeGitHub.installation_answer is not None:
            self._raw(*FakeGitHub.installation_answer)
            return
        owner = self.path.split("/")[2]
        if self.path.endswith("/installation") and owner in FakeGitHub.installed:
            self._json(200, {"id": 42})
        else:
            self._json(404, {"message": "Not Found"})

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        FakeGitHub.seen.append(("POST", self.path, self._claims(), body))
        if FakeGitHub.slow_repos & set(body["repositories"]):
            time.sleep(1.5)
        if FakeGitHub.refuse:
            self._json(422, {"message": "There is at least one repository that does not exist or is not accessible"})
            return
        if FakeGitHub.malformed:
            self._json(201, {"unexpected": True})
            return
        if FakeGitHub.token_body is not None:
            self._raw(201, FakeGitHub.token_body)
            return
        FakeGitHub.minted += 1
        self._json(201, {"token": f"ghs_{FakeGitHub.minted}", "expires_at": iso(FakeGitHub.lifetime)})

    def log_message(self, fmt, *args):
        pass


@pytest.fixture
def github(tmp_path):
    FakeGitHub.seen, FakeGitHub.installed = [], {"pytorch"}
    FakeGitHub.refuse, FakeGitHub.lifetime, FakeGitHub.minted = False, 3600, 0
    FakeGitHub.malformed = False
    FakeGitHub.installation_answer, FakeGitHub.token_body = None, None
    FakeGitHub.slow_repos = set()
    FakeGitHub.short_by, FakeGitHub.stall_s = 0, 0.0
    server = gateway.HTTPServerV6(("::1", 0), FakeGitHub)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    app_dir = tmp_path / "app"
    app_dir.mkdir()
    (app_dir / "app-id").write_text(APP_ID + "\n")
    (app_dir / "private-key").write_bytes(PEM)
    yield github_app.GitHubApp(str(app_dir), f"http://[::1]:{server.server_address[1]}")
    server.shutdown()
    server.server_close()


def posts():
    return [s for s in FakeGitHub.seen if s[0] == "POST"]


def test_the_token_request_names_the_repos_and_only_the_toolsets_permissions(github):
    github.prepare("aaaaaaaaaaaa", GRANT)
    (lookup, mint) = FakeGitHub.seen
    assert lookup[:2] == ("GET", "/repos/pytorch/pytorch/installation")
    assert mint[:2] == ("POST", "/app/installations/42/access_tokens")
    assert mint[3] == {"repositories": ["pytorch", "vision"], "permissions": {"metadata": "read", "issues": "read"}}
    for _, _, claims, _ in FakeGitHub.seen:
        assert claims["iss"] == APP_ID
        assert claims["exp"] - claims["iat"] <= 600
    assert github.header(GRANT) == "Bearer ghs_1"


def test_a_repo_without_the_app_is_refused_with_githubs_reason(github):
    with pytest.raises(gateway.Refused, match="not installed on meta-pytorch/tritonbench"):
        github.prepare("aaaaaaaaaaaa", ServiceGrant(("meta-pytorch/tritonbench",), ("issues",)))
    assert posts() == []


def test_a_refused_token_request_is_refused(github):
    FakeGitHub.refuse = True
    with pytest.raises(gateway.Refused, match="not accessible"):
        github.prepare("aaaaaaaaaaaa", GRANT)


def test_each_toolset_and_access_maps_to_its_permission(github):
    every = ServiceGrant(("pytorch/pytorch",), ("issues", "pull_requests", "repos"))
    assert github.permissions(every) == {
        "metadata": "read",
        "issues": "read",
        "pull_requests": "read",
        "contents": "read",
    }
    assert github.permissions(ServiceGrant(("pytorch/pytorch",), ("repos",), "write")) == {
        "metadata": "read",
        "contents": "write",
    }


def test_an_unknown_toolset_is_refused(github):
    with pytest.raises(gateway.Refused, match="actions"):
        github.prepare("aaaaaaaaaaaa", ServiceGrant(("pytorch/pytorch",), ("actions",)))
    assert posts() == []


def test_tokens_are_cached_per_repos_and_permissions(github):
    github.prepare("aaaaaaaaaaaa", GRANT)
    github.prepare("bbbbbbbbbbbb", ServiceGrant(("pytorch/vision", "pytorch/pytorch"), ("issues",)))
    assert github.header(GRANT) == "Bearer ghs_1"
    assert len(posts()) == 1  # same repositories and toolsets, whatever the order
    github.prepare("cccccccccccc", ServiceGrant(("pytorch/pytorch",), ("issues",)))
    github.prepare("dddddddddddd", ServiceGrant(("pytorch/pytorch", "pytorch/vision"), ("repos",)))
    assert len(posts()) == 3


def test_a_read_grant_never_shares_a_write_grants_token(github):
    """Write is refused before here today (manifest, grant verification); should it ever be
    granted, a read-only task must not be handed its cached token for the same repos."""
    writer = ServiceGrant(("pytorch/pytorch", "pytorch/vision"), ("issues",), "write")
    github.prepare("aaaaaaaaaaaa", writer)
    github.prepare("bbbbbbbbbbbb", GRANT)
    assert [p[3]["permissions"]["issues"] for p in posts()] == ["write", "read"]
    assert github.header(GRANT) == "Bearer ghs_2"
    assert github.header(writer) == "Bearer ghs_1"


def test_a_token_near_expiry_is_replaced(github):
    FakeGitHub.lifetime = github_app.REFRESH_BEFORE_S - 60
    github.prepare("aaaaaaaaaaaa", GRANT)
    assert github.header(GRANT) == "Bearer ghs_2"  # the cached one was too close to expiry
    FakeGitHub.lifetime = 3600
    assert github.header(GRANT) == "Bearer ghs_3"
    assert github.header(GRANT) == "Bearer ghs_3"


def test_no_app_secret_is_not_configured(tmp_path):
    app = github_app.GitHubApp(str(tmp_path / "missing"), "http://[::1]:9")
    with pytest.raises(gateway.NotConfigured, match="not configured"):
        app.prepare("aaaaaaaaaaaa", GRANT)


def test_an_unreadable_key_is_not_configured(tmp_path):
    (tmp_path / "app-id").write_text(APP_ID)
    (tmp_path / "private-key").write_text("not a key")
    with pytest.raises(gateway.NotConfigured, match="private key"):
        github_app.GitHubApp(str(tmp_path), "http://[::1]:9").prepare("aaaaaaaaaaaa", GRANT)


def test_github_unreachable_is_refused(tmp_path, github):
    unreachable = github_app.GitHubApp(github.app_dir, "http://[::1]:9")
    with pytest.raises(gateway.Refused, match="GitHub unreachable"):
        unreachable.prepare("aaaaaaaaaaaa", GRANT)


def test_the_github_service_is_wired():
    url, credentials = gateway.service_table()["github"]
    assert url == gateway.GITHUB_MCP_URL
    assert isinstance(credentials, github_app.GitHubApp)
    assert credentials.app_dir == github_app.APP_DIR


def test_the_jwt_is_short_lived(github, monkeypatch):
    monkeypatch.setattr(github_app.time, "time", lambda: 1_000_000)
    claims = jwt.decode(
        github._app_jwt(APP_ID, PEM), KEY.public_key(), algorithms=["RS256"], options={"verify_exp": False}
    )
    assert claims == {"iss": APP_ID, "iat": 1_000_000 - 60, "exp": 1_000_000 + 540}


def test_one_grants_slow_mint_does_not_hold_up_another(github):
    FakeGitHub.slow_repos = {"vision"}
    slow = threading.Thread(target=github.header, args=(ServiceGrant(("pytorch/vision",), ("issues",)),))
    slow.start()
    time.sleep(0.2)  # the slow mint is under way
    started = time.monotonic()
    assert github.header(ServiceGrant(("pytorch/pytorch",), ("issues",))).startswith("Bearer ghs_")
    assert time.monotonic() - started < 1.0
    slow.join(timeout=5)


def test_a_failed_refresh_serves_the_held_token(github, capsys):
    FakeGitHub.lifetime = github_app.REFRESH_BEFORE_S - 60  # due for a refresh, still valid
    github.prepare("aaaaaaaaaaaa", GRANT)
    FakeGitHub.refuse = True
    assert github.header(GRANT) == "Bearer ghs_1"
    assert "refresh failed" in capsys.readouterr().out


def test_a_failed_refresh_is_not_retried_on_every_call(github, monkeypatch):
    """During a GitHub outage, calls must not queue behind the mint lock one timeout each."""
    FakeGitHub.lifetime = github_app.REFRESH_BEFORE_S - 60
    github.prepare("aaaaaaaaaaaa", GRANT)
    FakeGitHub.refuse = True
    assert github.header(GRANT) == "Bearer ghs_1"
    assert github.header(GRANT) == "Bearer ghs_1"
    assert len(posts()) == 2  # the first mint and one failed refresh, not one per call
    monkeypatch.setattr(github_app, "RETRY_AFTER_FAILURE_S", 0)
    FakeGitHub.refuse = False
    assert github.header(GRANT) == "Bearer ghs_2"


@pytest.mark.parametrize(
    ("installation", "token_body", "reason"),
    [
        (None, None, "token answer .* was not understood"),  # 201 without token or expiry
        ((200, b"{}"), None, "installation was not understood"),  # no installation id
        ((200, b"not json"), None, "installation was not understood"),
        (None, b"not json", "token answer .* was not understood"),
        ((500, b"<html>oops</html>"), None, "GitHub answered 500"),  # an error that isn't JSON
        ((500, b'["oops"]'), None, "GitHub answered 500"),  # JSON, but not an object
        (None, b'"oops"', "token answer .* was not understood"),
    ],
)
def test_a_github_answer_that_is_not_understood_is_refused(github, installation, token_body, reason):
    FakeGitHub.malformed = installation is None and token_body is None
    FakeGitHub.installation_answer, FakeGitHub.token_body = installation, token_body
    with pytest.raises(gateway.Refused, match=reason):
        github.prepare("aaaaaaaaaaaa", GRANT)


def test_a_failed_refresh_near_expiry_is_refused(github):
    FakeGitHub.lifetime = github_app.MIN_LEFT_S - 5
    github.prepare("aaaaaaaaaaaa", GRANT)
    FakeGitHub.refuse = True
    with pytest.raises(gateway.Refused, match="not accessible"):
        github.header(GRANT)


def test_a_truncated_answer_is_refused(github):
    FakeGitHub.installation_answer, FakeGitHub.short_by = (200, b'{"id": 42}'), 100
    with pytest.raises(gateway.Refused, match="GitHub unreachable"):
        github.prepare("aaaaaaaaaaaa", GRANT)


def test_an_error_answer_that_stalls_is_refused(github, monkeypatch):
    monkeypatch.setattr(github_app, "TIMEOUT_S", 0.5)
    FakeGitHub.installation_answer, FakeGitHub.short_by, FakeGitHub.stall_s = (500, b"{"), 100, 1.5
    with pytest.raises(gateway.Refused, match="GitHub unreachable"):
        github.prepare("aaaaaaaaaaaa", GRANT)


def test_a_refresh_cut_short_serves_the_held_token(github, capsys):
    FakeGitHub.lifetime = github_app.REFRESH_BEFORE_S - 60  # due for a refresh, still valid
    github.prepare("aaaaaaaaaaaa", GRANT)
    FakeGitHub.token_body, FakeGitHub.short_by = b'{"token": "ghs_x"', 100
    assert github.header(GRANT) == "Bearer ghs_1"
    assert "refresh failed" in capsys.readouterr().out
