"""Приватная лента владельца."""
from __future__ import annotations

import contextlib
import hashlib
import json

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.exc import SQLAlchemyError
from vera_shared.inbox.read_policy import NAMES
from vera_shared.pult_bridge import VIA_MCP
from vera_shared.room import privacy
from vera_shared.room.source_kind import HUMAN
from vera_shared.telegram_accounts import SLOT

from dashboard.console import actions, prompt_feedback, session, whatsapp
from dashboard.console.areas import Area
from dashboard.console.inbox import (
    clarifications,
    delivery_retry,
    feed,
    flow,
    live_feed,
    marks,
    message,
    recovery,
    reply_resolution,
    reread,
    rules_editor,
)
from dashboard.console.inbox.dispatcher_route import (
    OfficeDispatcherRoute,
    office_dispatcher_route,
)

router = APIRouter(prefix="/console/api/inbox", dependencies=[Depends(session.require_console)])

router.add_api_route("/clarifications/revisit", reread.revisit_open, methods=["POST"],
                     dependencies=[Depends(actions.require_same_origin)])
router.add_api_route("/{event_id}/clarification", clarifications.answer, methods=["POST"],
                     dependencies=[Depends(actions.require_same_origin)])
router.add_api_route("/delivery/{task_id}/retry", delivery_retry.retry_delivery, methods=["POST"],
                     dependencies=[Depends(actions.require_same_origin)])
router.add_api_route("/flow", flow.flow_report, methods=["GET"])
router.add_api_route("/{event_id}/message", message.detail, methods=["GET"])
router.add_api_route("/{event_id}/files/{index}", message.attachment, methods=["GET"])


@router.get("/recovery")
async def backlog(before: int = Query(0, ge=0)) -> dict:
    return await recovery.backlog(before)


@router.post("/{event_id}/retry", dependencies=[Depends(actions.require_same_origin)])
async def retry(event_id: int) -> dict:
    return await recovery.retry_one(event_id)


@router.post("/{event_id}/close-without-task", dependencies=[Depends(actions.require_same_origin)])
async def close_without_task(event_id: int) -> dict:
    return await recovery.close_without_task(event_id)


@router.post("/{event_id}/dismiss-reply", dependencies=[Depends(actions.require_same_origin)])
async def dismiss_reply(event_id: int, body: dict) -> dict:
    """Explicit input from the authenticated console owner, never from MCP."""
    if VIA_MCP.get():
        raise HTTPException(403, "Решение доступно только владельцу в интерфейсе")
    revision = body.get("revision")
    if not isinstance(revision, str) or len(revision) != 64 or any(c not in "0123456789abcdef" for c in revision):
        raise HTTPException(422, "Не указана версия решения")
    return await reply_resolution.dismiss(event_id, revision)


@router.get("")
async def get_inbox(source: str = "", decision: str = "", q: str = Query("", max_length=300),
                    before: str = Query("", max_length=512), owner: str = Query("", max_length=256),
                    wa: str | None = Query(None, pattern=whatsapp.SLOT),
                    tg: str | None = Query(None, pattern=SLOT),
                    since: str = Query("", max_length=64), reaction: str = Query("", max_length=24),
                    waiting: bool = False, oldest: bool = False,
                    project: str = Query("", max_length=128), area: Area | None = None,
                    cards: bool = True, brief: bool = False) -> dict:
    """`brief` — только счётчики и короткий список «Ждут решения» для стола, остальные фильтры не читаются.
    `since` — etag прошлой страницы: без изменений ответ без тела (docs/console-live-store.md)."""
    if brief:
        return await feed.undecided_brief()
    if (source and source not in (*NAMES, "finance")) or decision not in (
            "", *feed.DECISIONS, *feed.TASK_FILTERS, feed.UNDECIDED, "history"):
        raise HTTPException(422, "Неизвестный фильтр")
    if tg and source != "telegram":
        raise HTTPException(422, "Выберите Telegram")
    if wa and source != "whatsapp":
        raise HTTPException(422, "Выберите WhatsApp")
    if reaction and reaction not in marks.REACTIONS:
        raise HTTPException(422, "Неизвестная реакция")
    page = await feed.inbox(source, decision, q.strip(), before, owner, wa, reaction, waiting,
                            oldest=oldest, project=project, tg=tg, area=area or "", cards=cards)
    etag = hashlib.sha256(json.dumps(page, sort_keys=True, default=str).encode()).hexdigest()[:24]
    return {"unchanged": True, "etag": etag} if since == etag else {**page, "etag": etag}


@router.get("/feed")
async def get_feed(since: str = Query("", max_length=64)) -> dict:
    """Лента входящих дашборда: шаги разбора каждого. `since` — etag прошлого ответа."""
    page = await live_feed.feed()
    return {"unchanged": True, "etag": page["etag"]} if since == page["etag"] else page


