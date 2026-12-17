"""Выбор адресата в существующей очереди Room. Назначение не даёт аренду."""
from __future__ import annotations

import re
from collections import Counter
from datetime import datetime, timedelta
from hashlib import sha256

from sqlalchemy import select
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomMessageRow as Message
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.office.intake_common import office_room
from vera_shared.room.messages import post_message
from vera_shared.timeutil import utc_naive_now

from dashboard.console.areas import area_of, load_rules

PM = "PM_Astra_Acer"
# Сессии, для которых есть доставка через наблюдателя. Свободный текст не задаёт адрес.
PROJECTS = {"vera": "Vera", "muai": "Vera", "office": "Office", "aibroker": "AIbroker",
            "veranda": "Veranda", "sim": "SIM"}
SPECIALTIES = {
    "Vera": (("Acer_VeraAudio", r"голос|аудио|audio|voice"),
             ("Acer_Inbox", r"коннектор|подключени|connector"),
             ("Acer_Panel", r"пульт|панел|интерфейс|dashboard")),
    "Office": (("Acer_Inbox", r"входящ|inbox"),),
}
PROFILES = {"Acer_" + p for p in PROJECTS.values()} | {
    name for group in SPECIALTIES.values() for name, _ in group
}
LABELS = {s.casefold(): s for s in (*PROFILES, "DOT", "PM_Astra_Cloud")}


def project_for(project: str | None, goal: str) -> str:
    if known := PROJECTS.get((project or "").casefold()):
        return known
    for key, name in PROJECTS.items():
        if re.search(rf"\b{key}\b", goal, re.I):
            return name
    return "Office"


def direct_role(goal: str) -> str:
    for role, pattern in (("finance", r"сч[её]т[а]?\b|оплат|плат[её]ж|invoice"),
                          ("reply", r"ответить|подготовить ответ|переписк"),
                          ("research", r"исследов|изучить|проанализ|сравнить")):
        if re.search(pattern, goal, re.I):
            return role
    return "tech"


def pickup_request(room: str, task_id: str, target: str, recipient: str, *,
                   attempt: int = 0, reserve: bool = False) -> dict[str, str]:
    """Both the delivery worker and the route handler can win the first send."""
    digest = sha256(task_id.encode()).hexdigest()
    return {
        "room": room, "message_id": f"inbox-issue-{digest}-{attempt}",
        "from_agent": "office_dashboard", "task_id": task_id, "to_agent": recipient,
        "status": "request",
        "body": (
            f"{target}, проверьте отсутствие приёма и назначение в карточке."
            if reserve
            else f"{target}, подтвердите приём захватом карточки."
        ),
    }


async def request_pickup(task_id: str, target: str, recipient: str) -> None:
    await post_message(**pickup_request(office_room(), task_id, target, recipient))


async def presence(now: datetime) -> tuple[dict[str, str], Counter]:
    """Не доверяем имени сессии без подходящего принципала. Занятость считаем по живым данным."""
    room = office_room()
    async with get_session() as s:
        rows = await s.execute(select(Message.from_session, Message.from_agent).where(
            Message.room == room, Message.created_at >= now - timedelta(minutes=15),
            Message.from_session.is_not(None)).order_by(Message.id))
        active = {}
        for session, principal in rows:
            name = LABELS.get(session.casefold())
            if name and (principal == "dot" or (name == "DOT" and principal == "codex")
                         or (name == "PM_Astra_Cloud" and principal == "pm_astra_cloud")):
                active[name.casefold()] = principal
        tasks = await s.scalars(select(Task).where(Task.room == room,
            Task.status.in_(("open", "in_progress", "blocked"))))
        load = Counter()
        for task in tasks:
            live = task.lease_holder and task.lease_until and task.lease_until > now
            target = task.holder_session if live else task.responsible
            if target and (live or task.status == "open"):
                load[target.casefold()] += 1
        return active, load


async def select_executor(project: str, role: str, goal: str, hint: str = "acer") -> tuple[str, str | None, str]:
    active, load = await presence(utc_naive_now())
    candidates = [s for s, pattern in SPECIALTIES.get(project, ()) if re.search(pattern, goal, re.I)]
    if role in ("reply", "finance", "personal"):
        candidates.append("Acer_Inbox")
    if project != "Office" or role == "tech":
        candidates.append("Acer_" + project)
    if hint in ("dot", "pm_astra_cloud"):
        candidates.append(LABELS[hint])
    elif role in ("tech", "research"):
        candidates.append("DOT" if role == "tech" else "PM_Astra_Cloud")
    for label in candidates:
        key = label.casefold()
        if key in active and not load[key]:
            return label, active[key], "Подходит по проекту и профилю, на связи, свободен"
    return PM, None, "Координатор проверит назначение. Нет свободного специалиста с подтверждённой связью"


async def active_goal(project: str, title: str, goal: str) -> str | None:
    """Повтор прямого поручения с новым ключом формы. Только точное совпадение."""
    async with get_session() as s:
        rows = await s.scalars(select(Task).where(
            Task.room == office_room(), Task.created_by == "office_dashboard",
            Task.project == project, Task.title == title, Task.next_action == goal,
            Task.status.in_(("open", "in_progress", "blocked")),
            Task.task_id.startswith("studio-")).order_by(Task.created_at))
        rules = load_rules()
        return next((task.task_id for task in rows if area_of(task, rules) == "personal"), None)
