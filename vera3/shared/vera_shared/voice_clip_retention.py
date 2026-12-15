"""Clear expired voice bytes on the dashboard watchdog's hourly pass."""
from __future__ import annotations

import logging

from vera_shared.office.file_repository import RETENTION
from vera_shared.timeutil import utc_naive_now
from vera_shared.voice_command_audio import purge_clips_created_before

log = logging.getLogger(__name__)


async def purge_expired_clips() -> int:
    purged = await purge_clips_created_before(utc_naive_now() - RETENTION)
    if purged:
        log.info("voice clips past Office attachment retention purged: %d", purged)
    return purged
