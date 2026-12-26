"""Модель прогона: выбор PM из карточки, если подписка исполнителя его отдаёт.

PM называет семейства по порядку предпочтения (`astra`, `opus`). Берётся первое, которое
исполнитель может запустить: своё семейство — с моделью из его настройки, другое — самая новая
модель семейства из каталога брокера по подписке исполнителя. Любая помеха не останавливает карточку: прогон идёт
с моделью исполнителя, причина пишется в журнал."""
from __future__ import annotations

import re

from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.office.executors.broker_config import BrokerWorker
from vera_shared.office.executors.broker_port import BrokerJobs, BrokerRefused
from vera_shared.office.executors.broker_run_state import ModelPick
from vera_shared.office.pm_model_fit import family
from vera_shared.office.pm_owner_choice import policy_for

NOT_ALLOWED = "Брокер не разрешил исполнителю выбранную модель"
SILENT = "каталог моделей Брокера не ответил"
_ORDINALS = ("первая", "вторая", "третья")


async def _chosen(room: str, task_id: str) -> tuple[str, ...]:
    """Семейства, которые выбрал PM, по порядку; пусто — выбора PM нет."""
    async with get_session() as s:
        task = await s.get(RoomTaskRow, (room, task_id))
        policy = await policy_for(s, task) if task is not None else None
    return tuple(policy["models"]) if policy else ()


def _version(model: str) -> list[int]:
    return [int(n) for n in re.findall(r"\d+", model)]


def _newest(w: BrokerWorker, catalog: tuple[str, ...], chosen: str) -> tuple[str | None, str]:
    """Самая новая модель семейства по подписке исполнителя или None и почему её нет."""
    offered = [m for m in catalog if family(m) == chosen]
    own = f"{w.capability.removeprefix('agent:')}-sub/"
    if mine := [m.removeprefix(own) for m in offered if m.startswith(own)]:
        return max(mine, key=_version), ""
    return None, (f"{chosen} работает по другой подписке" if offered else
                  f"{chosen} сейчас недоступна в каталоге Брокера")


def _ordinal(n: int) -> str:
    return _ORDINALS[n] if n < len(_ORDINALS) else f"{n + 1}-я"


async def pick_model(w: BrokerWorker, broker: BrokerJobs, room: str, task_id: str) -> ModelPick:
    """Первая модель PM, которую может запустить исполнитель; ни одной — модель из настройки.
    chosen — первое семейство PM; why — почему запущена не она."""
    models = await _chosen(room, task_id)
    if not models:
        return ModelPick(w.model)
    first, mine = models[0], family(w.model)
    if first == mine:
        return ModelPick(w.model, first)
    try:
        catalog = await broker.models()
    except BrokerRefused:
        return ModelPick(w.model, first, SILENT)
    missing: list[str] = []
    for n, chosen in enumerate(models):
        launched, why = (w.model, "") if chosen == mine else _newest(w, catalog, chosen)
        if launched is not None:
            return ModelPick(launched, first, f"{_ordinal(n)} модель PM ({chosen}), потому что "
                             f"{'; '.join(missing)}" if missing else None)
        missing.append(why)
    return ModelPick(w.model, first, "; ".join(missing))
