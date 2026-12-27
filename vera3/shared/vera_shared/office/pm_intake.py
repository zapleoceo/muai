"""Persist an incoming development request in the PM intake queue."""
from __future__ import annotations

import hashlib
import re

from vera_shared.db import studio_state as st
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.office import fitness, pm_engine
from vera_shared.office.intake_common import office_room
from vera_shared.office.owner_task import by_owner

KIND = "office_pm"
ACTIVE = ("queued", "running", "retry")
FAILED = "failed"


async def required(project: str, title: str, goal: str) -> bool:
    text = f"{title} {goal}".casefold()
    if re.search(r"\b(tech\b|development\b|bug\b|fix\b|implement|feature|разработ|доработ|реализ|"
                 r"исправ|сломал|почин|ошиб|дефект|сбой|баг|падает|зависает|добав|удал|внедр|"
                 r"не (работ|открыва|груз|хвата|отобража)|нет функц|отсутствует|код\b|депло|"
                 r"измен|передел|настро|интеграц|функционал|регресси|доработ|сломано|неисправ|"
                 r"нет (кноп|раздел|возможност)|remove|add\b|delete|broken|missing|error\b|crash)", text):
        return True
    if re.search(r"\b(сдела|созда|обнов|переписа|поменя|включ|выключ|вынес|убра|перенес)", text) and (
        re.search(r"\b(систем|код|пульт|виджет|кноп|форм[ауые]|раздел|интерфейс|функци|очеред|"
                  r"сервис|сайт|панел|приложен|экран|api|баз[ауые]|миграц|обработчик|агент)", text)
        or (project.casefold() in ("vera", "office", "aibroker", "snifferbot", "sim", "veranda")
            and fitness.direct_role(text) == "tech" and not re.search(r"отч[её]т|письм|встреч", text))
    ):
        return True
    return fitness.direct_role(text) == "tech" and not re.search(
        r"\b(провер|свер|оцен|узна|найти|выясн|отч[её]т|подтверд|напом|запрос|письм|соглас|"
        r"встреч|переписк|позвон|переда|плат[её]ж|ops\b|check\b)", text
    )


async def enqueue(*, task_id: str, project: str, title: str, goal: str, event_id: int | None = None,
                  priority: int | None = None, trusted: bool = False) -> str:
    """Join the source receipt transaction. A closed task allows a new explicit request."""
    digest = hashlib.sha256(repr((project.casefold(), " ".join(title.casefold().split()),
                                " ".join(goal.casefold().split()), trusted)).encode()).hexdigest()
    source = str(event_id) if event_id is not None else task_id
    async with st.atomic(), st._use() as db:
        if await st.find(KIND, task_id):
            return task_id
        index = await st.find("office_pm_goal", digest)
        if index and (other := await st.find(KIND, index["task_id"])):
            live = other["state"] in ACTIVE
            if not live:
                card = await db.get(Task, (office_room(), other["id"]))
                live = card and card.status in ("open", "blocked", "in_progress", "development")
            if live:
                if source not in other["sources"]:
                    other["sources"] = [*other["sources"], source]
                    await st.put(KIND, other["id"], other)
                return other["id"]
            if other["state"] == FAILED:
                await st.put(KIND, other["id"], dict(other, state="replaced"))
        await st.put(KIND, task_id, {"project": project, "title": title, "goal": goal, "event_id": event_id,
                     "trusted": trusted, "by_owner": trusted and by_owner(), "department_owner": pm_engine.PM,
                     "priority": priority if priority is not None else 2,
                     "at": st.clock(), "attempts": 0, "sources": [source], "state": "queued", "reason": "Готовится ТЗ PM"})
        await st.put("office_pm_goal", digest, {"task_id": task_id, "at": st.clock()})
        return task_id


async def preparing(task_id: str) -> bool:
    pending = await st.find(KIND, task_id)
    if not pending:
        raise LookupError(task_id)
    return pending["state"] in ACTIVE
