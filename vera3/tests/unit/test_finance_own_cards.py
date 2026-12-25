"""Карта оформлена на другого человека, а деньги владельца: настройка подключения, баланс, история, переводы."""
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
import pytest_asyncio
from console_kit import client, console_app
from dashboard.console.finance import (
    balances,
    calendar_facts,
    ledger,
    mono_owner,
    mono_sync,
    overview,
    own_transfers,
    recurring,
    scope,
)
from dashboard.console.financier import own_transfer, statement_coverage
from dashboard.console.financier.tables import suggestions_table
from dashboard.console.studio_team import state as st
from fastapi import HTTPException
from financier_support import sql
from vera_shared.finance import feed
from vera_shared.finance.scope import is_own

pytestmark = pytest.mark.asyncio
CARD, MAIN = "Карта родственника", "Своя карта"
SENT, CAME = "Переказ на картку", "З білої картки"  # так банк называет перевод себе
TODAY = date(2026, 2, 1)  # постоянный день: параметры считаются при сборе тестов, до полуночи, а тест может идти после


@pytest.fixture(autouse=True)
def fixed_today(monkeypatch):
    monkeypatch.setattr(ledger, "today", lambda: TODAY)


@pytest_asyncio.fixture(autouse=True)
async def _ledger_tables(sqlite_db):
    """Ответы и отказы владельца о парах: таблицы Финансов и Финансиста."""
    async with sqlite_db() as s:
        await (await s.connection()).run_sync(suggestions_table.create)
        await s.commit()
    for statement in (
            "CREATE TABLE fin_accounts (id INTEGER PRIMARY KEY, provider_ref TEXT)",
            "CREATE TABLE fin_transactions (id INTEGER PRIMARY KEY, account_id INTEGER, external_hash TEXT, status TEXT,"
            " explanation TEXT, explained_by TEXT, explained_at TIMESTAMP)",
            "CREATE TABLE fin_explanations (tx_id INTEGER PRIMARY KEY, status TEXT, explanation TEXT, explained_by TEXT,"
            " edited_by_owner BOOLEAN DEFAULT 0, explained_at TIMESTAMP)",
            "CREATE TABLE fin_explain_rules (id INTEGER PRIMARY KEY, auto_from TIMESTAMP)",
            "CREATE TABLE fin_auto_journal (tx_id INTEGER, rule TEXT, action TEXT, at TIMESTAMP)",
            "INSERT INTO fin_accounts VALUES (1, 'mono:own'), (2, 'mono:rel')",
            "INSERT INTO fin_transactions (id, account_id, external_hash) VALUES (1, 1, 'mono:pharmacy'), (2, 2, 'mono:person'),"
            " (3, 1, 'mono:out'), (4, 2, 'mono:in')"):
        await sql(sqlite_db, statement)


def _tx(at: datetime, amount: str, **extra) -> dict:
    return {"day": at.astimezone(st.TZ).date().isoformat(), "at": int(at.timestamp()), "amount": amount,
            "transfer": False, "hold": False, **extra}


def _noon() -> datetime:
    return datetime.combine(TODAY - timedelta(days=1), datetime.min.time(), st.TZ) + timedelta(hours=12)


async def _seed(*extra: tuple[str, dict], at: datetime | None = None) -> str:
    at = at or _noon()
    day = TODAY.isoformat()
    await st.put(mono_sync.STORE, "self", {"since": 1, "accounts": {"own": {"account": MAIN, "currency": "UAH", "cursor": 0}}})
    await st.put(mono_sync.STORE, "mother", {"since": 1, "accounts": {"rel": {"account": CARD, "currency": "UAH", "cursor": 0}}})
    months: dict[str, dict] = {}
    for key, name, tx in (("own", "out", _tx(at, "-100.00", description=SENT)),
                          ("rel", "in", _tx(at + timedelta(seconds=1), "100.00", description=CAME)),
                          ("rel", "shop", _tx(at, "-7.00")), ("rel", "salary", _tx(at, "50.00")),
                          *((key, tx.pop("name"), tx) for key, tx in extra)):
        months.setdefault(f"{key}:{tx['day'][:7]}", {})[name] = tx
    for ident, items in months.items():
        await st.put(mono_sync.CACHE, ident, {"items": items})
    await st.put(balances.STORE, "UAH", {"snapshots": [
        {"account": MAIN, "day": day, "balance": "10", "mono": "own"},
        {"account": CARD, "day": day, "balance": "5", "mono": "rel"}]})
    return day


def _total(report: dict) -> str:
    return report["balances"]["currencies"]["UAH"]["totals"][-1]


def _kinds(report: dict) -> list[tuple]:
    return sorted((r["kind"], r["account"], r["amount"], r["outside_owner"]) for r in report["items"])


