"""Tests of the certificate issuer (goc_pki.py, goc_certs.py)."""

from __future__ import annotations

import base64
import contextlib
import copy
import dataclasses
import itertools
import json
import socket
import ssl
import threading
import time
from datetime import UTC, datetime, timedelta

import goc_pki
import pytest
from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID
from goc_certs import KeyPair, cert_pem, dns_names, make_ca, make_leaf, renewal_due, validity
from goc_config import Root, ServiceConfig, replica_origins
from goc_kube import KubeClient, KubeConflict, KubeError, KubeNotFound
from goc_pki import CA_SECRET, OVERLAP_S, PUBLIC_CONFIG, TLS_SECRET, VERSION_ANNOTATION, Issuer, PkiError

HOUR = 3600
DAY = 24 * HOUR
START = 1_800_000_000
HOST = "git-a.git-object-cache.svc"
REFS = {ref.path: ref for ref in (CA_SECRET, TLS_SECRET, PUBLIC_CONFIG)}


class Crash(Exception):
    """The issuer's pod dies here."""


class Clock:
    def __init__(self, now: float = START) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class FakeKube:
    """The API server's objects, with resourceVersion checks on every write.

    They start empty, as deploy.sh creates them, and like the issuer's Role it takes no create.

    before_write and after_write are called with the write's number, counted from 1.
    """

    def __init__(self, clock: Clock) -> None:
        self.clock = clock
        self.objects: dict[str, dict] = {}
        self.writes: list[str] = []
        self.bundles: list[tuple[float, bytes]] = []
        self.peer_bundles: list[tuple[float, bytes]] = []
        self.leaves: list[tuple[float, x509.Certificate]] = []
        self.before_write = self.after_write = lambda number: None
        self._versions = itertools.count(1)
        for ref in REFS.values():
            self.create_empty(ref)

    def create_empty(self, ref: goc_pki.ObjectRef) -> None:
        metadata = {"name": ref.name, "namespace": ref.namespace, "labels": {"osdc.io/module": "git-object-cache"}}
        body = {"apiVersion": "v1", "kind": ref.kind, "metadata": metadata}
        self.store(ref.path, body | ({"type": "Opaque"} if ref.kind == "Secret" else {}))

    def request(self, method: str, path: str, body: dict | None = None) -> dict:
        if method == "GET":
            if path not in self.objects:
                raise KubeNotFound(f"GET {path}", 404)
            return copy.deepcopy(self.objects[path])
        if method != "PUT":
            raise KubeError(f"{method} {path}: HTTP 403 Forbidden", 403)
        self.before_write(len(self.writes) + 1)
        body = json.loads(json.dumps(body))
        if path not in self.objects:
            raise KubeNotFound(f"PUT {path}", 404)
        if self.objects[path]["metadata"]["resourceVersion"] != body["metadata"]["resourceVersion"]:
            raise KubeConflict(f"PUT {path}", 409)
        assert self.objects[path].get("type") == body.get("type")
        assert goc_pki._published_version(self.objects[path]) <= goc_pki._published_version(body)
        assert body["kind"] == REFS[path].kind
        assert body["apiVersion"] == "v1"
        self.store(path, body)
        self.writes.append(path)
        self._record(path)
        self.after_write(len(self.writes))
        return copy.deepcopy(body)

    def store(self, path: str, body: dict) -> None:
        """Write as another client of the API would, checks aside."""
        body["metadata"]["resourceVersion"] = str(next(self._versions))
        self.objects[path] = body

    def edit(self, ref: goc_pki.ObjectRef, data: dict[str, bytes | None], version: str | None = None) -> None:
        body = copy.deepcopy(self.objects[ref.path])
        for key, value in data.items():
            if value is None:
                del body["data"][key]
            else:
                body["data"][key] = base64.b64encode(value).decode() if ref.kind == "Secret" else value.decode()
        if version is not None:
            body["metadata"]["annotations"][VERSION_ANNOTATION] = version
        self.store(ref.path, body)

    def data(self, ref: goc_pki.ObjectRef) -> dict[str, bytes]:
        return goc_pki._decode(ref, self.objects[ref.path])

    def state(self) -> dict:
        return json.loads(self.data(CA_SECRET)["state.json"])

    def version(self, ref: goc_pki.ObjectRef) -> int:
        return int(self.objects[ref.path]["metadata"]["annotations"][VERSION_ANNOTATION])

    def leaf(self) -> x509.Certificate:
        return x509.load_pem_x509_certificate(self.data(TLS_SECRET)["tls.crt"])

    def _record(self, path: str) -> None:
        if path == PUBLIC_CONFIG.path:
            self.bundles.append((self.clock(), self.data(PUBLIC_CONFIG)["ca.pem"]))
        if path == TLS_SECRET.path:
            self.leaves.append((self.clock(), self.leaf()))
            self.peer_bundles.append((self.clock(), self.data(TLS_SECRET)["ca.crt"]))

    def check_trust(self) -> None:
        """Every bundle in use during the last overlap verifies every leaf in use during it."""
        since = self.clock() - OVERLAP_S + 1
        for bundle in _in_use(self.bundles, since) + _in_use(self.peer_bundles, since):
            for leaf in _in_use(self.leaves, since):
                verify(leaf, bundle, self.clock())


