#!/usr/bin/env python3
"""Certificate issuer of the Git object cache.

`reconcile` keeps three objects in step: the CA Secret (the only state), the servers' TLS Secret and
the public ConfigMap that client pods mount. Every write is a resourceVersion compare-and-swap, and
an object stamped with a newer CA state than the one read is never written over.

A new CA is trusted everywhere for OVERLAP_S before it signs anything, and the old one stays trusted
for OVERLAP_S after its last leaf was replaced. A run may stop anywhere: the next one resumes from
the CA Secret and from what is really published.
"""

from __future__ import annotations

import argparse
import base64
import json
import logging
import sys
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from cryptography import x509
from cryptography.exceptions import UnsupportedAlgorithm
from goc_certs import (
    DAY_S,
    KeyPair,
    cert_pem,
    dns_names,
    fingerprint,
    issued_by,
    make_ca,
    make_leaf,
    renewal_due,
    validity,
)
from goc_config import NAMESPACE, ConfigError, ServiceConfig
from goc_kube import KubeClient, KubeConflict, KubeError, KubeNotFound

if TYPE_CHECKING:
    from collections.abc import Callable

log = logging.getLogger("git-object-cache")

OVERLAP_S = DAY_S
MAX_ATTEMPTS = 5
HEADLESS_SERVICE = f"git-object-cache-headless.{NAMESPACE}.svc"
MODULE_LABEL = {"osdc.io/module": "git-object-cache"}
VERSION_ANNOTATION = "osdc.io/ca-state-version"
ISSUER_ANNOTATION = "osdc.io/issuer-ca-fingerprint"
# What reading PEM and JSON that is missing or damaged raises.
UNREADABLE = (KeyError, TypeError, ValueError, UnsupportedAlgorithm)


class PkiError(RuntimeError):
    """The certificates cannot be reconciled. The text never holds key material."""


class StaleStateError(PkiError):
    """A published object comes from a newer CA state than the one this run read."""


@dataclass(frozen=True)
class ObjectRef:
    kind: str
    namespace: str
    name: str
    type: str | None = None

    @property
    def collection(self) -> str:
        return f"/api/v1/namespaces/{self.namespace}/{self.kind.lower()}s"

    @property
    def path(self) -> str:
        return f"{self.collection}/{self.name}"

    def skeleton(self) -> dict:
        body = {"apiVersion": "v1", "kind": self.kind, "metadata": {"name": self.name, "namespace": self.namespace}}
        return body | ({"type": self.type} if self.type else {})

    def __str__(self) -> str:
        return f"{self.kind} {self.namespace}/{self.name}"


CA_SECRET = ObjectRef("Secret", NAMESPACE, "git-object-cache-ca", "Opaque")
TLS_SECRET = ObjectRef("Secret", NAMESPACE, "git-object-cache-tls", "kubernetes.io/tls")
PUBLIC_CONFIG = ObjectRef("ConfigMap", "arc-runners", "osdc-git-cache-v1")


@dataclass(frozen=True)
class CaState:
    """What the CA Secret holds. `version` grows whenever the bundle or the signing CA changes."""

    version: int
    active: KeyPair
    next: KeyPair | None = None
    previous: x509.Certificate | None = None
    next_published_at: int | None = None
    leaf_cutover_at: int | None = None

    @property
    def bundle(self) -> bytes:
        certs = [self.active.cert, self.next and self.next.cert, self.previous]
        return b"".join(cert_pem(cert) for cert in certs if cert)

    def to_data(self) -> dict[str, bytes]:
        state = {
            "caStateVersion": self.version,
            "nextBundlePublishedAt": self.next_published_at,
            "leafCutoverAt": self.leaf_cutover_at,
        }
        data = {"state.json": json.dumps(state).encode()}
        for role, pair in (("active", self.active), ("next", self.next)):
            if pair:
                data |= {f"{role}.crt": cert_pem(pair.cert), f"{role}.key": pair.key_pem()}
        if self.previous:
            data["previous.crt"] = cert_pem(self.previous)
        return data

    @classmethod
    def from_data(cls, data: dict[str, bytes]) -> CaState:
        doc = json.loads(data["state.json"])
        version, published, cutover = (doc[key] for key in ("caStateVersion", "nextBundlePublishedAt", "leafCutoverAt"))
        if type(version) is not int or not {type(published), type(cutover)} <= {int, type(None)}:
            raise ValueError("state.json: want integers")
        return cls(
            version=version,
            active=KeyPair.load(data["active.crt"], data["active.key"]),
            next=KeyPair.load(data["next.crt"], data["next.key"]) if {"next.crt", "next.key"} & set(data) else None,
            previous=x509.load_pem_x509_certificate(data["previous.crt"]) if "previous.crt" in data else None,
            next_published_at=published,
            leaf_cutover_at=cutover,
        )


