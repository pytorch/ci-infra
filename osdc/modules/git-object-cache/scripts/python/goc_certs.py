"""CA and leaf certificates of the Git object cache: making, reading and checking them.

Runs on cryptography 38 (Debian 12's) as well as current releases.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

if TYPE_CHECKING:
    from collections.abc import Iterable

DAY_S = 86400
CA_LIFETIME_S = 180 * DAY_S
LEAF_LIFETIME_S = 30 * DAY_S
CLOCK_SKEW_S = 300

KEY_USAGES = (
    "digital_signature",
    "content_commitment",
    "key_encipherment",
    "data_encipherment",
    "key_agreement",
    "key_cert_sign",
    "crl_sign",
    "encipher_only",
    "decipher_only",
)


@dataclass(frozen=True)
class KeyPair:
    cert: x509.Certificate
    key: ec.EllipticCurvePrivateKey

    @classmethod
    def load(cls, cert_pem: bytes, key_pem: bytes) -> KeyPair:
        cert = x509.load_pem_x509_certificate(cert_pem)
        key = serialization.load_pem_private_key(key_pem, password=None)
        if _public_der(key) != _public_der(cert):
            raise ValueError("the key does not belong to the certificate")
        return cls(cert, key)

    def key_pem(self) -> bytes:
        return self.key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        )


def _public_der(holder: x509.Certificate | ec.EllipticCurvePrivateKey) -> bytes:
    return holder.public_key().public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)


def cert_pem(cert: x509.Certificate) -> bytes:
    return cert.public_bytes(serialization.Encoding.PEM)


def fingerprint(cert: x509.Certificate) -> str:
    return cert.fingerprint(hashes.SHA256()).hex()


def validity(cert: x509.Certificate) -> tuple[float, float]:
    """The certificate's notBefore and notAfter as epoch seconds."""

    # cryptography 42 added the *_utc properties and deprecated the naive ones, all that 38 has.
    def edge(name: str) -> float:
        return (getattr(cert, f"{name}_utc", None) or getattr(cert, name).replace(tzinfo=UTC)).timestamp()

    return edge("not_valid_before"), edge("not_valid_after")


def renewal_due(cert: x509.Certificate, now: float) -> bool:
    """Whether half of the certificate's lifetime is spent."""
    start, end = validity(cert)
    return now >= (start + end) / 2


def dns_names(cert: x509.Certificate) -> set[str]:
    try:
        names = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    except x509.ExtensionNotFound:
        return set()
    return set(names.get_values_for_type(x509.DNSName))


def issued_by(cert: x509.Certificate, ca: x509.Certificate) -> bool:
    try:
        ca.public_key().verify(cert.signature, cert.tbs_certificate_bytes, ec.ECDSA(hashes.SHA256()))
    except InvalidSignature:
        return False
    return cert.issuer == ca.subject


def make_ca(now: float) -> KeyPair:
    key = ec.generate_private_key(ec.SECP256R1())
    # A distinct subject per CA keeps chain building unambiguous while a bundle holds two.
    subject = _name(f"OSDC Git object cache CA {x509.random_serial_number():x}"[:64])
    builder = _builder(subject, subject, key, key, now, now + CA_LIFETIME_S)
    builder = builder.add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
    builder = builder.add_extension(_key_usage("key_cert_sign", "crl_sign"), critical=True)
    return KeyPair(builder.sign(key, hashes.SHA256()), key)


def make_leaf(issuer: KeyPair, names: Iterable[str], now: float) -> KeyPair:
    """A server certificate for these DNS names that never outlives its CA."""
    key = ec.generate_private_key(ec.SECP256R1())
    end = min(now + LEAF_LIFETIME_S, validity(issuer.cert)[1])
    builder = _builder(_name("git-object-cache"), issuer.cert.subject, key, issuer.key, now, end)
    builder = builder.add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
    builder = builder.add_extension(_key_usage("digital_signature"), critical=True)
    builder = builder.add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
    san = x509.SubjectAlternativeName([x509.DNSName(name) for name in sorted(names)])
    return KeyPair(builder.add_extension(san, critical=False).sign(issuer.key, hashes.SHA256()), key)


def _name(common_name: str) -> x509.Name:
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])


def _key_usage(*allowed: str) -> x509.KeyUsage:
    return x509.KeyUsage(**{usage: usage in allowed for usage in KEY_USAGES})


def _builder(
    subject: x509.Name,
    issuer: x509.Name,
    key: ec.EllipticCurvePrivateKey,
    signing_key: ec.EllipticCurvePrivateKey,
    now: float,
    end: float,
) -> x509.CertificateBuilder:
    return (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(datetime.fromtimestamp(int(now) - CLOCK_SKEW_S, UTC))
        .not_valid_after(datetime.fromtimestamp(int(end), UTC))
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(signing_key.public_key()), critical=False)
    )