def _in_use(history: list[tuple[float, object]], since: float) -> list:
    """What was published at `since` or later, and what still was in place at `since`."""
    newer = [item for at, item in history if at > since]
    older = [item for at, item in history if at <= since]
    return older[-1:] + newer


class VerificationError(Exception):
    """The bundle does not vouch for the leaf."""


def verify(leaf: x509.Certificate, bundle: bytes, now: float) -> None:
    """Check the chain at a given time, which ssl cannot do."""
    start, end = validity(leaf)
    if not start <= now < end or HOST not in dns_names(leaf):
        raise VerificationError("the leaf is not valid now, or not for the host")
    for block in _blocks(bundle):
        root = x509.load_pem_x509_certificate(f"{block}-----END CERTIFICATE-----\n".encode())
        start, end = validity(root)
        if root.subject == leaf.issuer and start <= now < end:
            try:
                root.public_key().verify(leaf.signature, leaf.tbs_certificate_bytes, ec.ECDSA(hashes.SHA256()))
            except InvalidSignature as exc:
                raise VerificationError("the root did not sign the leaf") from exc
            return
    raise VerificationError("no valid root issued the leaf")


def _blocks(bundle: bytes) -> list[str]:
    *blocks, rest = bundle.decode().split("-----END CERTIFICATE-----\n")
    assert rest == ""
    return blocks


def make_config(replicas: int = 2, **changes) -> ServiceConfig:
    config = ServiceConfig(roots=(Root("pt", "pytorch/pytorch"),), replicas=replica_origins(replicas))
    return dataclasses.replace(config, **changes)


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def kube(clock) -> FakeKube:
    return FakeKube(clock)


@pytest.fixture
def issuer(kube, clock) -> Issuer:
    return Issuer(kube, make_config(), clock)


def run(issuer: Issuer, kube: FakeKube) -> list[str]:
    """One reconcile. Returns the objects it wrote."""
    before = len(kube.writes)
    issuer.reconcile()
    kube.check_trust()
    return kube.writes[before:]


def age(issuer: Issuer, kube: FakeKube, clock: Clock, seconds: float) -> None:
    """Let time pass with runs often enough to keep the leaf renewed, but none at the end."""
    end = clock.now + seconds
    while clock.now + 10 * DAY < end:
        clock.now += 10 * DAY
        run(issuer, kube)
    clock.now = end


def to_staged(issuer, kube, clock) -> None:
    run(issuer, kube)
    age(issuer, kube, clock, 90 * DAY)
    run(issuer, kube)
    assert kube.state() == {"caStateVersion": 2, "nextBundlePublishedAt": clock.now, "leafCutoverAt": None}


def to_promoted(issuer, kube, clock) -> None:
    to_staged(issuer, kube, clock)
    clock.now += OVERLAP_S
    run(issuer, kube)
    assert kube.state() == {"caStateVersion": 3, "nextBundlePublishedAt": None, "leafCutoverAt": clock.now}


