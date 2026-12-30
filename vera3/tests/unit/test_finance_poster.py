"""Депозит Poster: вымышленные аккаунт, клиент и чеки, без сети."""
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import httpx
import pytest
from dashboard.console.finance import (
    balances,
    ledger,
    overview,
    poster,
    poster_coverage,
    poster_names,
    poster_overview,
    poster_owner,
    poster_review,
    poster_rows,
    poster_sync,
)
from dashboard.console.studio_team import state as st
from fastapi import HTTPException
from vera_shared.finance import deposit_repo
from vera_shared.finance.repo import SyncPosition
from vera_shared.finance.scope import POSTING_KINDS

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
                self.rows[account, c.op, c.number] = {**facts, "raw": raw, "id": f"{c.op}-{c.number}",
                                                       "at": c.at or old["at"]}
        return len(checks)

    async def active(self, ref, op):
        return {n: {"day": r["day"], **{k: r["raw"][k] for k in ("proof", "category", "comment", "method", "state")}}
                for (a, o, n), r in self.rows.items() if (a, o) == (ref, op) and r["raw"]["state"] in ("charged", "missing")}

    async def entries(self, ref):
        return [{"id": r["id"], "op": o, "day": r["day"], "at": r["at"], "amount": r["amount"], "currency": "VND",
                 "number": n, **{k: r["raw"][k] for k in ("state", "method", "proof", "category", "comment", "check_sum")}, "description": deposit_repo._OPS[o][2].format(n)}
                for (a, o, n), r in self.rows.items() if a in (ref, ref + deposit_repo.CAFE)]

    async def locked(self, session, ident):
        return next(r for r in [r for a, _, _ in self.rows for r in await self.entries(a)] if r["id"] == ident)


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
    for name in ("account", "save_checks", "active", "entries", "locked"):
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
    monkeypatch.setenv("VERA_POSTER_PAYEE", "Тест | Test | Test Owner")
    server.answers[poster.CLIENT]["response"][0].update(firstname="Test ", lastname="Owner")
    server.answers[poster.ACCOUNTS] = {"response": [{"account_id": "1", "type": "1"}, {"account_id": "2", "type": "3"}]}
    server.flows = {
        "70": [flow("1", "70", 20000000, "Test Owner topped up the e-Wallet in cash", "2"),
               flow("2", "70", 700, "Test Ownerson topped up the e-Wallet in cash"),
               flow("3", "70", 900, "Тест депозит")],
        "71": [flow("7", "79", 100, "Test Owner topped up the e-Wallet in cash")], "80": [flow("4", "80", -50000000, " Test Owner", "2"), flow("5", "80", -800, "Чужой secret"),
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
    [reading] = [c for c in report["coverage"] if c["source"] == poster_names.ACCOUNT]
    assert row["contact"] is None and "Остаток: неизвестно" in reading["status"] and "код 10" in reading["status"]


@pytest.mark.parametrize(("name", "value"), [
    ("CLIENT_ID", ""), ("CLIENT_ID", "0"), ("CLIENT_ID", "5x"), ("ACCOUNT", ""), ("ACCOUNT", "100201"),
    ("TOKEN", ""), ("TOKEN", SECRET), ("TOKEN", f"{ACCOUNT}:"), ("TOKEN", f"100201:{SECRET}")])
async def test_unconfirmed_settings_read_nothing_and_say_so(sqlite_db, server, monkeypatch, name, value):
    monkeypatch.setenv("VERA_POSTER_" + name, value)
    await poster_sync.tick()
    assert not server.calls and not server.state and poster.account_scope() == ""
    report = await overview.read()
    assert not any(c["connection"] == "Poster" for c in report["connections"])
    assert "Чтение выключено" in next(c["status"] for c in report["coverage"] if c["source"] == poster_names.ACCOUNT)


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
    assert all(c["source"] != poster_names.ACCOUNT for c in (await overview.read())["coverage"])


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
    assert (charge["kind"], charge["status"], charge["amount"]) == ("deposit_charge", poster_rows.SPENT, "150000")
    assert [r["kind"] for r in report["items"] if r["origin"] != "deposit"] == ["expense"]
    assert "Оплата с депозита входит в расходы" in str(report["coverage"]) and "secret" not in str(report)
    deposit = next(a for a in report["balances"]["currencies"]["VND"]["accounts"] if a["account"] == poster_names.ACCOUNT)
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
    assert "Остаток: прочитано. Списания по чекам и заказы: неизвестно, чтение не удалось" in str(report["coverage"])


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


async def rows_of(op):
    return {r["id"].rpartition("-")[2]: r for r in (await overview.read())["items"] if r["kind"] == op}


async def decide(op, number, mine):
    seen = (await rows_of(op))[number]["seen"]
    return await poster_overview.decide(poster_review.Decision(id=f"deposit:{op}-{number}", seen=seen, mine=mine))


TOPUP, DIVIDEND = deposit_repo.TOPUP, deposit_repo.DIVIDEND


async def test_poster_facts_are_enough_and_a_bare_name_is_a_question(sqlite_db, cafe):
    cafe.flows["70"].append(flow("10", "70", 20000000, "Test Owner topped up the e-Wallet in cash", "2"))
    assert await poster_sync.tick() == poster_sync.HOUR
    topups, dividends = await rows_of(TOPUP), await rows_of(DIVIDEND)
    assert set(topups) == {"1", "3", "10"} and set(dividends) == {"4", "6"}
    for row in (topups["1"], topups["10"], dividends["4"]):
        assert (row["account_owner"], row["status"], row["sign"], row["review"]) == ("self", "reference", "+", "auto")
    for row in (topups["3"], dividends["6"]):  # имя без доказательства; два получателя
        assert (row["account_owner"], row["status"], row["sign"], row["review"]) == ("unknown", "unknown", "", "pending")
        assert row["note"] == "Нужно подтвердить"
    text = str(await overview.read()) + str(cafe.rows) + str(cafe.state)
    assert "Чужой" not in text and "secret" not in text and "Ownerson" not in text
    assert "Пополнения: прочитано, нужно подтвердить: 1. Дивиденды: прочитано, нужно подтвердить: 1." in text
    # Подтверждение действует на одну операцию и переживает следующее чтение.
    assert (await decide(TOPUP, "3", True))["account_owner"] == "self"
    await poster_sync.tick()
    assert (await rows_of(TOPUP))["3"]["review"] == "decided"


async def test_orders_and_charges_of_the_client_are_never_a_question(sqlite_db, cafe):
    await poster_sync.tick()
    for op in (deposit_repo.OP_TYPE, deposit_repo.ORDER):
        rows = (await rows_of(op)).values()
        assert rows and all((r["account_owner"], r["review"]) == ("self", "") for r in rows)


async def test_own_dividends_and_topups_stay_out_of_income_and_expense(sqlite_db, cafe):
    today = ledger.today()
    paid = ledger.Record(rev=0, kind="income", currency="VND", amount="500000", title="Поступление", day=today)
    await st.edit(ledger.STORE, str(uuid4()), 0, {**paid.clean(), "source": "Вручную"})
    before = ledger.dashboard(await st.rows(ledger.STORE), "")
    await poster_sync.tick()
    assert (await rows_of(DIVIDEND))["4"]["account_owner"] == (await rows_of(TOPUP))["1"]["account_owner"] == "self"
    assert ledger.dashboard(await st.rows(ledger.STORE), "") == before
    assert [r["kind"] for r in (await overview.read())["items"] if r["origin"] == "ledger"] == ["income"]


@pytest.mark.parametrize(("comment", "mine"), [
    ("Тест Владелец", True), (" тест владелец. ", True), ("Тест", False), ("Дивиденды Тест Владелец 1.200.000 со счета", True),
    ("Тест Владелец дивиденды часть счет Степана", True), ("Дивиденды Тест Владелец перевод со счета Степана 5млн", True),
    ("Тест Владелец (ушло за краску)", False), ("Тест Владелец. В счёт краски.", False), ("Вторая половина дивидендов Тест Владелец 700т", True),
    ("Created by someone@example.com тест владелец", True), ("Created by someone@example.comДивиденды Тест Владелец", True),
    ("Тест Владелец Чужой", False), ("Чужой Тест Владелец", False), ("Тест Владелец, Чужой", False), ("Тест Владелец + Чужой", False), ("Тест Владелец и Чужой", False),
    ("Тест Владелец/Чужой", False), ("Тест Владелец со счета Чужой", False), ("Дивиденды Чужой со счета Тест Владелеца", False),
    ("не Тест Владелец", False), ("Тест Владелец?", False), ("Тест Владелец Тест Владелец", False), ("Тест Владелецов", False),
    ("Created by test@example.com", False), ("", False)])
async def test_dividend_is_his_only_when_he_is_the_only_payee(comment, mine):
    assert poster_owner.is_only_payee(comment, "тест владелец") is mine


async def test_client_with_one_name_is_not_proof(sqlite_db, cafe):
    cafe.answers[poster.CLIENT]["response"][0].update(firstname="Test", lastname="")
    cafe.flows["70"][0]["comment"] = "Test topped up the e-Wallet in cash"
    await poster_sync.tick()
    assert (await rows_of(TOPUP))["1"]["review"] == "pending"


async def test_payee_removed_from_settings_is_a_question_again(sqlite_db, cafe, monkeypatch):
    monkeypatch.setattr(ledger, "today", lambda: date(2026, 1, 20))
    await poster_sync.tick()
    monkeypatch.setenv("VERA_POSTER_PAYEE", "Test")
    await poster_sync.tick()
    assert (await rows_of(DIVIDEND))["4"]["review"] == "pending"


DAY = timedelta(days=1)


def entry(ident, op, day, amount, **fields):
    return {"id": ident, "op": op, "number": ident, "at": AT + day * DAY, "amount": Decimal(amount), "state": "charged",
            "method": "account", "proof": "mention" if op == TOPUP else None, "category": "70", "comment": "h" + ident,
            "check_sum": None, **fields}


def spent(ident, day, amount, check_sum):
    return entry(ident, deposit_repo.OP_TYPE, day, -amount, check_sum=str(check_sum))


def mine_of(rows, points=(), decisions=None):
    return {ident: o.mine for ident, o in poster_owner.owners(rows, decisions or {}, points, covered=lambda start, end: True).items()}


async def test_topup_is_proven_by_the_change_of_the_deposit():
    # Оба чека с доплатой подтверждают нулевой остаток на границах интервала.
    start = spent("opening", -1, 100, 300)
    rows = [start, entry("t", TOPUP, 0, 500), spent("a", 1, 300, 300), spent("b", 2, 200, 900)]
    assert mine_of(rows)["t"] is True
    ownership = mine_of([*rows, entry("other", TOPUP, 1, 70)])
    assert (ownership["t"], ownership["other"]) == (True, None)
    # Полное покрытие импорта не доказывает ноль до первого известного остатка.
    assert mine_of(rows[1:])["t"] is None
    candidate = entry("unknown", TOPUP, 0, 100)
    assert mine_of([candidate], [(AT + DAY, Decimal(100))])["unknown"] is None
    # Два одинаковых пополнения не различить, пропавшая операция и лишний донг ничего не доказывают.
    assert mine_of([*rows, entry("twin", TOPUP, 1, 500)])["t"] is None
    assert mine_of([*rows, entry("gone", TOPUP, 1, 9, state="missing")])["t"] is None
    assert mine_of([start, entry("t", TOPUP, 0, 501), *rows[2:]])["t"] is None
    # Чек оплачен полностью: был ли после него ноль, неизвестно.
    assert mine_of([*rows[:-1], spent("b", 2, 200, 200)])["t"] is None


async def test_topup_is_proven_between_two_readings():
    rows = [entry("t", TOPUP, 1, 500), entry("sure", TOPUP, 1, 40, proof="client"), spent("a", 1, 100, 100)]
    points = [(AT, Decimal(1000)), (AT + 2 * DAY, Decimal(1440))]
    assert mine_of(rows, points)["t"] is True
    assert mine_of(rows, [points[0], (AT + 2 * DAY, Decimal(940))])["t"] is None  # остаток не вырос: пополнил другой человек
    assert mine_of(rows, points[:1])["t"] is None  # второго остатка ещё нет
    seen = {"mine": False, "seen": poster_owner.fingerprint(rows[0])}
    assert mine_of(rows, points, {poster_owner.key(TOPUP, "t"): seen})["t"] is False  # решение владельца сильнее


async def test_owner_can_reject_and_return_a_candidate(sqlite_db, cafe):
    await poster_sync.tick()
    row = await decide(DIVIDEND, "6", False)
    assert (row["account_owner"], row["status"], row["sign"], row["review"]) == ("unknown", "cancelled", "", "decided")
    assert (await decide(DIVIDEND, "6", None))["review"] == "pending"
    for op, number in ((deposit_repo.OP_TYPE, "11"), (DIVIDEND, "999")):
        with pytest.raises(HTTPException) as refused:
            await poster_overview.decide(poster_review.Decision(id=f"deposit:{op}-{number}", seen="", mine=True))
        assert refused.value.status_code == 404


async def test_number_from_settings_is_only_a_candidate(sqlite_db, cafe, monkeypatch):
    cafe.flows["80"].append(flow("20", "80", -700, "аванс"))
    monkeypatch.setenv("VERA_POSTER_CANDIDATES", "20")
    await poster_sync.tick()
    row = (await rows_of(DIVIDEND))["20"]
    assert (row["account_owner"], row["review"]) == ("unknown", "pending")
    assert (await decide(DIVIDEND, "20", True))["account_owner"] == "self"


async def test_owner_decision_is_stronger_than_the_rule(sqlite_db, cafe, monkeypatch):
    monkeypatch.setattr(ledger, "today", lambda: date(2026, 1, 20))
    await poster_sync.tick()
    for op, number in ((TOPUP, "1"), (DIVIDEND, "4")):
        row = await decide(op, number, False)
        assert (row["account_owner"], row["status"], row["sign"], row["review"]) == ("unknown", "cancelled", "", "rejected")
    cafe.flows["70"][0]["amount"] = "30000000"  # сумму поправили, комментарий прежний: отказ держится
    await poster_sync.tick()
    row = (await rows_of(TOPUP))["1"]
    assert (row["amount"], row["review"]) == ("300000", "rejected")
    cafe.flows["70"][0]["comment"] = "Test Owner topped up the e-Wallet with a card"  # это уже другая запись
    await poster_sync.tick()
    assert (await rows_of(TOPUP))["1"]["review"] == "auto"
    assert (await decide(DIVIDEND, "4", None))["review"] == "auto"


SAME = [{"comment": "Test Owner topped up the e-Wallet with a card"}, {"amount": "20000100"}, {"date": "2026-01-08 01:30:00"},
        {"date": "2026-01-07 01:31:00"}, {"account_id": "1"}, {"category_id": "71"}]


@pytest.mark.parametrize("confirmed", [True, False])
@pytest.mark.parametrize("change", SAME)
async def test_changed_operation_with_the_same_facts_asks_nothing(sqlite_db, cafe, monkeypatch, change, confirmed):
    monkeypatch.setattr(ledger, "today", lambda: date(2026, 1, 20))
    await poster_sync.tick()
    if confirmed:
        await decide(TOPUP, "1", True)
    row = {**cafe.flows["70"].pop(0), **change}
    cafe.flows[row["category_id"]].insert(0, row)
    await poster_sync.tick()
    now = (await rows_of(TOPUP))["1"]
    assert (now["account_owner"], now["sign"], now["review"]) == ("self", "+", "auto")


@pytest.mark.parametrize("change", [{"comment": "Тест и Чужой"}, {"comment": "Тест Чужой"}])
async def test_dividend_with_a_new_payee_is_a_question(sqlite_db, cafe, monkeypatch, change):
    monkeypatch.setattr(ledger, "today", lambda: date(2026, 1, 20))
    await poster_sync.tick()
    await decide(DIVIDEND, "4", True)
    cafe.flows["80"][0].update(change)
    await poster_sync.tick()
    row = (await rows_of(DIVIDEND))["4"]
    assert (row["account_owner"], row["review"], row["note"]) == ("unknown", "pending", "Нужно подтвердить")
    cafe.flows["80"][0]["comment"] = "Чужой"
    await poster_sync.tick()
    assert (await rows_of(DIVIDEND))["4"]["account_owner"] == "unknown"


CHANGES = [{"comment": "Тест депозит 2"}, {"amount": "1000"}, {"date": "2026-01-08 01:30:00"}, {"account_id": "2"}]


@pytest.mark.parametrize("change", CHANGES)
async def test_changed_operation_known_only_by_name_needs_a_new_decision(sqlite_db, cafe, monkeypatch, change):
    monkeypatch.setattr(ledger, "today", lambda: date(2026, 1, 20))
    await poster_sync.tick()
    old = (await rows_of(TOPUP))["3"]
    await decide(TOPUP, "3", True)
    await poster_sync.tick()
    assert (await rows_of(TOPUP))["3"]["account_owner"] == "self"  # без изменений решение действует
    cafe.flows["70"][2].update(change)
    for _ in range(2):
        await poster_sync.tick()
        now = (await rows_of(TOPUP))["3"]
        assert (now["account_owner"], now["status"], now["sign"], now["review"]) == ("unknown", "unknown", "", "pending")
    for mine in (True, False, None):  # решение по старому экрану
        with pytest.raises(HTTPException) as refused:
            await poster_overview.decide(poster_review.Decision(id=old["id"], seen=old["seen"], mine=mine))
        assert refused.value.status_code == 409 and "изменилась в Poster" in refused.value.detail
    assert (await decide(TOPUP, "3", True))["account_owner"] == "self"


async def test_operation_moved_to_another_kind_is_not_his(sqlite_db, cafe, monkeypatch):
    monkeypatch.setattr(ledger, "today", lambda: date(2026, 1, 20))
    await poster_sync.tick()
    await decide(TOPUP, "3", True)
    cafe.flows["80"].append({**cafe.flows["70"].pop(2), "category_id": "80"})
    await poster_sync.tick()
    assert (await rows_of(TOPUP))["3"]["status"] == "cancelled"
    assert (await rows_of(DIVIDEND))["3"]["review"] == "pending"  # лишнее слово: получатель не однозначен


async def test_unreadable_row_in_another_category_is_unknown(sqlite_db, cafe, monkeypatch):
    monkeypatch.setattr(ledger, "today", lambda: date(2026, 1, 20))
    await poster_sync.tick()
    moved = {**cafe.flows["70"].pop(0), "category_id": "80", "comment": "Тест"}
    cafe.flows["80"].append({**moved, "amount": "?"})
    await poster_sync.tick()
    row = (await rows_of(TOPUP))["1"]
    assert (row["status"], row["sign"]) == ("unknown", "") and row["note"].startswith("Неизвестно")
    cafe.flows["80"][-1] = moved  # строка прочитана: теперь перенос виден
    await poster_sync.tick()
    assert (await rows_of(TOPUP))["1"]["status"] == "cancelled"


async def test_decision_answers_with_the_row_as_it_is_now(sqlite_db, cafe, monkeypatch):
    await poster_sync.tick()
    save = poster_review._save

    async def slow(scope, doc, **fields):
        await save(scope, doc, **fields)
        cafe.rows["poster:" + scope, TOPUP, "3"]["amount"] = Decimal(300000)  # чтение Poster успело раньше ответа

    monkeypatch.setattr(poster_review, "_save", slow)
    row = await decide(TOPUP, "3", True)
    assert (row["amount"], row["account_owner"], row["review"]) == ("300000", "unknown", "pending")
    assert row["seen"] == (await rows_of(TOPUP))["3"]["seen"]


async def test_rows_saved_before_the_rule_become_his_without_any_reading(sqlite_db, cafe, monkeypatch):
    await poster_sync.tick()
    monkeypatch.setenv("VERA_POSTER_TOPUP_CATEGORIES", "")
    before = dict(cafe.rows)
    row = (await rows_of(TOPUP))["1"]
    assert cafe.rows == before and before["poster:" + poster.account_scope(), TOPUP, "1"]["raw"]["proof"] == "client"
    assert (row["account_owner"], row["review"]) == ("self", "auto")


def state_of(server, op):
    return {n: r["raw"]["state"] for (_, o, n), r in server.rows.items() if o == op}


async def test_row_absent_from_a_partial_answer_is_unknown_and_comes_back(sqlite_db, cafe, monkeypatch):
    monkeypatch.setattr(ledger, "today", lambda: date(2026, 1, 20))
    await poster_sync.tick()
    await decide(TOPUP, "1", True)
    flows = cafe.flows
    for page in ({**flows, "70": flows["70"][1:]}, {**flows, "70": []}):
        cafe.flows = page
        await poster_sync.tick()
        assert state_of(cafe, TOPUP)["1"] == "missing"
        row = (await rows_of(TOPUP))["1"]
        assert (row["status"], row["sign"]) == ("unknown", "") and row["note"].startswith("Неизвестно")
        cafe.flows = flows
        await poster_sync.tick()
        assert (await rows_of(TOPUP))["1"]["sign"] == "+"


async def test_refusal_of_one_category_changes_nothing(sqlite_db, cafe, monkeypatch):
    monkeypatch.setattr(ledger, "today", lambda: date(2026, 1, 20))
    await poster_sync.tick()
    before = dict(cafe.rows)
    del cafe.flows["80"][0]["category_id"]  # ответ второй категории не читается, первая уже прочитана без строки 1
    cafe.flows["70"] = cafe.flows["70"][1:]
    assert await poster_sync.tick() == poster_sync.RETRY
    assert cafe.rows == before


async def test_changed_category(sqlite_db, cafe, monkeypatch):
    monkeypatch.setattr(ledger, "today", lambda: date(2026, 1, 20))
    await poster_sync.tick()
    moved = cafe.flows["70"].pop(0)
    cafe.flows["71"].append({**moved, "category_id": "71"})  # другая категория пополнений
    await poster_sync.tick()
    assert state_of(cafe, TOPUP)["1"] == "charged"
    cafe.flows["71"].pop()  # категория, которую Вера не читает
    await poster_sync.tick()
    assert state_of(cafe, TOPUP)["1"] == "missing"
    cafe.flows["80"].append({**moved, "category_id": "80"})  # видно, что это больше не пополнение
    await poster_sync.tick()
    assert state_of(cafe, TOPUP)["1"] == "removed"


async def test_explicit_delete_and_correction(sqlite_db, cafe, monkeypatch):
    monkeypatch.setattr(ledger, "today", lambda: date(2026, 1, 20))
    await poster_sync.tick()
    cafe.flows["80"][0]["amount"] = "-40000000"
    await poster_sync.tick()
    assert shown(cafe, DIVIDEND)["4"]["amount"] == 400000
    cafe.flows["80"][0]["delete"] = "1"
    await poster_sync.tick()
    assert state_of(cafe, DIVIDEND)["4"] == "removed" and (await rows_of(DIVIDEND))["4"]["status"] == "cancelled"


async def test_one_unreadable_operation_does_not_stop_the_others(sqlite_db, cafe):
    cafe.flows["70"].insert(0, {**flow("x", "70", 1, "Test")})
    assert await poster_sync.tick() == poster_sync.HOUR
    assert "1" in shown(cafe, TOPUP) and "Пополнения: неизвестно, прочитано не всё: не разобрано записей 1" in await checks_status()


async def renamed(cafe, monkeypatch, **change):
    """Имя в карточке клиента сменили, а потом изменилось само пополнение."""
    monkeypatch.setattr(ledger, "today", lambda: date(2026, 1, 20))
    await poster_sync.tick()
    cafe.answers[poster.CLIENT]["response"][0]["firstname"] = "Renamed"
    cafe.flows["70"][0].update(change)
    await poster_sync.tick()
    return shown(cafe, TOPUP).get("1")


async def test_renamed_client_keeps_the_candidate_and_sees_its_correction(sqlite_db, cafe, monkeypatch):
    row = await renamed(cafe, monkeypatch, amount="30000000", date="2026-01-08 10:00:00")
    assert (row["amount"], row["day"]) == (300000, date(2026, 1, 8))


@pytest.mark.parametrize("change", [{"comment": "Test Ownerson topped up the e-Wallet in cash"}, {"delete": "1"}])
async def test_topup_of_another_person_or_deleted_is_dropped(sqlite_db, cafe, monkeypatch, change):
    assert await renamed(cafe, monkeypatch, **change) is None


async def test_client_name_is_compared_with_case(sqlite_db, cafe):
    cafe.flows["70"][0]["comment"] = "test owner topped up the e-Wallet in cash"
    await poster_sync.tick()
    assert "1" not in shown(cafe, TOPUP)


async def known(cafe, monkeypatch):
    """Всё прочитано: остаток за два дня, чек и пополнение между ними."""
    now = datetime.now(UTC)
    start = (now - timedelta(days=5)).astimezone(st.TZ)
    inside = now - timedelta(days=2)
    cafe.answers[poster.CHECKS] = {"response": [check("11", 15000000, date_close=str(int(inside.timestamp() * 1000)))]}
    stamp = inside.astimezone(st.TZ).strftime("%Y-%m-%d %H:%M:%S")
    cafe.flows = {"70": [flow("1", "70", 20000000, "Test Owner topped up the e-Wallet in cash", date=stamp)], "71": [],
                  "80": [flow("4", "80", -50000000, "Test Owner", date=stamp)]}
    await st.edit(balances.STORE, "VND", 0, {"snapshots": [{
        "account": poster_names.ACCOUNT, "day": start.date().isoformat(), "balance": "1184000", "provider": "poster",
        "observed_at": start.isoformat(timespec="seconds")}]})
    await poster_sync.tick()


async def test_reconciliation_compares_one_period_with_its_opening_balance(sqlite_db, cafe, monkeypatch):
    await known(cafe, monkeypatch)
    # Чек до первого остатка уже в нём учтён.
    cafe.answers[poster.CHECKS]["response"].append(check("9", 7000000))
    await poster_sync.tick()
    status = await checks_status(ledger.today().isoformat())
    assert "было 1184000, пополнения 200000, списания 150000, стало 1234000 VND; сходится." in status
    cafe.answers[poster.CLIENT]["response"][0]["ewallet"] = "123500000"
    await poster_sync.tick()
    assert "не объяснено 1000." in await checks_status(ledger.today().isoformat())
    cafe.flows["70"].append({**cafe.flows["70"][0], "transaction_id": "3", "amount": "900", "comment": "Тест депозит"})
    await poster_sync.tick()
    assert "неизвестно, есть неподтверждённые пополнения." in await checks_status(ledger.today().isoformat())
    # Срок обрезан раньше второго остатка: сравнивать не с чем.
    past = (ledger.today() - timedelta(days=1)).isoformat()
    assert "неизвестно, нужен остаток хотя бы за два дня" in await checks_status(past)


FIELDS = {"balance": "Остаток: ", "checks": "Списания по чекам и заказы: ", "topups": "Пополнения: ",
          "dividends": "Дивиденды: ", "reconciliation": "Сверка депозита"}


@pytest.mark.parametrize("problem", ["no data", "stale", "partial", "error"])
@pytest.mark.parametrize("name", [*FIELDS, "cancelled"])
async def test_what_is_not_known_is_shown_as_unknown(sqlite_db, cafe, monkeypatch, name, problem):
    if problem == "no data":
        cafe.answers[poster.CLIENT] = cafe.answers[poster.CHECKS] = {"response": []}
        cafe.flows = {key: [] for key in cafe.flows}
        await poster_sync.tick()
    else:
        await known(cafe, monkeypatch)
        status = await checks_status(ledger.today().isoformat())
        assert "неизвестно" not in status and "сходится" in status
    if problem == "stale":
        for row in cafe.state.values():
            row.update({key: row[key] - timedelta(days=1) for key in ("last_ok_at", "last_attempt_at")})
        doc = await st.find(balances.STORE, "VND")
        for point in doc["snapshots"]:
            point.update(day=(date.fromisoformat(point["day"]) - timedelta(days=1)).isoformat(),
                         observed_at=(datetime.fromisoformat(point["observed_at"]) - timedelta(days=1)).isoformat())
        await st.put(balances.STORE, "VND", doc)
    elif problem == "partial":
        del cafe.answers[poster.CLIENT]["response"][0]["ewallet"]
        del cafe.answers[poster.CHECKS]["response"][0]["payed_ewallet"]
        cafe.flows = {"70": [flow("x", "70", 1, "Test", date=f"{ledger.today()} 01:00:00")], "71": [], "80": []}
        await poster_sync.tick()
    elif problem == "error":
        cafe.answers |= dict.fromkeys((poster.CLIENT, poster.CHECKS, poster.CASHFLOW), 500)
        await poster_sync.tick()
    report = await overview.read()
    [status] = [c["status"] for c in report["coverage"] if c["source"] == poster_names.ACCOUNT]
    if name == "cancelled":
        # Молчание источника не отменяет запись: она либо прежняя, либо «неизвестно», и отсутствие видно.
        states = {r["status"] for r in report["items"] if r["origin"] == "deposit"}
        assert "cancelled" not in states and "неизвестно" in status
        assert ("unknown" in states) == (problem == "partial")
        return
    text = status.partition(FIELDS[name])[2]
    assert "неизвестно" in text.split(". ")[0] if name != "reconciliation" else "неизвестно" in text and "сходится" not in text
    if name == "balance":
        accounts = report["balances"]["currencies"].get("VND", {}).get("accounts", [])
        value = next((a["values"][-1] for a in accounts if a["account"] == poster_names.ACCOUNT), None)
        # Удачно прочитанный сегодня остаток остаётся с датой чтения; нуля нет нигде.
        assert value is None if problem in ("no data", "stale") else value == "1234000"


def closed(day):
    return str(int(datetime(day.year, day.month, day.day, 5, tzinfo=UTC).timestamp() * 1000))


async def checks_status(through="2026-12-31"):
    return (await poster_overview.overview(through))[2]["status"]


async def test_unclear_check_waits_in_a_list_and_does_not_hold_the_history(sqlite_db, server, monkeypatch):
    server.dated = True
    monkeypatch.setattr(ledger, "today", lambda: date(2026, 1, 20))
    old = date(2024, 11, 15)  # попадает в два соседних окна, после них есть ещё одно
    server.answers[poster.CHECKS]["response"].append(check("13", 15000001, payed_card="0", date_close=closed(old)))
    assert await poster_sync.tick() == poster_sync.HOUR
    assert set(shown(server, deposit_repo.OP_TYPE)) == {"11"} and set(shown(server, deposit_repo.ORDER)) == {"12"}
    assert "неизвестно, прочитано не всё: не разобрано записей 1" in await checks_status()
    assert server.state[poster_names.CHECKS]["cursor_ms"] == poster_sync._end_ms(date(2026, 1, 20))

    def asked():
        spans = [(p["dateFrom"], p["dateTo"]) for _, method, p in server.calls if method == poster.CHECKS]
        server.calls.clear()
        return spans

    asked()
    await poster_sync.tick()
    assert asked() == [("20251220", "20260120")]  # сегодня его уже спрашивали
    for day in (21, 22):
        monkeypatch.setattr(ledger, "today", lambda day=day: date(2026, 1, day))
        await poster_sync.tick()
        await poster_sync.tick()
        assert asked().count(("20241115", "20241115")) == 1  # раз в сутки и только его день
    assert "не разобрано записей 1" in await checks_status()
    server.answers[poster.CHECKS]["response"][2] = check("13", 15000000, date_close=closed(old))
    monkeypatch.setattr(ledger, "today", lambda: date(2026, 1, 23))
    await poster_sync.tick()
    assert "13" in shown(server, deposit_repo.OP_TYPE) and "неизвестно, прочитано" not in await checks_status()
    asked()
    monkeypatch.setattr(ledger, "today", lambda: date(2026, 1, 24))
    await poster_sync.tick()
    assert len(asked()) == 1


async def test_retry_of_unclear_checks_is_bounded(sqlite_db, server, monkeypatch):
    first = date(2024, 1, 1)
    spans = {str(n): (first + timedelta(n), first + timedelta(n)) for n in range(25)}
    monkeypatch.setattr(ledger, "today", lambda: date(2026, 1, 20))
    assert await poster_review.remember("s", spans) == 25
    monkeypatch.setattr(ledger, "today", lambda: date(2026, 1, 21))
    sizes = []
    for _ in range(4):
        part = poster_review.due(await poster_review.load("s"), poster_sync.RETRIES)
        sizes.append(len(part))
        await poster_review.remember("s", {}, asked=[n for numbers in part.values() for n in numbers])
    assert sizes == [10, 10, 5, 0]


async def test_check_without_the_refund_mark_does_not_stop_the_window(sqlite_db, server, monkeypatch):
    server.dated = True
    monkeypatch.setattr(ledger, "today", lambda: date(2026, 1, 20))
    unmarked = check("13", 0)
    del unmarked["print_fiscal"]
    server.answers[poster.CHECKS]["response"] += [unmarked, check("14", 0, print_fiscal=None)]
    assert await poster_sync.tick() == poster_sync.HOUR
    assert set(shown(server, deposit_repo.OP_TYPE)) == {"11"} and set(shown(server, deposit_repo.ORDER)) == {"12"}
    assert "не разобрано записей 2" in await checks_status()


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
        return {"id": ident, "kind": kind, "sign": sign, "currency": "VND", "amount": "500", "movement_day": "2026-01-07", "note": "",
                "account_owner": "self"}

    def bank(ident, kind, day, **fields):
        return {"id": ident, "kind": kind, "currency": "VND", "amount": "500.00", "movement_day": day, "title": "Банк",
                "account_owner": "self", **fields}

    paid, order = mine("d", "dividend", "+"), mine("o", "cafe_order", "−")
    poster_rows.propose([paid, order], [bank("1", "income", "2026-01-09"), bank("2", "expense", "2026-01-07"),
                                        bank("3", "expense", "2026-01-08"), bank("4", "income", "2026-01-20")])
    assert paid["match"] == "1" and "возможно" in paid["note"]
    assert "match" not in order and order["note"] == ""  # два варианта — подсказки нет
    returned, withdrawn = mine("r", "dividend", "−"), mine("w", "deposit_topup", "−")
    poster_rows.propose([returned], [bank("1", "income", "2026-01-07"), bank("2", "expense", "2026-01-09")])
    poster_rows.propose([withdrawn], [bank("1", "income", "2026-01-07"), bank("2", "expense", "2026-01-07")])
    assert (returned["match"], withdrawn["match"]) == ("2", "1")
    for other in (bank("1", "transfer", "2026-01-07"), bank("1", "expense", "2026-01-07"),
                  bank("1", "income", "2026-01-07", account_owner="unknown"), bank("1", "income", "2026-01-07", account_owner=None)):
        row = mine("d", "dividend", "+")
        poster_rows.propose([row], [other])
        assert "match" not in row
    doubtful = {**mine("d", "dividend", "+"), "account_owner": "unknown"}
    poster_rows.propose([doubtful], [bank("1", "income", "2026-01-07")])
    assert "match" not in doubtful


async def test_transition_ignores_a_check_that_never_charged():
    gone = deposit_repo.Check("5", "removed")
    assert deposit_repo.transition(None, gone, "t", "s") is None
    paid = deposit_repo.Check("5", "charged", AT, AT.date(), Decimal(7), Decimal(9))
    raw = deposit_repo.transition(None, paid, "t", "s")
    assert deposit_repo.transition(raw, paid, "t", "s") is None
    assert len(deposit_repo.transition(raw, replace(paid, amount=Decimal(8)), "t", "s")["changes"]) == 1

async def test_single_candidate_competes_with_signed_combinations():
    for alternatives in ((40, 60), (140, -40), (10, -10), (100,)):
        rows = [entry(str(i), TOPUP, 1, n) for i, n in enumerate((100, *alternatives))]
        points = [(AT, Decimal(0)), (AT + 2 * DAY, Decimal(100))]
        assert all(v is None for v in mine_of(rows, points).values())


async def test_withdrawal_and_shared_payment_preserve_six_answers(sqlite_db, cafe):
    cafe.flows["70"] += [flow(str(n), "70", -10000, "Тест депозит") for n in range(20, 25)]
    await poster_sync.tick()
    for n in range(20, 25):
        await decide(TOPUP, str(n), True)
    await decide(DIVIDEND, "6", True)
    before = dict(cafe.rows)
    await poster_sync.tick()
    assert cafe.rows == before
    for n in range(20, 25):
        row = (await rows_of(TOPUP))[str(n)]
        assert (row["poster_direction"], row["sign"], row["amount"]) == ("transfer", "−", "100")
        assert "Снятие" in row["title"]
    shared = (await rows_of(DIVIDEND))["6"]
    assert (shared["account_owner"], shared["poster_direction"], shared["sign"]) == ("self", "unknown", "")
    assert "дивиденд" not in (shared["title"] + shared["note"]).lower()

@pytest.mark.parametrize("legacy", ["payee", "sole_payee"])
async def test_old_payee_proof_waits_for_source_and_incomplete_window_stays_open(legacy):
    old = entry("old", DIVIDEND, 1, 100, proof=legacy)
    assert mine_of([old])["old"] is None
    candidate = entry("new", TOPUP, 1, 100)
    reading = [(AT + 2 * DAY, Decimal(100))]
    assert poster_owner.owners([candidate], {}, reading, covered=None)["new"].mine is None

@pytest.mark.parametrize(("comment", "firstname", "lastname", "expected"), [
    ("Test", "Test", "Owner", "pending"),
    ("Other Owner", "Test", "Owner", "pending"),
    ("Test Owner", "Test Owner", "", "pending"),
    ("Test Owner и Other Owner", "Test", "Owner", "pending"),
    ("Test Owner", "Test", "Owner", "auto"),
])
async def test_payee_requires_the_verified_client_identity(
    sqlite_db, cafe, monkeypatch, comment, firstname, lastname, expected
):
    monkeypatch.setenv("VERA_POSTER_PAYEE", "Test | Other Owner | Test Owner")
    cafe.answers[poster.CLIENT]["response"][0].update(firstname=firstname, lastname=lastname)
    cafe.flows["80"][0]["comment"] = comment
    await poster_sync.tick()
    assert (await rows_of(DIVIDEND))["4"]["review"] == expected


async def test_balance_proof_requires_both_completed_streams_for_this_window(sqlite_db, cafe):
    scope = poster.account_scope()
    rows = [entry("candidate", TOPUP, 1, 100)]
    points = [(AT, Decimal(0)), (AT + 2 * DAY, Decimal(100))]
    start, end = AT.date(), (AT + 3 * DAY).date()

    async def verdict():
        doc = await poster_review.load(scope)
        covered = poster_coverage.verified(doc, poster.coverage_stream())
        return poster_owner.owners(rows, {}, points, covered=covered)["candidate"].mine

    assert await verdict() is None
    await poster_sync._checks(start, end, scope)
    await poster_sync._cashflow(end, end + DAY, scope)
    assert await verdict() is None
    await poster_sync._cashflow(start, end, scope)
    assert await verdict() is True

    # A failed middle day stays open even when a later range succeeds.
    middle = start + DAY
    cafe.answers[poster.CHECKS] = 500
    with pytest.raises(httpx.HTTPStatusError):
        await poster_sync._checks(middle, middle, scope)
    cafe.answers[poster.CHECKS] = {"response": []}
    await poster_sync._checks(end, end, scope)
    assert await verdict() is None
    await poster_sync._checks(middle, middle, scope)
    assert await verdict() is True
    cafe.flows["70"].append(flow("901", "70", "?", "Test депозит"))
    await poster_sync._cashflow(middle, middle, scope)
    assert await verdict() is None

async def test_old_sole_payee_keeps_the_manual_answer_without_claiming_dividends(sqlite_db, cafe, monkeypatch):
    monkeypatch.setattr(ledger, "today", lambda: date(2026, 1, 20))
    cafe.flows["80"][0]["comment"] = "Test"
    await poster_sync.tick()
    await decide(DIVIDEND, "4", True)
    record = shown(cafe, DIVIDEND)["4"]
    record["raw"]["proof"] = "sole_payee"
    decisions = (await poster_review.load(poster.account_scope()))["decisions"].copy()
    for _ in range(2):
        row = (await rows_of(DIVIDEND))["4"]
        assert (row["account_owner"], row["poster_direction"], row["sign"]) == ("self", "unknown", "")
        await poster_sync.tick()
    assert (await poster_review.load(poster.account_scope()))["decisions"] == decisions
    saved = shown(cafe, DIVIDEND)["4"]
    assert saved["amount"] == record["amount"]
    assert saved["raw"]["changes"][-1]["old"]["proof"] == "sole_payee"
    assert saved["raw"]["proof"] == "mention"


async def test_current_day_coverage_stops_at_each_request(sqlite_db, cafe):
    scope, stream = poster.account_scope(), poster.coverage_stream()
    today = datetime.now(st.TZ).date()
    for name in ("checks", stream):
        ticket = await poster_coverage.begin(scope, name, today, today)
        await poster_coverage.finish(scope, name, ticket, complete=True)
    observed = datetime.now(UTC)
    covered = poster_coverage.verified(await poster_review.load(scope), stream)
    start = datetime.combine(today, datetime.min.time(), st.TZ)
    assert covered(start, start)
    assert not covered(start, observed)
