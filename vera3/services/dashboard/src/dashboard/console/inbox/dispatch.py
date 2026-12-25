"""Вторая ступень после brain-triage. Каждой задаче соответствует постоянный ключ в Room."""
from __future__ import annotations

import hashlib
import json

from fastapi import HTTPException
from vera_shared import flags
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.inbox import business, live_dispatcher
from vera_shared.inbox.clarification import KIND as CLARIFICATION
from vera_shared.inbox.clarification import is_answered
from vera_shared.inbox.policy import confidence_threshold
from vera_shared.llm.client import chat_async
from vera_shared.llm.redact_boundary import masked_json
from vera_shared.llm.templates_dashboard import TEMPLATES
from vera_shared.office import fitness
from vera_shared.office.acl import OfficePrincipal
from vera_shared.office.dispatcher_names import SERVER_DISPATCHER
from vera_shared.office.intake_common import office_room
from vera_shared.office.owner_task import keep_request
from vera_shared.office.request_terms import terms
from vera_shared.office.task_intake import submit
from vera_shared.room.jira_only import is_jira_only
from vera_shared.room.messages import post_message
from vera_shared.timeutil import utc_naive_now

from dashboard.console.inbox import ci, context, repo, security, selection
from dashboard.console.inbox import routing_gate as gate
from dashboard.console.inbox.policy import (
    NAMES,
    VERANDA_REASON,
    Row,
    channel,
    classify,
    linked_history,
    signals,
    veranda_mail,
    visible,
)
from dashboard.console.inbox.project_sources import (
    is_veranda_sepay,
    known_inbox_project,
)
from dashboard.console.inbox.store import DELEGATED, JOB
from dashboard.console.studio_team import state as st

ROLES = fitness.ROLE_LABELS
SKIP = {"work": "Рабочий контекст IT STEP · Jira", "memory": "Информация без открытого поручения",
        "noise": "Нет полезного действия · реклама, массовое уведомление или шум"}
# Эти профили всегда ведёт исполнитель: код и деньги диспетчер сам не закрывает.
HANDOVER = ("tech", "finance")
ACTIONS = ("new_task", "fact_to_card", "ask_owner", "to_finance", *SKIP)
DEFAULT_RULES = "Рабочие сообщения по SinOS и IT STEP: разбирать и показывать во Входящих, задачи в Офисе не создавать."
PROMPT = TEMPLATES["legacy-dispatcher"]
OWN = (" Для new_task добавь needs_executor (bool) и result. needs_executor=true, если нужен разработчик или исполнитель"
       " с доступом к коду, серверу, внешним источникам либо напоминание владельцу к сроку. Если хватает ответа, справки"
       " или вывода по переписке, поставь false и дай готовый результат в result до 600 символов. Для reply это черновик"
       " ответа, отправит его владелец. Называй сделанным только то, что есть в result.")

# В коде, а не в шаблоне: сохранённая в базе версия шаблона заменяет его целиком, и правка там не подействовала бы.
WORK_MEANING = (" В work «школа» и «академия» значат только академию IT STEP (филиал в Джакарте: студенты, группы, лиды,"
                " должники, сотрудники) и её продукты Sintegrum/SintOS, даже если название IT STEP не прозвучало."
                " «Академия финансовой грамотности» (academy.zapleo.com, «Шаг к рынку») — личный проект Дмитрия:"
                " её уроки, сайт, ученики и задачи не work, разбирай их как остальное личное.")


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


async def decide(rows: list[Row], job: int | str | None = None, *,
                 budget: float = 100, routing: Row | None = None) -> dict[int, Row]:
    groups: dict[str | None, list[Row]] = {}
    out: dict[int, Row] = {}
    for row in rows:
        if veranda_mail(row):
            out[row["id"]] = {"route": "memory", "project": "veranda", "reason": VERANDA_REASON}
            continue
        review = row.get("_review") if "_project_choice" in row else await gate.prepare(row)
        if review:
            out[row["id"]] = review
            continue
        groups.setdefault(row["_project_choice"].project, []).append(row)
    if not groups:
        return out
    if out:
        job = None  # прежний пакет содержал почту Веранды
    if job is not None and len(groups) != 1:
        raise ValueError("Результат Брокера относится к пакету одного проекта")

    available = await repo.available(utc_naive_now())
    rules = await owner_rules()
    prompt = PROMPT + (" Правила владельца (учитывай как контекст, решаешь сам): " + rules if rules else "")
    runtime = "Доступны: " + ", ".join(["acer", *available]) + ". Сейчас UTC " + utc_naive_now().isoformat()
    for batch in groups.values():
        answers = await _decide_project(batch, prompt, job, budget, routing, runtime)
        for row in batch:
            out[row["id"]] = await gate.stamped(row, answers[row["id"]])
    return out


