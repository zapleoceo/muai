"""Карта оформлена на другого человека, а деньги владельца: настройка подключения, баланс, история, переводы."""
from datetime import UTC, datetime, timedelta

import pytest
from console_kit import client, console_app
from dashboard.console.finance import (
    balances,
    ledger,
    mono_owner,
    mono_sync,
    overview,
    own_transfers,
    scope,
)
from dashboard.console.financier import own_transfer, statement_coverage
from dashboard.console.studio_team import state as st
from fastapi import HTTPException
from vera_shared.finance.scope import is_own

pytestmark = pytest.mark.asyncio
CARD, MAIN = "Карта родственника", "Своя карта"
SENT, CAME = "Переказ на картку", "З білої картки"  # так банк называет перевод себе


def _tx(at: datetime, amount: str, **extra) -> dict:
    return {"day": at.astimezone(st.TZ).date().isoformat(), "at": int(at.timestamp()), "amount": amount,
            "transfer": False, "hold": False, **extra}


def _noon() -> datetime:
    return datetime.combine(ledger.today() - timedelta(days=1), datetime.min.time(), st.TZ) + timedelta(hours=12)


async def _seed(*extra: tuple[str, dict]) -> str:
    at = _noon()
    day = ledger.today().isoformat()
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


async def test_a_purchase_and_somebodys_money_stay_expense_and_income(sqlite_db, monkeypatch):
    at = _noon()
    await _seed(("own", {"name": "pharmacy", **_tx(at + timedelta(hours=3), "-130.00", description="Аптека")}),
                ("rel", {"name": "person", **_tx(at + timedelta(hours=3, minutes=4), "130.00", description="Від: Другой Человек")}))
    await mono_owner.assign("mother", True)
    kinds = _kinds(await overview.read())
    assert ("expense", MAIN, "130.00", False) in kinds and ("income", CARD, "130.00", False) in kinds

    async def said(refs, keys):
        assert refs == {"mono:own", "mono:rel"} and set(keys) == {"mono:pharmacy", "mono:person"}
        return dict.fromkeys(keys, own_transfer.TEXT)
    monkeypatch.setattr(own_transfers.repo, "owner_explanations", said)  # владелец подтвердил пару
    assert ("transfer", MAIN, "130.00", False) in _kinds(await overview.read())


@pytest.mark.parametrize("third", [
    ("rel", {"name": "twin", **_tx(_noon() + timedelta(minutes=30), "100.00")}),  # второй кандидат: пара неоднозначна
    ("own", {"name": "out", **_tx(_noon(), "-100.00", description="Повернення покупки")}),  # банк назвал другой смысл
    ("rel", {"name": "in", **_tx(_noon() + timedelta(seconds=1), "100.00", hold=True)}),  # деньги ещё не проведены
])
async def test_doubtful_pair_is_not_folded(sqlite_db, third):
    await _seed((third[0], dict(third[1])))
    await mono_owner.assign("mother", True)
    assert "transfer" not in {r["kind"] for r in (await overview.read())["items"]}


async def test_statement_coverage_reads_every_own_connection(sqlite_db):
    at = datetime.now(UTC).replace(tzinfo=None)
    account = {"cursor": 0, "recent": int(datetime.now(UTC).timestamp()), "active": True}
    await st.put(mono_sync.STORE, "self", {"since": 1, "accounts": {"own": account}})
    await st.put(mono_sync.STORE, "mother", {"since": 1, "accounts": {"rel": account}})
    period = ({"mono:own", "mono:rel"}, at - timedelta(days=9), at - timedelta(days=8), at)
    assert await statement_coverage.gaps(*period) == ["mono"]
    await mono_owner.assign("mother", True)
    assert await statement_coverage.gaps(*period) == []
