"""Shared test fixtures.

Route/proxy tests are about proxying behaviour, so by default they run behind a stub
``authenticate`` that still fails closed on a missing/blank bearer. Tests that exercise real
JWT verification are marked ``real_auth`` and use the real verifier with a generated RSA key.
"""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt.algorithms import RSAAlgorithm

from app import auth as auth_mod
from app import main as main_mod

ISSUER = "https://idp.test/realms/dev"
AUDIENCE = "account"
KID = "test-kid-1"


def pytest_configure(config):
    config.addinivalue_line("markers", "real_auth: use the real JWT verifier (no stub)")


@pytest.fixture(scope="session")
def rsa_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture(autouse=True)
def _auth_stub(request, monkeypatch):
    if request.node.get_closest_marker("real_auth"):
        yield
        auth_mod.reset_verifier(None)
        return

    async def _stub(authorization):
        token = auth_mod.bearer_token(authorization)  # still fails closed without a bearer
        return auth_mod.Principal(sub=f"sub-of-{token}", azp="am-web-client", claims={})

    monkeypatch.setattr(main_mod, "authenticate", _stub)
    yield


@pytest.fixture
def make_token(rsa_key):
    def _make(**over):
        now = int(time.time())
        claims = {
            "iss": ISSUER, "aud": AUDIENCE, "sub": "user-123", "azp": "am-web-client",
            "iat": now, "exp": now + 3600,
        }
        claims.update(over.pop("claims", {}))
        claims = {k: v for k, v in claims.items() if v is not None}
        headers = {"kid": over.pop("kid", KID)}
        return jwt.encode(
            claims, over.pop("key", rsa_key), algorithm=over.pop("alg", "RS256"), headers=headers
        )
    return _make


@pytest.fixture
def real_verifier(rsa_key):
    """Install a configured verifier whose JWKS cache is pre-seeded (no network)."""
    v = auth_mod.JwtVerifier(
        issuer=ISSUER, jwks_url="https://idp.test/certs", audiences=(AUDIENCE,),
        allowed_azp=("am-web-client",),
    )
    jwk = RSAAlgorithm.to_jwk(rsa_key.public_key(), as_dict=True) if hasattr(RSAAlgorithm, "to_jwk") else None
    v._keys = {KID: rsa_key.public_key()}
    v._fetched_at = time.monotonic()
    auth_mod.reset_verifier(v)
    return v
