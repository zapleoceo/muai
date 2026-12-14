"""Срок хранения клипов голосовых просьб: старше срока — надгробие 'retention'.

Зовётся раз в час из цикла сторожа дашборда (`dashboard/watchdog_loop.py`):
UPDATE по частичному индексу живых клипов дёшев, а срок в днях — часовой
точности хватает. Текст поручения и событие не трогаются, только байты.
"""
from __future__ import annotations

import logging
import os
from datetime import timedelta

from vera_shared.timeutil import utc_naive_now
from vera_shared.voice_command_audio import purge_clips_created_before

log = logging.getLogger(__name__)

RETENTION_ENV = "VOICE_CLIP_RETENTION_DAYS"
DEFAULT_RETENTION_DAYS = 30


def clip_retention_days(raw: str | None = None) -> int:
    value = (os.environ.get(RETENTION_ENV, "") if raw is None else raw).strip()
    if not value:
        return DEFAULT_RETENTION_DAYS
    try:
        days = int(value)
    except ValueError:
        days = 0
    if days <= 0:
        log.error("%s=%r is not a positive integer, using %d days",
                  RETENTION_ENV, value, DEFAULT_RETENTION_DAYS)
        return DEFAULT_RETENTION_DAYS
    return days


async def purge_expired_clips() -> int:
    days = clip_retention_days()
    purged = await purge_clips_created_before(utc_naive_now() - timedelta(days=days))
    if purged:
        log.info("voice clips past %d-day retention purged: %d", days, purged)
    return purged
