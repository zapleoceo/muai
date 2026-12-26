"""Правила владельца, запись решения и постановка карточки. Каждой задаче соответствует постоянный ключ в Room."""
from __future__ import annotations

from fastapi import HTTPException
from vera_shared import flags
from vera_shared.inbox.clarification import owner_answer
from vera_shared.office import fitness
from vera_shared.office.acl import OfficePrincipal
from vera_shared.office.dispatcher_names import SERVER_DISPATCHER
from vera_shared.office.intake_common import office_room
from vera_shared.office.task_intake import submit
from vera_shared.room.jira_only import is_jira_only

from dashboard.console.inbox import ci, context, repo, selection
from dashboard.console.inbox import routing_gate as gate
from dashboard.console.inbox.policy import (
    NAMES,
    Row,
    channel,
    classify,
    linked_history,
    veranda_mail,
    visible,
)
from dashboard.console.inbox.project_sources import (
    is_veranda_sepay,
    known_inbox_project,
)
from dashboard.console.studio_team import state as st

ROLES = fitness.ROLE_LABELS
SKIP = {"work": "Рабочий контекст IT STEP · Jira", "memory": "Информация без открытого поручения",
        "noise": "Нет полезного действия · реклама, массовое уведомление или шум"}
# Эти профили всегда ведёт исполнитель: код и деньги диспетчер сам не закрывает.
HANDOVER = ("tech", "finance")
DEFAULT_RULES = "Рабочие сообщения по SinOS и IT STEP: разбирать и показывать во Входящих, задачи в Офисе не создавать."


async def owner_rules() -> str:
    """Правила владельца как контекст агента: строка в состоянии пульта, затем INBOX_OWNER_RULES, затем умолчание."""
    row = await st.find("inbox", "rules")
    if row and isinstance(row.get("text"), str):
        return row["text"].strip()
    return flags.text("INBOX_OWNER_RULES").strip() or DEFAULT_RULES


async def set_owner_rules(text: str) -> Row:
    """Последняя запись побеждает; прежнее значение хранится одно, повтор того же текста ничего не меняет."""
    async with st.atomic():
        row, fresh = await st.find("inbox", "rules"), text.strip()
        current = await owner_rules()
        if row and fresh == current:
            return row
        return await st.put("inbox", "rules", {"text": fresh, "previous": current})


async def revert_owner_rules() -> Row:
    """Меняет местами действующие и прежние правила; второй вызов возвращает всё обратно."""
    async with st.atomic():
        row = await st.find("inbox", "rules")
        previous = row.get("previous") if row else None
        if not isinstance(previous, str):
            raise HTTPException(409, "Прежних правил нет")
        return await st.put("inbox", "rules", {"text": previous, "previous": await owner_rules()})


async def save_decision(ident: int, decision: str, reason: str, task_id: str | None = None, **facts: object) -> Row:
    async with st.atomic():
        previous = await st.find(repo.RECEIPT, str(ident))
        if previous and (previous.get("task_id") or (not task_id and
                        (previous["decision"] != "pending" or decision == "pending"))):
            return previous
        timing = {k: previous[k] for k in ("decision_ms", "late", "at", "reaction", "fallback", "security")
                  if previous and k in previous}
        if timing.get("reaction") == "payment_notice":
            timing.pop("reaction")
        now = st.clock()
        return await st.put(repo.RECEIPT, str(ident), {"decision": decision, "reason": reason,
                                                      "task_id": task_id, "at": now, **facts, **timing,
                                                      **({"outcome_at": now} if "at" in timing else {})})


async def enqueue(ident: int, role: str = "ops", same: str | None = None, *, automatic: bool = False, executor: str = "acer", summary: str = "",
                  note: str = "", facts: Row | None = None) -> Row:
    rows = await repo.events(ident=ident)
    if not rows or not visible(rows[0]):
        raise HTTPException(404, "Входящее недоступно")
    row = rows[0]
    facts = facts or {}
    if linked_history(row) or veranda_mail(row) or is_veranda_sepay(row):
        raise HTTPException(409, "Источник сохранён без постановки задачи")
    # A specialist may finish a provisional decision once triage is ready.
    label, _ = classify({**row, "receipt": None}, await repo.work_chats())
    if label in ("pending", "work"):
        raise HTTPException(409, "Ожидается разбор или действует маршрут IT STEP")
    room = office_room()
    linked = (row["receipt"] or {}).get("task_id") or (await repo.existing([ident])).get(ident)
    if not linked and ci.ci_notice(row):
        result = await ci.ci_result(row)
        if not result.get("task_id"):
            raise HTTPException(409, result["reason"])
        await save_decision(ident, **result)
        return {"room": room, "task_id": result["task_id"]}
    if same and not linked and same not in await repo.outstanding():
        same = None
    if linked or same:
        key = linked or same
        reason = "Привязано к существующей карточке"
    else:
        key = f"vera-inbox-{ident}"
        source = NAMES[channel(row["source"])]
        goal = context.goal(summary)
        if not facts:
            if await gate.prepare(row, automatic=automatic):
                raise HTTPException(409, "Сначала уточните проект входящего")
            facts = await gate.stamped(row, {})
        project = facts.get("project") or known_inbox_project(row) or row["project"]
        if is_jira_only(project=project):
            raise HTTPException(409, "Рабочее обращение без задачи Офиса")
        project = selection.PROJECTS.get(project, project)
        async with st.atomic(), st._use() as db:
            if not await gate.current(db, row, facts):
                raise HTTPException(409, "Изменились проект или правила")
            if prepared := await gate.pm_task(ident, project, role, goal or f"Проверить запрос №{ident}",
                                              2, owner_answer(row), trusted=gate.by_owner(row)):
                from dashboard.console import office_pm
                preparing = await office_pm.preparing(prepared)
                await save_decision(ident, "action", "Готовится ТЗ PM" if preparing else "Уже есть карточка",
                                    prepared, role=role, pm_preparing=preparing, **facts)
                return {"room": room, "task_id": prepared}
            queued = await gate.server_pickup(db, project)
        if queued:
            target, recipient, why = SERVER_DISPATCHER, None, "Ожидает подбора исполнителя"
        else:
            target, recipient, why = await selection.select_executor(project, role, goal, executor)
        title = context.card_title(goal, ident) if goal else f"{ROLES[role]} · {source} · №{ident}"
        made = await submit(
                        OfficePrincipal(name="office_dashboard", project=project), key=key,
                        title=title, origin={"channel": "inbox", "message": str(ident)},
                        result_recipient={"channel": "console"}, task_id=key,
                        suggested=target, refs=[{"kind": "event", "ref": str(ident)}],
                        body=context.work_step(ident, ROLES[role], goal, owner=gate.by_owner(row)), event_id=ident)
        created = made["created"]
        reason = ("Агент" if automatic else "Владелец") + f" · {project} · {ROLES[role]} → {target}. {why}"
        reason += f" {note}" if note else ""
        if created and recipient:
            await selection.request_pickup(key, target, recipient)
    receipt = await save_decision(ident, "action", reason, key, role=role, **facts)
    return {"room": room, "task_id": receipt["task_id"]}
