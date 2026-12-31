"""Модель прогона: выбор PM из карточки, если подписка исполнителя его отдаёт.

PM называет семейства по порядку предпочтения (`astra`, `opus`). Берётся первое, которое
исполнитель может запустить: своё семейство — с моделью из его настройки, другое — самая новая
модель семейства из каталога брокера по подписке исполнителя. Обе — только из моделей, отмеченных в Студии. Для архитектуры и класса complex на Codex
нужна подтверждённая каталогом Astra. В остальных случаях возможен резерв из настройки."""
from __future__ import annotations

import re

from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.office.executors.broker_config import BrokerWorker
from vera_shared.office.executors.broker_port import BrokerJobs, BrokerRefused, BrokerRunRequest
from vera_shared.office.executors.broker_run_state import ModelPick
from vera_shared.office.pm_model_fit import CLASSES, family, is_architecture
from vera_shared.office.pm_owner_choice import policy_for

NOT_ALLOWED = "Брокер не разрешил исполнителю выбранную модель"
SILENT = "каталог моделей Брокера не ответил"
_ORDINALS = ("первая", "вторая", "третья")


class AstraUnavailable(Exception):
    """Новую архитектурную задачу нельзя поставить на этом исполнителе."""


async def _policy(room: str, task_id: str) -> tuple[tuple[str, ...] | None, bool]:
    async with get_session() as s:
        task = await s.get(RoomTaskRow, (room, task_id))
        policy = await policy_for(s, task) if task is not None else None
        architecture = bool(task and (is_architecture(task.title, task.note)
                                      or is_architecture(None, task.next_action)))
    return (tuple(policy.get("models") or ()) if policy is not None else None), architecture


async def _chosen(room: str, task_id: str) -> tuple[str, ...] | None:
    """Семейства по порядку. None — нет политики PM, пустой список ничего не разрешает."""
    return (await _policy(room, task_id))[0]


def _complex_only(models: tuple[str, ...] | None) -> bool:
    return bool(models and set(models).issubset(CLASSES["complex"]))


async def unsafe_replay(room: str, task_id: str, req: BrokerRunRequest, card: dict | None) -> bool:
    """An unconfirmed POST could start its first run. Check the original and current order."""
    if req.capability != "agent:codex" or family(req.model or "") == "astra":
        return False
    models, architecture = await _policy(room, task_id)
    return architecture or _complex_only(models) or bool(card and (
        is_architecture(card.get("title"), card.get("note")) or is_architecture(None, card.get("next_action"))))


def _version(model: str) -> list[int]:
    return [int(n) for n in re.findall(r"\d+", model)]


def _newest(w: BrokerWorker, catalog: tuple[str, ...], chosen: str) -> tuple[str | None, str]:
    """Самая новая модель семейства по подписке исполнителя или None и почему её нет."""
    offered = [m for m in catalog if family(m) == chosen]
    own = f"{w.capability.removeprefix('agent:')}-sub/"
    if mine := [m.removeprefix(own) for m in offered if m.startswith(own)]:
        if allowed := [m for m in mine if w.may_run(m)]:
            return max(allowed, key=_version), ""
        return None, f"{chosen} не отмечена в настройках разработчика"
    return None, (f"{chosen} работает по другой подписке" if offered else
                  f"{chosen} сейчас недоступна в каталоге Брокера")


def _ordinal(n: int) -> str:
    return _ORDINALS[n] if n < len(_ORDINALS) else f"{n + 1}-я"


async def _astra(w: BrokerWorker, broker: BrokerJobs, models: tuple[str, ...] | None) -> ModelPick:
    if models is not None and "astra" not in models:
        raise AstraUnavailable("Astra не входит в выбор PM")
    try:
        launched, why = _newest(w, await broker.models(), "astra")
    except BrokerRefused as exc:
        raise AstraUnavailable(SILENT) from exc
    if launched is None:
        raise AstraUnavailable(why)
    first = models[0] if models else None
    return ModelPick(launched, first, "для сложной задачи на Codex требуется Astra"
                     if first and first != "astra" else None)


async def pick_codex(w: BrokerWorker, broker: BrokerJobs, room: str, task_id: str,
                     architecture: bool) -> tuple[ModelPick, bool]:
    """Новая постановка на Codex. Та же политика определяет выбор и запрет резерва после 403."""
    models, live_architecture = await _policy(room, task_id)
    if architecture or live_architecture or _complex_only(models):
        return await _astra(w, broker, models), True
    return await _usual(w, broker, models), False


async def pick_model(w: BrokerWorker, broker: BrokerJobs, room: str, task_id: str) -> ModelPick:
    return await _usual(w, broker, await _chosen(room, task_id))


async def _usual(w: BrokerWorker, broker: BrokerJobs, models: tuple[str, ...] | None) -> ModelPick:
    """Первая модель PM, которую может запустить исполнитель; ни одной — модель из настройки.
    chosen — первое семейство PM; why — почему запущена не она."""
    if w.capability == "agent:opencode":
        return ModelPick(w.model, models[0] if models else None)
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
