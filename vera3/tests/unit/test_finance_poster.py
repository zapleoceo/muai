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
            "payed_sum": "15000000", "payed_cash": "0", "payed_card": str(15000000 - int(paid)), "date_close": str(int(AT.timestamp() * 1000)), "client_phone": "secret", "print_fiscal": "0", **fields}


class FakeStore:
    """Хранилище в памяти; правила переходов — настоящие (`deposit_repo.transition`)."""

    def __init__(self):
        self.rows, self.state, self.explanations = {}, {}, {}

    async def sync_position(self, source, scope, endpoint):
        return SyncPosition(self.state.get(endpoint, {}).get("cursor_ms"))

    async def record_sync(self, source, scope, endpoint, result):
        old, now = self.state.get(endpoint, {}), datetime.now(UTC).replace(tzinfo=None)
        self.state[endpoint] = {"endpoint": endpoint, "last_attempt_at": now, "ret_code": result.ret_code,
                                "ret_msg": result.ret_msg,
                                "last_ok_at": now if result.ok else old.get("last_ok_at"),
                                "cursor_ms": result.cursor_ms or old.get("cursor_ms")}

    async def scope_report(self, source, scope):
        return list(self.state.values())

    async def account(self, ref, name, currency, kind="deposit"):
        return ref

    async def save_checks(self, account, checks, *, currency, source):
        for c in checks:
            old = self.rows.get((account, c.op, c.number))
            raw = deposit_repo.transition(old and old["raw"], c, "seen", source)
            if raw:
                facts = {"amount": c.amount * deposit_repo._OPS[c.op][1], "day": c.day} if c.amount is not None else {k: old[k] for k in ("amount", "day")}
                self.rows[account, c.op, c.number] = {**facts, "raw": raw, "id": f"{c.op}-{c.number}"}
        return len(checks)

    async def active(self, ref, op):
        return {n: {"day": r["day"], **{k: r["raw"][k] for k in ("proof", "category", "comment")}}
                for (a, o, n), r in self.rows.items() if (a, o) == (ref, op) and r["raw"]["state"] == "charged"}

    async def entries(self, ref):
        return [{"id": r["id"], "op": o, "day": r["day"], "amount": r["amount"], "currency": "VND",
                 "state": r["raw"]["state"], "method": r["raw"]["method"], "description": deposit_repo._OPS[o][2].format(n)}
                for (a, o, n), r in self.rows.items() if a in (ref, ref + deposit_repo.CAFE)]


@pytest.fixture
def server(monkeypatch):
    monkeypatch.setenv("VERA_POSTER_TOKEN", f"{ACCOUNT}:{SECRET}")
    monkeypatch.setenv("VERA_POSTER_ACCOUNT", ACCOUNT)
    monkeypatch.setenv("VERA_POSTER_CLIENT_ID", OWNER)
    monkeypatch.setattr(poster_sync, "PAUSE", 0)
    monkeypatch.setattr(poster_sync, "_flow_cursor", {})
    fake = FakeStore()
    for name in ("sync_position", "record_sync", "scope_report"):
        monkeypatch.setattr(poster_sync.repo, name, getattr(fake, name))
    for name in ("account", "save_checks", "active", "entries"):
        monkeypatch.setattr(deposit_repo, name, getattr(fake, name))
    fake.answers = {poster.CLIENT: {"response": [{"client_id": OWNER, "ewallet": "123400000"}]},
                    poster.CHECKS: {"response": [check("11", 15000000), check("12", 0)]}}
    fake.calls, fake.dated = [], False

    def reply(request):
        method = request.url.path.rsplit("/", 1)[-1]
        fake.calls.append((request.method, method, dict(request.url.params)))
        params = request.url.params
        answer = fake.answers.get(method)
        if method == poster.CASHFLOW and answer is None:
            answer = {"response": [r for r in fake.flows[params["category_id"]]
                                   if params["dateFrom"] <= r["date"][:10].replace("-", "") <= params["dateTo"]]}
        if method == poster.CHECKS and fake.dated:  # как Poster: только чеки, закрытые в эти дни
            answer = {"response": [r for r in answer["response"] if params["dateFrom"] <= datetime.fromtimestamp(
                int(r["date_close"]) / 1000, st.TZ).strftime("%Y%m%d") <= params["dateTo"]]}
        return httpx.Response(answer) if isinstance(answer, int) else httpx.Response(200, json=answer)

    real = httpx.AsyncClient
    monkeypatch.setattr(poster.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(reply)))
    return fake


