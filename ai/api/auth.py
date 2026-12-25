"""Bearer-token authentication for the platform facade and the internal agent API.

* The algorithm is pinned to the kind of key (no ``alg`` confusion, no ``none``): ES256 for the
  platform's public keys, HS256 for a shared key, which only local mode accepts.
* Required claims: ``iss``, ``aud``, ``sub``, ``tenant_id``, ``roles``, ``iat``, ``exp``.
* Lifetimes are bounded (``max_ttl_s``); verification allows 30 s clock skew.
* The principal is derived only from a verified token — never from request bodies.

Production identity comes from the platform's OIDC integration (Phase 3); the platform
then mints short-lived service tokens for the agent with :class:`TokenAuthority`.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any

import jwt
from cryptography.hazmat.primitives.asymmetric.ec import EllipticCurvePublicKey

from skills.runtime.contracts import Principal

ALGORITHM = "HS256"
MIN_KEY_BYTES = 32
REQUIRED_CLAIMS = ["iss", "aud", "sub", "tenant_id", "roles", "iat", "exp"]


class AuthError(Exception):
    pass


class TokenAuthority:
    def __init__(
        self,
        key: bytes | None,
        *,
        public_keys: tuple[EllipticCurvePublicKey, ...] = (),
        issuer: str,
        audience: str,
        max_ttl_s: int = 3600,
        clock: Callable[[], float] = time.time,
    ) -> None:
        if key is None and not public_keys:
            raise ValueError("a signing key or a public key is required")
        if key is not None and len(key) < MIN_KEY_BYTES:
            raise ValueError(f"signing key must be at least {MIN_KEY_BYTES} bytes")
        self._key = key
        self._public_keys = public_keys
        self.issuer = issuer
        self.audience = audience
        self.max_ttl_s = max_ttl_s
        self._clock = clock

    def issue(self, principal: Principal, *, ttl_s: int | None = None) -> str:
        ttl = min(ttl_s or self.max_ttl_s, self.max_ttl_s)
        now = int(self._clock())
        claims: dict[str, Any] = {
            "iss": self.issuer,
            "aud": self.audience,
            "sub": principal.subject,
            "tenant_id": principal.tenant_id,
            "roles": sorted(principal.roles),
            "iat": now,
            "exp": now + ttl,
        }
        if self._key is None:
            raise RuntimeError("only the platform can issue these tokens")
        return jwt.encode(claims, self._key, algorithm=ALGORITHM)

    def verify(self, token: str) -> Principal:
        claims = self._claims(token)
        if int(claims["exp"]) - int(claims["iat"]) > self.max_ttl_s:
            raise AuthError("token lifetime exceeds policy")
        roles = claims["roles"]
        if not isinstance(roles, list) or not all(isinstance(r, str) for r in roles):
            raise AuthError("malformed roles claim")
        try:
            return Principal(
                subject=str(claims["sub"]),
                tenant_id=str(claims["tenant_id"]),
                roles=frozenset(roles),
            )
        except ValueError as exc:
            raise AuthError("malformed principal claims") from exc

    def _claims(self, token: str) -> dict[str, Any]:
        candidates: list[tuple[Any, str]] = [(key, "ES256") for key in self._public_keys]
        if self._key is not None:
            candidates.append((self._key, ALGORITHM))
        for key, algorithm in candidates:
            try:
                return jwt.decode(
                    token,
                    key,
                    algorithms=[algorithm],
                    audience=self.audience,
                    issuer=self.issuer,
                    leeway=30,
                    options={"require": REQUIRED_CLAIMS},
                )
            except (jwt.InvalidSignatureError, jwt.InvalidAlgorithmError):
                continue  # perhaps the next key made it
            except jwt.PyJWTError as exc:
                raise AuthError("invalid or expired token") from exc
        raise AuthError("invalid or expired token")


def bearer(header: str | None) -> str:
    if not header or not header.lower().startswith("bearer "):
        raise AuthError("missing bearer token")
    token = header[7:].strip()
    if not token:
        raise AuthError("missing bearer token")
    return token
