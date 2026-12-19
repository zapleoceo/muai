"""Ход разбора и дозаполнения: те же числа, что на `/_progress`; пауза и лимит правятся в «Оповещениях»."""
from __future__ import annotations

from typing import Any

from fastapi import HTTPException
from sqlalchemy.exc import SQLAlchemyError
from vera_shared.control import get_backfill_max_per_hour, is_backfill_paused
from vera_shared.timeutil import utc_naive_now

from dashboard.console.vera.gate import section_router
from dashboard.gmail_accounts_repo import list_gmail_poll_status
from dashboard.stats import get_stats

router = section_router()


def _eta_hours(remaining: int, per_hour: float) -> float | None:
    """Сколько часов осталось по темпу именно этой очереди; None — темпа нет или делать нечего."""
    return None if per_hour <= 0 or remaining <= 0 else remaining / per_hour


def _percent(done: int, total: int) -> int:
    return min(100, int(100 * done / total)) if total > 0 else 0


@router.get("/progress")
async def vera_progress() -> dict[str, Any]:
    try:
        return await _snapshot()
    except (SQLAlchemyError, OSError, KeyError, TypeError) as error:
        raise HTTPException(503, "Счётчики разбора сейчас недоступны") from error


async def _snapshot() -> dict[str, Any]:
    now = utc_naive_now()
    stats = await get_stats()
    queue = stats["pending"] + stats["error"]
    media_left, media_total = stats["media_backlog_left"], stats["media_backlog_total"]
    vision_per_hour = stats["vision_24h"] / 24
    return {
        "paused": await is_backfill_paused(), "max_per_hour": await get_backfill_max_per_hour(),
        "ingest_1h": stats["ingest_1h"], "ingest_24h": stats["ingest_24h"],
        "triage_1h": stats["triage_1h"], "triage_24h": stats["triage_24h"],
        "triage": {"done": stats["done"], "queue": queue, "pending": stats["pending"],
                   "retry": stats["error"], "dead": stats["dead"],
                   "percent": _percent(stats["done"], stats["done"] + queue),
                   "eta_hours": _eta_hours(queue, stats["triage_1h"])},
        "media": {"left": media_left, "total": media_total, "in_work": stats["media_pending"],
                  "per_hour": round(vision_per_hour, 1),
                  "percent": _percent(media_total - media_left, media_total),
                  "eta_hours": _eta_hours(media_left, vision_per_hour)},
        "sources_1h": [{"source": source, "count": count} for source, count in stats["per_source_1h"]],
        "gmail": [{"email": email,
                   "minutes_ago": None if polled is None else int((now - polled).total_seconds() / 60)}
                  for email, polled in await list_gmail_poll_status()],
    }
