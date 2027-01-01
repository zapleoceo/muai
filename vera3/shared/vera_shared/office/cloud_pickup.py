"""Готовая карточка PM уходит в облако, когда на сервере её взять некому: по одному запуску."""
from __future__ import annotations

import httpx

from vera_shared.office import cloud_launchers
from vera_shared.office import cloud_pickup_repo as repo
from vera_shared.office.intake_common import office_room


async def pickup_pass() -> None:
    room = office_room()
    await repo.expire(room)
    launchers = {item.name: item for item in await cloud_launchers.load()}
    if not launchers or await repo.launch_waiting(room):
        return
    for task_id in await repo.candidates(room):
        if name := await repo.reserve(room, task_id, list(launchers)):
            state, session = await _fire(launchers[name], task_id)
            await repo.outcome(room, task_id, state, session,
                               cloud_launchers.session_link(launchers[name].kind, session) if session else None)
            return


async def _fire(launcher: cloud_launchers.Launcher, task_id: str) -> tuple[str, str | None]:
    try:
        reply = await cloud_launchers.fire(launcher, task_id)
    except httpx.HTTPError:
        return "unknown", None
    if reply.code == httpx.codes.GATEWAY_TIMEOUT:      # вызов дошёл, сессия могла начаться
        return "unknown", None
    return ("accepted" if 200 <= reply.code < 300 else "refused"), reply.session
