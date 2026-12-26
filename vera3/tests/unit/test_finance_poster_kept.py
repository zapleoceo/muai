"""Что чтение Poster помнит и куда относит: место в движении денег, счёт строки, автор остатка. Данные вымышленные."""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest
import test_finance_poster as kit
from dashboard.console.finance import (
    balances,
    ledger,
    overview,
    poster,
    poster_names,
    poster_sync,
)
from dashboard.console.studio_team import state as st
from vera_shared.finance import deposit_repo

pytestmark = pytest.mark.asyncio
server = kit.server
cafe = kit.cafe


def _starts(server):
    return [p["dateFrom"] for _, method, p in server.calls if method == poster.CASHFLOW]


async def test_next_hour_reads_only_the_last_window_of_the_cash_flow(sqlite_db, cafe, monkeypatch):
    await poster_sync.tick()
    assert min(_starts(cafe)) == f"{poster_sync.BEGIN:%Y%m%d}"
    cafe.calls.clear()
    await poster_sync.tick()
    assert set(_starts(cafe)) == {f"{ledger.today() - poster_sync.OVERLAP:%Y%m%d}"}
    # Место помнится для своего аккаунта: другой читается с начала.
    monkeypatch.setenv("VERA_POSTER_ACCOUNT", "100201")
    monkeypatch.setenv("VERA_POSTER_TOKEN", f"100201:{kit.SECRET}")
    cafe.calls.clear()
    await poster_sync.tick()
    assert min(_starts(cafe)) == f"{poster_sync.BEGIN:%Y%m%d}"


async def test_rows_stand_on_the_account_their_money_moved_through(sqlite_db, cafe):
    await poster_sync.tick()
    rows = [r for r in (await overview.read())["items"] if r["origin"] == "deposit"]
    assert {r["kind"]: r["account"] for r in rows} == {
        deposit_repo.OP_TYPE: poster_names.ACCOUNT, deposit_repo.TOPUP: poster_names.ACCOUNT,
        deposit_repo.ORDER: poster_names.CAFE_ACCOUNT, deposit_repo.DIVIDEND: poster_names.CAFE_ACCOUNT}


async def test_a_balance_typed_by_hand_is_not_a_reading_of_poster(sqlite_db, cafe):
    """Сверяются только прочитанные остатки, введённый вручную за другой день вторым чтением не считается."""
    await poster_sync.tick()
    doc = await st.find(balances.STORE, poster.CURRENCY)
    before = datetime.now(st.TZ) - timedelta(days=2)
    typed = {"account": poster_names.ACCOUNT, "day": before.date().isoformat(), "balance": "5",
             "observed_at": before.isoformat(timespec="seconds")}

    async def reconciled(point):
        await st.put(balances.STORE, poster.CURRENCY, {**doc, "snapshots": [point, *doc["snapshots"]]})
        return next(c["status"] for c in (await overview.read())["coverage"] if c["source"] == poster_names.ACCOUNT)

    assert "нужен остаток хотя бы за два дня" in await reconciled(typed)
    assert "Сверка депозита с " in await reconciled({**typed, "provider": poster_names.SOURCE})
