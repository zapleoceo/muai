"""Личный финансовый журнал. Операции записи меняют только документы владельца."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path, Query

from dashboard.console import actions, session, studio_broker
from dashboard.console.finance import ledger, sources
from dashboard.console.studio_team import state as st

router = APIRouter(prefix="/console/api/finance", dependencies=[Depends(session.require_console)])
Month = Annotated[str, Query(pattern=r"^(?:[0-9]{4}-[0-9]{2})?$")]
Key = Annotated[str, Path(pattern=r"^(?:[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}|evt-[1-9][0-9]{0,17}-[0-9]{1,9})$")]


@router.get("")
async def get_dashboard(month: Month = "") -> dict:
    return ledger.dashboard(await st.rows(ledger.STORE), month)


@router.get("/suggestions")
async def suggestions(month: Month = "", before: str = Query("", pattern=r"^[0-9]{0,18}$")) -> dict:
    return await sources.collect(month, before)


@router.get("/broker")
async def broker(month: Month = "") -> dict:
    start, end = ledger.period(month)
    end = min(end, datetime.now(UTC).date() + timedelta(days=1))
    if start >= end:
        return {"available": False, "reason": "Месяц ещё не начался по UTC"}
    try:
        data = await studio_broker.usage(start=start, end=end)
    except HTTPException:
        return {"available": False, "reason": "Расходы Брокера сейчас недоступны"}
    total = data.get("total", {})
    if total.get("cost_usd") is None:
        return {"available": False, "reason": "Брокер не вернул сумму"}
    return {"available": True, "usd": str(total["cost_usd"]), "calls": total.get("calls"),
            "start": start, "through": end - timedelta(days=1)}


@router.post("/{key}", dependencies=[Depends(actions.require_same_origin)])
async def save(key: Key, record: ledger.Record) -> dict:
    candidate = None
    if key.startswith("evt-") and record.rev == 0:
        candidate = await sources.proposal(key)
        if not candidate:
            raise HTTPException(404, "Предложение недоступно. Обновите список")
    async with st.atomic():
        old = await st.find(ledger.STORE, key)
        if record.kind in ("opening", "budget"):
            ledger.validate_unique(record, key, await st.rows(ledger.STORE))
        source = (old or candidate or {}).get("source", "Вручную")
        return await st.edit(ledger.STORE, key, record.rev, {**record.clean(), "source": source})
