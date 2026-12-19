"""Подключение источников под входом в пульт: токен Slack проверяется до записи и не возвращается."""
from __future__ import annotations

import logging

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict

from dashboard.console.vera.gate import WRITE, section_router
from dashboard.slack_connect import save_token, verify

log = logging.getLogger(__name__)
router = section_router()


class SlackToken(BaseModel):
    model_config = ConfigDict(extra="forbid")
    token: str


@router.post("/connect/slack", dependencies=WRITE)
async def vera_connect_slack(body: SlackToken) -> dict[str, str]:
    token = body.token.strip()
    if not 10 <= len(token) <= 300:
        raise HTTPException(422, "Токен слишком короткий или длинный")
    who, reason = await verify(token)
    if reason is not None:
        log.warning("slack connect отклонён: %s", reason)
        raise HTTPException(400, "Slack не принял токен или не ответил. Проверьте, что токен скопирован целиком")
    await save_token(token, who)
    return {"team": str(who.get("team") or ""), "user": str(who.get("user") or "")}
