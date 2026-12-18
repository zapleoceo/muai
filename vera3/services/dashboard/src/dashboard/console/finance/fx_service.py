"""Сбор курсов: ежедневная порция и дозаполнение 12 месяцев. Сеть — fx_sources, запись — fx_repo."""
from __future__ import annotations

import logging
from datetime import date, timedelta

from dashboard.console.finance import balances, fx_repo, ledger
from dashboard.console.finance import fx_sources as src
from dashboard.console.studio_team import state as st

log = logging.getLogger(__name__)
HISTORY_DAYS = 366


def _missing(have: set[date], start: date, end: date) -> list[date]:
    return [start + timedelta(n) for n in range((end - start).days + 1) if start + timedelta(n) not in have]


async def collect_today() -> dict:
    """Текущий курс Монобанка: история публичным API не отдаётся, копим по дню."""
    return {"monobank": await fx_repo.upsert(await src.monobank(), replace=True)}


async def backfill(today: date | None = None, days: int = HISTORY_DAYS) -> dict:
    """Дозаполняет только пропуски. Сбой одного источника не мешает остальным."""
    today = today or ledger.today()
    start = today - timedelta(days=days)
    report: dict = {}

    async def run(name: str, job) -> None:
        try:
            report[name] = await job()
        except src.FAILURES as exc:
            log.warning("fx %s: %s", name, type(exc).__name__)
            report[name] = f"ошибка: {type(exc).__name__}"

    async def nbu() -> int:
        gaps = _missing(await fx_repo.present(src.NBU, start, today), start, today)
        return await fx_repo.upsert(await src.nbu(gaps[0], gaps[-1])) if gaps else 0

    async def vnd() -> int:
        gaps = _missing(await fx_repo.present(src.CURRENCY_API, start, today), start, today)
        return await fx_repo.upsert(await src.usd_vnd(gaps)) if gaps else 0

    async def bybit() -> int:
        # Свечи по монетам не равны по длине: докачиваем по самому старому пропуску общего окна.
        have = await fx_repo.present(src.BYBIT, start, today - timedelta(days=1))
        gaps = _missing(have, start, today - timedelta(days=1))
        return await fx_repo.upsert(await src.bybit(gaps[0], gaps[-1])) if gaps else 0

    for name, job in (("nbu", nbu), ("currency-api", vnd), ("bybit", bybit)):
        await run(name, job)
    return report


async def balance_days() -> dict[str, set[date]]:
    """Даты остатков по валютам из текущего хранилища снимков (после F1 — из fin_balances)."""
    out: dict[str, set[date]] = {}
    for doc in await st.rows(balances.STORE):
        out[doc["id"]] = {date.fromisoformat(p["day"]) for p in doc.get("snapshots", []) if p.get("balance") is not None}
    return out


async def coverage(today: date | None = None) -> dict:
    start, end = fx_repo.window(today or ledger.today())
    return await fx_repo.coverage(await balance_days(), start, end)