async def _decide_project(rows: list[Row], prompt: str, job: int | str | None,
                          budget: float, routing: Row | None, runtime: str) -> dict[int, Row]:
    payload, links = await context.packet(rows)
    if len(rows) == 1 and rows[0].get("_related_example"):
        from dashboard.console.inbox.revisits import GUIDE
        payload["related_example"] = rows[0]["_related_example"]
        prompt += " " + GUIDE
    answers = {row["id"]: row.get("owner_answer") for row in rows}
    for entry in payload["inputs"]:
        if answer := answers.get(entry["id"]):
            entry["owner_answer"] = answer
    prompt += " Учти ответ владельца owner_answer. Укажи confidence (0..1), при неуверенности ask_owner."
    prompt += (" Только для ask_owner по важному обращению, где требуется одно конкретное решение"
               " исключительно владельца, добавь owner_decision=true и один короткий вопрос."
               " В owner_context укажи одним предложением до 140 знаков, кто обратился, о чём и какой срок"
               " известен. Перескажи факты без контактов, ссылок, секретов и служебных номеров."
               " Вопрос должен быть понятен без перехода по ссылке и требовать конкретного выбора."
               " При сомнениях, выборе проекта, карточки или исполнителя этот признак запрещён.")
    prompt += OWN + WORK_MEANING
    if routing is not None:
        payload["routing"] = routing
        prompt += " Добавь importance (целое 0..100), save (bool). Приоритет — внутренние факты и сроки."
    # Keep project rules trusted. Only the final system suffix changes with availability and time.
    prompt = "\n".join((prompt, rows[0]["_policy"].prompt, runtime))
    raw, _ = await chat_async(
        agent="legacy-dispatcher", messages=[{"role": "system", "content": prompt},
                                              {"role": "user", "content": masked_json(payload)}],
        capability="chat:fast", workflow="inbox-dispatch", event_id=rows[0]["id"],
        interactive=routing is not None,
        free_only=routing is not None or live_dispatcher.configured_live(),
        max_tokens=3600, temperature=0, resume_job_id=job, poll_deadline_s=budget)
    items = json.loads(raw[raw.index("{"):raw.rindex("}") + 1])["items"]
    out = {item["id"]: item for item in items}
    if any(type(k) is not int for k in out):
        raise ValueError("Неверные идентификаторы событий")
    if len(items) != len(rows) or set(out) != {r["id"] for r in rows}:
        raise ValueError("Неполный разбор")
    inputs = {i["id"]: i for i in payload["inputs"]}
    source = {row["id"]: row for row in rows}
    for item in items:
        if item.get("action") not in ACTIONS:
            raise ValueError("Неизвестное действие")
        if (item["action"] not in ("ask_owner", "noise", "work")
                and (type(item.get("confidence")) not in (float, int)
                     or not confidence_threshold() <= item["confidence"] <= 1)):
            item.update(action="ask_owner", question="Что сделать с этим входящим?")
        for key in ("policy", "project", "review", "evidence"):
            item.pop(key, None)
        own = inputs[item["id"]]
        # Цель факта берётся только из контекста этого входящего: его кандидаты или более раннее
        # входящее того же диалога в пакете. Чужой диалог в том же пакете целью не становится.
        allowed = {c["card"] for c in own.get("candidates", ())}
        earlier = [i["id"] for i in payload["inputs"][:payload["inputs"].index(own)] if i["dialog"] == own["dialog"]]
        _target(item, allowed, {k: v for k, v in links.items() if v in allowed}, earlier)
        _finish_own(item, source[item["id"]])
        if item.get("executor") not in ("dot", "pm_astra_cloud"):
            item["executor"] = "acer"
    return out


