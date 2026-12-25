"""Bybit setup uses synthetic credentials and a mocked exchange only."""
import asyncio
import base64
import hashlib
import json

import httpx
import pytest
from console_kit import client, console_app
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding
from dashboard.console import secrets_repo
from dashboard.console.finance import bybit, bybit_setup
from vera_shared import crypto

pytestmark = pytest.mark.asyncio
BASE = "/console/api/finance/bybit/"
KEY = "fixture-key-123456"


@pytest.fixture(autouse=True)
def config(monkeypatch):
    for name in ("API_KEY", "API_SECRET", "PRIVATE_KEY_B64", "PRIVATE_KEY_FILE"):
        monkeypatch.delenv("VERA_BYBIT_" + name, raising=False)
    monkeypatch.setenv("TOKEN_SECRET", "s" * 40)
    monkeypatch.setenv("CONSOLE_BASE_URL", "http://testserver")
    real = httpx.AsyncClient
    calls = []

    def handler(request):
        calls.append(request)
        if request.headers["x-bapi-api-key"] != KEY:
            return httpx.Response(403, text="confidential")
        if request.method == "GET":
            assert request.url.path == bybit._TOTAL
            return httpx.Response(200, json={"retCode": 0, "result": {"stat": 0, "total": "12"}})
        assert request.url.path == bybit._CARD
        return httpx.Response(200, json={"retCode": 0, "result": {"totalCount": 0, "data": []}})

    def create(**options):
        if "transport" not in options:
            options["transport"] = httpx.MockTransport(handler)
        return real(**options)

    monkeypatch.setattr(httpx, "AsyncClient", create)
    return calls


async def test_setup_login_origin_and_input(sqlite_db, config, monkeypatch):
    app = console_app()
    async with client(app, signed_in=False) as c:
        for action in ("prepare", "connect"):
            assert (await c.post(BASE + action)).status_code == 401
    async with client(app) as c:
        for action in ("prepare", "connect"):
            assert (await c.post(BASE + action, headers={"origin": "https://bad.invalid"})).status_code == 403
        r = await c.post(BASE + "connect", json={"api_key": KEY, "private_key": "never echo"})
        assert r.status_code == 422 and "never echo" not in r.text
        assert (await c.post(BASE + "connect", json={"api_key": KEY})).status_code == 409
        monkeypatch.delenv("TOKEN_SECRET")
        monkeypatch.delenv("ALLOW_SESSION_SECRET_FALLBACK", raising=False)
        assert (await c.post(BASE + "prepare")).status_code == 503
        assert await secrets_repo.read(bybit_setup.SECRET) is None
        assert not config


@pytest.mark.parametrize("storage_key", ["", "1:" + "a1" * 32])
async def test_prepare_connect_verify_and_use_stored_pair(sqlite_db, config, monkeypatch, storage_key):
    monkeypatch.setenv("TOKEN_STORAGE_KEY", storage_key)
    async with client(console_app()) as c:
        first = (await c.post(BASE + "prepare")).json()
        assert set(first) == {"public_key"}
        public = serialization.load_pem_public_key(first["public_key"].encode())
        assert public.key_size == 2048
        assert (await c.post(BASE + "prepare")).json() == first
        assert await secrets_repo.generation(bybit_setup.SECRET) == 1
        assert not (await c.get(BASE + "status")).json()["configured"]
        assert not config
        connected = await c.post(BASE + "connect", json={"api_key": KEY})
        assert connected.json() == {"configured": True, "scope": "all"}
        request, = config
        headers = request.headers
        public.verify(base64.b64decode(headers["x-bapi-sign"]),
                      (headers["x-bapi-timestamp"] + KEY + "5000").encode(),
                      padding.PKCS1v15(), hashes.SHA256())
        stored = await secrets_repo.read(bybit_setup.SECRET)
        assert stored[0].startswith(crypto.write_prefix()) and KEY not in stored[0] and "PRIVATE KEY" not in stored[0]
        assert json.loads(crypto.decrypt(stored[0]))["api_key"] == KEY
        assert not bybit.account_scope()
        async with bybit_setup.active():
            assert bybit.account_scope() == hashlib.sha256(KEY.encode()).hexdigest()
        assert bybit.account_scope() == ""
        assert (await c.get(BASE + "status")).json()["configured"]
        assert (await c.post(BASE + "prepare")).json() == first
        failed = await c.post(BASE + "connect", json={"api_key": "rejected-key"})
        assert failed.status_code == 502 and "confidential" not in failed.text
        assert await secrets_repo.read(bybit_setup.SECRET) == stored
        sync = await c.post(BASE + "sync", json={"month": "2025-01"})
        assert sync.json()["snapshot_saved"] and KEY not in sync.text
        assert not bybit.account_scope()
        monkeypatch.setenv("TOKEN_SECRET", "new-key")
        monkeypatch.setenv("TOKEN_STORAGE_KEY", storage_key and "2:" + "b2" * 32)
        assert (await c.post(BASE + "prepare")).status_code == 503
        assert (await c.get(BASE + "status")).status_code == 503
        assert await secrets_repo.read(bybit_setup.SECRET) == stored
        monkeypatch.setenv("VERA_BYBIT_API_KEY", "configured-elsewhere")
        monkeypatch.setenv("VERA_BYBIT_API_SECRET", "fixture-sign")
        assert (await c.get(BASE + "status")).json()["last_sync"] is None
        assert (await c.post(BASE + "connect", json={"api_key": KEY})).status_code == 409


async def test_independent_contexts_and_concurrent_update(sqlite_db, config, monkeypatch):
    async def scope(key):
        with bybit.credentials(key, "fixture"):
            await asyncio.sleep(0)
            return bybit.account_scope()

    assert await asyncio.gather(scope("a"), scope("b")) == [hashlib.sha256(k).hexdigest() for k in (b"a", b"b")]
    assert bybit.account_scope() == ""

    async def race(start, end):
        await secrets_repo.clear(bybit_setup.SECRET)
        return {"configured": True, "scope": "all", "total_usd": "0"}

    async with client(console_app()) as c:
        await c.post(BASE + "prepare")
        monkeypatch.setattr(bybit, "snapshot", race)
        assert (await c.post(BASE + "connect", json={"api_key": KEY})).status_code == 409
        assert await secrets_repo.read(bybit_setup.SECRET) is None
        assert not config


async def test_parallel_prepare_only_generates_once(sqlite_db, config, monkeypatch):
    generated = []
    new = bybit_setup._new_pem

    def count():
        generated.append(True)
        return new()

    monkeypatch.setattr(bybit_setup, "_new_pem", count)
    a, b = await asyncio.gather(bybit_setup.prepare(), bybit_setup.prepare())
    assert a == b and generated == [True] and not config
