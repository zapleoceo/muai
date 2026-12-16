"""Личный финансовый журнал. Операции записи меняют только документы владельца."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Annotated

from fastapi import APIRouter, Body, Depends, HTTPException, Path, Query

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


@router.get("/evidence/{key}")
async def evidence(key: Key) -> dict:
    item = await sources.proposal(key) if key.startswith("evt-") else None
    if not item:
        raise HTTPException(404, "Источник больше недоступен")
    return {k: item[k] for k in ("source", "preview", "excerpt")}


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


def _validate_candidate(record: ledger.Record, candidate: dict, rows: list[dict]) -> None:
    if candidate["proof"] and any(row.get("proof") == candidate["proof"] and not row.get("reopened")
                                  for row in rows):
        raise HTTPException(409, "Эта операция уже обработана. Обновите очередь")
    if record.archived:
        return
    if candidate["classification"] in ("declined", "hold"):
        raise HTTPException(422, "Подтверждения нет. Можно только отклонить предложение")
    if not {"payer", "account_owner"}.issubset(record.model_fields_set):
        raise HTTPException(422, "Проверьте плательщика и владельца счёта")
    if not record.separate and sources.signature(candidate) in sources.known_signatures(rows):
        raise HTTPException(409, "Уже есть запись с этой суммой. Подтвердите отдельную операцию")


@router.post("/{key}", dependencies=[Depends(actions.require_same_origin)])
async def save(key: Key, record: ledger.Record) -> dict:
    async with st.atomic():
        old = await st.find(ledger.STORE, key)
        if (old["rev"] if old else 0) != record.rev:
            raise HTTPException(409, "Запись изменилась. Обновите страницу")
        original = old or {}
        if key.startswith("evt-") and (not old or old.get("reopened")):
            candidate = await sources.proposal(key)
            if not candidate:
                raise HTTPException(404, "Предложение недоступно. Обновите список")
            _validate_candidate(record, candidate, await st.rows(ledger.STORE))
            original = candidate
        if record.kind in ("opening", "budget"):
            ledger.validate_unique(record, key, await st.rows(ledger.STORE))
        body = {**record.clean(), "source": original.get("source", "Вручную"),
                "proof": original.get("proof", ""), "classification": original.get("classification")}
        if body["classification"] in ("declined", "hold") and not record.archived:
            raise HTTPException(422, "Удержания и отказы нельзя провести в журнале")
        if old and not old.get("reopened"):
            await st.put("finance_undo", key, old)
        elif key.startswith("evt-"):
            await st.put("finance_undo", key, {"reopened": True, "archived": True})
        body["can_undo"] = bool(old or key.startswith("evt-"))
        return await st.edit(ledger.STORE, key, record.rev, body)


@router.post("/{key}/undo", dependencies=[Depends(actions.require_same_origin)])
async def undo(key: Key, rev: int = Body(embed=True, ge=1)) -> dict:
    async with st.atomic():
        current = await st.require(ledger.STORE, key)
        if current["rev"] != rev or not current.get("can_undo"):
            raise HTTPException(409, "Запись уже изменилась. Обновите страницу")
        previous = await st.require("finance_undo", key)
        if previous.get("kind") in ("opening", "budget"):
            fields = {k: v for k, v in previous.items() if k in ledger.Record.model_fields}
            ledger.validate_unique(ledger.Record(**fields), key, await st.rows(ledger.STORE))
        return await st.edit(ledger.STORE, key, rev, {**previous, "can_undo": False})
