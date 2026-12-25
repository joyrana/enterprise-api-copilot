"""The platform's public keys (``COPILOT_PLATFORM_PUBLIC_KEY``).

The platform signs service tokens and approvals with a private key that only it has; the agent
gets the public key. So a compromised agent, or a stolen agent configuration, cannot approve a
write or act as a user. Keys are EC P-256 (ES256). Several may be given while one replaces another.
"""

from __future__ import annotations

import base64
import binascii
import re

from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
from cryptography.hazmat.primitives.asymmetric.ec import (
    ECDSA,
    SECP256R1,
    EllipticCurvePublicKey,
)
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
from cryptography.hazmat.primitives.hashes import SHA256
from cryptography.hazmat.primitives.serialization import load_der_public_key

_PEM = re.compile(r"-----BEGIN PUBLIC KEY-----(.*?)-----END PUBLIC KEY-----", re.DOTALL)


def load_public_keys(text: str) -> tuple[EllipticCurvePublicKey, ...]:
    """One or more PEM blocks, or their base64 content separated by commas (one line)."""
    text = text.replace("\\n", "\n")
    blocks = _PEM.findall(text) or [part for part in text.split(",") if part.strip()]
    keys = []
    for block in blocks:
        try:
            key = load_der_public_key(base64.b64decode("".join(block.split()), validate=True))
        except (ValueError, binascii.Error, UnsupportedAlgorithm) as exc:
            raise ValueError("COPILOT_PLATFORM_PUBLIC_KEY is not a public key") from exc
        if not isinstance(key, EllipticCurvePublicKey) or not isinstance(key.curve, SECP256R1):
            raise ValueError("COPILOT_PLATFORM_PUBLIC_KEY must be an EC P-256 key")
        keys.append(key)
    return tuple(keys)


def signed_by_any(
    keys: tuple[EllipticCurvePublicKey, ...], signature: bytes, message: bytes
) -> bool:
    """Whether one of ``keys`` made this 64-byte (r, s) signature."""
    if len(signature) != 64:
        return False
    der = encode_dss_signature(
        int.from_bytes(signature[:32], "big"), int.from_bytes(signature[32:], "big")
    )
    for key in keys:
        try:
            key.verify(der, message, ECDSA(SHA256()))
            return True
        except InvalidSignature:
            continue
    return False
