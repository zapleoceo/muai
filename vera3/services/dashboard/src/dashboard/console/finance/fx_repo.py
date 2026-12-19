"""Таблица fx_rates: последний курс пары от источника; в ответе — время котировки и признак «не обновился»."""
from __future__ import annotations

from collections import deque
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_EVEN, Decimal
from typing import NamedTuple

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from vera_shared.db.engine import get_session
from vera_shared.db.models_fx import FxRateRow

from dashboard.console.finance import fx_sources as src

PRIORITY = {src.MONOBANK: 0, src.BYBIT: 1, src.CURRENCY_API: 2}
# Через сколько после котировки курс считается «не обновился» (воркер ходит раз в час).
MAX_AGE = {src.MONOBANK: timedelta(hours=6), src.BYBIT: timedelta(hours=3), src.CURRENCY_API: timedelta(hours=36)}
APPROX = "approx"
Q = Decimal("0.0000000001")


class Leg(NamedTuple):
    rate: Decimal
    source: str
    quoted_at: datetime | None
    stale: bool


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


async def upsert(rows: list[src.Rate]) -> int:
    """Идемпотентно: обновляет последний курс пары от источника и время загрузки."""
    if not rows:
        return 0
    now = _now()
    async with get_session() as s:
        insert = pg_insert if s.bind.dialect.name == "postgresql" else sqlite_insert
        for base, quote, rate, source, quoted_at in rows:
            stmt = insert(FxRateRow).values(base=base, quote=quote, source=source, rate=rate,
                                            quoted_at=quoted_at, fetched_at=now)
            await s.execute(stmt.on_conflict_do_update(
                index_elements=["base", "quote", "source"],
                set_={"rate": stmt.excluded.rate, "quoted_at": stmt.excluded.quoted_at, "fetched_at": now},
                where=FxRateRow.quoted_at <= stmt.excluded.quoted_at))  # поздний старый ответ не затирает свежий
        await s.commit()
    return len(rows)


def _legs(rows: list[FxRateRow], now: datetime) -> dict[str, dict[str, Leg]]:
    """Граф валют: из каждой валюты — лучший курс в каждую соседнюю (свежий важнее приоритета источника)."""
    best: dict[tuple[str, str], tuple[tuple[bool, int], Leg]] = {}
    for r in rows:
        stale = now - r.quoted_at > MAX_AGE.get(r.source, timedelta(hours=6))
        key = (stale, PRIORITY.get(r.source, 9))
        for pair, rate in (((r.base, r.quote), Decimal(r.rate)), ((r.quote, r.base), 1 / Decimal(r.rate))):
            if pair not in best or key < best[pair][0]:
                best[pair] = (key, Leg(rate, r.source, r.quoted_at, stale))
    graph: dict[str, dict[str, Leg]] = {}
    for (a, b), (_, leg) in best.items():
        graph.setdefault(a, {})[b] = leg
    if "USDT" not in graph.get("USD", {}):  # реального курса USDT нет — приблизительно 1:1, с пометкой
        graph.setdefault("USD", {})["USDT"] = Leg(Decimal(1), APPROX, None, False)
        graph.setdefault("USDT", {})["USD"] = Leg(Decimal(1), APPROX, None, False)
    return graph


def _path(graph: dict[str, dict[str, Leg]], base: str, quote: str) -> list[Leg] | None:
    queue: deque[tuple[str, list[Leg]]] = deque([(base, [])])
    seen = {base}
    while queue:
        node, legs = queue.popleft()
        if node == quote:
            return legs
        if len(legs) == 3:
            continue
        for nxt, leg in graph.get(node, {}).items():
            if nxt not in seen:
                seen.add(nxt)
                queue.append((nxt, [*legs, leg]))
    return None


def _iso(moment: datetime | None) -> str | None:
    return moment.isoformat(timespec="seconds") + "Z" if moment else None


async def lookup(base: str, quote: str, source: str | None = None) -> dict:
    base, quote = base.upper(), quote.upper()
    now = _now()
    async with get_session() as s:
        query = select(FxRateRow)
        if source:
            query = query.where(FxRateRow.source == source)
        rows = list((await s.execute(query)).scalars())
    head = {"base": base, "quote": quote}
    legs = [] if base == quote else _path(_legs(rows, now), base, quote)
    if legs is None:
        return {**head, "rate": None, "source": None, "quoted_at": None,
                "stale": False, "approximate": False, "gap": True, "reason": f"нет курса {base}/{quote}"}
    rate = Decimal(1)
    for leg in legs:
        rate *= leg.rate
    real = [leg for leg in legs if leg.source != APPROX]
    stale = any(leg.stale for leg in real)
    times = [leg.quoted_at for leg in real if leg.quoted_at]
    oldest = min(times) if times else None
    approximate = len(real) != len(legs)
    result = {**head, "rate": format(rate.quantize(Q, ROUND_HALF_EVEN).normalize(), "f"),
              "source": "+".join(dict.fromkeys(leg.source for leg in real)) or "identity",
              "quoted_at": _iso(oldest), "stale": stale, "approximate": approximate,
              "gap": False, "reason": None}
    if stale:
        result["reason"] = f"не обновился: котировка от {_iso(oldest)}"
    if approximate:
        result["notes"] = ["USDT≈USD, приблизительно: реального курса USDT нет"]
    return result