async def test_marked_connection_is_the_owners_money(sqlite_db):
    await _seed()
    before = await overview.read()
    assert _total(before) == "10" and await scope.confirmed_refs() == {"mono:own"}
    assert ("expense", CARD, "7.00", True) in _kinds(before) and len(before["items"]) == 4

    assert await mono_owner.assign("mother", True) == 1
    after = await overview.read()
    assert _total(after) == "15" and await scope.confirmed_refs() == {"mono:own", "mono:rel"}
    assert _kinds(after) == [("expense", CARD, "7.00", False), ("income", CARD, "50.00", False),
                             ("transfer", MAIN, "100.00", False)]
    [move] = [r for r in after["items"] if r["kind"] == "transfer"]
    assert (move["target"], move["target_amount"], move["status"]) == (CARD, "100.00", own_transfers.STATUS)
    assert {(a["name"], a["source"], a["owner"]) for a in after["account_options"]} == {
        (MAIN, "Mono", "self"), (CARD, "Mono", "self")}
    assert not any("другой владелец" in c["source"] for c in after["coverage"])

    assert await mono_owner.assign("mother", False) == 1
    assert _kinds(await overview.read()) == _kinds(before)


async def test_other_connections_stay_foreign(sqlite_db):
    await _seed()
    await st.put(mono_sync.STORE, "guest", {"since": 1, "accounts": {"alien": {"account": "Чужая", "currency": "UAH", "cursor": 0}}})
    await mono_owner.assign("mother", True)
    assert await scope.confirmed_refs() == {"mono:own", "mono:rel"}
    assert any("другой владелец" in c["source"] for c in (await overview.read())["coverage"])
    with pytest.raises(ValueError):
        await mono_owner.assign("self", False)
    with pytest.raises(HTTPException):
        await mono_owner.assign("absent", True)


async def test_sync_keeps_the_setting(sqlite_db, monkeypatch):
    monkeypatch.setenv("TOKEN_SECRET", "z" * 40)
    await st.put(mono_sync.STORE, "mother", {"person": "p", "since": 1, "accounts": {}})
    await mono_owner.assign("mother", True)
    row = {"key": "rel", "account": CARD, "currency": "UAH", "credit": 0, "net": "5.00", "ref": "r"}
    now = int(_noon().timestamp())
    await mono_sync._save_profile("mother", "synthetic", "p", [row], now, 1)

    async def statement(*_):
        return {"n": _tx(_noon(), "-1.00", balance="5.00")}, 0

    monkeypatch.setattr(mono_sync.mono, "statement", statement)
    await mono_sync.tick("mother", now + 100)
    doc = await st.find(mono_sync.STORE, "mother")
    assert doc["last"] == now + 100 and is_own(doc)
    async with client(console_app()) as c:
        profiles = (await c.get("/console/api/finance/mono")).json()["profiles"]
    assert {p["owner"]: p["own"] for p in profiles} == {"self": True, "mother": True}


async def test_pair_the_owner_refused_stays_two_operations(sqlite_db, monkeypatch):
    await _seed()
    await mono_owner.assign("mother", True)

    async def ids(hashes):
        assert hashes == {"mono:out", "mono:in"}
        return {"mono:out": 9, "mono:in": 4}

    async def rejections(keys):
        assert keys == ["transfer:4:9"]
        return {keys[0]: datetime.now(UTC)}

    monkeypatch.setattr(own_transfer.deps_ledger, "ids_by_hash", ids)
    monkeypatch.setattr(own_transfer.suggestions, "rejections", rejections)
    assert "transfer" not in {r["kind"] for r in (await overview.read())["items"]}


async def _doubtful() -> None:
    """Покупка с одной карты и поступление от человека на другую: сумма одна, слов банка о переводе себе нет."""
    at = _noon()
    await _seed(("own", {"name": "pharmacy", **_tx(at + timedelta(hours=3), "-130.00", description="Аптека")}),
                ("rel", {"name": "person", **_tx(at + timedelta(hours=3, minutes=4), "130.00", description="Від: Другой Человек")}))
    await mono_owner.assign("mother", True)


async def _said(db, ident: int, words: str, hour: int = 10) -> None:
    await sql(db, "UPDATE fin_transactions SET status='explained', explained_by='owner', explanation=:w, explained_at=:at"
                  " WHERE id=:i", {"i": ident, "w": words, "at": f"2026-12-20 {hour:02}:00:00.000000"})


async def _transfers() -> list[str]:
    return sorted(r["amount"] for r in (await overview.read())["items"] if r["kind"] == "transfer")


async def test_a_purchase_and_somebodys_money_stay_expense_and_income(sqlite_db):
    await _doubtful()
    report = await overview.read()
    kinds = _kinds(report)
    assert ("expense", MAIN, "130.00", False) in kinds and ("income", CARD, "130.00", False) in kinds
    # раньше такая пара была свёрнута, поэтому и теперь в прогноз не идёт
    assert "130.00" in {r["amount"] for r in report["items"]}
    assert Decimal(130) not in {move.amount for move in calendar_facts.moves(report["items"], {})}