def test_first_run_fills_everything_and_the_second_writes_nothing(issuer, kube, clock):
    assert run(issuer, kube) == [CA_SECRET.path, PUBLIC_CONFIG.path, TLS_SECRET.path]
    assert set(kube.data(CA_SECRET)) == {"state.json", "active.crt", "active.key"}
    assert set(kube.data(TLS_SECRET)) == {"tls.crt", "tls.key", "ca.crt"}
    assert kube.objects[CA_SECRET.path]["type"] == "Opaque"
    assert kube.objects[TLS_SECRET.path]["type"] == "Opaque"
    assert "type" not in kube.objects[PUBLIC_CONFIG.path]
    for body in kube.objects.values():
        assert body["metadata"]["labels"] == {"osdc.io/module": "git-object-cache"}
    active = x509.load_pem_x509_certificate(kube.data(CA_SECRET)["active.crt"])
    annotations = kube.objects[TLS_SECRET.path]["metadata"]["annotations"]
    assert annotations == {VERSION_ANNOTATION: "1", goc_pki.ISSUER_ANNOTATION: goc_pki.fingerprint(active)}
    assert kube.version(PUBLIC_CONFIG) == 1

    assert run(issuer, kube) == []
    clock.now += 14 * DAY
    assert run(issuer, kube) == []


def test_public_config_map_is_certificates_and_the_shared_config_only(issuer, kube, clock):
    to_staged(issuer, kube, clock)
    data = kube.data(PUBLIC_CONFIG)
    assert set(data) == {"ca.pem", "config.json"}
    assert json.loads(data["config.json"]) == make_config().public_config()
    assert len(_blocks(data["ca.pem"])) == 2
    assert all(block.startswith("-----BEGIN CERTIFICATE-----") for block in _blocks(data["ca.pem"]))
    assert b"PRIVATE KEY" not in b"".join(data.values())


def test_a_private_key_never_reaches_the_public_config_map(kube, clock):
    config = make_config(roots=(Root("pt", "pytorch/pytorch"),))

    class Leaky(ServiceConfig):
        def public_config(self) -> dict:
            return {"oops": "-----BEGIN PRIVATE KEY-----"}

    leaky = Leaky(config.roots, config.replicas)
    with pytest.raises(PkiError, match="refusing to write a private key"):
        Issuer(kube, leaky, clock).reconcile()
    assert "data" not in kube.objects[PUBLIC_CONFIG.path]


def test_labels_of_others_are_kept(issuer, kube):
    for body in kube.objects.values():
        body["metadata"]["labels"] = {"kept": "yes"}
    run(issuer, kube)
    assert run(issuer, kube) == []
    for body in kube.objects.values():
        assert body["metadata"]["labels"] == {"kept": "yes", "osdc.io/module": "git-object-cache"}


@pytest.mark.parametrize("ref", REFS.values(), ids=str)
@pytest.mark.parametrize("issued", [False, True])
def test_a_missing_object_is_an_error_that_asks_for_a_deploy(issuer, kube, ref, issued):
    if issued:
        run(issuer, kube)
    del kube.objects[ref.path]
    before = copy.deepcopy(kube.objects)
    with pytest.raises(PkiError, match=f"{ref} is missing: deploy"):
        issuer.reconcile()
    assert kube.objects == before


def test_an_object_deleted_during_a_run_is_an_error_that_names_it(issuer, kube):
    kube.before_write = lambda number: kube.objects.pop(TLS_SECRET.path, None)
    with pytest.raises(PkiError, match=f"{TLS_SECRET} is missing: deploy"):
        issuer.reconcile()


def test_ca_certificate_profile():
    pair = make_ca(START)
    ext = {type(e.value): e for e in pair.cert.extensions}
    assert validity(pair.cert) == (START - 300, START + 180 * DAY)
    assert ext[x509.BasicConstraints].critical
    assert ext[x509.BasicConstraints].value == x509.BasicConstraints(ca=True, path_length=0)
    usage = ext[x509.KeyUsage].value
    assert (usage.key_cert_sign, usage.crl_sign, usage.digital_signature) == (True, True, False)
    assert ext[x509.AuthorityKeyIdentifier].value.key_identifier == ext[x509.SubjectKeyIdentifier].value.digest
    assert isinstance(pair.key.curve, ec.SECP256R1)
    assert make_ca(START).cert.subject != pair.cert.subject


