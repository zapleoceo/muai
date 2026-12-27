"""Подключение Cloudflare из пульта: только владелец, проверка у Cloudflare, токен не утекает."""
from __future__ import annotations

import asyncio
import logging

import httpx
import pytest
from console_kit import client, console_app
from dashboard.console import cf_connect, cf_routes, cloudflare_verify
from sqlalchemy import select
from vera_shared.crypto import is_encrypted
from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleSecretRow

pytestmark = pytest.mark.asyncio
TOKEN = "".join(('cfTok_01', '23456789', 'abcdefAB', 'CDEF'))
PATH = "/console/api/sites/cloudflare"
LEAK = "acc-42-private"
ACTIVE = {"success": True, "result": {"id": "t", "status": "active"}}
REFUSED = {"success": False, "errors": [{"code": 1000, "message": f"Invalid API Token {LEAK}"}]}
ANALYTICS = {"data": {"viewer": {"accounts": [{"hosts": [], "totals": [], "pages": [],
                                               "referrers": [], "countries": []}]}}, "errors": None}


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("TOKEN_SECRET", "s" * 40)
    monkeypatch.setenv("CONSOLE_BASE_URL", "http://testserver")
    monkeypatch.delenv("CF_ANALYTICS_TOKEN", raising=False)


def cloudflare(user=ACTIVE, account=REFUSED, graphql=ANALYTICS, *, down=False):
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if down:
            raise httpx.ConnectError("boom")
        assert request.headers["authorization"] == f"Bearer {TOKEN}"
        if request.url.path.endswith("/user/tokens/verify"):
            return httpx.Response(200 if user is ACTIVE else 401, json=user)
        if request.url.path.endswith("/tokens/verify"):
            return httpx.Response(200 if account is ACTIVE else 401, json=account)
        return httpx.Response(200, json=graphql)

    return httpx.MockTransport(handler), calls


def through(monkeypatch, transport: httpx.MockTransport) -> None:
    real = cloudflare_verify.verify
    monkeypatch.setattr(cloudflare_verify, "verify",
                        lambda token, account, transport=None: real(token, account, transport=mock))
    mock = transport


async def stored() -> list[ConsoleSecretRow]:
    async with get_session() as s:
        return [r for r in (await s.execute(select(ConsoleSecretRow))).scalars().all()
                if r.value_enc is not None]


async def test_only_the_owner_from_the_console_page(sqlite_db, monkeypatch):
    transport, calls = cloudflare()
    through(monkeypatch, transport)
    evil = {"origin": "https://evil.example"}
    async with client(console_app(), signed_in=False) as c:
        anonymous = [(await c.get(PATH)).status_code,
                     (await c.post(PATH, json={"token": TOKEN})).status_code,
                     (await c.delete(PATH)).status_code]
    async with client(console_app()) as c:
        foreign = [(await c.post(PATH, json={"token": TOKEN}, headers=evil)).status_code,
                   (await c.delete(PATH, headers=evil)).status_code]
    assert anonymous == [401, 401, 401] and foreign == [403, 403]
    assert calls == [] and await stored() == []


