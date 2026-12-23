"""Депозит Poster: вымышленный клиент и чеки, без сети."""
from datetime import UTC, date, datetime
from decimal import Decimal

import httpx
import pytest
from dashboard.console.finance import (
    balances,
    ledger,
    overview,
    poster,
    poster_sync,
    scope,
)
from dashboard.console.studio_team import state as st
from vera_shared.finance.repo import SyncPosition

pytestmark = pytest.mark.asyncio
OWNER, OTHER = "501", "777"
AT = datetime(2026, 1, 6, 18, 30, tzinfo=UTC)  # 01:30 7 января по ICT


def check(number, paid, client=OWNER, status="2"):
    return {"transaction_id": number, "client_id": client, "status": status, "payed_ewallet": str(paid),
            "payed_sum": "15000000", "date_close": str(int(AT.timestamp() * 1000)), "client_phone": "secret"}


class FakeRepo:
    def __init__(self):
        self.ops, self.state, self.starts = {}, {}, []

    async def sync_position(self, source, scope_, endpoint):
        return SyncPosition(self.state.get(endpoint, {}).get("cursor_ms"))

    async def poster_account(self, scope_, name, currency):
        assert scope_ == poster.account_scope() and currency == "VND"
        return 1

    async def delete_operations(self, account, hashes):
        for key in hashes:
            self.ops.pop(key, None)

    async def upsert_operations(self, account, ops):
        self.ops.update({op.external_hash: op for op in ops})
        return len(ops)

    async def record_sync(self, source, scope_, endpoint, result):
        old, now = self.state.get(endpoint, {}), datetime.now(UTC).replace(tzinfo=None)
        self.state[endpoint] = {"endpoint": endpoint, "last_attempt_at": now, "ret_code": result.ret_code,
                                "last_ok_at": now if result.ok else old.get("last_ok_at"),
                                "cursor_ms": result.cursor_ms or old.get("cursor_ms")}

    async def sync_report(self, source, scope_):
        return list(self.state.values())

    async def account_operations(self, ref):
        assert {ref} == poster.account_refs()
        return [{"external_hash": o.external_hash, "day": o.day, "amount": o.amount, "currency": o.currency,
                 "description": o.description} for o in self.ops.values()]


@pytest.fixture
def server(monkeypatch):
    monkeypatch.setenv("VERA_POSTER_TOKEN", "fixture")
    monkeypatch.setenv("VERA_POSTER_CLIENT_ID", OWNER)
    monkeypatch.setattr(ledger, "today", lambda: datetime.now(st.TZ).date())
    fake = FakeRepo()
    for name in ("sync_position", "poster_account", "delete_operations", "upsert_operations", "record_sync",
                 "sync_report", "account_operations"):
        monkeypatch.setattr(poster_sync.repo, name, getattr(fake, name))
    fake.answers = {poster.CLIENT: {"response": [{"client_id": OWNER, "ewallet": "123400000"}]},
                    poster.CHECKS: {"response": [check("11", 15000000), check("12", 0), check("13", 900, OTHER)]}}
    fake.calls = []

    def reply(request):
        method = request.url.path.rsplit("/", 1)[-1]
        fake.calls.append((request.method, method, dict(request.url.params)))
        answer = fake.answers[method]
        return httpx.Response(answer) if isinstance(answer, int) else httpx.Response(200, json=answer)

    real = httpx.AsyncClient
    monkeypatch.setattr(poster.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(reply)))
    return fake


async def points():
    return (await st.find(balances.STORE, "VND") or {}).get("snapshots", [])


async def test_import_and_repeat(sqlite_db, server):
    assert await poster_sync.tick() == poster_sync.HOUR
    first = dict(server.ops)
    assert await poster_sync.tick() == poster_sync.HOUR
    assert server.ops == first and list(first) == ["poster:11"]  # без чека без депозита и чужого чека
    op = first["poster:11"]
    assert (op.amount, op.currency, op.day, op.op_type) == (Decimal("-150000"), "VND", date(2026, 1, 7), "withdrawal")
    assert op.raw == {"transaction_id": "11", "payed_sum": "150000"}
    [point] = await points()
    assert (point["balance"], point["provider"]) == ("1234000", "poster") and point["observed_at"]
    assert {(verb, method) for verb, method, _ in server.calls} == {("GET", poster.CLIENT), ("GET", poster.CHECKS)}
    assert all(p.get("client_id", p.get("id")) == OWNER for _, _, p in server.calls)


async def test_top_up_moves_the_balance_without_inventing_an_operation(sqlite_db, server):
    await poster_sync.tick()
    server.answers[poster.CLIENT]["response"][0]["ewallet"] = "223400000"
    await poster_sync.tick()
    assert [p["balance"] for p in await points()] == ["2234000"]
    assert list(server.ops) == ["poster:11"] and not await st.rows(ledger.STORE)


async def test_removed_check_takes_its_charge_away(sqlite_db, server):
    await poster_sync.tick()
    server.answers[poster.CHECKS] = {"response": [check("11", 15000000, status="3")]}
    await poster_sync.tick()
    assert not server.ops


@pytest.mark.parametrize("answer", [{"response": []}, {"error": 10}, {"error": {"code": 10, "message": "x"}}, 500,
                                    {"response": [{"client_id": OTHER, "ewallet": "900"}]},
                                    {"response": [{"client_id": OWNER}]}])
async def test_no_data_and_refusals_are_not_zero(sqlite_db, server, answer):
    server.answers = {poster.CLIENT: answer, poster.CHECKS: {"error": 10}}
    assert await poster_sync.tick() == poster_sync.RETRY
    assert await points() == [] and not server.ops
    report = await overview.read()
    assert "VND" not in report["balances"]["currencies"]
    [row] = [c for c in report["connections"] if c["connection"] == "Poster"]
    assert row["contact"] is None
    [reading] = [c for c in report["coverage"] if c["source"] == poster_sync.ACCOUNT]
    assert "нет данных" in reading["status"] and "код 10" in reading["status"]


async def test_failure_keeps_the_last_balance_and_says_so(sqlite_db, server):
    await poster_sync.tick()
    server.answers[poster.CLIENT] = {"error": 10}
    await poster_sync.tick()
    assert [p["balance"] for p in await points()] == ["1234000"]
    report = await overview.read()
    assert any("показаны прежние данные" in c["status"] for c in report["coverage"])


async def test_overview_counts_the_deposit_and_lists_charges(sqlite_db, server):
    await poster_sync.tick()
    report = await overview.read()
    assert report["balances"]["currencies"]["VND"]["totals"][-1] == "1234000"
    [row] = report["items"]
    assert (row["amount"], row["currency"], row["kind"], row["origin"]) == ("150000", "VND", "expense", "statement")
    assert row["title"] == "Veranda, чек № 11" and row["id"] == "statement:poster:11"
    assert [c["contact"] is not None for c in report["connections"] if c["connection"] == "Poster"] == [True]
    assert "secret" not in str(report)


async def test_off_without_settings_and_outside_the_inbox(sqlite_db, server, monkeypatch):
    assert not (poster.account_refs() & await scope.confirmed_refs())
    monkeypatch.delenv("VERA_POSTER_CLIENT_ID")
    await poster_sync.tick()
    assert not server.calls and poster.account_refs() == set()
    assert not any(c["connection"] == "Poster" for c in (await overview.read())["connections"])