def test_leaf_certificate_profile(issuer, kube):
    run(issuer, kube)
    leaf = kube.leaf()
    ext = {type(e.value): e for e in leaf.extensions}
    ca = x509.load_pem_x509_certificate(kube.data(CA_SECRET)["active.crt"])
    ca_id = ca.extensions.get_extension_for_class(x509.SubjectKeyIdentifier).value.digest
    assert validity(leaf) == (START - 300, START + 30 * DAY)
    assert list(ext[x509.ExtendedKeyUsage].value) == [ExtendedKeyUsageOID.SERVER_AUTH]
    assert ext[x509.BasicConstraints].value.ca is False
    assert ext[x509.KeyUsage].value.digital_signature
    assert not ext[x509.KeyUsage].value.key_cert_sign
    assert ext[x509.AuthorityKeyIdentifier].value.key_identifier == ca_id
    short = {
        "git-a.git-object-cache.svc",
        "git-b.git-object-cache.svc",
        "git-object-cache-headless.git-object-cache.svc",
        "git-object-cache-0.git-object-cache-headless.git-object-cache.svc",
        "git-object-cache-1.git-object-cache-headless.git-object-cache.svc",
    }
    assert dns_names(leaf) == short | {f"{name}.cluster.local" for name in short}


def test_leaf_never_outlives_its_ca():
    ca = make_ca(START)
    leaf = make_leaf(ca, [HOST], START + 170 * DAY)
    assert validity(leaf.cert)[1] == validity(ca.cert)[1]


def test_leaf_is_renewed_at_half_life(issuer, kube, clock):
    run(issuer, kube)
    first = kube.leaf()
    clock.now += 15 * DAY - 301
    assert run(issuer, kube) == []
    clock.now += 301
    assert run(issuer, kube) == [TLS_SECRET.path]
    assert kube.leaf().serial_number != first.serial_number
    assert not renewal_due(kube.leaf(), clock.now)
    assert kube.state()["caStateVersion"] == 1


def test_replica_count_change_publishes_config_and_leaf_at_once(issuer, kube, clock):
    run(issuer, kube)
    grown = Issuer(kube, make_config(3), clock)
    assert run(grown, kube) == [PUBLIC_CONFIG.path, TLS_SECRET.path]
    assert json.loads(kube.data(PUBLIC_CONFIG)["config.json"])["replicas"] == list(replica_origins(3))
    assert "git-c.git-object-cache.svc" in dns_names(kube.leaf())
    assert "git-object-cache-2.git-object-cache-headless.git-object-cache.svc" in dns_names(kube.leaf())
    assert run(grown, kube) == []


def test_root_change_during_an_overlap_does_not_restart_it(issuer, kube, clock):
    to_staged(issuer, kube, clock)
    clock.now += HOUR
    changed = Issuer(kube, make_config(roots=(Root("et", "pytorch/executorch"),)), clock)
    assert run(changed, kube) == [PUBLIC_CONFIG.path]
    clock.now += OVERLAP_S - HOUR
    run(changed, kube)
    assert kube.state()["caStateVersion"] == 3


def test_full_rotation(issuer, kube, clock):
    run(issuer, kube)
    old = kube.data(CA_SECRET)["active.crt"]
    age(issuer, kube, clock, 90 * DAY - 301)
    run(issuer, kube)
    assert kube.state()["caStateVersion"] == 1

    clock.now += 301
    run(issuer, kube)
    new = kube.data(CA_SECRET)["next.crt"]
    assert kube.data(PUBLIC_CONFIG)["ca.pem"] == kube.data(TLS_SECRET)["ca.crt"] == old + new
    verify(kube.leaf(), old, clock.now)

    clock.now += OVERLAP_S - 1
    assert run(issuer, kube) == []
    clock.now += 1
    run(issuer, kube)
    assert kube.data(PUBLIC_CONFIG)["ca.pem"] == kube.data(TLS_SECRET)["ca.crt"] == new + old
    verify(kube.leaf(), new, clock.now)
    with pytest.raises(VerificationError):
        verify(kube.leaf(), old, clock.now)
    assert set(kube.data(CA_SECRET)) == {"state.json", "active.crt", "active.key", "previous.crt"}

    clock.now += OVERLAP_S - 1
    assert run(issuer, kube) == []
    clock.now += 1
    run(issuer, kube)
    assert kube.data(PUBLIC_CONFIG)["ca.pem"] == kube.data(TLS_SECRET)["ca.crt"] == new
    assert kube.state() == {"caStateVersion": 4, "nextBundlePublishedAt": None, "leafCutoverAt": None}
    assert run(issuer, kube) == []