def _target(item: Row, allowed: set[str], links: dict[int, str], earlier: list[int]) -> None:
    """Переводит решение агента в маршрут. Цель вне контекста входящего становится вопросом владельцу."""
    action, card = item["action"], item.get("card")
    item.pop("linked", None)
    item.pop("same", None)
    if action == "fact_to_card":
        if isinstance(card, str) and card in allowed:
            item["linked"] = card
        elif type(card) is int and card in links:
            item["linked"] = links[card]
        elif type(card) is int and card in earlier:
            item["same"] = card
        else:
            action = item["action"] = "ask_owner"
            item["question"] = "К какой карточке это относится? Агент указал карточку вне контекста этого сообщения"
    if action == "new_task" and item.get("route") not in ROLES:
        item["route"] = "ops"
    item["route"] = {"fact_to_card": "linked", "ask_owner": "ask"}.get(action, item.get("route") if action == "new_task"
                                                                       else action)


def _finish_own(item: Row, row: Row) -> None:
    """Задача Офиса нужна для работы исполнителя. Готовый результат диспетчера остаётся во Входящих."""
    for key in ("outcome", "own", "dispatcher_reaction"):
        item.pop(key, None)
    role = item["route"]
    if role not in ROLES or role in HANDOVER or item.get("needs_executor") is not False:
        return
    if row["_project_choice"].project in {"itstep", "sinos"} or _alarming(row):
        return
    if done := context.outcome(item.get("result")):
        item.update(action="memory", route="memory", reason=done, outcome=done, own=True)
        if role == "reply":
            item["dispatcher_reaction"] = "reply_needed"  # черновик готов, отправляет владелец


def _alarming(row: Row) -> bool:
    return security.notice(row) is not None or any(
        s.get("type") in {"anomaly", "security_alert"} for s in signals(row))


def _why(item: Row) -> str:
    reason = item.get("reason")
    return " ".join(reason.split())[:300] if isinstance(reason, str) else ""


async def attach(ident: int, card: str, reason: str, **facts: object) -> Row:
    """Факт дописывается в карточку комментарием без текста модели. Статус карточки не меняется."""
    if card not in await repo.outstanding({card}):
        if await gate.defer_pm_link(card, ident):
            return await save_decision(ident, "action", "Факт передан PM", card, pm_preparing=True, **facts)
        return await save_decision(ident, "memory", "Вопрос владельцу · карточка закрыта или недоступна. "
                                   + reason, review=True, **facts)
    digest = hashlib.sha256(f"{card}:{ident}".encode()).hexdigest()[:32]
    # В общую карточку не попадает текст модели или письма: только основание и ссылка на входящее,
    # открытое по правам владельца. Постоянное тело делает повтор того же message_id дублем.
    await post_message(room=office_room(), message_id="inbox-fact-" + digest, from_agent="office_dashboard",
                       task_id=card, status="info",
                       body=f"Новый факт из входящих по этой карточке. Источник: https://my.zapleo.com/#event:{ident}")
    return await save_decision(ident, "action", "Агент: факт к карточке · " + reason, card, **facts)


async def save_decision(ident: int, decision: str, reason: str, task_id: str | None = None, **facts: object) -> Row:
    async with st.atomic():
        previous = await st.find(repo.RECEIPT, str(ident))
        if previous and (previous.get("task_id") or (not task_id and
                        (previous["decision"] != "pending" or decision == "pending"))):
            return previous
        if (previous and not task_id and facts.get("review")
                and is_answered(await st.find(CLARIFICATION, str(ident)) or {}, ident)):
            # The batch worker cannot turn an answered input into a final question, not even through
            # attach to a closed card. The scheduled attempt (or pending recovery) still owns this decision.
            if previous.get("clarification") and not previous.get("review"):
                return previous
            kept = {k: v for k, v in previous.items() if k not in {"dispatcher_reaction", "question"}}
            return await st.put(repo.RECEIPT, str(ident), {
                **kept, "clarification": True, "review": False, "reason": "Ответ получен, продолжаю разбор"})
        timing = {k: previous[k] for k in ("decision_ms", "late", "at", "reaction", "fallback", "security")
                  if previous and k in previous}
        if facts.get("review") or facts.get("reaction") == "finance" or timing.get("reaction") == "payment_notice":
            timing.pop("reaction", None)
        if facts.get("project_rule") in ("veranda_mail", business.RULE):
            timing.pop("reaction", None)
            async with st._use() as db:
                event = await db.get(EventRow, ident, with_for_update=True)
                if event is not None:
                    event.project = str(facts.get("project") or "veranda")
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
        goal = context.brief(summary)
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
                                              2, row.get("owner_answer"), trusted=gate.by_owner(row)):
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
        title = f"{goal} · №{ident}" if goal else f"{ROLES[role]} · {source} · №{ident}"
        made = await submit(
                        OfficePrincipal(name="office_dashboard", project=project), key=key,
                        title=title, origin={"channel": "inbox", "message": str(ident)},
                        result_recipient={"channel": "console"}, task_id=key,
                        suggested=target, refs=[{"kind": "event", "ref": str(ident)}],
                        body=f"{goal} Сделать, о чём просят в https://my.zapleo.com/#event:{ident} (входящие Офиса). "
                                    f"Профиль «{ROLES[role]}». {terms(owner=gate.by_owner(row))} "
                                    "Зафиксировать результат в этой карточке.")
        created = made["created"]
        if created:
            async with get_session() as db:
                await keep_request(db, room, key, ident)
        reason = ("Агент" if automatic else "Владелец") + f" · {project} · {ROLES[role]} → {target}. {why}"
        reason += f" {note}" if note else ""
        if created and recipient:
            await selection.request_pickup(key, target, recipient)
    receipt = await save_decision(ident, "action", reason, key, role=role, **facts)
    return {"room": room, "task_id": receipt["task_id"]}


