"""Доработка продолжает ветку прошлого PR, если он открыт и ветку создал серверный исполнитель.

Брокер начинает каталог с этой ветки и отправляет правки в неё же, поэтому обновляется тот же PR. Старый
брокер полей не знает и начнёт с основной ветки: тогда всё идёт по-прежнему, с новым PR."""
from __future__ import annotations

import logging
import re
from dataclasses import replace

import httpx

from vera_shared.office.executors.broker_pr import previous_pull
from vera_shared.office.executors.broker_return_kinds import FROM_BASE, Rework

log = logging.getLogger(__name__)

CONTINUED = ("Каталог прогона продолжает ветку прошлого PR: прошлые правки в нём уже есть, исправь замечания "
             "поверх них, тот же PR обновится сам. Если прошлых правок в каталоге нет, он начат с master: "
             "сверь их по PR и перенеси нужное.")
UNSENT = "Каталог продолжает отправленную ветку прежнего прогона. Учти новый ответ перед открытием PR."


async def continue_previous(project: str, task_id: str, rework: Rework) -> Rework:
    """Доработка с веткой и текущим коммитом прошлого PR; без них — если продолжить нельзя."""
    if rework.from_base:
        return replace(rework, branch=None, sha=None)
    if (re.fullmatch(rf"office/{re.escape(project)}/run-[1-9]\d{{0,18}}", rework.branch or "")
            and re.fullmatch(r"[0-9a-f]{40}", rework.sha or "")):
        return replace(rework, brief=rework.brief.replace(FROM_BASE, UNSENT))
    rework = replace(rework, branch=None, sha=None)
    try:
        past = await previous_pull(project, task_id, rework.replaces)
    except (httpx.HTTPError, httpx.InvalidURL, ValueError) as exc:
        log.warning("previous PR of a rework not read: %s", type(exc).__name__)
        return rework
    if past is None or not past.open or not re.fullmatch(r"[0-9a-f]{40}", past.sha):
        return rework
    return replace(rework, brief=rework.brief.replace(FROM_BASE, CONTINUED), branch=past.branch, sha=past.sha)
