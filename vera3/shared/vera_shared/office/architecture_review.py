"""Version-bound decisions in the Studio run. Sending and PM intake share its existing event log."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select

from vera_shared.db import studio_state as st
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.db.studio_state import Row
from vera_shared.office import pm_intake
from vera_shared.office.architecture_report import PLAN, Finding
from vera_shared.office.intake_common import office_room
from vera_shared.room.owner_block import pause_state
from vera_shared.room.task_status import FINAL_STATUSES

LATEST = "arch_latest"
PENDING = ("ready", "sending", "sent")
CLOSED = "Предложение закрыто или изменилось"


async def prepare(row: Row, findings: list[Finding]) -> list[Row]:
    """Called under the Studio lock before completing the read-only step."""
    cards = []
    for finding in findings:
        key = f"{finding.project}:{finding.key}"
        version = finding.version()
        old = await st.find(LATEST, key)
        if old and old["version"] == version and old["revision"] == row["revision"]:
            continue
        await st.put(LATEST, key, {"run": row["id"], "version": version, "revision": row["revision"],
                                   "previous": (old or {}).get("previous")})
        cards.append({"key": key, "version": version, "content": finding.model_dump(), "status": "ready"})
    return cards


async def _current(row: Row, card: Row) -> bool:
    plan = await st.find("plan", PLAN)
    latest = await st.find(LATEST, card["key"])
    return bool(plan and plan["rev"] == row["revision"] and not plan.get("archived")
                and (row["trigger"] != "schedule" or plan["enabled"])
                and latest and latest["run"] == row["id"] and latest["version"] == card["version"]
                and Finding.model_validate(card["content"]).version() == card["version"]
                and datetime.now(UTC) < datetime.fromisoformat(row["at"]) + timedelta(hours=24))


async def _save(row: Row, card: Row, status: str, note: str, **values: object) -> None:
    card.update(status=status, **values)
    if all(c["status"] not in PENDING for c in row["reviews"]):
        row["state"] = "done"
    row["updated"] = st.clock()
    row["events"].append({"at": row["updated"], "state": row["state"], "index": row["index"],
                          "message": f"{card['version'][:10]} · {note}"})
    await st.put("run", row["id"], row)


async def waiting() -> list[str]:
    async with st._use() as db:
        return list(await db.scalars(select(Item.id).where(
            Item.kind == "run", Item.body["plan"].as_string() == PLAN,
            Item.body["state"].as_string() == "review")))


async def take(key: str) -> tuple[int, Finding] | None:
    async with st.atomic():
        row = await st.find("run", key)
        if not row or row["plan"] != PLAN or row["state"] != "review":
            return None
        for index, card in enumerate(row.get("reviews", [])):
            if card["status"] not in PENDING:
                continue
            if not await _current(row, card):
                await _save(row, card, "expired", CLOSED)
            elif card["status"] == "ready":
                await _save(row, card, "sending", "Начата отправка в Telegram")
                return index, Finding.model_validate(card["content"])
    return None


async def delivered(key: str, index: int, version: str, message: int | None) -> None:
    async with st.atomic():
        row = await st.find("run", key)
        if row and row["state"] == "review" and row["plan"] == PLAN:
            card = row["reviews"][index]
            if card["status"] == "sending" and card["version"] == version:
                if message:
                    await _save(row, card, "sent", f"Telegram №{message} · ждём решения", message=message)
                else:
                    await _save(row, card, "unknown", "Доставка не подтверждена. Повтор запрещён")


async def _submit(finding: Finding, latest: Row) -> tuple[str, str]:
    previous = latest.get("previous")
    if previous and (item := await st.find(pm_intake.KIND, previous)) and item["state"] in pm_intake.ACTIVE:
        return "held", "Предыдущее предложение уже у PM"
    async with st._use() as db:
        match = func.lower(Task.title) == func.lower(finding.title)
        if previous:
            match |= Task.task_id == previous
        if finding.related:
            match |= Task.task_id == finding.related
        rows = await db.scalars(select(Task).where(
            Task.room == office_room(), func.lower(Task.project) == finding.project.lower(),
            Task.status.not_in(FINAL_STATUSES), match).with_for_update())
        for task in rows:
            paused = any((await pause_state(db, task.room, task.task_id)).values())
            return "held", "Есть карточка на паузе" if paused else "Уже есть действующая карточка"
    if finding.related:
        return "held", "Требуется проверка связанной карточки"
    goal = f"{finding.file}\nСейчас: {finding.before}\nПредлагается: {finding.after}\n{finding.details()}"
    task_id = await pm_intake.enqueue(task_id="studio-" + finding.version()[:32], project=finding.project,
                                      title=finding.title, goal=goal)
    await st.put(LATEST, latest["id"], {**latest, "previous": task_id})
    return "approved", f"Передано PM · {task_id}"


async def decide(key: str, index: int, version: str, message: int, action: str) -> str:
    """The private bot verifies the owner and chat before calling this transaction."""
    async with st.atomic():
        row = await st.find("run", key)
        if (not row or row["plan"] != PLAN or row["state"] != "review"
                or not 0 <= index < len(row.get("reviews", []))):
            return CLOSED
        card = row["reviews"][index]
        if (card["status"] != "sent" or card["message"] != message or card["version"][:16] != version
                or not await _current(row, card)):
            return CLOSED
        if action == "a":
            latest = await st.find(LATEST, card["key"])
            if not latest:
                return CLOSED
            status, note = await _submit(Finding.model_validate(card["content"]), latest)
        elif action == "q":
            status, note = "clarify", "Нужно уточнение и повторное согласование"
        elif action == "r":
            status, note = "rejected", "Отклонено"
        else:
            return CLOSED
        await _save(row, card, status, note, decision=action)
        return note