def leaf_names(config: ServiceConfig) -> set[str]:
    """Every DNS name clients and peers reach a replica by."""
    names = {urlsplit(origin).hostname for origin in config.replicas} | {HEADLESS_SERVICE}
    names |= {f"git-object-cache-{index}.{HEADLESS_SERVICE}" for index in range(len(config.replicas))}
    return names | {f"{name}.cluster.local" for name in names}


def _decode(ref: ObjectRef, live: dict | None) -> dict[str, bytes]:
    decode = base64.b64decode if ref.kind == "Secret" else str.encode
    return {key: decode(value) for key, value in ((live or {}).get("data") or {}).items()}


def _metadata(live: dict | None, field: str) -> dict[str, str]:
    """An object's labels or annotations."""
    return (live or {}).get("metadata", {}).get(field) or {}


def _published_version(live: dict | None) -> int:
    """The CA state version stamped on an object, 0 for none."""
    raw = _metadata(live, "annotations").get(VERSION_ANNOTATION, "")
    return int(raw) if raw.isdecimal() else 0


def _holds_bundle(ref: ObjectRef, live: dict | None, key: str, state: CaState) -> bool:
    """Whether a derived object already holds the state's trust bundle. Raises when it is ahead of the state."""
    published = _published_version(live)
    if published > state.version:
        raise StaleStateError(f"{ref} is at caStateVersion {published}, the CA Secret at {state.version}")
    return published == state.version and _decode(ref, live).get(key) == state.bundle


