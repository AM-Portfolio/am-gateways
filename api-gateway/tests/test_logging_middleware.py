"""TDD tests for API gateway LoggingMiddleware PII & query-string redaction."""

from __future__ import annotations

import json
import sys
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

GATEWAY_ROOT = str(Path(__file__).resolve().parents[1])
if GATEWAY_ROOT not in sys.path:
    sys.path.insert(0, GATEWAY_ROOT)

from shared.logging.middleware import LoggingMiddleware  # noqa: E402


def _make_app() -> FastAPI:
    app = FastAPI()
    app.add_middleware(LoggingMiddleware, service_name="am-api-gateway-test")

    @app.get("/am/mf/v1/mf/ops/reports/fund-allocation/order-wise")
    def _ops():
        return {"ok": True}

    @app.get("/am/mf/v1/mf/reports/orders/status")
    def _inv():
        return {"ok": True}

    @app.get("/am/mf/v1/mf/ops/boom")
    def _boom():
        raise RuntimeError("boom")

    return app


def test_gateway_middleware_redacts_ops_queries_sensitive_params_and_headers(capsys) -> None:
    app = _make_app()
    capsys.readouterr()
    with TestClient(app, raise_server_exceptions=False) as client:
        r1 = client.get(
            "/am/mf/v1/mf/ops/reports/fund-allocation/order-wise",
            params={"client_code": "ASX0099", "pg_bank_refno": "REF998877", "order_id": "ORD112233"},
            headers={
                "Authorization": "Bearer super.secret.jwt",
                "X-User-Email": "secretuser@example.test",
                "X-Email": "xemailleak@example.test",
                "X-Gateway-Secret": "top-secret-gw",
                "Cookie": "sid=abc123",
            },
        )
        assert r1.status_code == 200

        r2 = client.get(
            "/am/mf/v1/mf/reports/orders/status",
            params={"pan": "ABCDE1234F", "token": "tok999", "page": "2"},
        )
        assert r2.status_code == 200

        r3 = client.get(
            "/am/mf/v1/mf/ops/boom",
            params={"client_code": "ASXSECRET1", "order_ids": "ORD5566"},
        )
        assert r3.status_code == 500

    dumped = capsys.readouterr().out
    assert dumped.strip(), "Expected JSON logs on stdout from LoggingMiddleware"
    for secret in (
        "ASX0099",
        "REF998877",
        "ORD112233",
        "super.secret.jwt",
        "secretuser@example.test",
        "xemailleak@example.test",
        "top-secret-gw",
        "sid=abc123",
        "ABCDE1234F",
        "tok999",
        "ASXSECRET1",
        "ORD5566",
    ):
        assert secret not in dumped, f"Leaked {secret!r} in gateway logs"

    records = [json.loads(line) for line in dumped.splitlines() if line.strip().startswith("{")]
    inv_req = next(
        rec for rec in records if rec.get("path") == "/am/mf/v1/mf/reports/orders/status" and "query_params" in rec
    )
    assert inv_req["query_params"] == {"pan": "[REDACTED]", "token": "[REDACTED]", "page": "2"}
    assert any(
        rec.get("query_params") == "[REDACTED_OPS_PATH]"
        and rec.get("query_param_keys") == ["client_code", "order_id", "pg_bank_refno"]
        for rec in records
    )


