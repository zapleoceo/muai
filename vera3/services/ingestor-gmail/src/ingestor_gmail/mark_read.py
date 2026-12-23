"""Internal action `POST /internal/mark_read`: remove UNREAD from one message of a personal mailbox.

Not a hub operation: agents cannot reach it. The only Gmail write is `messages/{id}/modify`
with `removeLabelIds=["UNREAD"]`; no mail text, subject or address reaches the audit row.
"""
from __future__ import annotations

import os
from typing import Annotated, Any

import httpx
from fastapi import APIRouter, HTTPException
from fastapi import Request as HttpRequest
from pydantic import BaseModel, Field
from vera_shared.auth import internal_secret_ok
from vera_shared.db.engine import get_session
from vera_shared.db.models_mcp import McpAuditRow
from vera_shared.ingest import gmail_mark_read

from ingestor_gmail import hub_http

MODIFY_SCOPES = frozenset({"https://www.googleapis.com/auth/gmail.modify", "https://mail.google.com/"})
AUDIT_KIND = "gmail_mark_read"
UNREAD = "UNREAD"


class MarkRead(BaseModel):
    message_id: Annotated[str, Field(pattern=r"^[0-9a-fA-F]{1,32}$")]
    account: Annotated[str, Field(min_length=3, max_length=255)]


async def _audit(message_id: str, facts: dict[str, Any]) -> None:
    before, after = facts.get("before"), facts.get("after")
    async with get_session() as db:
        db.add(McpAuditRow(
            client="internal/inbox", tool="mark_read", target_kind=AUDIT_KIND, target_id=None,
            args={"message_id": message_id, "account_id": facts.get("account_id"),
                  "result": facts["result"]},
            before=None if before is None else {"unread": before},
            after=None if after is None else {"unread": after}))


async def _modify(client: httpx.AsyncClient, headers: dict[str, str], message_id: str) -> bool:
    """Returns whether the message is still unread."""
    try:
        response = await client.post(f"{hub_http.API}messages/{message_id}/modify",
                                     json={"removeLabelIds": [UNREAD]}, headers=headers)
    except httpx.RequestError:
        raise HTTPException(502, "google_unavailable") from None
    if response.status_code != 200:
        raise HTTPException(502, f"google_http_{response.status_code}")
    return UNREAD in response.json().get("labelIds", [])


async def _perform(body: MarkRead, mode: str, facts: dict[str, Any]) -> str:
    if mode == "off":
        raise HTTPException(409, "mark_read_off")
    row = await hub_http._account(body.account)
    facts["account_id"] = row.id
    async with hub_http.google_client() as client:
        grant = await hub_http._grant(client, row)
        if mode == "on" and not MODIFY_SCOPES & set(str(grant.get("scope", "")).split()):
            raise HTTPException(403, "no_modify_scope")
        headers = hub_http._bearer(grant)
        message = await hub_http._get(client, headers, f"messages/{body.message_id}",
                                      format="minimal")
        unread = facts["before"] = facts["after"] = UNREAD in message.get("labelIds", [])
        if not unread:
            return "already_read"
        if mode == "dry_run":
            return "would_mark"
        facts["after"] = None  # unknown if the write fails halfway
        facts["after"] = await _modify(client, headers, body.message_id)
    return "marked"


async def mark_read(body: MarkRead) -> dict[str, Any]:
    """Repeatable: a message that is already read is left alone. Every attempt is audited."""
    facts: dict[str, Any] = {"result": "error"}
    try:
        facts["result"] = await _perform(body, gmail_mark_read.mode(), facts)
    except HTTPException as error:
        facts["result"] = str(error.detail)
        raise
    finally:
        await _audit(body.message_id, facts)
    return {"result": facts["result"]}


def router() -> APIRouter:
    routes = APIRouter()

    @routes.post(gmail_mark_read.PATH, include_in_schema=False)
    async def perform(request: HttpRequest, body: MarkRead) -> dict[str, Any]:
        if not internal_secret_ok(request.headers.get("x-internal-secret"),
                                  os.environ.get("INTERNAL_SECRET")):
            raise HTTPException(401, "invalid_grant")
        return await mark_read(body)

    return routes