def flow(number, category, amount, comment, account="1", **fields):
    return {"transaction_id": number, "category_id": category, "amount": str(amount), "comment": comment,
            "account_id": account, "date": "2026-01-07 01:30:00", "delete": "0", **fields}


@pytest.fixture
def cafe(server, monkeypatch):
    """Движение денег кафе: рядом с операциями владельца — чужие."""
    monkeypatch.setenv("VERA_POSTER_TOPUP_CATEGORIES", "70,71")
    monkeypatch.setenv("VERA_POSTER_DIVIDEND_CATEGORIES", "80")
    monkeypatch.setenv("VERA_POSTER_PAYEE", "Тест | Test")
    server.answers[poster.CLIENT]["response"][0].update(firstname="Test ", lastname="Owner")
    server.answers[poster.ACCOUNTS] = {"response": [{"account_id": "1", "type": "1"}, {"account_id": "2", "type": "3"}]}
    server.flows = {
        "70": [flow("1", "70", 20000000, "Test Owner topped up the e-Wallet in cash", "2"),
               flow("2", "70", 700, "Test Ownerson topped up the e-Wallet in cash"),
               flow("3", "70", 900, "Тест депозит")],
        "71": [flow("7", "79", 100, "Test Owner topped up the e-Wallet in cash")], "80": [flow("4", "80", -50000000, " тест", "2"), flow("5", "80", -800, "Чужой secret"),
                         flow("6", "80", -600, "Тест и Чужой")]}
    return server


def shown(server, op):
    return {n: r for (_, o, n), r in server.rows.items() if o == op and r["raw"]["state"] == "charged"}


async def points():
    return (await st.find(balances.STORE, "VND") or {}).get("snapshots", [])


async def test_import_and_repeat(sqlite_db, server):
    assert await poster_sync.tick() == poster_sync.HOUR
    first = dict(server.rows)
    assert await poster_sync.tick() == poster_sync.HOUR
    [row] = [r for (_, op, _), r in server.rows.items() if op == deposit_repo.OP_TYPE]
    assert server.rows == first and row["raw"]["changes"] == []
    assert (row["amount"], row["day"], row["raw"]["number"]) == (Decimal("-150000"), date(2026, 1, 7), "11")
    [point] = await points()
    assert (point["balance"], point["provider"]) == ("1234000", "poster")


async def test_only_read_methods_can_be_called(sqlite_db, server):
    await poster_sync.tick()
    assert {(verb, method) for verb, method, _ in server.calls} == {("GET", poster.CLIENT), ("GET", poster.CHECKS)}
    assert all(p.get("client_id", p.get("id")) == OWNER for _, _, p in server.calls)
    for method in ("clients.addEWalletPayment", "clients.addEWalletTransaction", "clients.updateClient",
                   "clients.getClients", "finance.createTransactions", "finance.updateTransactions"):
        with pytest.raises(poster.PosterError):
            await poster._query(method)
    windows = [(p["dateFrom"], p["dateTo"]) for _, method, p in server.calls if method == poster.CHECKS]
    assert windows[0][0] == "20230101" and windows[-1][1] == f"{ledger.today():%Y%m%d}"
    assert all(left[1] > right[0] for left, right in zip(windows, windows[1:], strict=False))
    before = len(server.calls)
    await poster_sync.tick()
    assert len(server.calls) == before + 2  # дальше — только последнее окно


@pytest.mark.parametrize(("answer", "state"), [
    ([check("11", 0, status="3")], "removed"), ([check("11", 0, status="1", date_close="0")], "open"),
    ([check("11", 0)], "paid_otherwise")])
