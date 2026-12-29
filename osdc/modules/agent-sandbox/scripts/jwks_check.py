#!/usr/bin/env python3
"""Check an oidc-jwks document (the refresher's JSON, on stdin) the way the dispatcher reads it.

Prints how long the key set stays acceptable ("<n> min"), or why it is not, with exit 1.
The dispatcher refuses a set older than 24h or more than 300s in the future
(dispatcher/oidc.py); --min-left-seconds also wants the set to outlive what the caller
still has to do with it.

Without --require-pyjwt only the document's shape is checked: the refresher is the only
writer (its Role can patch only this ConfigMap) and it parses every set with PyJWT before
writing it. --require-pyjwt also parses the set with PyJWT, as the dispatcher does, and
wants at least one RSA key with a kid that can verify RS256, the only algorithm the
dispatcher accepts; without PyJWT installed that check fails, so a caller deciding
whether a refresh can be skipped runs the refresh.

Usage: uv run scripts/jwks_check.py [--min-left-seconds N] [--require-pyjwt] < jwks.json
"""

from __future__ import annotations

import argparse
import json
import sys
import time

MAX_AGE_S = 24 * 3600
FUTURE_SKEW_S = 300
DEFAULT_MIN_LEFT_S = 3600


class UnusableKeys(Exception):
    """The key set would not carry the caller; the message says why."""


def _check_pyjwt(jwks: dict) -> None:
    try:
        import jwt
    except ImportError:
        raise UnusableKeys("PyJWT is not installed, so the keys cannot be parsed") from None
    try:
        keyset = jwt.PyJWKSet.from_dict(jwks)
    except (ValueError, KeyError, TypeError, AttributeError, jwt.PyJWTError) as exc:
        raise UnusableKeys(f"keys PyJWT cannot load: {exc}") from None
    if not any(k.key_type == "RSA" and k.key_id and k.algorithm_name == "RS256" for k in keyset.keys):
        raise UnusableKeys("no RSA key with a kid for RS256")


def check(text: str, *, min_left_s: int, require_pyjwt: bool, now: float) -> str:
    """How long the set stays acceptable, or raise UnusableKeys."""
    try:
        doc = json.loads(text)
    except ValueError:
        raise UnusableKeys("not valid JSON") from None
    if not isinstance(doc, dict):
        raise UnusableKeys("not a JSON object")
    fetched = doc.get("fetched_at")
    if isinstance(fetched, bool) or not isinstance(fetched, (int, float)):
        raise UnusableKeys("no fetched_at")
    jwks = doc.get("jwks")
    keys = jwks.get("keys") if isinstance(jwks, dict) else None
    if not isinstance(keys, list) or not keys:
        raise UnusableKeys("no keys")
    age = now - fetched
    if age > MAX_AGE_S:
        raise UnusableKeys(f"{int(age)}s old, past the 24h limit")
    if age < -FUTURE_SKEW_S:
        raise UnusableKeys(f"timestamped {int(-age)}s in the future")
    if MAX_AGE_S - age < min_left_s:
        within = "the hour" if min_left_s == DEFAULT_MIN_LEFT_S else f"{min_left_s}s"
        raise UnusableKeys(f"{int(age)}s old, expiring within {within}")
    if require_pyjwt:
        _check_pyjwt(jwks)
    return f"{int((MAX_AGE_S - age) // 60)} min"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--min-left-seconds", type=int, default=DEFAULT_MIN_LEFT_S)
    parser.add_argument("--require-pyjwt", action="store_true")
    args = parser.parse_args(argv)
    try:
        print(
            check(
                sys.stdin.read(),
                min_left_s=args.min_left_seconds,
                require_pyjwt=args.require_pyjwt,
                now=time.time(),
            )
        )
    except UnusableKeys as exc:
        print(exc)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
