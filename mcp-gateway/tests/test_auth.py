import asyncio
import json

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

from app import auth as auth_mod
from app.main import app

pytestmark = pytest.mark.real_auth


def _verify(token):
    return asyncio.run(auth_mod.get_verifier().verify(token))


def _reason(token):
    with pytest.raises(auth_mod.AuthError) as ei:
        _verify(token)
    return ei.value


def test_valid_token_binds_sub(real_verifier, make_token):
    p = _verify(make_token(claims={"sub": "abc"}))
    assert p.sub == "abc" and p.azp == "am-web-client"


def test_expired_rejected(real_verifier, make_token):
    import time
    e = _reason(make_token(claims={"exp": int(time.time()) - 600, "iat": int(time.time()) - 4200}))
    assert e.reason == "token_expired" and e.status_code == 401


def test_wrong_issuer_rejected(real_verifier, make_token):
    assert _reason(make_token(claims={"iss": "https://evil.test/realms/x"})).status_code == 401


def test_wrong_audience_rejected(real_verifier, make_token):
    assert _reason(make_token(claims={"aud": "other"})).status_code == 401


def test_missing_exp_rejected(real_verifier, make_token):
    assert _reason(make_token(claims={"exp": None})).status_code == 401


def test_missing_sub_rejected(real_verifier, make_token):
    assert _reason(make_token(claims={"sub": None})).status_code == 401


def test_azp_not_allowed(real_verifier, make_token):
    assert _reason(make_token(claims={"azp": "random-client"})).reason == "azp_not_allowed"


def test_bad_signature_rejected(real_verifier, make_token):
    other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    assert _reason(make_token(key=other)).status_code == 401


def test_unknown_kid_rejected(real_verifier, make_token, monkeypatch):
    async def _no_refresh(*a, **k):
        return None
    monkeypatch.setattr(real_verifier, "_refresh_keys", _no_refresh)
    assert _reason(make_token(kid="nope")).status_code == 401


def test_alg_none_rejected(real_verifier):
    import base64
    b = lambda d: base64.urlsafe_b64encode(json.dumps(d).encode()).rstrip(b"=").decode()
    tok = f"{b({'alg': 'none', 'kid': 'x'})}.{b({'sub': 'a', 'iss': 'x', 'aud': 'account'})}."
    assert _reason(tok).reason in {"disallowed_algorithm", "malformed_token"}


def test_hs256_confusion_rejected(real_verifier):
    tok = jwt.encode({"sub": "a", "iss": auth_mod.get_verifier().issuer, "aud": "account"},
                     "secret" * 8, algorithm="HS256", headers={"kid": "test-kid-1"})
    assert _reason(tok).reason == "disallowed_algorithm"


def test_garbage_rejected(real_verifier):
    assert _reason("not-a-jwt").reason == "malformed_token"


def test_unconfigured_fails_closed_503(monkeypatch):
    for k in ("OIDC_ISSUER", "OIDC_AUDIENCE", "OIDC_JWKS_URL"):
        monkeypatch.delenv(k, raising=False)
    auth_mod.reset_verifier(None)
    e = _reason("a.b.c")
    assert e.status_code == 503


# ── route level: identity bound from the verified token, never from the request ──

@pytest.fixture
def client(real_verifier):
    return TestClient(app)


def test_chat_without_token_is_401(client):
    r = client.post("/v1/ai/chat", json={"message": "hi", "userId": "victim"})
    assert r.status_code == 401
    assert r.headers["www-authenticate"].startswith("Bearer")


def test_chat_with_garbage_token_is_401(client):
    r = client.post("/v1/ai/chat", json={"message": "hi"}, headers={"Authorization": "Bearer user-jwt"})
    assert r.status_code == 401


@pytest.mark.parametrize("path,method", [
    ("/v1/ai/sessions", "get"), ("/v1/ai/feedback", "post"),
    ("/v1/ai/actions/confirm", "post"), ("/v1/ai/chat/stream", "get"),
])
def test_all_protected_routes_reject_no_token(client, path, method):
    r = getattr(client, method)(path, **({'json': {}} if method == 'post' else {}))
    assert r.status_code == 401, path


def test_health_stays_open(client):
    assert client.get("/v1/ai/health").status_code == 200


def test_body_identity_is_overridden(real_verifier, make_token, monkeypatch):
    from app import main
    seen = {}

    class _Resp:
        status_code = 200
        headers = {"content-type": "application/json"}
        content = b"{}"
        text = "{}"
        def json(self): return {}

    class _C:
        def __init__(self, *a, **k): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def post(self, url, content=None, headers=None, **kw):
            seen["body"] = json.loads(content); return _Resp()

    monkeypatch.setattr(main.httpx, "AsyncClient", _C)
    async def _quota(*a, **k): return None
    monkeypatch.setattr(main, "check_ai_chat_quota", _quota, raising=False)
    c = TestClient(app)
    tok = make_token(claims={"sub": "real-user"})
    c.post("/v1/ai/chat", json={"message": "hello", "userId": "victim", "user_id": "victim"},
           headers={"Authorization": f"Bearer {tok}"})
    assert "body" in seen, "chat request never reached the upstream"
    assert seen["body"]["userId"] == "real-user" and seen["body"]["user_id"] == "real-user"


def test_bind_helpers():
    from app.main import _bind_body_identity, _bind_query_identity
    p = auth_mod.Principal(sub="s1")
    out = json.loads(_bind_body_identity(b'{"message":"x","userId":"evil"}', p))
    assert out["userId"] == "s1" and out["user_id"] == "s1"
    q = _bind_query_identity("message=hi&user_id=evil&userId=evil2&UserId=e3", p)
    assert q.count("user_id=s1") == 1 and "evil" not in q and "e3" not in q
    with pytest.raises(Exception):
        _bind_body_identity(b"[1]", p)
