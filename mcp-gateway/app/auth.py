"""JWT verification for the AI gateway (fail closed).

Every protected route resolves the caller from a *verified* Keycloak access token:

* RS256 signature checked against the realm JWKS (algorithm allow-list, no ``none``/HS*)
* ``iss`` must equal ``OIDC_ISSUER``
* ``aud`` must contain one of ``OIDC_AUDIENCE`` (comma separated)
* ``azp`` must be in ``OIDC_ALLOWED_AZP`` when that list is set
* ``exp`` / ``iat`` / ``sub`` are required; ``exp`` and ``nbf`` are enforced (small leeway)

The authenticated identity is the verified ``sub`` claim. A ``userId`` supplied by the
client (body, query or header) is never trusted.

There is deliberately **no** setting that disables verification. If the verifier is not
configured (no issuer) every protected request is rejected with 503.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from dataclasses import dataclass, field
from typing import Any

import httpx
import jwt
from jwt import InvalidTokenError
from jwt.algorithms import RSAAlgorithm

logger = logging.getLogger("am.ai.gateway.auth")

ALLOWED_ALGORITHMS = ("RS256",)
_JWKS_TTL_SECONDS = 600.0
_JWKS_MIN_REFRESH_SECONDS = 30.0


class AuthError(Exception):
    """Authentication failed (HTTP 401) or the verifier cannot decide (HTTP 503)."""

    def __init__(self, reason: str, *, status_code: int = 401) -> None:
        super().__init__(reason)
        self.reason = reason
        self.status_code = status_code


@dataclass(frozen=True)
class Principal:
    """Identity bound from a verified token."""

    sub: str
    azp: str | None = None
    claims: dict[str, Any] = field(default_factory=dict, repr=False)


def _csv(value: str | None) -> tuple[str, ...]:
    return tuple(p.strip() for p in (value or "").split(",") if p.strip())


class JwtVerifier:
    def __init__(
        self,
        *,
        issuer: str,
        jwks_url: str | None = None,
        audiences: tuple[str, ...] = (),
        allowed_azp: tuple[str, ...] = (),
        leeway_seconds: int = 30,
        http_timeout: float = 5.0,
    ) -> None:
        self.issuer = issuer.rstrip("/")
        self.jwks_url = jwks_url or (
            f"{self.issuer}/protocol/openid-connect/certs" if self.issuer else ""
        )
        self.audiences = audiences
        self.allowed_azp = allowed_azp
        self.leeway_seconds = leeway_seconds
        self._http_timeout = http_timeout
        self._keys: dict[str, Any] = {}
        self._fetched_at = 0.0
        self._last_refresh_attempt = 0.0
        self._lock = asyncio.Lock()

    @property
    def configured(self) -> bool:
        return bool(self.issuer and self.jwks_url and self.audiences)

    @classmethod
    def from_env(cls) -> "JwtVerifier":
        return cls(
            issuer=os.getenv("OIDC_ISSUER", "").strip(),
            jwks_url=os.getenv("OIDC_JWKS_URL", "").strip() or None,
            audiences=_csv(os.getenv("OIDC_AUDIENCE")),
            allowed_azp=_csv(os.getenv("OIDC_ALLOWED_AZP")),
            leeway_seconds=int(os.getenv("OIDC_LEEWAY_SECONDS", "30")),
        )

    async def _refresh_keys(self, *, force: bool) -> None:
        now = time.monotonic()
        if not force and self._keys and now - self._fetched_at < _JWKS_TTL_SECONDS:
            return
        # Rate-limit refetches so unknown-kid tokens cannot hammer the identity provider.
        if self._keys and now - self._last_refresh_attempt < _JWKS_MIN_REFRESH_SECONDS:
            return
        async with self._lock:
            now = time.monotonic()
            if not force and self._keys and now - self._fetched_at < _JWKS_TTL_SECONDS:
                return
            if self._keys and now - self._last_refresh_attempt < _JWKS_MIN_REFRESH_SECONDS:
                return
            self._last_refresh_attempt = now
            try:
                async with httpx.AsyncClient(timeout=self._http_timeout) as client:
                    resp = await client.get(self.jwks_url)
                    resp.raise_for_status()
                    jwks = resp.json()
            except Exception as exc:  # network/JSON/HTTP — keep any cached keys
                logger.error("JWKS fetch failed: %s", type(exc).__name__)
                if not self._keys:
                    raise AuthError("jwks_unavailable", status_code=503) from exc
                return
            keys: dict[str, Any] = {}
            for jwk in jwks.get("keys", []):
                if jwk.get("kty") != "RSA" or jwk.get("use", "sig") != "sig":
                    continue
                kid = jwk.get("kid")
                if not kid:
                    continue
                try:
                    keys[kid] = RSAAlgorithm.from_jwk(jwk)
                except Exception:
                    continue
            if not keys:
                if not self._keys:
                    raise AuthError("jwks_empty", status_code=503)
                return
            self._keys = keys
            self._fetched_at = time.monotonic()

    async def _key_for(self, kid: str) -> Any:
        await self._refresh_keys(force=False)
        key = self._keys.get(kid)
        if key is None:
            await self._refresh_keys(force=True)  # rate limited; handles key rotation
            key = self._keys.get(kid)
        if key is None:
            raise AuthError("unknown_signing_key")
        return key

    async def verify(self, token: str) -> Principal:
        if not self.configured:
            # Fail closed: never fall back to unverified identity.
            raise AuthError("auth_not_configured", status_code=503)
        if not token or token.count(".") != 2:
            raise AuthError("malformed_token")
        try:
            header = jwt.get_unverified_header(token)
        except InvalidTokenError as exc:
            raise AuthError("malformed_token") from exc
        if header.get("alg") not in ALLOWED_ALGORITHMS:
            raise AuthError("disallowed_algorithm")
        kid = header.get("kid")
        if not kid:
            raise AuthError("missing_kid")
        key = await self._key_for(kid)
        try:
            claims = jwt.decode(
                token,
                key=key,
                algorithms=list(ALLOWED_ALGORITHMS),
                audience=list(self.audiences),
                issuer=self.issuer,
                leeway=self.leeway_seconds,
                options={"require": ["exp", "iat", "sub", "iss", "aud"]},
            )
        except jwt.ExpiredSignatureError as exc:
            raise AuthError("token_expired") from exc
        except InvalidTokenError as exc:
            raise AuthError(f"invalid_token:{type(exc).__name__}") from exc
        sub = str(claims.get("sub") or "").strip()
        if not sub:
            raise AuthError("missing_sub")
        azp = claims.get("azp")
        if self.allowed_azp and azp not in self.allowed_azp:
            raise AuthError("azp_not_allowed")
        return Principal(sub=sub, azp=azp, claims=claims)


_verifier: JwtVerifier | None = None


def get_verifier() -> JwtVerifier:
    global _verifier
    if _verifier is None:
        _verifier = JwtVerifier.from_env()
        if not _verifier.configured:
            logger.error(
                "OIDC_ISSUER/OIDC_AUDIENCE not set — all protected AI gateway routes will return 503"
            )
    return _verifier


def reset_verifier(verifier: JwtVerifier | None = None) -> None:
    """Test hook: replace (or clear) the process-wide verifier."""
    global _verifier
    _verifier = verifier


def bearer_token(authorization: str | None) -> str:
    if not authorization:
        raise AuthError("missing_token")
    scheme, _, value = authorization.partition(" ")
    if scheme.lower() != "bearer" or not value.strip():
        raise AuthError("missing_token")
    return value.strip()


async def authenticate(authorization: str | None) -> Principal:
    return await get_verifier().verify(bearer_token(authorization))
