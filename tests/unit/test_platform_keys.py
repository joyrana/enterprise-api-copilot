"""The agent checks what the platform signed, and cannot make it itself (ADR-0015)."""

from __future__ import annotations

import base64
import hashlib
import hmac
import time

import jwt
import pytest
from cryptography.hazmat.primitives import serialization as s
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from cryptography.hazmat.primitives.hashes import SHA256

from ai.api.agent_app import service_authority
from ai.api.auth import AuthError
from skills.runtime.approvals import ApprovalGrant, ApprovalSigner, ApprovalVerifier, canonical_json
from skills.runtime.contracts import Principal
from skills.runtime.errors import SkillError
from skills.runtime.keys import load_public_keys
from tests.support import public_text

OLD, NEW, OTHER = (ec.generate_private_key(ec.SECP256R1()) for _ in range(3))
KEYS = load_public_keys(f"{public_text(OLD)},{public_text(NEW)}")
ACTION = "a" * 64


def approval(key: ec.EllipticCurvePrivateKey, version: str = "v2") -> str:
    now = time.time()
    grant = ApprovalGrant(
        approval_id="i" * 22,
        action_hash=ACTION,
        approver="priya",
        tenant_id="acme",
        issued_at=now,
        expires_at=now + 60,
    )
    raw = canonical_json(grant.model_dump()).encode()
    body = base64.urlsafe_b64encode(raw).rstrip(b"=").decode()
    r, t = decode_dss_signature(key.sign(f"{version}.{body}".encode(), ec.ECDSA(SHA256())))
    signature = base64.urlsafe_b64encode(r.to_bytes(32, "big") + t.to_bytes(32, "big"))
    return f"{version}.{body}.{signature.rstrip(b'=').decode()}"


def service_token(key: object, algorithm: str) -> str:
    now = int(time.time())
    claims = {
        "iss": "copilot-platform",
        "aud": "copilot-agent",
        "sub": "alice",
        "tenant_id": "acme",
        "roles": ["developer"],
        "iat": now,
        "exp": now + 60,
    }
    return jwt.encode(claims, key, algorithm=algorithm)  # type: ignore[arg-type]


def test_both_keys_work_during_a_rotation_and_no_other() -> None:
    verifier, authority = ApprovalVerifier(KEYS), service_authority(None, KEYS)
    for key in (OLD, NEW):
        grant = verifier.verify(approval(key), expected_action=ACTION, tenant_id="acme")
        assert grant.approver == "priya"
        assert authority.verify(service_token(key, "ES256")).subject == "alice"
    with pytest.raises(SkillError, match="signature mismatch"):
        verifier.verify(approval(OTHER), expected_action=ACTION, tenant_id="acme")
    with pytest.raises(AuthError):
        authority.verify(service_token(OTHER, "ES256"))


def test_the_agent_cannot_sign_and_shared_keys_do_not_count() -> None:
    verifier, authority = ApprovalVerifier(KEYS), service_authority(None, KEYS)
    with pytest.raises(RuntimeError):
        verifier.issue(action=ACTION, approver="x", tenant_id="acme")
    with pytest.raises(RuntimeError):
        authority.issue(Principal(subject="x", tenant_id="acme", roles=frozenset()))
    # An HMAC made with the public key, the classic mix-up of the two kinds of key.
    public = NEW.public_key().public_bytes(s.Encoding.DER, s.PublicFormat.SubjectPublicKeyInfo)
    forged = ApprovalSigner(public).issue(action=ACTION, approver="x", tenant_id="acme")
    with pytest.raises(SkillError, match="signature mismatch"):
        verifier.verify(forged, expected_action=ACTION, tenant_id="acme")
    header, claims, _ = service_token(b"x" * 32, "HS256").split(".")
    mac = hmac.new(public, f"{header}.{claims}".encode(), hashlib.sha256).digest()
    with pytest.raises(AuthError):
        authority.verify(f"{header}.{claims}.{base64.urlsafe_b64encode(mac).decode().rstrip('=')}")
    with pytest.raises(AuthError):
        authority.verify(service_token(None, "none"))
    with pytest.raises(SkillError):  # a signature is bound to its version
        verifier.verify(approval(NEW, "v1"), expected_action=ACTION, tenant_id="acme")


def test_pem_bundles_are_accepted_and_other_keys_refused() -> None:
    pem = "".join(
        k.public_key().public_bytes(s.Encoding.PEM, s.PublicFormat.SubjectPublicKeyInfo).decode()
        for k in (OLD, NEW)
    )
    assert len(load_public_keys(pem)) == len(load_public_keys(pem.replace("\n", "\\n"))) == 2
    assert load_public_keys("") == ()
    with pytest.raises(ValueError, match="P-256"):
        load_public_keys(public_text(ec.generate_private_key(ec.SECP384R1())))
    with pytest.raises(ValueError, match="not a public key"):
        load_public_keys("bm90IGEga2V5")
