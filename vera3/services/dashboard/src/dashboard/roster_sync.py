"""Опрос участников проектных групп через юзербота: запуск и отдельно его состояние.

Троттлинг, защита от бана и запрет второго прогона — на стороне юзербота
(`ingestor_telegram/roster_sync.py`), ответ приходит сразу, опрос идёт в фоне.
"""
from __future__ import annotations

import logging
import os
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

log = logging.getLogger(__name__)

TELEGRAM_TOOLS_URL = os.environ.get("TELEGRAM_TOOLS_URL", "http://ingestor-telegram:8000")
INTERNAL_SECRET = os.environ.get("INTERNAL_SECRET", "")


FRESH = timedelta(hours=24)  # итог старше суток о нынешнем составе групп не говорит


class RosterSyncUnavailable(RuntimeError):
    """Юзербот не ответил, отказал или прислал не то: что с опросом — неизвестно."""


def _last(raw: Any) -> dict[str, Any] | None:
    """Свежий итог прошлого опроса или None; названия закрытых групп заменяет их количество."""
    if raw is None:
        return None
    numbers = {**{key: raw[key] for key in ("chats", "people", "errors")}, "skipped": len(raw["skipped"])}
    if not isinstance(raw["skipped"], list) or any(type(n) is not int or n < 0 for n in numbers.values()):
        raise ValueError("bad roster numbers")
    finished = datetime.fromisoformat(raw["finished_at"])
    if datetime.now(UTC) - finished > FRESH:
        return None
    return {**numbers, "finished_at": finished.isoformat()}


async def _ask(method: str, flag: str) -> dict[str, Any]:
    """{flag, last}. `flag` — только настоящий bool: строка "false" успехом не считается."""
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            reply = await client.request(method, f"{TELEGRAM_TOOLS_URL}/tools/sync_project_rosters",
                                         headers={"X-Internal-Secret": INTERNAL_SECRET})
        reply.raise_for_status()
        data = reply.json()
        if type(data[flag]) is not bool:
            raise ValueError("bad roster flag")
        return {flag: data[flag], "last": _last(data["last"])}
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as error:
        log.warning("roster sync %s failed: %s", method, type(error).__name__)
        raise RosterSyncUnavailable from error


async def start_roster_sync() -> dict[str, Any]:
    """{started, last}: начат ли новый опрос. `False` — прошлый ещё идёт."""
    result = await _ask("POST", "started")
    log.info("roster sync trigger: started=%s", result["started"])
    return result


async def roster_sync_status() -> dict[str, Any]:
    """{running, last}: только чтение. Без `running` и без `last` состояние неизвестно."""
    return await _ask("GET", "running")
