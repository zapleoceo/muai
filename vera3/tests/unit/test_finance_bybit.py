"""Synthetic data only. Replace the HTTP transport even in missing-key cases."""
import asyncio
import base64
import hmac
import json

import httpx
import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from dashboard.console.finance import bybit

pytestmark = pytest.mark.asyncio


@pytest.fixture
def api(monkeypatch):
    for name in ("PRIVATE_KEY_B64", "PRIVATE_KEY_FILE"):
        monkeypatch.delenv("VERA_BYBIT_" + name, raising=False)
    monkeypatch.setenv("VERA_BYBIT_API_KEY", "fixture")
    monkeypatch.setattr(bybit, "CARD_PAUSE", 0)
    monkeypatch.setenv("VERA_BYBIT_API_SECRET", "fixture-sign")
    client = httpx.AsyncClient
    calls = []

    def replace(handler=None, public=None):
        def check(request):
            assert request.url.host == "api.bybit.com" and request.url.scheme == "https"
            assert request.method == ("POST" if request.url.path == bybit._CARD else "GET")
            headers = request.headers
            assert headers["x-bapi-api-key"] == "fixture"
            signed = (headers["x-bapi-timestamp"] + "fixture5000").encode()
            signed += request.content if request.method == "POST" else request.url.query
            signature = headers["x-bapi-sign"]
            if public:
                public.verify(base64.b64decode(signature), signed, padding.PKCS1v15(), hashes.SHA256())
            else:
                assert signature == hmac.digest(b"fixture-sign", signed, "sha256").hex()
            calls.append(request.url.path)
            assert handler is not None
            result = handler(request)
            if isinstance(result, httpx.Response):
                return result
            return httpx.Response(200, json={"retCode": 0, "result": result})

        monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(check), **kw))
        return calls

    replace()
    return replace


def card(ref, side="3", **fields):
    return {"txnId": ref, "txnCreate": 11, "tradeStatus": "1", "status": "1", "side": side,
            "basicAmount": "12.30", "basicCurrency": "USD", "pan4": "9876", "merchName": "Cafe", **fields}


async def test_total_includes_unified_and_card_clearing_only(api):
    def respond(request):
        if request.url.path == bybit._TOTAL:
            return {"total": "12.345678912345", "stat": 0, "quoteTotal": "1",
                    "list": [{"stat": 0, "items": [{"type": "ACCOUNT_TYPE_UNIFIED", "origb": "10"}]}]}
        assert request.url.path == bybit._CARD and not request.url.query
        params = json.loads(request.content)
        assert params["createBeginTime"] == 10 and params["createEndTime"] == 19
        refund = card("refund", "5", basicAmount="-1.50")
        if params["type"] == "SIDE_QUERY_FINANCIAL_ALL":
            batch = [card("one"), refund] if params["page"] == 1 else [card("two", "7"), card("one")]
            return {"totalCount": 4, "data": batch}
        if params["type"] == "SIDE_QUERY_FINANCIAL_REFUND":
            return {"totalCount": 2, "data": [refund, card("unsettled", "4")]}
        assert params["type"] == "SIDE_QUERY_AUTH_ALL"
        return {"totalCount": 3, "data": [card("auth", "1"), card("d", tradeStatus="2"), card("p", status="0")]}

    calls = api(respond)
    result = await bybit.snapshot(10, 20)
    assert not result["errors"] and result["scope"] == "all" and result["total_usd"] == "12.34567891"
    assert len(calls) == 5 and bybit._WALLET not in calls
    assert result["pending"] == result["declined"] == result["ignored"] == result["hold"] == 1
    assert {r["merchant"] for r in result["transactions"]} == {"Cafe"}
    assert "9876" not in json.dumps(result)
    rows = result["transactions"]
    assert [(r["kind"], r["amount"]) for r in rows] == [("expense", "12.3"), ("refund", "1.5"), ("expense", "12.3")]
    assert len({r["id"] for r in rows}) == 3
    assert rows == (await bybit.snapshot(10, 20))["transactions"]


@pytest.mark.parametrize("said,name", [
    ("  Shop \n One ", "Shop One"), ("Shop 4111 1111 1111 1111", "Shop [скрыто]"), ("4111111111111111", ""),
    ("Shop DE89370400440532013000", "Shop [скрыто]"), ("Shop 12", "Shop 12"), (None, ""), (" - ", ""), ("S" * 200, "S" * 160)])
async def test_merchant_name_is_cleaned(said, name):
    assert bybit._merchant(said) == name


