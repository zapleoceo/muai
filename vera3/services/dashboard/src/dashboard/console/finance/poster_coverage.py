"""Проверенные интервалы чтения Poster в документе подключения."""
from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, date, datetime, time, timedelta
from uuid import uuid4

from dashboard.console.studio_team import state as st

STORE = "finance_poster"
BEGIN = date(2023, 1, 1)
ORIGIN = datetime.combine(BEGIN, time(), st.TZ)
Window = Callable[[datetime, datetime], bool]


def verified(doc: dict, flow: str) -> Window:
    coverage = doc.get("coverage", {})

    def contains(start: datetime, end: datetime) -> bool:
        left, right = start.timestamp(), end.timestamp()
        return all(any(a <= left and right < b for a, b in coverage.get(stream, {}).get("ranges", []))
                   for stream in ("checks", flow))

    return contains


async def begin(scope: str, stream: str, start: date, end: date) -> tuple[str, float, float]:
    """Сначала отзываем старую отметку: ошибка, останов и частичная запись оставят разрыв."""
    left = datetime.combine(start, time(), st.TZ).timestamp()
    limit = datetime.combine(end + timedelta(days=1), time(), st.TZ).timestamp()
    right = min(datetime.now(UTC).timestamp(), limit)
    token = uuid4().hex
    async with st.atomic():
        doc = await st.find(STORE, scope) or {}
        coverage = dict(doc.get("coverage", {}))
        ranges = []
        for a, b in coverage.get(stream, {}).get("ranges", []):
            if a < left:
                ranges.append([a, min(left, b)])
            if b > limit:
                ranges.append([max(limit, a), b])
        coverage[stream] = {"ranges": ranges, "token": token}
        await st.edit(STORE, scope, doc.get("rev", 0), {**doc, "coverage": coverage})
    return token, left, right


async def finish(scope: str, stream: str, ticket: tuple[str, float, float], *,
                 complete: bool, history_cursor: int | None = None) -> None:
    token, left, right = ticket
    async with st.atomic():
        doc = await st.find(STORE, scope) or {}
        coverage = dict(doc.get("coverage", {}))
        entry = coverage.get(stream, {})
        if entry.get("token") != token:
            return
        merged: list[list[float]] = []
        new_ranges = [[left, right]] if complete and left < right else []
        for a, b in sorted(entry["ranges"] + new_ranges):
            if merged and a <= merged[-1][1]:
                merged[-1][1] = max(b, merged[-1][1])
            else:
                merged.append([a, b])
        coverage[stream] = {"ranges": merged}
        if history_cursor is not None:
            doc = {**doc, "checks_history_cursor": history_cursor}
        await st.edit(STORE, scope, doc.get("rev", 0), {**doc, "coverage": coverage})