def rotate(kube: FakeKube, clock: Clock, clobber: bool) -> None:
    """Rotate the CA with a run every 6 h, each rerun a while after a crash."""
    issuer = Issuer(kube, make_config(), clock)

    def run_through_crashes() -> None:
        while True:
            try:
                run(issuer, kube)
                return
            except Crash:
                kube.check_trust()
                clock.now += HOUR

    for _ in range(9):
        run_through_crashes()
        clock.now += 10 * DAY
    for turn in range(16):
        run_through_crashes()
        if clobber and turn == 2:
            kube.edit(PUBLIC_CONFIG, {"ca.pem": kube.data(CA_SECRET)["active.crt"]})
            kube.bundles[:] = [(clock.now, kube.data(PUBLIC_CONFIG)["ca.pem"])]
        clock.now += 6 * HOUR
    assert kube.state()["caStateVersion"] == 4


def count_writes(clobber: bool) -> int:
    clock = Clock()
    kube = FakeKube(clock)
    rotate(kube, clock, clobber)
    return len(kube.writes)


# Writes of an undisturbed rotation; test_crash_points_cover_every_write keeps them true.
WRITES = {False: 18, True: 21}


@pytest.mark.parametrize("clobber", [False, True])
def test_crash_points_cover_every_write(clobber):
    assert count_writes(clobber) == WRITES[clobber]


@pytest.mark.parametrize("moment", ["before", "after"])
@pytest.mark.parametrize(
    ("clobber", "at"), [(clobber, at) for clobber, count in WRITES.items() for at in range(1, count + 1)]
)
def test_rotation_survives_a_crash_at_every_write(kube, clock, clobber, at, moment):
    crashed = []

    def crash(number: int) -> None:
        if number == at and not crashed:
            crashed.append(number)
            raise Crash

    setattr(kube, f"{moment}_write", crash)
    rotate(kube, clock, clobber)
    assert crashed == [at]


def test_clobbered_bundle_restarts_the_overlap(issuer, kube, clock):
    to_staged(issuer, kube, clock)
    both = kube.data(PUBLIC_CONFIG)["ca.pem"]
    clock.now += OVERLAP_S
    kube.edit(PUBLIC_CONFIG, {"ca.pem": kube.data(CA_SECRET)["active.crt"]})
    run(issuer, kube)
    assert kube.data(PUBLIC_CONFIG)["ca.pem"] == both
    assert kube.state() == {"caStateVersion": 2, "nextBundlePublishedAt": clock.now, "leafCutoverAt": None}
    clock.now += OVERLAP_S - 1
    assert run(issuer, kube) == []
    clock.now += 1
    run(issuer, kube)
    assert kube.state()["caStateVersion"] == 3


@pytest.mark.parametrize("ref", [PUBLIC_CONFIG, TLS_SECRET])
@pytest.mark.parametrize("stamp", ["1", "", "x"])
def test_an_older_or_missing_version_stamp_restarts_the_overlap(issuer, kube, clock, ref, stamp):
    to_staged(issuer, kube, clock)
    clock.now += OVERLAP_S
    kube.edit(ref, {}, version=stamp)
    run(issuer, kube)
    assert kube.version(ref) == 2
    assert kube.state()["nextBundlePublishedAt"] == clock.now


def test_objects_created_again_are_filled_and_restart_the_overlap(issuer, kube, clock):
    to_staged(issuer, kube, clock)
    clock.now += OVERLAP_S
    for ref in (PUBLIC_CONFIG, TLS_SECRET):
        kube.create_empty(ref)
    run(issuer, kube)
    assert kube.state() == {"caStateVersion": 2, "nextBundlePublishedAt": clock.now, "leafCutoverAt": None}