async def test_incomplete_snapshot_and_failed_second_page(api):
    def respond(request):
        if request.url.path == bybit._TOTAL:
            return {"total": "0", "stat": 0, "list": [{"stat": 1}]}
        if request.url.path == bybit._WALLET:
            assert request.url.query == b"accountType=UNIFIED"
            return {"list": [{"accountType": "UNIFIED", "totalEquity": "8.00"}]}
        params = json.loads(request.content)
        if params["type"] == "SIDE_QUERY_FINANCIAL_ALL":
            if params["page"] == 1:
                return {"totalCount": 2, "data": [card("partial")]}
            raise httpx.ReadTimeout("fixture-sign")
        if params["type"] == "SIDE_QUERY_FINANCIAL_REFUND":
            return httpx.Response(403, text="sensitive")
        return {"totalCount": 0, "data": []}

    api(respond)
    result = await bybit.snapshot(10, 20)
    assert result["scope"] == "unified" and result["total_usd"] == "8"
    assert result["errors"] == ["portfolio", "purchases", "refunds"]
    assert not result["transactions"] and "fixture" not in json.dumps(result)


async def test_json_post_and_bad_rows(api):
    def respond(request):
        if request.method == "GET":
            return httpx.Response(200, json={"retCode": 10005, "retMsg": "private"})
        assert not request.url.query
        params = json.loads(request.content)
        if params["type"] != "SIDE_QUERY_FINANCIAL_ALL":
            return {"totalCount": 0, "data": []}
        rows = [card("outside", txnCreate=20), card("r", tradeStatus="3"), card("bad", basicAmount="NaN"),
                card("bad-currency", basicCurrency=""), card("ok")]
        return {"totalCount": len(rows), "data": rows}

    api(respond)
    result = await bybit.snapshot(10, 20)
    assert result["errors"] == ["portfolio", "unified"] and result["total_usd"] is None
    assert result["ignored"] == 3 and len(result["transactions"]) == 1
    assert result["refusals"] == {bybit._TOTAL: 10005, bybit._WALLET: 10005}
    assert "private" not in json.dumps(result)


