"""Таблица fx_rates: запись, поиск курса на дату, отчёт о разрывах. Подстановки соседних дат нет."""
from __future__ import annotations

from collections import defaultdict
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_HALF_EVEN, Decimal

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from vera_shared.db.engine import get_session
from vera_shared.db.models_fx import FxRateRow

from dashboard.console.finance import fx_sources as src

PIVOT = "USD"
STABLE = {"USDT": "USDT=USD"}  # стейбл приравнивается к доллару только с пометкой в ответе
PRIORITY = {src.MONOBANK: 0, src.NBU: 1, src.BYBIT: 2, src.CURRENCY_API: 3}
Q = Decimal("0.0000000001")


async def upsert(rows: list[src.Rate], *, replace: bool = False) -> int:
    """Идемпотентно: повтор не удваивает; replace обновляет курс текущего дня (Монобанк)."""
    if not rows:
        return 0
    unique = {(d, b, q, s): r for d, b, q, r, s in rows}
    now = datetime.now(UTC).replace(tzinfo=None)
    async with get_session() as s:
        insert = pg_insert if s.bind.dialect.name == "postgresql" else sqlite_insert
        for (d, b, q, source), rate in unique.items():
            stmt = insert(FxRateRow).values(day=d, base=b, quote=q, source=source, rate=rate, fetched_at=now)
            keys = ["day", "base", "quote", "source"]
            stmt = (stmt.on_conflict_do_update(index_elements=keys, set_={"rate": stmt.excluded.rate, "fetched_at": now})
                    if replace else stmt.on_conflict_do_nothing(index_elements=keys))
            await s.execute(stmt)
        await s.commit()
    return len(unique)


async def present(source: str, start: date, end: date) -> set[date]:
    async with get_session() as s:
        res = await s.execute(select(FxRateRow.day).where(
            FxRateRow.source == source, FxRateRow.day >= start, FxRateRow.day <= end).distinct())
        return {r[0] for r in res}


def _legs(rows: list[FxRateRow], source: str | None) -> dict[tuple[str, str], tuple[Decimal, str]]:
    """Лучшая строка по каждой паре в обе стороны; приоритет источника, потом явный выбор."""
    best: dict[tuple[str, str], tuple[int, Decimal, str]] = {}
    for r in rows:
        if source and r.source != source:
            continue
        rank = PRIORITY.get(r.source, 9)
        for pair, rate in (((r.base, r.quote), Decimal(r.rate)), ((r.quote, r.base), 1 / Decimal(r.rate))):
            if pair not in best or rank < best[pair][0]:
                best[pair] = (rank, rate, r.source)
    return {k: (v[1], v[2]) for k, v in best.items()}


def _resolve(legs: dict, base: str, quote: str) -> tuple[Decimal, list[str], list[str]] | None:
    """Прямой курс, обратный, либо через доллар; USDT приравнивается к USD с пометкой."""
    if base == quote:
        return Decimal(1), ["identity"], []
    if (base, quote) in legs:
        rate, source = legs[(base, quote)]
        return rate, [source], []
    one = (Decimal(1), "")
    for x, y in ((PIVOT, PIVOT), ("USDT", "USDT"), ("USDT", PIVOT), (PIVOT, "USDT")):
        first = one if base == x else legs.get((base, x))
        second = one if quote == y else legs.get((y, quote))
        if first and second:
            return (first[0] * second[0], [s for s in (first[1], second[1]) if s],
                    [STABLE["USDT"]] if x != y else [])
    return None


async def lookup(day: date, base: str, quote: str, source: str | None = None) -> dict:
    base, quote = base.upper(), quote.upper()
    async with get_session() as s:
        rows = list((await s.execute(select(FxRateRow).where(FxRateRow.day == day))).scalars())
    found = _resolve(_legs(rows, source), base, quote)
    head = {"day": day.isoformat(), "base": base, "quote": quote}
    if not found:
        return {**head, "rate": None, "source": None, "rate_date": None, "gap": True,
                "reason": f"нет курса {base}/{quote} на {day.isoformat()}"}
    rate, sources, notes = found
    return {**head, "rate": format(rate.quantize(Q, ROUND_HALF_EVEN).normalize(), "f"),
            "source": "+".join(dict.fromkeys(sources)), "rate_date": day.isoformat(),
            "gap": False, "reason": None, **({"notes": notes} if notes else {})}


async def coverage(balance_days: dict[str, set[date]], start: date, end: date) -> dict:
    """Для каждой даты остатков в окне: курс к USD с источником или явный пропуск."""
    async with get_session() as s:
        rows = list((await s.execute(select(FxRateRow).where(
            FxRateRow.day >= start, FxRateRow.day <= end))).scalars())
    by_day: dict[date, list[FxRateRow]] = defaultdict(list)
    for r in rows:
        by_day[r.day].append(r)
    covered, gaps, sources = 0, [], defaultdict(int)
    for cur, days in sorted(balance_days.items()):
        for day in sorted(d for d in days if start <= d <= end):
            found = _resolve(_legs(by_day.get(day, []), None), cur, PIVOT) if cur != PIVOT else None
            if cur == PIVOT:
                covered += 1
            elif found:
                covered += 1
                sources["+".join(dict.fromkeys(found[1]))] += 1
            else:
                gaps.append({"day": day.isoformat(), "currency": cur})
    return {"from": start.isoformat(), "to": end.isoformat(), "checked": covered + len(gaps),
            "covered": covered, "gaps": gaps, "by_source": dict(sources)}


def window(today: date, months: int = 12) -> tuple[date, date]:
    return today - timedelta(days=round(months * 30.5)), today