async def test_a_good_token_is_checked_stored_encrypted_and_never_returned(
        sqlite_db, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    transport, calls = cloudflare()
    through(monkeypatch, transport)
    async with client(console_app()) as c:
        connected = await c.post(PATH, json={"token": f"  {TOKEN}\n"})
        status = await c.get(PATH)
    assert connected.status_code == 200 and connected.json() == status.json()
    assert status.json()["connected"] is True and status.json()["source"] == "console"
    assert status.json()["verified_at"]
    assert calls[0].endswith("/user/tokens/verify") and calls[-1].endswith("/graphql")
    [row] = await stored()
    assert is_encrypted(row.value_enc) and TOKEN not in row.value_enc
    assert await cf_connect.current_token() == TOKEN
    for text in (connected.text, status.text, caplog.text):
        assert TOKEN not in text


async def test_account_tokens_are_checked_on_the_account_address(sqlite_db, monkeypatch):
    transport, calls = cloudflare(user=REFUSED, account=ACTIVE)
    through(monkeypatch, transport)
    async with client(console_app()) as c:
        assert (await c.post(PATH, json={"token": TOKEN})).status_code == 200
    assert any("/accounts/" in path for path in calls)


async def test_the_console_token_beats_the_server_one_until_disconnected(sqlite_db, monkeypatch):
    monkeypatch.setenv("CF_ANALYTICS_TOKEN", "server_token_0123456789")
    transport, _ = cloudflare()
    through(monkeypatch, transport)
    async with client(console_app()) as c:
        assert (await c.get(PATH)).json()["source"] == "server"
        await c.post(PATH, json={"token": TOKEN})
        assert await cf_connect.current_token() == TOKEN
        after = (await c.delete(PATH)).json()
    assert after == {"connected": True, "source": "server", "verified_at": None,
                     "server_fallback": True}
    assert await cf_connect.current_token() == "server_token_0123456789"
    assert await stored() == []


@pytest.mark.parametrize(("token", "kind", "status"), [
    ("not a token!", "format", 422),
    (TOKEN, "invalid", 422),
    (TOKEN, "no_analytics", 422),
    (TOKEN, "unavailable", 502),
])
async def test_refusals_are_fixed_phrases_without_cloudflare_text(
        sqlite_db, monkeypatch, caplog, token, kind, status):
    caplog.set_level(logging.DEBUG)
    setups = {
        "format": {}, "invalid": {"user": REFUSED},
        "no_analytics": {"graphql": {"errors": [{"message": f"not authorized {LEAK}"}]}},
        "unavailable": {"down": True},
    }
    transport, calls = cloudflare(**setups[kind])
    through(monkeypatch, transport)
    async with client(console_app()) as c:
        refused = await c.post(PATH, json={"token": token})
    assert refused.status_code == status
    assert refused.json() == {"detail": cf_connect.REFUSALS[kind][1]}
    assert (calls == []) is (kind == "format")
    for text in (refused.text, caplog.text):
        assert TOKEN not in text and LEAK not in text and "not a token" not in text
    assert await stored() == []


async def test_without_an_encryption_key_nothing_is_stored(sqlite_db, monkeypatch):
    monkeypatch.delenv("TOKEN_SECRET")
    monkeypatch.delenv("ALLOW_SESSION_SECRET_FALLBACK", raising=False)
    transport, calls = cloudflare()
    through(monkeypatch, transport)
    async with client(console_app()) as c:
        refused = await c.post(PATH, json={"token": TOKEN})
    assert refused.status_code == 503 and calls == [] and await stored() == []


@pytest.mark.parametrize("body", [{"token": int("".join(('12345678', '90123456', '7890123')))}, ["x"], {"tok": TOKEN}])
async def test_odd_bodies_are_refused_without_echoing_them(sqlite_db, body):
    async with client(console_app()) as c:
        refused = await c.post(PATH, json=body)
    assert refused.status_code == 422 and refused.json() == {"detail": cf_connect.REFUSALS["format"][1]}



def held(monkeypatch) -> list[asyncio.Event]:
    """Каждая проверка у Cloudflare «висит», пока тест не отпустит её событие."""
    gates: list[asyncio.Event] = []

    async def slow(token, account, transport=None):
        gate = asyncio.Event()
        gates.append(gate)
        await gate.wait()

    monkeypatch.setattr(cloudflare_verify, "verify", slow)
    return gates


async def started(gates: list[asyncio.Event], n: int) -> None:
    while len(gates) < n:
        await asyncio.sleep(0.01)


async def test_a_disconnect_during_the_check_beats_the_old_connect(sqlite_db, monkeypatch):
    gates = held(monkeypatch)
    old = asyncio.create_task(cf_connect.connect(TOKEN))
    await started(gates, 1)
    await cf_connect.disconnect()
    gates[0].set()
    with pytest.raises(cf_connect.ConnectRefused) as refused:
        await old
    assert refused.value.status == 409
    assert await stored() == [] and await cf_connect.current_token() == ""


async def test_the_later_of_two_concurrent_connects_cannot_be_overwritten(sqlite_db, monkeypatch):
    gates = held(monkeypatch)
    first = asyncio.create_task(cf_connect.connect(TOKEN))
    await started(gates, 1)
    second = asyncio.create_task(cf_connect.connect(f"{TOKEN}second"))
    await started(gates, 2)
    gates[1].set()
    assert (await second).source == "console"
    gates[0].set()
    with pytest.raises(cf_connect.ConnectRefused):
        await first
    assert await cf_connect.current_token() == f"{TOKEN}second"


async def test_the_conflict_reaches_the_owner_as_409(sqlite_db, monkeypatch):
    gates = held(monkeypatch)
    async with client(console_app()) as c:
        pending = asyncio.create_task(c.post(PATH, json={"token": TOKEN}))
        await started(gates, 1)
        assert (await c.delete(PATH)).json()["connected"] is False
        gates[0].set()
        late = await pending
    assert late.status_code == 409 and late.json() == {"detail": cf_connect.REFUSALS["conflict"][1]}
    assert TOKEN not in late.text



@pytest.mark.parametrize("headers", [
    {"origin": "https://testserver"},
    {"origin": "http://testserver:8080"},
    {"origin": "http://evil.example", "sec-fetch-site": "same-origin"},
    {"origin": "http://testserver.evil.example"},
    {"origin": "null"},
    {"origin": "", "sec-fetch-site": "same-origin"},
])
async def test_secret_changes_need_the_exact_console_origin(sqlite_db, monkeypatch, headers):
    transport, calls = cloudflare()
    through(monkeypatch, transport)
    async with client(console_app()) as c:
        c.headers.pop("origin", None)
        posted = await c.post(PATH, json={"token": TOKEN}, headers=headers)
        removed = await c.delete(PATH, headers=headers)
    assert (posted.status_code, removed.status_code) == (403, 403)
    assert calls == [] and await stored() == []


async def test_the_exact_console_origin_passes(sqlite_db, monkeypatch):
    transport, _ = cloudflare()
    through(monkeypatch, transport)
    async with client(console_app()) as c:
        assert (await c.post(PATH, json={"token": TOKEN},
                             headers={"origin": "http://testserver"})).status_code == 200
        assert (await c.delete(PATH, headers={"origin": "http://testserver"})).status_code == 200


def test_origin_keys_normalise_scheme_host_and_default_port():
    key = cf_routes._origin_key
    assert key("http://TestServer") == key("http://testserver:80") == ("http", "testserver", 80)
    assert key("https://my.zapleo.com") == ("https", "my.zapleo.com", 443)
    assert key("https://my.zapleo.com/path") is None and key("null") is None
    assert key("http://h:notaport") is None


@pytest.mark.parametrize(("user", "graphql"), [
    (["not", "an", "object"], ANALYTICS),
    ({"success": True, "result": "active"}, ANALYTICS),
    ({"success": "yes", "result": {"status": "active"}}, ANALYTICS),
    (ACTIVE, ["odd"]),
    (ACTIVE, {"data": {"viewer": {"accounts": "nope"}}}),
    (ACTIVE, {"data": {"viewer": ["x"]}}),
    (ACTIVE, {"data": {"viewer": {"accounts": ["not a dict"]}}}),
])
async def test_odd_provider_answers_are_normalised_refusals(sqlite_db, monkeypatch, caplog,
                                                          user, graphql):
    caplog.set_level(logging.DEBUG)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/user/tokens/verify"):
            return httpx.Response(200, json=user)
        if request.url.path.endswith("/tokens/verify"):
            return httpx.Response(401, json=REFUSED)
        return httpx.Response(200, json=graphql)

    through(monkeypatch, httpx.MockTransport(handler))
    async with client(console_app()) as c:
        refused = await c.post(PATH, json={"token": TOKEN})
    assert refused.status_code == 422
    assert refused.json()["detail"] in {cf_connect.REFUSALS["invalid"][1],
                                        cf_connect.REFUSALS["no_analytics"][1]}
    assert TOKEN not in caplog.text and await stored() == []