def test_an_old_leaf_put_back_restarts_the_last_overlap(issuer, kube, clock):
    to_staged(issuer, kube, clock)
    old = kube.data(TLS_SECRET)
    clock.now += OVERLAP_S
    run(issuer, kube)
    clock.now += OVERLAP_S
    kube.edit(TLS_SECRET, {"tls.crt": old["tls.crt"], "tls.key": old["tls.key"]})
    run(issuer, kube)
    assert kube.state() == {"caStateVersion": 3, "nextBundlePublishedAt": None, "leafCutoverAt": clock.now}
    verify(kube.leaf(), kube.data(CA_SECRET)["active.crt"], clock.now)


@pytest.mark.parametrize(
    "broken", [{"tls.crt": b"junk"}, {"tls.key": b"junk"}, {"tls.crt": b"", "tls.key": b""}, {"tls.key": None}]
)
def test_an_unusable_leaf_is_replaced(issuer, kube, broken):
    run(issuer, kube)
    kube.edit(TLS_SECRET, broken)
    assert run(issuer, kube) == [TLS_SECRET.path]
    data = kube.data(TLS_SECRET)
    KeyPair.load(data["tls.crt"], data["tls.key"])


def test_a_leaf_without_names_is_replaced(issuer, kube, clock):
    run(issuer, kube)
    data = kube.data(CA_SECRET)
    active = KeyPair.load(data["active.crt"], data["active.key"])
    builder = x509.CertificateBuilder().subject_name(x509.Name([])).issuer_name(active.cert.subject)
    builder = builder.public_key(active.key.public_key()).serial_number(1)
    moment = datetime.fromtimestamp(clock.now, UTC)
    builder = builder.not_valid_before(moment).not_valid_after(moment + timedelta(days=30))
    bare = builder.sign(active.key, active.cert.signature_hash_algorithm)
    kube.edit(TLS_SECRET, {"tls.crt": cert_pem(bare), "tls.key": active.key_pem()})
    run(issuer, kube)
    assert HOST in dns_names(kube.leaf())


class PausingKube:
    """The API as a slow run sees it: `meanwhile` happens just before its `at`-th request."""

    def __init__(self, kube: FakeKube, at: int, meanwhile) -> None:
        self.kube, self.at, self.meanwhile, self.count = kube, at, meanwhile, 0

    def request(self, method: str, path: str, body: dict | None = None) -> dict:
        self.count += 1
        if self.count == self.at:
            self.meanwhile()
        return self.kube.request(method, path, body)


def to_rotation_due(issuer, kube, clock) -> None:
    run(issuer, kube)
    age(issuer, kube, clock, 90 * DAY)


def to_promotion_due(issuer, kube, clock) -> None:
    to_staged(issuer, kube, clock)
    clock.now += OVERLAP_S


def to_retirement_due(issuer, kube, clock) -> None:
    to_promoted(issuer, kube, clock)
    clock.now += OVERLAP_S


@pytest.mark.parametrize("steps", [1, 2, 3])
@pytest.mark.parametrize("prepare", [None, to_rotation_due, to_promotion_due, to_retirement_due])
def test_a_stale_run_never_undoes_a_newer_one(prepare, steps):
    """Run A stops before each of its requests in turn while run B takes `steps` rotation steps."""
    for at in itertools.count(1):
        clock = Clock()
        kube = FakeKube(clock)
        other = Issuer(kube, make_config(), clock)
        if prepare:
            prepare(other, kube, clock)
        seen: dict[str, int] = {}

        def meanwhile(kube=kube, clock=clock, other=other, seen=seen) -> None:
            for step in range(steps):
                run(other, kube)
                if step < steps - 1:
                    rotating = kube.state()["caStateVersion"] in (2, 3)
                    age(other, kube, clock, OVERLAP_S if rotating else 90 * DAY)
            seen.update({ref.path: kube.version(ref) for ref in (PUBLIC_CONFIG, TLS_SECRET)})

        slow = PausingKube(kube, at, meanwhile)
        kube.after_write = lambda number, kube=kube: kube.check_trust()
        run(Issuer(slow, make_config(), clock), kube)
        if slow.count < at:
            assert at > 7
            return
        assert all(kube.version(REFS[path]) >= version for path, version in seen.items())
        versions = {kube.version(PUBLIC_CONFIG), kube.version(TLS_SECRET), kube.state()["caStateVersion"]}
        assert len(versions) == 1
        assert run(other, kube) == []


