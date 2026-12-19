"""Приватная лента владельца."""
from __future__ import annotations

import hashlib
import json

from fastapi import APIRouter, Depends, HTTPException, Query

from dashboard.console import actions, session, whatsapp
from dashboard.console.inbox import feed, message
from dashboard.console.inbox.policy import NAMES

router = APIRouter(prefix="/console/api/inbox", dependencies=[Depends(session.require_console)])

router.add_api_route("/{event_id}/message", message.detail, methods=["GET"])
router.add_api_route("/{event_id}/files/{index}", message.attachment, methods=["GET"])


@router.get("")
async def get_inbox(source: str = "", decision: str = "", q: str = Query("", max_length=300),
                    before: str = Query("", max_length=512), owner: str = Query("", max_length=256),
                    wa: str | None = Query(None, pattern=whatsapp.SLOT),
                    since: str = Query("", max_length=64)) -> dict:
    """`since` — etag прошлой страницы: без изменений ответ без тела (docs/console-live-store.md)."""
    if (source and source not in NAMES) or decision not in ("", *feed.DECISIONS, *feed.TASK_FILTERS, "history"):
        raise HTTPException(422, "Неизвестный фильтр")
    if wa and source != "whatsapp":
        raise HTTPException(422, "Выберите WhatsApp")
    page = await feed.inbox(source, decision, q.strip(), before, owner, wa)
    etag = hashlib.sha256(json.dumps(page, sort_keys=True, default=str).encode()).hexdigest()[:24]
    return {"unchanged": True, "etag": etag} if since == etag else {**page, "etag": etag}


@router.post("/{event_id}/task", dependencies=[Depends(actions.require_same_origin)])
async def create(event_id: int) -> dict:
    from dashboard.console.inbox.dispatch import enqueue
    return await enqueue(event_id)
