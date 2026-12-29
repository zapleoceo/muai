"""Канарейка боевых оферов: OFFICE_DISPATCH_CANARY — канонические ключи проектов через
запятую. Читается из окружения процесса при каждом проходе, office_wait и accept. Новое
значение действует, как только процесс его перечитал: в контейнере — после пересоздания
mcp и bot-telegram с новым .env, не мгновенно во всех процессах (room #8917). С этого
момента новые accept получают offer_lost, не дожидаясь срока открытых оферов (#8903).
Пусто — оферов нет.

Проекты из OFFICE_SELF_PICKUP новых оферов не получают: исполнители берут карточки сами.
Уже отправленный офер такого проекта принимается до своего срока (`accepts_offers`)."""
from __future__ import annotations

from vera_shared import flags
from vera_shared.office.routing.project_key import access_key, project_key_or_none
from vera_shared.office.self_pickup import self_pickup_projects

ENV = "OFFICE_DISPATCH_CANARY"
MISSED_ENV = "OFFICE_OFFER_MISSED"


def _listed() -> frozenset[str]:
    names = flags.text(ENV).split(",")
    return frozenset(filter(None, (project_key_or_none(n) for n in names if n.strip())))


def canary_projects() -> frozenset[str]:
    return _listed() - self_pickup_projects()


def offers_missed() -> bool:
    """Предлагать ли старые карточки, которые исполнителю брокера ни разу не предлагали (`retry`)."""
    return flags.on(MISSED_ENV)


def is_canary(project: str | None) -> bool:
    key = project_key_or_none(project)
    return key is not None and key in canary_projects()


def accepts_offers(project: str | None) -> bool:
    """Офер, выданный до включения самоподбора, доживает по прежним правилам."""
    key = project_key_or_none(project)
    return key is not None and key in _listed()


def executor_projects() -> frozenset[str]:
    """Ключи доступа проектов серверных исполнителей: и по оферам, и по самоподбору."""
    return frozenset(map(access_key, _listed() | self_pickup_projects()))
