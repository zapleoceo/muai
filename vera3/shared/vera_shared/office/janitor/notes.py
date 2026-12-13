"""Последний вердикт сторожа по карточкам — для пульта (строка задачи и карточка)."""
from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime, timedelta
from typing import Any

from vera_shared.db.engine import get_session
from vera_shared.office.janitor import repository as repo
from vera_shared.office.janitor.rules import VERDICT_RU

FRESH = timedelta(days=7)


async def janitor_notes(pairs: Iterable[tuple[str, str]],
                        now: datetime) -> dict[tuple[str, str], dict[str, Any]]:
    async with get_session() as s:
        hits = await repo.latest_hits(s, pairs)
    out: dict[tuple[str, str], dict[str, Any]] = {}
    for pair, hit in hits.items():
        if now - hit.at > FRESH:
            continue
        data = hit.data or {}
        out[pair] = {"verdict": hit.action, "verdict_label": VERDICT_RU.get(hit.action, hit.action),
                     "reason": str(data.get("reason") or ""),
                     "applied": bool(data.get("applied")), "at": hit.at}
    return out