async def legacy_owns_event(ident: int, lock: str) -> bool:
    """Recheck under the Studio transaction used by D1, after waiting for the model."""
    cfg = await st.find("inbox", "config")
    if not cfg or not cfg.get("enabled") or cfg.get("lock") != lock:
        return False
    receipt = await st.find(repo.RECEIPT, str(ident))
    if receipt and (receipt.get("task_id") or receipt.get("decision") != "pending"):
        return False
    job = await st.find(JOB, str(ident))
    if job and job.get("state") in DELEGATED:
        return True
    if job and cfg.get("fast_dispatch"):
        return False
    async with st._use() as db:
        return not (await live_dispatcher.read_state(db))["active"]


async def process(rows: list[Row], job: int | str | None = None, lock: str | None = None) -> None:
    decisions = await decide(rows, job)
    cards: dict[int, str] = {}
    finished: set[int] = set()
    for row in rows:
        ident = row["id"]
        async with st.atomic():
            if lock and not await legacy_owns_event(ident, lock):
                continue
            item = await gate.stamped(row, row.get("_review") or decisions[ident])
            route, why = item["route"], _why(item)
            facts = {k: item[k] for k in ("project", "evidence", "policy") if k in item}
            if item.get("review"):
                route = "ask"
            if route in (*ROLES, "linked", "to_finance") or item.get("own"):
                async with st._use() as db:
                    if not await gate.current(db, row, item):
                        route = "ask"
                        item["question"] = "Изменились правила или проект. Как поступить с входящим?"
            if item.get("project") in {"itstep", "sinos"}:
                route = "work"
            if route == "to_finance":
                async with st._use() as db:
                    report = await business.keep_in_project(db, row, item)
                if report:
                    await save_decision(ident, "memory", business.REASON, reaction="memory", project_rule=business.RULE,
                                        dispatcher_reaction="no_action", summary=business.REASON, **facts)
                    continue
                await save_decision(ident, "memory", "Передано Финансисту", reaction="finance",
                                    dispatcher_reaction="to_finance", summary="Передано Финансисту", **facts)
                continue
            if route == "linked" and item.get("same") in finished:
                route = "memory"  # продолжение того, что диспетчер уже завершил сам
            if route in SKIP:
                if route == "memory" and item.get("own"):
                    finished.add(ident)
                    if waits := item.get("dispatcher_reaction"):
                        facts["dispatcher_reaction"] = waits
                await save_decision(ident, route, f"Агент: {why}" if why else SKIP[route], **facts)
                continue
            if route == "linked" and (card := item.get("linked") or cards.get(item.get("same"))):
                cards[ident] = (await attach(ident, card, why or "продолжение переписки", **facts)).get("task_id")
                continue
            if route in ("ask", "linked"):
                if not gate.routine(row):
                    async with st._use() as db:
                        facts.update(await gate.question(db, row, item))
                await save_decision(ident, "memory", facts.pop("reason", "Рассылка без поручения"), **facts)
                continue
            try:
                task = await enqueue(ident, route, None, automatic=True, executor=item.get("executor", "acer"),
                                     summary=item.get("brief", ""), note=why, facts=facts)
            except HTTPException as exc:
                if exc.status_code in (404, 409):
                    continue
                raise
            cards[ident] = task["task_id"]