async def test_cancelled_check_keeps_the_row_and_the_evidence(sqlite_db, server, answer, state):
    await poster_sync.tick()
    server.answers[poster.CHECKS] = {"response": answer}
    await poster_sync.tick()
    await poster_sync.tick()
    [row] = [r for (_, op, _), r in server.rows.items() if op == deposit_repo.OP_TYPE]
    assert row["amount"] == Decimal("-150000") and row["raw"]["state"] == state
    [change] = row["raw"]["changes"]
    assert (change["old"]["state"], change["old"]["amount"], change["new"]["state"]) == ("charged", "150000", state)
    assert change["seen_at"] and change["source"] == "poster:dash.getTransactions"
    [charge] = [r for r in (await overview.read())["items"] if r["kind"] == deposit_repo.OP_TYPE]
    assert (charge["status"], charge["sign"]) == ("cancelled", "")
    # Чек закрыли снова с другой суммой: строка та же, след обоих переходов остаётся.
    server.answers[poster.CHECKS] = {"response": [check("11", 9000000)]}
    await poster_sync.tick()
    [row] = [r for (_, op, _), r in server.rows.items() if op == deposit_repo.OP_TYPE]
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
    assert not {deposit_repo.ORDER, deposit_repo.TOPUP, deposit_repo.DIVIDEND} & set(POSTING_KINDS)
    [charge] = [r for r in report["items"] if r["kind"] == deposit_repo.OP_TYPE]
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
    assert "Остаток: прочитано. Списания по чекам и заказы: нет данных" in str(report["coverage"])


async def test_a_check_is_split_between_deposit_and_order(sqlite_db, server):
    server.answers[poster.CHECKS] = {"response": [
        check("11", 15000000), check("12", 0), check("13", 4000000), check("14", 0, payed_sum="0", payed_card="0")]}
    await poster_sync.tick()
    charges, orders = shown(server, deposit_repo.OP_TYPE), shown(server, deposit_repo.ORDER)
    assert {n: r["amount"] for n, r in charges.items()} == {"11": -150000, "13": -40000}
    assert {n: r["amount"] for n, r in orders.items()} == {"12": -150000, "13": -110000, "14": 0}
    assert [orders[n]["raw"]["method"] for n in ("12", "14")] == ["card", "free"]
    # Заказ переоплатили с депозита: он больше не показан как оплаченный картой.
    server.answers[poster.CHECKS] = {"response": [check("12", 15000000)]}
    await poster_sync.tick()
    assert "12" not in shown(server, deposit_repo.ORDER) and "12" in shown(server, deposit_repo.OP_TYPE)


async def test_only_proven_cash_flow_is_kept(sqlite_db, cafe):
    assert await poster_sync.tick() == poster_sync.HOUR
    [(top, topup)], [(paid, dividend)] = (shown(cafe, op).items() for op in (deposit_repo.TOPUP, deposit_repo.DIVIDEND))
    assert (top, topup["amount"], topup["raw"]["method"], topup["raw"]["proof"]) == ("1", 200000, "cash", "client")
    assert (paid, dividend["amount"], dividend["raw"]["method"], dividend["raw"]["proof"]) == ("4", 500000, "cash", "payee")
    assert topup["day"] == date(2026, 1, 7)
    report = await overview.read()
    text = str(report) + str(cafe.rows) + str(cafe.state)
    assert "Чужой" not in text and "secret" not in text and "Ownerson" not in text
    status = next(c["status"] for c in report["coverage"] if c["source"] == poster_sync.ACCOUNT)
    # 1 234 000 остатка при пополнениях 200 000 и списании 150 000.
    assert "не объяснено 1184000" in status
    assert {r["kind"]: r["sign"] for r in report["items"]} == {
        "deposit_charge": "−", "cafe_order": "−", "deposit_topup": "+", "dividend": "+"}


async def test_confirmed_operation_is_found_in_the_old_history(sqlite_db, cafe, monkeypatch):
    await poster_sync.tick()
    monkeypatch.setenv("VERA_POSTER_CONFIRMED", "3, 6")
    poster_sync._flow_cursor.clear()  # новые настройки приходят с перезапуском
    await poster_sync.tick()
    assert set(shown(cafe, deposit_repo.TOPUP)) == {"1", "3"} and set(shown(cafe, deposit_repo.DIVIDEND)) == {"4", "6"}
    monkeypatch.setenv("VERA_POSTER_CONFIRMED", "")
    poster_sync._flow_cursor.clear()
    await poster_sync.tick()
    assert set(shown(cafe, deposit_repo.TOPUP)) == {"1"} and set(shown(cafe, deposit_repo.DIVIDEND)) == {"4"}


