"""Приватная лента владельца."""
from __future__ import annotations

import hashlib
import json

from fastapi import APIRouter, Depends, HTTPException, Query

from dashboard.console import actions, session, whatsapp
from dashboard.console.inbox import feed, live_feed, marks, message
from dashboard.console.inbox.policy import NAMES

router = APIRouter(prefix="/console/api/inbox", dependencies=[Depends(session.require_console)])

router.add_api_route("/{event_id}/message", message.detail, methods=["GET"])
router.add_api_route("/{event_id}/files/{index}", message.attachment, methods=["GET"])


@router.get("")
async def get_inbox(source: str = "", decision: str = "", q: str = Query("", max_length=300),
                    before: str = Query("", max_length=512), owner: str = Query("", max_length=256),
                    wa: str | None = Query(None, pattern=whatsapp.SLOT),
                    since: str = Query("", max_length=64), reaction: str = Query("", max_length=24),
                    waiting: bool = False) -> dict:
    """`since` — etag прошлой страницы: без изменений ответ без тела (docs/console-live-store.md)."""
    if (source and source not in (*NAMES, "finance")) or decision not in ("", *feed.DECISIONS, *feed.TASK_FILTERS, "history"):
        raise HTTPException(422, "Неизвестный фильтр")
    if wa and source != "whatsapp":
        raise HTTPException(422, "Выберите WhatsApp")
    if reaction and reaction not in marks.REACTIONS:
        raise HTTPException(422, "Неизвестная реакция")
    page = await feed.inbox(source, decision, q.strip(), before, owner, wa, reaction, waiting)
    etag = hashlib.sha256(json.dumps(page, sort_keys=True, default=str).encode()).hexdigest()[:24]
    return {"unchanged": True, "etag": etag} if since == etag else {**page, "etag": etag}


@router.get("/feed")
async def get_feed(since: str = Query("", max_length=64)) -> dict:
    """Лента входящих дашборда: шаги разбора каждого. `since` — etag прошлого ответа."""
    page = await live_feed.feed()
    return {"unchanged": True, "etag": page["etag"]} if since == page["etag"] else page


@router.get("/rules")
async def get_rules() -> dict:
    from dashboard.console.inbox.dispatch import owner_rules
    return {"text": await owner_rules()}


@router.put("/rules", dependencies=[Depends(actions.require_same_origin)])
async def put_rules(body: dict) -> dict:
    from dashboard.console.inbox.dispatch import set_owner_rules
    text = body.get("text")
    if not isinstance(text, str) or len(text) > 2000:
        raise HTTPException(422, "Нужен текст правил до 2000 символов")
    await set_owner_rules(text)
    return {"text": text.strip()}


@router.post("/rules/revert", dependencies=[Depends(actions.require_same_origin)])
async def revert_rules() -> dict:
    from dashboard.console.inbox.dispatch import owner_rules, revert_owner_rules
    await revert_owner_rules()
    return {"text": await owner_rules()}


@router.post("/{event_id}/task", dependencies=[Depends(actions.require_same_origin)])
async def create(event_id: int) -> dict:
    from dashboard.console.inbox.dispatch import enqueue
    return await enqueue(event_id)
