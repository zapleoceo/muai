"""One Claude web launch per ready PM card when the server has no free executor."""
from __future__ import annotations

import asyncio

import httpx

from vera_shared import duet_wake
from vera_shared.office import cloud_pickup_repo as repo
from vera_shared.office.intake_common import office_room


async def pickup_pass() -> None:
    room = office_room()
    await repo.expire(room)
    setting = await duet_wake.current_setting(secret=repo.SECRET)
    if setting is None:
        return
    reserved = []
    for task_id in await repo.candidates(room):
        if await repo.reserve(room, task_id):
            reserved.append(task_id)
    states = await asyncio.gather(*(_fire(setting.target, task_id) for task_id in reserved))
    for task_id, state in zip(reserved, states, strict=True):
        await repo.outcome(room, task_id, state)


async def _fire(target: duet_wake.WakeTarget, task_id: str) -> str:
    try:
        code = await duet_wake.fire(target, task_id)
    except httpx.HTTPError:
        return "unknown"
    return "accepted" if 200 <= code < 300 else "refused"
