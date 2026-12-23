"""Чтение Финансов: KV или таблицы `fin_*` по переключателю FINANCE_READ.

`kv` (по умолчанию) — как раньше. `shadow` — читает оба, отдаёт KV, пишет в журнал число расхождений
(без сумм). `pg_fallback` — читает таблицы, при любой ошибке отдаёт KV. Только чтение вида `finance`
(ручные записи); остатки (`finance_balances`) и всё остальное читаются из KV: в таблицах нет полей
документа остатков. Запись и чтение перед записью остаются в `studio_team.state`.
Итог каждого сравнения и чтения таблиц считает `finance_read_stats`.
"""
from __future__ import annotations

import json
import logging
import os
from typing import Any

from vera_shared.finance import repo

from dashboard.console.studio_team import finance_read_stats as stats
from dashboard.console.studio_team import state as st

log = logging.getLogger("dashboard.finance_read")
MODES = ("kv", "shadow", "pg_fallback")
PG_KINDS = frozenset({"finance"})


def mode() -> str:
    value = os.environ.get("FINANCE_READ", "kv").strip().lower()
    return value if value in MODES else "kv"


def _canon(doc: Any) -> str:
    return json.dumps(doc, sort_keys=True, default=str, ensure_ascii=False)


def _differences(kv: list[dict], pg: list[dict]) -> int:
    """Число документов, которые есть только с одной стороны или разошлись."""
    a = {d.get("id"): _canon(d) for d in kv}
    b = {d.get("id"): _canon(d) for d in pg}
    return sum(1 for k in a.keys() | b.keys() if a.get(k) != b.get(k))


async def rows(kind: str) -> list[dict]:
    chosen = mode()
    if chosen == "kv" or kind not in PG_KINDS:
        return await st.rows(kind)
    if chosen == "pg_fallback":
        try:
            found = await repo.records_if_fresh()
        except Exception as error:
            await _failed(chosen, kind, error)
            return await st.rows(kind)
        if found is not None:
            await stats.record(chosen, "table")
            return found
        await _stale(chosen, kind)
        return await st.rows(kind)
    kv = await st.rows(kind)
    try:
        pg = await repo.records_all()
        differ = _differences(kv, pg)
    except Exception as error:
        await _failed(chosen, kind, error)
        return kv
    log.info("finance_read shadow store=%s kv=%d pg=%d differ=%d", kind, len(kv), len(pg), differ)
    await _compared(chosen, differ)
    return kv


async def find(kind: str, key: str) -> dict | None:
    chosen = mode()
    if chosen == "kv" or kind not in PG_KINDS:
        return await st.find(kind, key)
    if chosen == "pg_fallback":
        try:
            fresh, found = await repo.record_if_fresh(key)
        except Exception as error:
            await _failed(chosen, kind, error)
            return await st.find(kind, key)
        if fresh:
            await stats.record(chosen, "table")
            return found
        await _stale(chosen, kind)
        return await st.find(kind, key)
    kv = await st.find(kind, key)
    try:
        differ = int(_canon(kv) != _canon(await repo.record_all(key)))
    except Exception as error:
        await _failed(chosen, kind, error)
        return kv
    log.info("finance_read shadow store=%s key_differs=%d", kind, differ)
    await _compared(chosen, differ)
    return kv


async def _compared(chosen: str, differ: int) -> None:
    await stats.record(chosen, "differ" if differ else "same", differ=differ)


async def _stale(chosen: str, kind: str) -> None:
    log.warning("finance_read fallback to kv store=%s reason=mirror_stale", kind)
    await stats.record(chosen, "stale")


async def _failed(chosen: str, kind: str, error: Exception) -> None:
    """Только тип ошибки: её текст может нести содержимое записи."""
    what = "fallback to kv" if chosen == "pg_fallback" else "shadow table read failed"
    log.warning("finance_read %s store=%s error=%s", what, kind, type(error).__name__)
    await stats.record(chosen, "error", error=type(error).__name__)
