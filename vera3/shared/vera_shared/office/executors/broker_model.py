"""Модель прогона: выбор PM из карточки, если подписка исполнителя её отдаёт.

PM называет семейство (`astra`), точный номер даёт каталог брокера: самая новая доступная модель
семейства. Своё семейство исполнителя остаётся с моделью из его настройки. Любая помеха не
останавливает карточку: прогон идёт с моделью исполнителя, причина пишется в журнал."""
from __future__ import annotations

import re

from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.office.executors.broker_config import BrokerWorker
from vera_shared.office.executors.broker_port import BrokerJobs, BrokerRefused
from vera_shared.office.executors.broker_run_state import ModelPick
from vera_shared.office.pm_models import family, policy_for

NOT_ALLOWED = "Брокер не разрешил исполнителю выбранную модель"


async def _chosen(room: str, task_id: str) -> str | None:
    async with get_session() as s:
        task = await s.get(RoomTaskRow, (room, task_id))
        policy = await policy_for(s, task) if task is not None else None
    return policy["models"][0] if policy else None


def _version(model: str) -> list[int]:
    return [int(n) for n in re.findall(r"\d+", model)]


async def pick_model(w: BrokerWorker, broker: BrokerJobs, room: str, task_id: str) -> ModelPick:
    chosen = await _chosen(room, task_id)
    if chosen is None or chosen == family(w.model):
        return ModelPick(w.model, chosen)
    try:
        offered = [m for m in await broker.models() if family(m) == chosen]
    except BrokerRefused:
        return ModelPick(w.model, chosen, "каталог моделей Брокера не ответил")
    own = f"{w.capability.removeprefix('agent:')}-sub/"
    if mine := [m.removeprefix(own) for m in offered if m.startswith(own)]:
        return ModelPick(max(mine, key=_version), chosen)
    return ModelPick(w.model, chosen, f"{chosen} работает по другой подписке" if offered else
                     f"{chosen} сейчас недоступна в каталоге Брокера")
