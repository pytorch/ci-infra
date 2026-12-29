"""jwks_check.py: when an oidc-jwks document carries a deploy, and when a refresh is due."""

from __future__ import annotations

import io
import json
import subprocess
import sys
import time
from pathlib import Path

import jwks_check
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt.algorithms import RSAAlgorithm

SCRIPT = Path(__file__).resolve().parent / "jwks_check.py"
NOW = 1_800_000_000.0
HOUR = 3600


@pytest.fixture(scope="module")
def rsa_jwk() -> dict:
    """A real RSA public JWK shaped like GitHub's."""
    public = rsa.generate_private_key(public_exponent=65537, key_size=2048).public_key()
    return {**RSAAlgorithm.to_jwk(public, as_dict=True), "kid": "k1", "use": "sig", "alg": "RS256"}


def doc(keys, age_s: float = HOUR, now: float = NOW) -> str:
    return json.dumps({"fetched_at": now - age_s, "jwks": {"keys": list(keys)}})


def run(text: str, *, min_left_s: int = jwks_check.DEFAULT_MIN_LEFT_S, require_pyjwt: bool = False) -> str:
    return jwks_check.check(text, min_left_s=min_left_s, require_pyjwt=require_pyjwt, now=NOW)


def test_a_fresh_rsa_set_with_a_kid_passes_the_pyjwt_check(rsa_jwk):
    assert run(doc([rsa_jwk]), min_left_s=12 * HOUR, require_pyjwt=True) == "1380 min"


def test_an_rsa_key_without_alg_defaults_to_rs256(rsa_jwk):
    key = {k: v for k, v in rsa_jwk.items() if k != "alg"}
    assert run(doc([key]), require_pyjwt=True) == "1380 min"


def test_one_usable_key_among_unusable_ones_is_enough(rsa_jwk):
    assert run(doc([{"kty": "oct", "k": "c2VjcmV0", "kid": "h"}, rsa_jwk]), require_pyjwt=True) == "1380 min"


def test_the_shape_check_alone_does_not_parse_key_material():
    assert run(doc([{"kty": "RSA", "kid": "k"}])) == "1380 min"


@pytest.mark.parametrize(
    ("keys", "why"),
    [
        ([{}], "keys PyJWT cannot load"),
        ([{"kty": "RSA", "kid": "k"}], "keys PyJWT cannot load"),
        ([1], "keys PyJWT cannot load"),
        ([{"kty": "oct", "k": "c2VjcmV0", "kid": "h"}], "no RSA key with a kid"),
    ],
    ids=["empty-key", "rsa-without-material", "not-an-object", "oct"],
)
def test_keys_the_dispatcher_cannot_use_fail_the_pyjwt_check(keys, why):
    with pytest.raises(jwks_check.UnusableKeys, match=why):
        run(doc(keys), require_pyjwt=True)


@pytest.mark.parametrize(
    "change",
    [
        lambda k: {**k, "kid": ""},
        lambda k: {name: v for name, v in k.items() if name != "kid"},
        lambda k: {**k, "alg": "RS512"},
    ],
    ids=["empty-kid", "no-kid", "rs512"],
)
def test_an_rsa_key_unfit_for_rs256_with_a_kid_fails(rsa_jwk, change):
    with pytest.raises(jwks_check.UnusableKeys, match="no RSA key with a kid for RS256"):
        run(doc([change(rsa_jwk)]), require_pyjwt=True)


def test_without_pyjwt_the_pyjwt_check_fails(rsa_jwk, monkeypatch):
    monkeypatch.setitem(sys.modules, "jwt", None)
    with pytest.raises(jwks_check.UnusableKeys, match="PyJWT is not installed"):
        run(doc([rsa_jwk]), require_pyjwt=True)


@pytest.mark.parametrize(
    ("text", "why"),
    [
        ("{not json", "not valid JSON"),
        ("", "not valid JSON"),
        ("[1]", "not a JSON object"),
        (json.dumps({"jwks": {"keys": [{"kid": "k"}]}}), "no fetched_at"),
        (json.dumps({"fetched_at": True, "jwks": {"keys": [{"kid": "k"}]}}), "no fetched_at"),
        (json.dumps({"fetched_at": NOW, "jwks": []}), "no keys"),
        (doc([]), "no keys"),
        (doc([{"kid": "k"}], age_s=25 * HOUR), "past the 24h limit"),
        (doc([{"kid": "k"}], age_s=-HOUR), "in the future"),
        (doc([{"kid": "k"}], age_s=23.5 * HOUR), "expiring within the hour"),
    ],
    ids=["garbage", "empty", "list", "no-ts", "bool-ts", "jwks-list", "empty-set", "stale", "future", "nearly-stale"],
)
def test_documents_the_dispatcher_refuses(text, why):
    with pytest.raises(jwks_check.UnusableKeys, match=why):
        run(text)


def test_a_small_future_skew_is_accepted():
    assert run(doc([{"kid": "k"}], age_s=-200)) == "1443 min"


def test_the_minimum_left_is_a_parameter(rsa_jwk):
    text = doc([rsa_jwk], age_s=13 * HOUR)
    assert run(text) == "660 min"
    with pytest.raises(jwks_check.UnusableKeys, match="46800s old, expiring within 43200s"):
        run(text, min_left_s=12 * HOUR, require_pyjwt=True)


def test_main_prints_the_time_left_and_exits_zero(rsa_jwk, monkeypatch, capsys):
    monkeypatch.setattr(sys, "stdin", io.StringIO(doc([rsa_jwk], now=time.time())))
    assert jwks_check.main(["--min-left-seconds", "43200", "--require-pyjwt"]) == 0
    assert capsys.readouterr().out.strip() in {"1380 min", "1379 min"}


def test_main_prints_why_and_exits_one(monkeypatch, capsys):
    monkeypatch.setattr(sys, "stdin", io.StringIO("{not json"))
    assert jwks_check.main([]) == 1
    assert capsys.readouterr().out.strip() == "not valid JSON"


def test_the_script_runs_standalone(rsa_jwk):
    """deploy.sh runs it as a script with the document on stdin."""
    stale = doc([rsa_jwk], age_s=13 * HOUR, now=time.time())
    ok = subprocess.run(
        [sys.executable, str(SCRIPT)], input=stale, capture_output=True, text=True, timeout=30, check=False
    )
    assert ok.returncode == 0, ok.stderr
    assert ok.stdout.strip() in {"660 min", "659 min"}
    due = subprocess.run(
        [sys.executable, str(SCRIPT), "--min-left-seconds", "43200", "--require-pyjwt"],
        input=stale,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert due.returncode == 1
    assert "expiring within 43200s" in due.stdout
