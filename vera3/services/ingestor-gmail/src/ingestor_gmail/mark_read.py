"""Internal action `POST /internal/mark_read`: remove UNREAD from one message of a personal mailbox.

Not a hub operation: agents cannot reach it. The only Gmail write is `messages/{id}/modify`
with `removeLabelIds=["UNREAD"]`, after the dashboard confirmed the event, letter and decision.
No mail text, subject or address reaches the audit row.
"""
from __future__ import annotations

import asyncio
import os
from typing import Any

import httpx
from fastapi import APIRouter, HTTPException
from fastapi import Request as HttpRequest
from sqlalchemy import select
from vera_shared.auth import internal_secret_ok
from vera_shared.db.engine import get_session
from vera_shared.db.models_mcp import McpAuditRow
from vera_shared.ingest import gmail_mark_read
from vera_shared.ingest.gmail_mark_read import MarkRead

from ingestor_gmail import hub_http
from ingestor_gmail.sender_proof import ci_unproven

MODIFY_SCOPES = frozenset({"https://www.googleapis.com/auth/gmail.modify", "https://mail.google.com/"})
UNREAD = "UNREAD"
# Gmail's own marks that the owner may want this letter.
_KEPT = frozenset({"STARRED", "IMPORTANT"})
_auditing = asyncio.Lock()


def permit_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=10, trust_env=False)


async def _permit(asked: MarkRead) -> None:
    """Fail closed: only an explicit `refused: null` lets the action continue."""
    try:
        async with permit_client() as client:
            response = await client.post(
                gmail_mark_read.DASHBOARD_URL + gmail_mark_read.PERMIT_PATH,
                json=asked.model_dump(),
                headers={"X-Internal-Secret": os.environ.get("INTERNAL_SECRET", "")})
        answer = response.json() if response.status_code == 200 else None
    except (httpx.RequestError, ValueError):
        answer = None
    if (not isinstance(answer, dict) or "refused" not in answer
            or asked.exact and answer.get("scope") != "exact"):
        raise HTTPException(502, "permit_unavailable")
    if answer["refused"] is not None:
        raise HTTPException(409, str(answer["refused"]))


def _header(part: dict[str, Any], name: str) -> str:
    return next((str(h.get("value", "")) for h in part.get("headers") or []
                 if str(h.get("name", "")).lower() == name), "").strip()


def _inline_image(part: dict[str, Any], disposition: str, related: bool) -> bool:
    """Only an explicitly inline image inside a related MIME body is not a file."""
    return (related and str(part.get("mimeType", "")).lower().startswith("image/")
            and bool(_header(part, "content-id")) and disposition.split(";", 1)[0].strip() == "inline")


def _has_file(part: dict[str, Any], related: bool = False) -> bool:
    disposition = _header(part, "content-disposition").lower()
    mime = str(part.get("mimeType", "")).lower()
    own = (bool(part.get("filename")) or disposition.startswith("attachment") or mime.startswith("image/")
           or bool((part.get("body") or {}).get("attachmentId")))
    return (own and not _inline_image(part, disposition, related)
            or any(_has_file(child, mime == "multipart/related") for child in part.get("parts") or []))


def _labels(message: Any, message_id: str) -> list[str] | None:
    """Labels of exactly this letter; None when the answer is about another one or malformed."""
    if not isinstance(message, dict) or message.get("id") != message_id:
        return None
    labels = message.get("labelIds")
    whole = isinstance(labels, list) and all(isinstance(label, str) for label in labels)
    return labels if whole else None


def _keep_reason(message: dict[str, Any]) -> str | None:
    if _KEPT & set(message["labelIds"]):
        return "kept_for_owner"
    if not isinstance(message.get("payload"), dict):
        return "attachments_unknown"
    if ci_unproven(message["payload"]):
        return "sender_unproven"
    return "has_attachments" if _has_file(message["payload"]) else None


async def _audit(message_id: str, facts: dict[str, Any]) -> None:
    """One row per letter and answer. This service is one process, so the lock covers every caller."""
    before, after = facts.get("before"), facts.get("after")
    async with _auditing, get_session() as db:
        same = await db.scalar(select(McpAuditRow).where(
            McpAuditRow.target_kind == gmail_mark_read.AUDIT_KIND,
            McpAuditRow.target_id == facts["event_id"],
            McpAuditRow.args["result"].as_string() == facts["result"]).limit(1))
        if same is not None:
            same.args = {**same.args, "tries": same.args.get("tries", 1) + 1}
            return
        db.add(McpAuditRow(
            client="internal/inbox", tool="mark_read", target_kind=gmail_mark_read.AUDIT_KIND,
            target_id=facts["event_id"],
            args={"message_id": message_id, "account_id": facts.get("account_id"),
                  "event_id": facts["event_id"], "result": facts["result"]},
            before=None if before is None else {"unread": before},
            after=None if after is None else {"unread": after}))


async def _modify(client: httpx.AsyncClient, headers: dict[str, str],
                  message_id: str) -> bool | None:
    """Whether the message is still unread; None when Gmail's answer does not tell."""
    try:
        response = await client.post(f"{hub_http.API}messages/{message_id}/modify",
                                     json={"removeLabelIds": [UNREAD]}, headers=headers)
    except httpx.RequestError:
        raise HTTPException(502, "google_unavailable") from None
    if response.status_code != 200:
        raise HTTPException(502, f"google_http_{response.status_code}")
    try:
        labels = _labels(response.json(), message_id)
    except ValueError:
        return None
    return None if labels is None else UNREAD in labels


async def _perform(body: MarkRead, mode: str, facts: dict[str, Any]) -> str:
    if mode == "off":
        raise HTTPException(409, "mark_read_off")
    if not gmail_mark_read.scoped(body, gmail_mark_read.exact_scope()):
        raise HTTPException(409, "outside_exact_scope")
    row = await hub_http._account(body.account)
    facts["account_id"] = row.id
    await _permit(body)
    async with hub_http.google_client() as client:
        grant = await hub_http._grant(client, row)
        if mode == "on" and not MODIFY_SCOPES & set(str(grant.get("scope", "")).split()):
            raise HTTPException(403, "no_modify_scope")
        headers = hub_http._bearer(grant)
        message = await hub_http._get(client, headers, f"messages/{body.message_id}",
                                      format="full")
        if (labels := _labels(message, body.message_id)) is None:
            raise HTTPException(409, "labels_unknown")
        unread = facts["before"] = facts["after"] = UNREAD in labels
        if not unread:
            return "already_read"
        if reason := _keep_reason(message):
            raise HTTPException(409, reason)
        if mode == "dry_run":
            return "would_mark"
        if not gmail_mark_read.scoped(body, gmail_mark_read.exact_scope()):
            raise HTTPException(409, "outside_exact_scope")
        await _permit(body)  # the decision may have changed while Gmail was answering
        facts["after"] = None  # unknown if the write fails halfway
        facts["after"] = await _modify(client, headers, body.message_id)
    return "marked" if facts["after"] is False else "not_confirmed"


async def mark_read(body: MarkRead) -> dict[str, Any]:
    """Repeatable: a message that is already read is left alone. Every answer is audited."""
    facts: dict[str, Any] = {"result": "error", "event_id": body.event_id}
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
