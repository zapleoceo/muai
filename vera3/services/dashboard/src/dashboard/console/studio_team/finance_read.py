"""Чтение Финансов: KV или таблицы `fin_*` по переключателю FINANCE_READ.

`kv` (по умолчанию) — как раньше. `shadow` — читает оба, отдаёт KV, пишет в журнал число расхождений
(без сумм). `pg_fallback` — читает таблицы, при любой ошибке отдаёт KV. Только чтение вида `finance`
(ручные записи); остатки (`finance_balances`) и всё остальное читаются из KV: в таблицах нет полей
документа остатков. Запись и чтение перед записью остаются в `studio_team.state`.
"""
from __future__ import annotations

import json
import logging
import os
from typing import Any

from vera_shared.finance import repo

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
            found = await repo.records()
            if found:
                return found
            kv = await st.rows(kind)
            if kv:
                log.warning("finance_read fallback to kv store=%s reason=pg_empty kv=%d", kind, len(kv))
            return kv
        except Exception as error:
            log.warning("finance_read fallback to kv store=%s error=%s", kind, type(error).__name__)
            return await st.rows(kind)
    kv = await st.rows(kind)
    try:
        pg = await repo.records()
        log.info("finance_read shadow store=%s kv=%d pg=%d differ=%d", kind, len(kv), len(pg), _differences(kv, pg))
    except Exception as error:
        log.warning("finance_read shadow store=%s pg_error=%s", kind, type(error).__name__)
    return kv


async def find(kind: str, key: str) -> dict | None:
    chosen = mode()
    if chosen == "kv" or kind not in PG_KINDS:
        return await st.find(kind, key)
    if chosen == "pg_fallback":
        try:
            found = await repo.record(key)
            if found is not None:
                return found
            return await st.find(kind, key)
        except Exception as error:
            log.warning("finance_read fallback to kv store=%s error=%s", kind, type(error).__name__)
            return await st.find(kind, key)
    kv = await st.find(kind, key)
    try:
        pg = await repo.record(key)
        log.info("finance_read shadow store=%s key_differs=%d", kind, int(_canon(kv) != _canon(pg)))
    except Exception as error:
        log.warning("finance_read shadow store=%s pg_error=%s", kind, type(error).__name__)
    return kv