async def test_changed_deleted_and_unread_cash_flow(sqlite_db, cafe, monkeypatch):
    monkeypatch.setattr(ledger, "today", lambda: date(2026, 1, 20))
    await poster_sync.tick()
    cafe.flows["80"][0]["amount"] = "-40000000"
    await poster_sync.tick()
    assert shown(cafe, deposit_repo.DIVIDEND)["4"]["amount"] == 400000 and "1" in shown(cafe, deposit_repo.TOPUP)
    flows = cafe.flows
    cafe.flows = {key: [] for key in flows}  # пустой ответ ничего не удаляет
    await poster_sync.tick()
    assert "4" in shown(cafe, deposit_repo.DIVIDEND)
    cafe.flows = {**flows, "80": flows["80"][1:], "70": flows["70"][1:]}
    await poster_sync.tick()
    assert not shown(cafe, deposit_repo.DIVIDEND) and not shown(cafe, deposit_repo.TOPUP)


async def renamed(cafe, monkeypatch, **change):
    """Имя в карточке клиента сменили, а потом изменилось само пополнение."""
    monkeypatch.setattr(ledger, "today", lambda: date(2026, 1, 20))
    await poster_sync.tick()
    cafe.answers[poster.CLIENT]["response"][0]["firstname"] = "Renamed"
    cafe.flows["70"][0].update(change)
    await poster_sync.tick()
    return shown(cafe, deposit_repo.TOPUP)


async def test_renamed_client_keeps_the_topup_and_sees_its_correction(sqlite_db, cafe, monkeypatch):
    rows = await renamed(cafe, monkeypatch, amount="30000000", date="2026-01-08 10:00:00")
    assert (rows["1"]["amount"], rows["1"]["day"]) == (300000, date(2026, 1, 8)) and set(rows) == {"1"}


async def test_topup_rewritten_to_another_person_is_dropped(sqlite_db, cafe, monkeypatch):
    assert await renamed(cafe, monkeypatch, comment="Test Ownerson topped up the e-Wallet in cash") == {}


async def test_topup_deleted_after_a_renaming_is_dropped(sqlite_db, cafe, monkeypatch):
    assert await renamed(cafe, monkeypatch, delete="1") == {}


async def test_client_name_is_compared_with_case(sqlite_db, cafe):
    cafe.flows["70"][0]["comment"] = "test owner topped up the e-Wallet in cash"
    await poster_sync.tick()
    assert not shown(cafe, deposit_repo.TOPUP)


async def test_empty_category_removes_nothing_while_another_answers(sqlite_db, cafe, monkeypatch):
    monkeypatch.setattr(ledger, "today", lambda: date(2026, 1, 20))
    cafe.flows["71"] = [flow("8", "71", 100, "Test Owner topped up the e-Wallet with a card")]
    await poster_sync.tick()
    assert set(shown(cafe, deposit_repo.TOPUP)) == {"1", "8"}
    cafe.flows["71"] = []
    await poster_sync.tick()
    assert set(shown(cafe, deposit_repo.TOPUP)) == {"1", "8"}
    cafe.flows["71"] = [flow("9", "71", 100, "Чужой")]
    await poster_sync.tick()
    assert set(shown(cafe, deposit_repo.TOPUP)) == {"1"}


def closed(day):
    return str(int(datetime(day.year, day.month, day.day, 5, tzinfo=UTC).timestamp() * 1000))


async def checks_status():
    return (await poster_sync.overview("2026-12-31"))[2]["status"]


