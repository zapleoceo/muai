"""Bank wording of a Mono movement: kept, never erased, and a safe full reread. Synthetic data only."""
from datetime import date

import pytest
from dashboard.console.finance import mono, mono_rescan, mono_sync
from dashboard.console.studio_team import state as st
from test_finance_mono import NOW, PAYLOAD, bank  # noqa: F401

pytestmark = pytest.mark.asyncio
ACCOUNT = {"account": "test", "currency": "UAH", "key": "k", "ref": "first", "credit": 0}


def _bank_row(**extra) -> dict:
    return {"id": "A", "time": NOW - 60, "amount": -250, "balance": 750, **extra}


async def _read(monkeypatch, row: dict) -> dict:
    async def fake(token, path):
        return [row]

    monkeypatch.setattr(mono, "_get", fake)
    items, _ = await mono.statement("synthetic", ACCOUNT, NOW - 3600, NOW)
    item, = items.values()
    return item


async def test_statement_keeps_bank_texts(monkeypatch):
    item = await _read(monkeypatch, _bank_row(description=" Тестова\nкрамниця ", counterName="ТОВ Зразок"))
    assert (item["description"], item["counterparty"]) == ("Тестова крамниця", "ТОВ Зразок")
    assert not item["transfer"]


@pytest.mark.parametrize("extra", [{}, {"description": None, "counterName": ""}, {"description": "  "}])
async def test_missing_texts_stay_absent(monkeypatch, extra):
    item = await _read(monkeypatch, _bank_row(**extra))
    assert not mono.TEXTS.keys() & item.keys()


async def test_text_hides_secrets_and_is_bounded():
    found = mono.texts({"description": "password: synthetic-secret", "counterName": "я" * 900})
    assert "synthetic-secret" not in found["description"]
    assert len(found["counterparty"]) == mono.TEXT_LIMIT


async def test_reread_adds_texts_to_same_row_and_never_erases(sqlite_db):
    plain = {"day": "2026-01-07", "at": NOW - 86400, "amount": "-2.50", "balance": "12.00"}
    full = {**plain, "description": "Крамниця", "counterparty": "ТОВ Зразок"}
    for item in (plain, full, plain):
        async with st.atomic():
            await mono_sync._archive(ACCOUNT, {"a": item})
    doc = await st.find(mono_sync.CACHE, "k:2026-01")
    assert doc["items"] == {"a": full}
    async with st.atomic():
        await mono_sync._archive(ACCOUNT, {"a": {**plain, "description": "Уточнено"}})
    doc = await st.find(mono_sync.CACHE, "k:2026-01")
    assert doc["items"] == {"a": {**full, "description": "Уточнено"}}


async def test_rescan_rereads_whole_period_at_the_usual_pace(sqlite_db, bank):  # noqa: F811
    await mono_sync.connect("self", PAYLOAD["token"], date(2026, 1, 1))
    for shift in (0, 65):
        await mono_sync.tick("self", NOW + shift)
    before = await st.find(mono_sync.STORE, "self")
    account, = before["accounts"].values()
    assert account["cursor"] < before["since"]
    bank.clear()

    assert await mono_rescan.rescan("self", NOW + 70) == 1
    assert not bank
    queued = await st.find(mono_sync.STORE, "self")
    assert queued["due"] > max(before["due"], NOW + 70 + mono_sync.INTERVAL)
    await mono_sync.tick("self", NOW + 71)
    assert not bank
    await mono_sync.tick("self", queued["due"])
    assert bank == [f"statement/first/{before['since']}/{NOW + 70}"]
    after = await st.find(mono_sync.STORE, "self")
    assert next(iter(after["accounts"].values()))["cursor"] < before["since"]


async def test_rescan_discards_a_read_already_in_flight(sqlite_db, bank, monkeypatch):  # noqa: F811
    await mono_sync.connect("self", PAYLOAD["token"], date(2026, 1, 1))

    async def slow(token, account, start, end):
        await mono_rescan.rescan("self", NOW)
        return {}, start - 1

    monkeypatch.setattr(mono, "statement", slow)
    await mono_sync.tick("self", NOW)
    doc = await st.find(mono_sync.STORE, "self")
    assert next(iter(doc["accounts"].values()))["cursor"] == NOW
