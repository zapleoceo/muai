"""Таблица fx_rates: запись текущих курсов и поиск сегодняшнего курса с источником и временем."""
from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import ROUND_HALF_EVEN, Decimal

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from vera_shared.db.engine import get_session
from vera_shared.db.models_fx import FxRateRow

from dashboard.console.finance import fx_sources as src

PIVOT = "USD"
PRIORITY = {src.MONOBANK: 0, src.BYBIT: 1, src.CURRENCY_API: 2}
Q = Decimal("0.0000000001")


async def upsert(day: date, rows: list[src.Rate]) -> int:
    """Идемпотентно: повтор в тот же день обновляет курс и время."""
    if not rows:
        return 0
    now = datetime.now(UTC).replace(tzinfo=None)
    async with get_session() as s:
        insert = pg_insert if s.bind.dialect.name == "postgresql" else sqlite_insert
        for base, quote, rate, source in rows:
            stmt = insert(FxRateRow).values(day=day, base=base, quote=quote, source=source, rate=rate, fetched_at=now)
            await s.execute(stmt.on_conflict_do_update(
                index_elements=["day", "base", "quote", "source"],
                set_={"rate": stmt.excluded.rate, "fetched_at": now}))
        await s.commit()
    return len(rows)


def _legs(rows: list[FxRateRow]) -> dict[tuple[str, str], tuple[Decimal, str, datetime]]:
    best: dict[tuple[str, str], tuple[int, Decimal, str, datetime]] = {}
    for r in rows:
        rank = PRIORITY.get(r.source, 9)
        for pair, rate in (((r.base, r.quote), Decimal(r.rate)), ((r.quote, r.base), 1 / Decimal(r.rate))):
            if pair not in best or rank < best[pair][0]:
                best[pair] = (rank, rate, r.source, r.fetched_at)
    return {k: v[1:] for k, v in best.items()}


def _resolve(legs: dict, base: str, quote: str):
    """Прямой, обратный или через доллар; USDT приравнен к USD с пометкой."""
    if base == quote:
        return Decimal(1), ["identity"], [], None
    if (base, quote) in legs:
        rate, source, at = legs[(base, quote)]
        return rate, [source], [], at
    for x, y in ((PIVOT, PIVOT), ("USDT", "USDT"), ("USDT", PIVOT), (PIVOT, "USDT")):
        first = (Decimal(1), "", None) if base == x else legs.get((base, x))
        second = (Decimal(1), "", None) if quote == y else legs.get((y, quote))
        if first and second:
            times = [t for t in (first[2], second[2]) if t]
            return (first[0] * second[0], [s for s in (first[1], second[1]) if s],
                    ["USDT=USD"] if x != y else [], min(times) if times else None)
    return None


async def lookup(day: date, base: str, quote: str, source: str | None = None) -> dict:
    base, quote = base.upper(), quote.upper()
    async with get_session() as s:
        query = select(FxRateRow).where(FxRateRow.day == day)
        if source:
            query = query.where(FxRateRow.source == source)
        rows = list((await s.execute(query)).scalars())
    head = {"day": day.isoformat(), "base": base, "quote": quote}
    found = _resolve(_legs(rows), base, quote)
    if not found:
        return {**head, "rate": None, "source": None, "fetched_at": None, "gap": True,
                "reason": f"нет курса {base}/{quote} на {day.isoformat()}"}
    rate, sources, notes, at = found
    return {**head, "rate": format(rate.quantize(Q, ROUND_HALF_EVEN).normalize(), "f"),
            "source": "+".join(dict.fromkeys(sources)),
            "fetched_at": at.isoformat(timespec="seconds") + "Z" if at else None,
            "gap": False, "reason": None, **({"notes": notes} if notes else {})}