@pytest.mark.parametrize("ref", [PUBLIC_CONFIG, TLS_SECRET])
def test_a_ca_secret_behind_what_is_published_is_an_error(issuer, kube, clock, ref):
    run(issuer, kube)
    kube.edit(ref, {}, version="7")
    before = copy.deepcopy(kube.objects)
    with pytest.raises(goc_pki.StaleStateError, match="caStateVersion 7, the CA Secret at 1"):
        issuer.reconcile()
    assert kube.objects == before


def test_an_empty_ca_secret_gets_a_ca_above_the_published_version(issuer, kube, clock):
    to_promoted(issuer, kube, clock)
    kube.create_empty(CA_SECRET)
    issuer.reconcile()
    assert kube.state()["caStateVersion"] == kube.version(PUBLIC_CONFIG) == kube.version(TLS_SECRET) == 4
    verify(kube.leaf(), kube.data(PUBLIC_CONFIG)["ca.pem"], clock.now)


@pytest.mark.parametrize(("conflicts", "fails"), [(goc_pki.MAX_ATTEMPTS - 1, False), (goc_pki.MAX_ATTEMPTS, True)])
def test_conflicts_are_retried_a_bounded_number_of_times(issuer, kube, conflicts, fails):
    left = [KubeConflict("PUT", 409)] * conflicts

    def conflict(number: int) -> None:
        if left:
            raise left.pop()

    kube.before_write = conflict
    if fails:
        with pytest.raises(KubeConflict):
            issuer.reconcile()
    else:
        run(issuer, kube)
        assert run(issuer, kube) == []


@pytest.mark.parametrize(
    "damage",
    [
        {"active.crt": b"junk"},
        {"active.key": b"-----BEGIN PRIVATE KEY-----\nc2VjcmV0\n-----END PRIVATE KEY-----\n"},
        {"active.key": None},
        {"active.key": make_ca(START).key_pem()},
        {"next.crt": cert_pem(make_ca(START).cert)},
        {"next.key": make_ca(START).key_pem()},
        {"previous.crt": b"junk"},
        {"state.json": b"{"},
        {"state.json": b"[]"},
        {"state.json": b"{}"},
        {"state.json": None},
        {"state.json": b'{"caStateVersion": "1", "nextBundlePublishedAt": null, "leafCutoverAt": null}'},
        {"state.json": b'{"caStateVersion": 1, "nextBundlePublishedAt": "x", "leafCutoverAt": null}'},
    ],
)
def test_a_damaged_ca_secret_is_refused(issuer, kube, damage, caplog):
    run(issuer, kube)
    kube.edit(CA_SECRET, damage)
    before = copy.deepcopy(kube.objects)
    with pytest.raises(PkiError, match="is damaged") as caught:
        issuer.reconcile()
    assert kube.objects == before
    assert "PRIVATE" not in str(caught.value) + caplog.text
    assert caught.value.__cause__ is None


def test_an_expired_ca_is_refused(issuer, kube, clock):
    run(issuer, kube)
    clock.now += 180 * DAY
    before = copy.deepcopy(kube.objects)
    with pytest.raises(PkiError, match="has expired"):
        issuer.reconcile()
    assert kube.objects == before


def test_nothing_secret_is_logged_or_shown(issuer, kube, clock, caplog):
    caplog.set_level("DEBUG")
    to_promoted(issuer, kube, clock)
    state = goc_pki.CaState.from_data(kube.data(CA_SECRET))
    shown = caplog.text + repr(state)
    keys = [value for ref in (CA_SECRET, TLS_SECRET) for key, value in kube.data(ref).items() if key.endswith(".key")]
    assert keys
    for key in keys:
        assert not any(line in shown for line in key.decode().splitlines() if line)
    assert "promoted the next CA (caStateVersion 3)" in caplog.text


