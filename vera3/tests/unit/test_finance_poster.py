"""Депозит Poster: вымышленные аккаунт, клиент и чеки, без сети."""
from dataclasses import replace
from datetime import UTC, date, datetime
from decimal import Decimal
from uuid import uuid4

import httpx
import pytest
import test_console_browser as browser
from dashboard.console.finance import balances, ledger, overview, poster, poster_sync
from dashboard.console.studio_team import state as st
from vera_shared.finance import deposit_repo
from vera_shared.finance.repo import SyncPosition
from vera_shared.finance.scope import POSTING_KINDS

chromium = browser.chromium
served = browser.served
pytestmark = pytest.mark.asyncio
OWNER, OTHER = "501", "777"
ACCOUNT = "100200"
SECRET = "0" * 32
AT = datetime(2026, 1, 6, 18, 30, tzinfo=UTC)  # 01:30 7 января по ICT


def check(number, paid, client=OWNER, status="2", **fields):
    return {"transaction_id": number, "client_id": client, "status": status, "payed_ewallet": str(paid),
            "payed_sum": "15000000", "date_close": str(int(AT.timestamp() * 1000)), "client_phone": "secret", **fields}


class FakeStore:
    """Хранилище в памяти; правила переходов — настоящие (`deposit_repo.transition`)."""

    def __init__(self):
        self.rows, self.state, self.explanations = {}, {}, {}

    async def sync_position(self, source, scope, endpoint):
        return SyncPosition(self.state.get(endpoint, {}).get("cursor_ms"))

    async def record_sync(self, source, scope, endpoint, result):
        old, now = self.state.get(endpoint, {}), datetime.now(UTC).replace(tzinfo=None)
        self.state[endpoint] = {"endpoint": endpoint, "last_attempt_at": now, "ret_code": result.ret_code,
                                "last_ok_at": now if result.ok else old.get("last_ok_at"),
                                "cursor_ms": result.cursor_ms or old.get("cursor_ms")}

    async def scope_report(self, source, scope):
        return list(self.state.values())

    async def account(self, ref, name, currency):
        return ref

    async def save_checks(self, account, checks, *, currency, source):
        for c in checks:
            old = self.rows.get((account, c.number))
            raw = deposit_repo.transition(old and old["raw"], c, "seen", source)
            if raw:
                facts = {"amount": -c.amount, "day": c.day} if c.amount else {k: old[k] for k in ("amount", "day")}
                self.rows[account, c.number] = {**facts, "raw": raw, "id": int(c.number)}
        return len(checks)

    async def charges(self, ref):
        return [{"id": r["id"], "day": r["day"], "amount": r["amount"], "currency": "VND", "state": r["raw"]["state"],
                 "description": "Veranda, чек № " + n} for (a, n), r in self.rows.items() if a == ref]


@pytest.fixture
def server(monkeypatch):
    monkeypatch.setenv("VERA_POSTER_TOKEN", f"{ACCOUNT}:{SECRET}")
    monkeypatch.setenv("VERA_POSTER_ACCOUNT", ACCOUNT)
    monkeypatch.setenv("VERA_POSTER_CLIENT_ID", OWNER)
    fake = FakeStore()
    for name in ("sync_position", "record_sync", "scope_report"):
        monkeypatch.setattr(poster_sync.repo, name, getattr(fake, name))
    for name in ("account", "save_checks", "charges"):
        monkeypatch.setattr(deposit_repo, name, getattr(fake, name))
    fake.answers = {poster.CLIENT: {"response": [{"client_id": OWNER, "ewallet": "123400000"}]},
                    poster.CHECKS: {"response": [check("11", 15000000), check("12", 0)]}}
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
    first = dict(server.rows)
    assert await poster_sync.tick() == poster_sync.HOUR
    [row] = server.rows.values()
    assert server.rows == first and row["raw"]["changes"] == []
    assert (row["amount"], row["day"], row["raw"]["number"]) == (Decimal("-150000"), date(2026, 1, 7), "11")
    [point] = await points()
    assert (point["balance"], point["provider"]) == ("1234000", "poster")


