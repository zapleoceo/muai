"""Команда юзерботу «опросить участников проектных групп»: молчуны попадают в граф.

Троттлинг, защита от бана и запрет второго прогона — на стороне юзербота
(`ingestor_telegram/roster_sync.py`), ответ приходит сразу, опрос идёт в фоне.
"""
from __future__ import annotations

import logging
import os
from typing import Any

import httpx

log = logging.getLogger(__name__)

TELEGRAM_TOOLS_URL = os.environ.get("TELEGRAM_TOOLS_URL", "http://ingestor-telegram:8000")
INTERNAL_SECRET = os.environ.get("INTERNAL_SECRET", "")


class RosterSyncUnavailable(RuntimeError):
    """Юзербот не ответил или отказал: опрос не запущен."""


async def start_roster_sync() -> dict[str, Any]:
    """{started, last}: запущен ли новый опрос и числа прошлого (без названий групп)."""
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            reply = await client.post(f"{TELEGRAM_TOOLS_URL}/tools/sync_project_rosters",
                                      headers={"X-Internal-Secret": INTERNAL_SECRET})
        reply.raise_for_status()
        data = reply.json()
        started, last = bool(data["started"]), data.get("last")
        if last:
            last = {"chats": int(last["chats"]), "people": int(last["people"]),
                    "errors": int(last["errors"]), "skipped": len(last["skipped"])}
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as error:
        log.warning("roster sync trigger failed: %s", type(error).__name__)
        raise RosterSyncUnavailable from error
    log.info("roster sync trigger: started=%s", started)
    return {"started": started, "last": last or None}
