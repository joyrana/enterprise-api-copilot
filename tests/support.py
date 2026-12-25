"""Test helpers (harness parts are re-exported from ``sandbox.harness``, shared with evaluations)."""

import base64

from cryptography.hazmat.primitives import serialization as s
from cryptography.hazmat.primitives.asymmetric.ec import EllipticCurvePrivateKey

from sandbox.harness import FaultTransport, Harness, build_harness, fake_resolver

__all__ = [
    "FaultTransport",
    "Harness",
    "build_harness",
    "fake_resolver",
    "private_text",
    "public_text",
]


def public_text(key: EllipticCurvePrivateKey) -> str:
    """The one-line form of ``COPILOT_PLATFORM_PUBLIC_KEY``."""
    der = key.public_key().public_bytes(s.Encoding.DER, s.PublicFormat.SubjectPublicKeyInfo)
    return base64.b64encode(der).decode()


def private_text(key: EllipticCurvePrivateKey) -> str:
    """The one-line form of ``COPILOT_SIGNING_KEY``."""
    der = key.private_bytes(s.Encoding.DER, s.PrivateFormat.PKCS8, s.NoEncryption())
    return base64.b64encode(der).decode()