class Issuer:
    def __init__(self, kube: KubeClient, config: ServiceConfig, clock: Callable[[], float] = time.time) -> None:
        self._kube = kube
        self._config = config
        self._clock = clock

    def reconcile(self) -> None:
        """Take every step that is due. Losing a race to another run starts over from fresh state."""
        attempt = 1
        while True:
            try:
                while self._step():
                    pass
                return
            except (KubeConflict, KubeNotFound, StaleStateError) as exc:
                if attempt == MAX_ATTEMPTS:
                    raise
                log.info("starting over from fresh state: %s", exc)
                attempt += 1

    def _step(self) -> bool:
        """Publish what the CA state calls for, or move that state one step. False: nothing was due."""
        live = self._read(CA_SECRET)
        if not _decode(CA_SECRET, live):
            self._create_ca(live)
            return True
        state = self._load(live)
        public, tls = self._read(PUBLIC_CONFIG), self._read(TLS_SECRET)
        clients_trust = _holds_bundle(PUBLIC_CONFIG, public, "ca.pem", state)
        peers_trust = _holds_bundle(TLS_SECRET, tls, "ca.crt", state)
        leaf, problem = self._served_leaf(tls, state)
        cut_over = leaf is not None and issued_by(leaf.cert, state.active.cert)
        moved = self._restart_overlap(state, clients_trust and peers_trust, cut_over)
        if moved is None:
            self._publish_bundle(public, state)
            self._publish_leaf(tls, state, leaf, problem)
            moved = self._advance(state)
        if moved is None:
            return False
        after, action = moved
        self._write(CA_SECRET, live, after.to_data(), {})
        log.info("%s (caStateVersion %d)", action, after.version)
        return True

    def _create_ca(self, live: dict | None) -> None:
        # The count goes on above what is already published, or that would look newer than the new CA.
        version = 1 + max(_published_version(self._read(ref)) for ref in (PUBLIC_CONFIG, TLS_SECRET))
        self._write(CA_SECRET, live, CaState(version, make_ca(self._clock())).to_data(), {})
        log.info("created the CA (caStateVersion %d)", version)

    def _load(self, live: dict) -> CaState:
        try:
            state = CaState.from_data(_decode(CA_SECRET, live))
        except UNREADABLE as exc:
            # Unchained: a parser's error may quote what it could not read.
            raise PkiError(f"{CA_SECRET} is damaged ({type(exc).__name__}): restore it") from None
        if self._clock() >= validity(state.active.cert)[1]:
            raise PkiError(f"{CA_SECRET}: the active CA has expired: delete it and redeploy for a new one")
        return state

    def _served_leaf(self, tls: dict | None, state: CaState) -> tuple[KeyPair | None, str | None]:
        """The leaf being served, None when unusable, and why it must be replaced, None when it must not."""
        data = _decode(TLS_SECRET, tls)
        try:
            leaf = KeyPair.load(data["tls.crt"], data["tls.key"])
        except UNREADABLE as exc:
            return None, f"no usable leaf ({type(exc).__name__})"
        if not issued_by(leaf.cert, state.active.cert):
            return leaf, "the active CA did not issue it"
        if dns_names(leaf.cert) != leaf_names(self._config):
            return leaf, "the DNS names changed"
        return leaf, "renewal is due" if renewal_due(leaf.cert, self._clock()) else None

    def _restart_overlap(self, state: CaState, trusted: bool, cut_over: bool) -> tuple[CaState, str] | None:
        """Forget an overlap whose start no longer holds.

        This is written before the objects are repaired: a run that repaired them and stopped would
        otherwise leave the old start time to count for the repaired ones.
        """
        if state.next_published_at is not None and not trusted:
            return replace(state, next_published_at=None), "the next CA is not published any more"
        if state.leaf_cutover_at is not None and not cut_over:
            return replace(state, leaf_cutover_at=None), "the served leaf is not from the active CA any more"
        return None

    def _advance(self, state: CaState) -> tuple[CaState, str] | None:
        """The step that is due once everything `state` calls for is published: the state after it, and its name."""
        now = int(self._clock())
        if state.next:
            if state.next_published_at is None:
                return replace(state, next_published_at=now), "the next CA is published, its overlap starts"
            if now - state.next_published_at >= OVERLAP_S:
                promoted = CaState(state.version + 1, active=state.next, previous=state.active.cert)
                return promoted, "promoted the next CA"
        elif state.previous:
            if state.leaf_cutover_at is None:
                return replace(state, leaf_cutover_at=now), "the leaf moved to the new CA, the last overlap starts"
            if now - state.leaf_cutover_at >= OVERLAP_S:
                return CaState(state.version + 1, active=state.active), "dropped the previous CA"
        elif renewal_due(state.active.cert, now):
            return CaState(state.version + 1, active=state.active, next=make_ca(now)), "staged the next CA"
        return None

    def _publish_bundle(self, live: dict | None, state: CaState) -> None:
        """Publish what client pods mount."""
        config = json.dumps(self._config.public_config(), indent=2) + "\n"
        data = {"ca.pem": state.bundle, "config.json": config.encode()}
        if any(b"PRIVATE KEY" in value for value in data.values()):
            raise PkiError(f"refusing to write a private key to {PUBLIC_CONFIG}")
        self._publish(PUBLIC_CONFIG, live, data, {VERSION_ANNOTATION: str(state.version)})

    def _publish_leaf(self, live: dict | None, state: CaState, leaf: KeyPair | None, problem: str | None) -> None:
        """Publish the servers' certificate, and the bundle they check each other with."""
        if problem:
            log.info("issuing a new leaf: %s", problem)
            leaf = make_leaf(state.active, leaf_names(self._config), self._clock())
        data = {"tls.crt": cert_pem(leaf.cert), "tls.key": leaf.key_pem(), "ca.crt": state.bundle}
        annotations = {VERSION_ANNOTATION: str(state.version), ISSUER_ANNOTATION: fingerprint(state.active.cert)}
        self._publish(TLS_SECRET, live, data, annotations)

    def _read(self, ref: ObjectRef) -> dict | None:
        try:
            return self._kube.request("GET", ref.path)
        except KubeNotFound:
            return None

    def _publish(self, ref: ObjectRef, live: dict | None, data: dict[str, bytes], annotations: dict[str, str]) -> None:
        """Write a derived object unless it already is as wanted."""
        labels_live = MODULE_LABEL.items() <= _metadata(live, "labels").items()
        annotations_live = annotations.items() <= _metadata(live, "annotations").items()
        if _decode(ref, live) == data and labels_live and annotations_live:
            return
        self._write(ref, live, data, annotations)
        log.info("published %s (caStateVersion %s)", ref, annotations[VERSION_ANNOTATION])

    def _write(self, ref: ObjectRef, live: dict | None, data: dict[str, bytes], annotations: dict[str, str]) -> None:
        """Create the object, or replace it only while it still is what `live` read."""
        encode = (lambda value: base64.b64encode(value).decode()) if ref.kind == "Secret" else bytes.decode
        base = live or ref.skeleton()
        body = base | {
            "metadata": base["metadata"]
            | {
                "labels": _metadata(live, "labels") | MODULE_LABEL,
                "annotations": _metadata(live, "annotations") | annotations,
            },
            "data": {key: encode(value) for key, value in data.items()},
        }
        if live:
            self._kube.request("PUT", ref.path, body)
        else:
            self._kube.request("POST", ref.collection, body)


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Certificate issuer of the Git object cache.")
    parser.add_argument("command", choices=("reconcile",))
    parser.add_argument("--service-config", type=Path, required=True)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        config = ServiceConfig.from_json(args.service_config.read_text())
        Issuer(KubeClient.in_cluster(), config).reconcile()
    except (ConfigError, KubeError, OSError, PkiError):
        log.exception("reconcile failed")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