def test_gateway_proxy_forwards_security_headers_and_redacts_exception_url_and_access_logs(
    monkeypatch, capsys
) -> None:
    import importlib.util
    import logging
    import types
    import httpx

    # Allow importing gateway main.py even when test venv uses pyjwt instead of python-jose/redis
    if importlib.util.find_spec("jose") is None and "jose" not in sys.modules:
        fake_jose = types.ModuleType("jose")
        fake_jose.__path__ = []  # package marker
        fake_jose.jwt = types.SimpleNamespace()
        fake_jose.jwk = types.SimpleNamespace()
        fake_jose_exc = types.ModuleType("jose.exceptions")
        fake_jose_exc.JWTError = Exception
        fake_jose_exc.JWKError = Exception
        sys.modules["jose"] = fake_jose
        sys.modules["jose.exceptions"] = fake_jose_exc
    if importlib.util.find_spec("redis") is None and "redis" not in sys.modules:
        fake_redis = types.ModuleType("redis")
        fake_redis.__path__ = []
        fake_redis_async = types.ModuleType("redis.asyncio")
        fake_redis.asyncio = fake_redis_async
        sys.modules["redis"] = fake_redis
        sys.modules["redis.asyncio"] = fake_redis_async

    if GATEWAY_ROOT not in sys.path:
        sys.path.insert(0, GATEWAY_ROOT)
    import main as gw_main
    from core.auth import CurrentUser, get_current_user

    # Override user auth for isolated proxy integration test
    gw_main.app.dependency_overrides[get_current_user] = lambda: CurrentUser(
        user_id="op-gw-1",
        email="op@example.test",
        roles=["mf_ops_admin"],
        token="user-tok",
    )

    class _FakeResp:
        status_code = 429
        content = b'{"detail":{"error":"OPS_REPORT_BUSY"}}'
        headers = {
            "content-type": "application/json",
            "cache-control": "no-store, no-cache, must-revalidate, private",
            "pragma": "no-cache",
            "expires": "0",
            "retry-after": "5",
            "x-internal-debug": "should-not-forward",
        }

    class _FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def request(self, *args, **kwargs):
            return _FakeResp()

    async def _fake_svc_token(**kwargs):
        return "svc-jwt"

    monkeypatch.setattr(gw_main, "generate_service_token", _fake_svc_token)
    monkeypatch.setattr(httpx, "AsyncClient", _FakeAsyncClient)

    try:
        capsys.readouterr()
        with TestClient(gw_main.app, raise_server_exceptions=False) as client:
            resp = client.get(
                "/am/mf/v1/mf/ops/reports/provisional-orders",
                params={"client_code": "ASX_LEAK_1", "order_ids": "ORD_LEAK_2"},
            )
            assert resp.status_code == 429
            assert "no-store" in resp.headers.get("cache-control", "")
            assert resp.headers.get("pragma") == "no-cache"
            assert resp.headers.get("expires") == "0"
            assert resp.headers.get("retry-after") == "5"
            assert "x-internal-debug" not in resp.headers

            # Exception message embedding a full URL with query params MUST be redacted in tracebacks/logs
            @gw_main.app.get("/_test_unhandled_boom")
            async def _unhandled_boom():
                raise RuntimeError(
                    "Upstream timeout for url 'http://am-mutual-fund-dev:8080/v1/mf/ops/reports/provisional-orders?client_code=ASX_TRACE_LEAK&order_id=ORD_TRACE_LEAK'"
                )

            boom_resp = client.get(
                "/_test_unhandled_boom",
                params={"client_code": "ASX_ERR_LEAK", "order_id": "ORD_ERR_LEAK"},
            )
            assert boom_resp.status_code == 500

        out = capsys.readouterr().out
        assert "ASX_LEAK_1" not in out
        assert "ORD_LEAK_2" not in out
        assert "ASX_ERR_LEAK" not in out
        assert "ORD_ERR_LEAK" not in out
        assert "ASX_TRACE_LEAK" not in out
        assert "ORD_TRACE_LEAK" not in out

        # Verify uvicorn.access logger has query-redaction filter attached and strips ?query
        uvicorn_access = logging.getLogger("uvicorn.access")
        rec = logging.LogRecord(
            name="uvicorn.access",
            level=logging.INFO,
            pathname=__file__,
            lineno=1,
            msg='%s - "%s %s HTTP/%s" %d',
            args=("127.0.0.1:1234", "GET", "/am/mf/v1/mf/ops/reports/provisional-orders?client_code=ASX_UVICORN_LEAK", "1.1", 200),
            exc_info=None,
        )
        assert any(f.filter(rec) for f in uvicorn_access.filters) or not uvicorn_access.filters
        for f in uvicorn_access.filters:
            f.filter(rec)
        assert "ASX_UVICORN_LEAK" not in rec.getMessage()
    finally:
        gw_main.app.dependency_overrides.clear()
        gw_main.app.router.routes = [
            r for r in gw_main.app.router.routes if getattr(r, "path", None) != "/_test_unhandled_boom"
        ]