async def test_only_two_read_methods_can_be_called(sqlite_db, server):
    await poster_sync.tick()
    assert [(verb, method) for verb, method, _ in server.calls] == [("GET", poster.CLIENT), ("GET", poster.CHECKS)]
    assert all(p.get("client_id", p.get("id")) == OWNER for _, _, p in server.calls)
    for method in ("clients.addEWalletPayment", "clients.addEWalletTransaction", "clients.updateClient",
                   "clients.getClients", "finance.createTransactions"):
        with pytest.raises(poster.PosterError):
            await poster._query(method)
    assert len(server.calls) == 2


@pytest.mark.parametrize(("answer", "state"), [
    ([check("11", 0, status="3")], "removed"), ([check("11", 0, status="1", date_close="0")], "open"),
    ([check("11", 0)], "paid_otherwise")])
async def test_cancelled_check_keeps_the_row_and_the_evidence(sqlite_db, server, answer, state):
    await poster_sync.tick()
    server.answers[poster.CHECKS] = {"response": answer}
    await poster_sync.tick()
    await poster_sync.tick()
    [row] = server.rows.values()
    assert row["amount"] == Decimal("-150000") and row["raw"]["state"] == state
    [change] = row["raw"]["changes"]
    assert (change["old"]["state"], change["old"]["amount"], change["new"]["state"]) == ("charged", "150000", state)
    assert change["seen_at"] and change["source"] == "poster:dash.getTransactions"
    [shown] = (await overview.read())["items"]
    assert shown["status"] == "cancelled"
    # Чек закрыли снова с другой суммой: строка та же, след обоих переходов остаётся.
    server.answers[poster.CHECKS] = {"response": [check("11", 9000000)]}
    await poster_sync.tick()
    [row] = server.rows.values()
    assert row["amount"] == Decimal("-90000") and [c["new"]["state"] for c in row["raw"]["changes"]] == [state, "charged"]


@pytest.mark.parametrize("answer", [
    {"response": []}, {"response": [check("11", 0, status="4")]}, {"response": None}, {"error": 10}, 500,
    {"response": [{k: v for k, v in check("11", 0).items() if k != "payed_ewallet"}]},
    {"response": [check("11", 0), check("13", 900, OTHER)]}])
async def test_unclear_answer_keeps_previous_charges(sqlite_db, server, answer):
    await poster_sync.tick()
    before = dict(server.rows)
    server.answers[poster.CHECKS] = answer
    await poster_sync.tick()
    assert server.rows == before


@pytest.mark.parametrize("answer", [{"response": []}, {"error": 10}, {"error": {"code": 10, "message": "x"}}, 500,
                                    {"response": [{"client_id": OTHER, "ewallet": "900"}]},
                                    {"response": [{"client_id": OWNER}]}])
async def test_no_data_and_refusals_are_not_zero(sqlite_db, server, answer):
    server.answers = {poster.CLIENT: answer, poster.CHECKS: {"error": 10}}
    assert await poster_sync.tick() == poster_sync.RETRY
    assert await points() == [] and not server.rows
    report = await overview.read()
    assert "VND" not in report["balances"]["currencies"]
    [row] = [c for c in report["connections"] if c["connection"] == "Poster"]
    [reading] = [c for c in report["coverage"] if c["source"] == poster_sync.ACCOUNT]
    assert row["contact"] is None and "нет данных" in reading["status"] and "код 10" in reading["status"]


@pytest.mark.parametrize(("name", "value"), [
    ("CLIENT_ID", ""), ("CLIENT_ID", "0"), ("CLIENT_ID", "5x"), ("ACCOUNT", ""), ("ACCOUNT", "100201"),
    ("TOKEN", ""), ("TOKEN", SECRET), ("TOKEN", f"{ACCOUNT}:"), ("TOKEN", f"100201:{SECRET}")])
async def test_unconfirmed_settings_read_nothing_and_say_so(sqlite_db, server, monkeypatch, name, value):
    monkeypatch.setenv("VERA_POSTER_" + name, value)
    await poster_sync.tick()
    assert not server.calls and not server.state and poster.account_scope() == ""
    report = await overview.read()
    assert not any(c["connection"] == "Poster" for c in report["connections"])
    assert "Чтение выключено" in next(c["status"] for c in report["coverage"] if c["source"] == poster_sync.ACCOUNT)


async def test_same_client_id_in_another_account_is_another_deposit(sqlite_db, server, monkeypatch):
    await poster_sync.tick()
    mine = poster.account_scope()
    monkeypatch.setenv("VERA_POSTER_ACCOUNT", "100201")
    monkeypatch.setenv("VERA_POSTER_TOKEN", f"100201:{SECRET}")
    assert poster.account_scope() != mine
    assert (await overview.read())["items"] == []