def handshake(tmp_path, tls: dict[str, bytes], bundle: bytes, family=socket.AF_INET, address="127.0.0.1") -> dict:
    """The peer certificate a client that trusts `bundle` gets from a server with the TLS Secret `tls`."""
    (tmp_path / "chain.pem").write_bytes(tls["tls.crt"] + tls["tls.key"])
    (tmp_path / "ca.pem").write_bytes(bundle)
    server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server.load_cert_chain(tmp_path / "chain.pem")
    client = ssl.create_default_context(cafile=tmp_path / "ca.pem")
    client.verify_flags |= ssl.VERIFY_X509_STRICT
    with socket.create_server((address, 0), family=family) as listener:

        def serve() -> None:
            conn, _ = listener.accept()
            with conn, contextlib.suppress(OSError), server.wrap_socket(conn, server_side=True) as stream:
                stream.recv(1)

        thread = threading.Thread(target=serve)
        thread.start()
        try:
            with (
                socket.create_connection(listener.getsockname()[:2], timeout=5) as raw,
                client.wrap_socket(raw, server_hostname=HOST) as stream,
            ):
                stream.sendall(b"x")
                return stream.getpeercert()
        finally:
            thread.join(5)


@pytest.mark.parametrize(("family", "address"), [(socket.AF_INET, "127.0.0.1"), (socket.AF_INET6, "::1")])
def test_tls_handshake_with_the_published_files(tmp_path, issuer, kube, clock, family, address):
    try:
        socket.create_server((address, 0), family=family).close()
    except OSError:
        pytest.skip(f"no {address} on this host")
    clock.now = time.time()
    run(issuer, kube)
    peer = handshake(tmp_path, kube.data(TLS_SECRET), kube.data(PUBLIC_CONFIG)["ca.pem"], family, address)
    assert ("DNS", HOST) in peer["subjectAltName"]


def test_tls_handshakes_across_a_rotation(tmp_path, issuer, kube, clock):
    clock.now = int(time.time()) - 90 * DAY - OVERLAP_S - HOUR
    to_staged(issuer, kube, clock)
    old_tls, staged = kube.data(TLS_SECRET), kube.data(PUBLIC_CONFIG)["ca.pem"]
    old_ca, new_ca = (kube.data(CA_SECRET)[key] for key in ("active.crt", "next.crt"))
    clock.now += OVERLAP_S
    run(issuer, kube)
    new_tls, promoted = kube.data(TLS_SECRET), kube.data(PUBLIC_CONFIG)["ca.pem"]
    for bundle, tls in itertools.product((staged, promoted), (old_tls, new_tls)):
        assert handshake(tmp_path, tls, bundle)
    for bundle, tls in ((old_ca, new_tls), (new_ca, old_tls)):
        with pytest.raises(ssl.SSLCertVerificationError):
            handshake(tmp_path, tls, bundle)


def test_main(tmp_path, monkeypatch, kube, caplog):
    kube.clock.now = time.time()
    monkeypatch.setattr(KubeClient, "in_cluster", classmethod(lambda cls: kube))
    path = tmp_path / "service.json"
    argv = ["reconcile", "--service-config", str(path)]
    assert goc_pki.main(argv) == 1
    path.write_text(make_config().to_json())
    assert goc_pki.main(argv) == 0
    assert all("data" in body for body in kube.objects.values())
    writes = len(kube.writes)
    assert goc_pki.main(argv) == 0
    assert len(kube.writes) == writes

    kube.edit(CA_SECRET, {"active.crt": b"junk"})
    assert goc_pki.main(argv) == 1
    assert "is damaged" in caplog.text

    def refuse(number: int) -> None:
        raise KubeError("PUT: HTTP 403 Forbidden", 403)

    kube.create_empty(CA_SECRET)
    kube.before_write = refuse
    assert goc_pki.main(argv) == 1
    assert "HTTP 403" in caplog.text
    del kube.objects[CA_SECRET.path]
    assert goc_pki.main(argv) == 1
    assert f"{CA_SECRET} is missing" in caplog.text
    path.write_text("{}")
    assert goc_pki.main(argv) == 1