@pytest.mark.parametrize(("one", "other", "folded"), [
    (feed.PRESETS[4], feed.PRESETS[4], True), (own_transfer.TEXT, None, True), (None, "перевод между своими картами", True),
    (feed.PRESETS[4], "Долг", False), ("Лекарства", None, False)])
async def test_the_owner_confirms_a_pair_with_any_of_its_halves(sqlite_db, one, other, folded):
    await _doubtful()
    for ident, words in ((1, one), (2, other)):
        if words:
            await _said(sqlite_db, ident, words)
    assert ("130.00" in await _transfers()) is folded


@pytest.mark.parametrize(("ident", "words", "folded"), [(1, feed.TO_SELF, False), (2, "Долг", True)])
async def test_only_the_owners_own_answer_decides_a_pair(sqlite_db, ident, words, folded):
    """Правило назвало половину переводом себе — это не подтверждение; назвало иначе — ответу владельца не мешает."""
    await _doubtful()
    if folded:
        await _said(sqlite_db, 3 - ident, feed.TO_SELF)
    await sql(sqlite_db, "INSERT INTO fin_explanations VALUES (:i, 'explained', :w, 'owner_rule', 0, '2026-12-20 09:00:00.000000')",
              {"i": ident, "w": words})
    assert ("130.00" in await _transfers()) is folded


@pytest.mark.parametrize("decision", ["Лекарства", "undone"])
async def test_a_pair_that_is_not_a_transfer_reaches_the_forecast(sqlite_db, decision):
    """Обе половины — обычные деньги. Разовая операция повторяющейся от этого не становится."""
    await _doubtful()
    if decision == "undone":
        await sql(sqlite_db, "INSERT INTO fin_auto_journal VALUES (1, 'transfer:1:2', 'undone', '2026-12-20 10:00:00.000000')")
    else:
        await _said(sqlite_db, 1, decision)
    moves = calendar_facts.moves((await overview.read())["items"], {})
    assert sorted(m.direction for m in moves if m.amount == 130) == ["in", "out"]
    named = [replace(m, name="Аптека") for m in moves if m.amount == 130]
    assert recurring.find(named, ledger.today()) == []


@pytest.mark.parametrize("answered, folded", [(8, False), (12, True)])
async def test_the_later_decision_of_the_owner_wins(sqlite_db, answered, folded):
    """Отмена записи кода в 10:00, ответ «перевод» раньше или позже неё. Пару 100 банк назвал сам, пару 130 нет."""
    await _doubtful()
    assert await _transfers() == ["100.00"]
    for rule in ("transfer:1:2", "transfer:3:4"):
        await sql(sqlite_db, "INSERT INTO fin_auto_journal VALUES (1, :r, 'undone', '2026-12-20 10:00:00.000000')", {"r": rule})
    assert await _transfers() == []
    for ident in (1, 2, 3, 4):
        await _said(sqlite_db, ident, feed.TO_SELF, answered)
    assert await _transfers() == (["100.00", "130.00"] if folded else [])


@pytest.mark.parametrize("third", [
    ("rel", {"name": "twin", **_tx(_noon() + timedelta(minutes=30), "100.00")}),  # второй кандидат: пара неоднозначна
    ("own", {"name": "out", **_tx(_noon(), "-100.00", description="Повернення покупки")}),  # банк назвал другой смысл
    ("rel", {"name": "in", **_tx(_noon() + timedelta(seconds=1), "100.00", hold=True)}),  # деньги ещё не проведены
])
async def test_doubtful_pair_is_not_folded(sqlite_db, third):
    await _seed((third[0], dict(third[1])))
    await mono_owner.assign("mother", True)
    assert "transfer" not in {r["kind"] for r in (await overview.read())["items"]}


async def test_pair_across_midnight_and_month_is_one_transfer(sqlite_db):
    """Списание в последнюю секунду месяца, зачисление в первую секунду следующего: день разный, перевод один."""
    midnight = datetime.combine(TODAY, datetime.min.time(), st.TZ)
    await _seed(at=midnight - timedelta(seconds=1))
    await mono_owner.assign("mother", True)
    [move] = [r for r in (await overview.read())["items"] if r["amount"] == "100.00"]
    assert (move["kind"], move["day"], move["target"]) == ("transfer", "2026-01-31", CARD)


async def test_statement_coverage_reads_every_own_connection(sqlite_db):
    at = datetime.now(UTC).replace(tzinfo=None)
    account = {"cursor": 0, "recent": int(datetime.now(UTC).timestamp()), "active": True}
    await st.put(mono_sync.STORE, "self", {"since": 1, "accounts": {"own": account}})
    await st.put(mono_sync.STORE, "mother", {"since": 1, "accounts": {"rel": account}})
    period = ({"mono:own", "mono:rel"}, at - timedelta(days=9), at - timedelta(days=8), at)
    assert await statement_coverage.gaps(*period) == ["mono"]
    await mono_owner.assign("mother", True)
    assert await statement_coverage.gaps(*period) == []