@router.get("/dispatcher-route")
async def get_dispatcher_route() -> OfficeDispatcherRoute:
    return await office_dispatcher_route()


@router.get("/rules")
async def get_rules(project: str | None = None, agent: str | None = None, chat: str | None = None) -> dict:
    doc = rules_editor.rules_document(project, agent, chat)
    return await _rules_response(doc)


@router.get("/rules/chats")
async def get_chat_rules(project: str) -> dict:
    return {"chats": await rules_editor.project_chats(project)}


@router.get("/rules/projects")
async def get_rule_projects() -> dict:
    return {"projects": await rules_editor.rule_projects()}


async def _rules_response(doc: tuple[str, str]) -> dict:
    text = await rules_editor.read_rules(doc)
    if doc[0] == rules_editor.AGENT_RULES_KIND:
        return {"text": text, "agent": doc[1]}
    if doc[0] == rules_editor.CHAT_RULES_KIND:
        return {"text": text, "chat": doc[1]}
    return {"text": text} if doc[0] == rules_editor.COMMON_KIND else {"text": text, "project": doc[1]}


def _rules_document(body: dict) -> tuple[str, str]:
    project = body.get("project")
    if project is not None and not isinstance(project, str):
        raise HTTPException(422, "Нужен ключ проекта")
    return rules_editor.rules_document(project, body.get("agent"), body.get("chat"))


@router.put("/rules", dependencies=[Depends(actions.require_same_origin)])
async def put_rules(body: dict) -> dict:
    text = body.get("text")
    if not isinstance(text, str) or len(text) > 2000:
        raise HTTPException(422, "Нужен текст правил до 2000 символов")
    doc = _rules_document(body)
    await rules_editor.save_rules(doc, text.strip())
    return await _rules_response(doc)


@router.post("/rules/revert", dependencies=[Depends(actions.require_same_origin)])
async def revert_rules(body: dict | None = None) -> dict:
    doc = _rules_document(body or {})
    await rules_editor.revert_rules_document(doc)
    return await _rules_response(doc)


@router.post("/{event_id}/task", dependencies=[Depends(actions.require_same_origin)])
async def create(event_id: int) -> dict:
    from dashboard.console.inbox.dispatch import enqueue
    result = await enqueue(event_id)
    await prompt_feedback.note_edit("create_task", event_id=event_id)
    return result


@router.post("/{event_id}/personal", dependencies=[Depends(actions.require_same_origin)])
async def set_event_personal(event_id: int, body: actions.PersonalBody) -> dict:
    if not await privacy.mark_event(event_id=event_id, personal=body.personal, agent="owner", source_kind=HUMAN):
        raise HTTPException(404, "Нет такого входящего")
    return {"ok": True}


@router.get("/owner-actions")
async def get_owner_actions(limit: int = Query(50, ge=1, le=200)) -> dict:
    from vera_shared.inbox import owner_actions
    with _journal():
        found = await owner_actions.recent(limit)
    return {"items": [{**a.__dict__, "at": a.at.isoformat()} for a in found]}


@router.post("/owner-actions", dependencies=[Depends(actions.require_same_origin)])
async def post_owner_action(body: dict) -> dict:
    """Записать действие владельца (пульт; Дуэт и Dot пишут через vera_shared.inbox.owner_actions)."""
    from vera_shared.inbox import owner_actions
    with _journal():
        made = await owner_actions.record(
            system=str(body.get("system", "")), account=str(body.get("account", "")),
            action=str(body.get("action", "")), params=body.get("params") or {},
            source="console", recorded_by="owner")
    return {"id": made.id}


@router.post("/{event_id}/expected", dependencies=[Depends(actions.require_same_origin)])
async def mark_expected(event_id: int) -> dict:
    """«Это ожидаемо»: закрыть уведомление безопасности. Что это за действие, берётся из самого письма."""
    from vera_shared.inbox import owner_actions

    with _journal():
        await owner_actions.recent(1)  # журнала нет (092 не накатана) — 503, а не вводящий в заблуждение 409
        try:
            made = await owner_actions.mark_expected(str(event_id), recorded_by="pult-mcp" if VIA_MCP.get() else "owner")
        except LookupError:
            raise HTTPException(404, "Нет такого входящего") from None
        except owner_actions.NotSecurityAlert as exc:
            raise HTTPException(409, str(exc)) from None
    return {"owner_action_id": made.id}


@contextlib.contextmanager
def _journal():
    """Ошибки журнала — понятные коды: нет таблицы (092 не накатана) — 503, плохие значения — 422."""
    try:
        yield
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    except SQLAlchemyError:
        raise HTTPException(503, "Журнал действий недоступен") from None