async def test_source_is_absent_without_any_setting(sqlite_db, server, monkeypatch):
    for name in ("TOKEN", "ACCOUNT", "CLIENT_ID"):
        monkeypatch.delenv("VERA_POSTER_" + name)
    assert all(c["source"] != poster_sync.ACCOUNT for c in (await overview.read())["coverage"])


async def test_charges_are_never_a_second_expense(sqlite_db, server):
    today = ledger.today()
    top_up = ledger.Record(rev=0, kind="expense", currency="VND", amount="500000", title="Пополнение", day=today)
    await st.edit(ledger.STORE, str(uuid4()), 0, {**top_up.clean(), "source": "Вручную"})
    before = ledger.dashboard(await st.rows(ledger.STORE), "")
    await poster_sync.tick()
    assert ledger.dashboard(await st.rows(ledger.STORE), "") == before
    assert deposit_repo.OP_TYPE not in POSTING_KINDS  # лента, Входящие, Финансист и fin_postings берут только их
    report = await overview.read()
    [charge] = [r for r in report["items"] if r["origin"] == "deposit"]
    assert (charge["kind"], charge["status"], charge["amount"]) == ("deposit_charge", "funding_unknown", "150000")
    assert [r["kind"] for r in report["items"] if r["origin"] != "deposit"] == ["expense"]
    assert "в расходы не входят" in str(report["coverage"]) and "secret" not in str(report)
    deposit = next(a for a in report["balances"]["currencies"]["VND"]["accounts"] if a["account"] == poster_sync.ACCOUNT)
    assert deposit["values"][-1] == "1234000" and not deposit["excluded"]


async def test_same_balance_refreshes_its_freshness(sqlite_db, server):
    await poster_sync.tick()
    doc = await st.find(balances.STORE, "VND")
    old = "2026-01-01T00:00:00+07:00"
    doc["snapshots"][0]["observed_at"] = old
    await st.put(balances.STORE, "VND", doc)
    await poster_sync.tick()
    [point] = await points()
    assert point["balance"] == "1234000" and point["observed_at"] > old


async def test_failed_checks_do_not_touch_the_balance_freshness(sqlite_db, server):
    server.answers[poster.CHECKS] = {"error": 10}
    await poster_sync.tick()
    report = await overview.read()
    assert next(c for c in report["connections"] if c["connection"] == "Poster")["contact"]
    assert "Остаток: прочитано. Списания по чекам: нет данных" in str(report["coverage"])


async def test_transition_ignores_a_check_that_never_charged():
    gone = deposit_repo.Check("5", "removed")
    assert deposit_repo.transition(None, gone, "t", "s") is None
    paid = deposit_repo.Check("5", "charged", AT, AT.date(), Decimal(7), Decimal(9))
    raw = deposit_repo.transition(None, paid, "t", "s")
    assert deposit_repo.transition(raw, paid, "t", "s") is None
    assert len(deposit_repo.transition(raw, replace(paid, amount=Decimal(8)), "t", "s")["changes"]) == 1


async def test_zero_deposit_and_the_toggle(served, chromium, server):
    server.answers[poster.CLIENT]["response"][0]["ewallet"] = "0"
    await poster_sync.tick()
    page, errors = await browser.open_console(chromium, served, 1280, "#finance")
    try:
        view = browser.window(page, "finance").locator(".fin-page")
        await view.get_by_text("в расходы не входит", exact=False).wait_for()
        assert await view.locator('.fin-entry[data-direction="deposit"]').count() == 1
        await view.get_by_role("button", name="Источники", exact=True).click()
        sources = view.get_by_role("region", name="Источники счетов")
        await sources.get_by_text(poster_sync.ACCOUNT, exact=True).wait_for()
        await sources.get_by_label("Показывать нулевые балансы", exact=True).click()
        await sources.get_by_text("Скрыто счетов с нулём: 1", exact=False).wait_for()
        # Последнее удачное чтение остатка устарело: ноль больше не подтверждён и счёт виден.
        server.state[poster.CLIENT]["last_ok_at"] = datetime(2026, 1, 1)
        await view.get_by_role("button", name="Обновить финансы", exact=True).click()
        await sources.get_by_text(poster_sync.ACCOUNT, exact=True).wait_for()
        assert not errors
    finally:
        await page.context.close()