async def test_card_rate_limit_is_retried_then_reported(api, monkeypatch):
    sleeps = []

    async def no_wait(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr(bybit.asyncio, "sleep", no_wait)
    replies = iter([{"retCode": 10006, "retMsg": "busy"}, {"retCode": 0, "result": {"totalCount": 0, "data": []}}])

    def respond(request):
        if request.method == "GET":
            return {"stat": 0, "total": "1", "list": []}
        params = json.loads(request.content)
        if params["type"] == "SIDE_QUERY_FINANCIAL_ALL":
            return httpx.Response(200, json=next(replies))
        return httpx.Response(200, json={"retCode": 120110001, "retMsg": "param_illegal"})

    api(respond)
    result = await bybit.snapshot(10, 20)
    assert sleeps == [2]
    assert result["errors"] == ["refunds", "authorizations"]
    assert result["refusals"] == {bybit._CARD: 120110001}


def _pages(sizes, size=10, refuse=lambda params: False):
    """The card endpoint: `size` rows a page whatever `limit` asks for."""
    names = {name: source for source, name in bybit._TYPES.items()}

    def respond(request):
        if request.method == "GET":
            return {"stat": 0, "total": "1", "list": []}
        params = json.loads(request.content)
        if refuse(params):
            return httpx.Response(200, json={"retCode": 10006, "retMsg": "busy"})
        source, first = names[params["type"]], (params["page"] - 1) * size
        rows = [card(f"{source}{n}", "5" if source == "refunds" else "3") for n in range(sizes.get(source, 0))]
        return {"totalCount": len(rows), "pageSize": size, "data": rows[first:first + size]}
    return respond


async def test_card_requests_keep_the_pace(api, monkeypatch):
    """Without the pause every second request was refused with 10006 and cost a retry."""
    now, sleeps = [100.0], []

    async def sleep(seconds):
        sleeps.append(seconds)
        now[0] += seconds

    monkeypatch.setattr(bybit, "CARD_PAUSE", 2)
    monkeypatch.setattr(bybit.asyncio, "sleep", sleep)
    monkeypatch.setattr(bybit.time, "monotonic", lambda: now[0])
    api(_pages({"purchases": 25}))
    result = await bybit.snapshot(10, 20)
    assert len(result["transactions"]) == 25 and not result["errors"]
    assert sleeps == [2] * 4  # five card requests


async def test_a_long_month_goes_on_from_the_page_where_it_stopped(api):
    asked, stop = [], [True]

    def refuse(params):
        asked.append((params["type"], params["page"]))
        return stop[0] and params["page"] == 3

    api(_pages({"purchases": 45, "refunds": 2}, refuse=refuse))
    progress, waits = {}, bybit._RATE_RETRIES
    bybit._RATE_RETRIES = 1
    try:
        first = await bybit.snapshot(10, 20, progress)
    finally:
        bybit._RATE_RETRIES = waits
    assert first["errors"] == ["purchases"] and [t["kind"] for t in first["transactions"]] == ["refund"] * 2
    progress = json.loads(json.dumps(progress))  # it is kept as JSON between the calls
    stop[0] = False
    asked.clear()
    second = await bybit.snapshot(10, 20, progress)
    assert [page for _, page in asked] == [2, 3, 4, 5]  # the last kept page is checked first
    assert not second["errors"] and len({t["id"] for t in second["transactions"]}) == 47
    assert second["transactions"] == (await bybit.snapshot(10, 20))["transactions"]


async def test_the_end_of_the_budget_keeps_the_pages(api, monkeypatch):
    monkeypatch.setattr(bybit, "CARD_PAUSE", 0.2)
    api(_pages({"purchases": 45}))
    progress = {}
    result = await bybit.snapshot(10, 20, progress, asyncio.get_running_loop().time() + 0.5)
    assert result["errors"] == ["partial"] and not result["transactions"] and result["total_usd"] == "1"
    assert 0 < len(progress["purchases"]["rows"]) < 45
    monkeypatch.setattr(bybit, "CARD_PAUSE", 0)
    assert len((await bybit.snapshot(10, 20, progress))["transactions"]) == 45


async def test_a_changed_list_is_read_from_its_first_page(api):
    api(_pages({"purchases": 12}))
    progress = {}
    await bybit.snapshot(10, 20, progress)
    progress["purchases"] = {"page": 1, "size": 10, "total": 11, "rows": progress["purchases"]["rows"][:10]}
    result = await bybit.snapshot(10, 20, progress)
    assert not result["errors"] and len(result["transactions"]) == 12


async def test_rows_that_moved_between_two_calls_are_not_lost(api):
    """One row left the pages already read and one came at the end: the number is the same, `n10` is now on page 1."""
    names = [f"n{n}" for n in range(25)]

    def respond(request):
        if request.method == "GET":
            return {"stat": 0, "total": "1", "list": []}
        params = json.loads(request.content)
        rows = [card(name) for name in names] if params["type"] == "SIDE_QUERY_FINANCIAL_ALL" else []
        first = (params["page"] - 1) * 10
        return {"totalCount": len(rows), "data": rows[first:first + 10]}

    api(respond)
    progress = {}
    await bybit.snapshot(10, 20, progress)
    progress["purchases"] = {"page": 1, "size": 10, "total": 25, "rows": progress["purchases"]["rows"][:10]}
    names[:] = names[1:] + ["late"]
    result = await bybit.snapshot(10, 20, progress)
    fresh = await bybit.snapshot(10, 20)
    assert len(result["transactions"]) == 25 and result["transactions"] == fresh["transactions"]


@pytest.mark.parametrize("encoded", [True, False])
async def test_rsa_signature(api, monkeypatch, tmp_path, encoded):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption())
    monkeypatch.delenv("VERA_BYBIT_API_SECRET")
    if encoded:
        monkeypatch.setenv("VERA_BYBIT_PRIVATE_KEY_B64", base64.b64encode(pem).decode())
    else:
        path = tmp_path / "fixture.pem"
        path.write_bytes(pem)
        monkeypatch.setenv("VERA_BYBIT_PRIVATE_KEY_FILE", str(path))
    api(lambda req: {"stat": 0, "total": "0"} if req.method == "GET" else {"totalCount": 0, "data": []},
        key.public_key())
    assert (await bybit.snapshot(10, 20))["errors"] == []


async def test_misconfiguration_never_sends(api, monkeypatch):
    original = bybit.account_scope()
    monkeypatch.setenv("VERA_BYBIT_API_KEY", "rotated")
    assert original and original != bybit.account_scope()
    monkeypatch.setenv("VERA_BYBIT_PRIVATE_KEY_B64", "invalid")
    assert not bybit.configured() and not bybit.account_scope()
    assert (await bybit.snapshot(10, 20))["errors"] == ["config"]
    monkeypatch.delenv("VERA_BYBIT_API_SECRET")
    assert (await bybit.snapshot(10, 20))["errors"] == ["config"]
    monkeypatch.delenv("VERA_BYBIT_API_KEY")
    monkeypatch.delenv("VERA_BYBIT_PRIVATE_KEY_B64")
    result = await bybit.snapshot(10, 20)
    assert not result["configured"] and not result["errors"]