async def test_skipped_check_is_counted_and_read_again_until_it_is_clear(sqlite_db, server, monkeypatch):
    server.dated = True
    monkeypatch.setattr(ledger, "today", lambda: date(2026, 1, 20))
    old = date(2024, 11, 15)  # попадает в два соседних окна, после них есть ещё одно
    server.answers[poster.CHECKS]["response"].append(check("13", 15000001, payed_card="0", date_close=closed(old)))
    assert await poster_sync.tick() == poster_sync.HOUR
    assert set(shown(server, deposit_repo.OP_TYPE)) == {"11"} and set(shown(server, deposit_repo.ORDER)) == {"12"}
    assert "пропущено чеков с непонятной оплатой: 1" in await checks_status()
    stuck = server.state[poster_sync.CHECKS]["cursor_ms"]
    assert stuck <= int(closed(old))
    # Проходят месяцы: место пропуска не сдвигается, а новые чеки читаются.
    monkeypatch.setattr(ledger, "today", lambda: date(2026, 6, 1))
    server.answers[poster.CHECKS]["response"].append(check("14", 15000000, date_close=closed(date(2026, 5, 30))))
    await poster_sync.tick()
    assert server.state[poster_sync.CHECKS]["cursor_ms"] == stuck and "14" in shown(server, deposit_repo.OP_TYPE)
    server.answers[poster.CHECKS]["response"][2] = check("13", 15000000, date_close=closed(old))
    await poster_sync.tick()
    assert "13" in shown(server, deposit_repo.OP_TYPE) and "пропущено" not in await checks_status()
    server.calls.clear()
    await poster_sync.tick()
    assert [p["dateFrom"] for _, method, p in server.calls if method == poster.CHECKS] == ["20260501"]


async def test_check_without_the_refund_mark_does_not_stop_the_window(sqlite_db, server, monkeypatch):
    server.dated = True
    monkeypatch.setattr(ledger, "today", lambda: date(2026, 1, 20))
    unmarked = check("13", 0)
    del unmarked["print_fiscal"]
    server.answers[poster.CHECKS]["response"] += [unmarked, check("14", 0, print_fiscal=None)]
    assert await poster_sync.tick() == poster_sync.HOUR
    assert set(shown(server, deposit_repo.OP_TYPE)) == {"11"} and set(shown(server, deposit_repo.ORDER)) == {"12"}
    assert "пропущено чеков с непонятной оплатой: 2" in await checks_status()


async def test_refunded_check_is_no_longer_paid(sqlite_db, server):
    await poster_sync.tick()
    server.answers[poster.CHECKS] = {"response": [check(n, p, print_fiscal="2") for n, p in (("11", 15000000), ("12", 0))]}
    await poster_sync.tick()
    assert not shown(server, deposit_repo.OP_TYPE) and not shown(server, deposit_repo.ORDER)
    assert {r["raw"]["state"] for r in server.rows.values()} == {"refunded"}


async def test_interrupted_history_resumes(sqlite_db, server, monkeypatch):
    read, seen = poster.checks, []

    async def checks(start, end):
        seen.append(start)
        if len(seen) == 2:
            raise poster.PosterError
        return await read(start, end)

    monkeypatch.setattr(poster, "checks", checks)
    assert await poster_sync.tick() == poster_sync.RETRY
    assert await poster_sync.tick() == poster_sync.HOUR
    assert seen[0] == poster_sync.BEGIN and seen[1] == seen[2] > seen[0]


async def test_bank_pair_is_only_a_unique_hint():
    def mine(ident, kind, sign):
        return {"id": ident, "kind": kind, "sign": sign, "currency": "VND", "amount": "500", "movement_day": "2026-01-07", "note": ""}

    def bank(ident, kind, day, **fields):
        return {"id": ident, "kind": kind, "currency": "VND", "amount": "500.00", "movement_day": day, "title": "Банк", **fields}

    paid, order = mine("d", "dividend", "+"), mine("o", "cafe_order", "−")
    poster_sync.propose([paid, order], [bank("1", "income", "2026-01-09"), bank("2", "expense", "2026-01-07"),
                                        bank("3", "expense", "2026-01-08"), bank("4", "income", "2026-01-20")])
    assert paid["match"] == "1" and "возможно" in paid["note"]
    assert "match" not in order and order["note"] == ""  # два варианта — подсказки нет
    returned, withdrawn = mine("r", "dividend", "−"), mine("w", "deposit_topup", "−")
    poster_sync.propose([returned], [bank("1", "income", "2026-01-07"), bank("2", "expense", "2026-01-09")])
    poster_sync.propose([withdrawn], [bank("1", "income", "2026-01-07"), bank("2", "expense", "2026-01-07")])
    assert (returned["match"], withdrawn["match"]) == ("2", "1")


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
        await view.get_by_text("в расходы не входит", exact=False).first.wait_for()
        assert await view.locator('.fin-entry[data-direction="deposit"]').count() == 1
        assert await view.locator('.fin-entry[data-direction="expense"]').get_by_text("Заказ оплачен: картой", exact=False).count() == 1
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
