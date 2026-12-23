"""Internal path of the MCP hub to the owner's Gmail and Calendar: read-only, Duet and DOT only.

The Gmail ingestor already holds and decrypts the stored refresh tokens (`gmail.readonly`), so
the reads run here and the mcp service only forwards. `POST /hub/{operation}` needs the
INTERNAL_SECRET and a hub agent; the hub's own tables (`personal/google` row, agent, allow) are
re-read on every call. Calendar has its own grant. No mail or event is changed,
and no mail text, token or Google response body reaches a log, an audit row or an error.
"""
from __future__ import annotations

import base64
import os
import re
from typing import Annotated, Any

import httpx
from cryptography.fernet import InvalidToken
from fastapi import APIRouter, Body, HTTPException
from fastapi import Request as HttpRequest
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from vera_shared.auth import internal_secret_ok
from vera_shared.crypto import decrypt
from vera_shared.db.engine import get_session
from vera_shared.db.models import ProjectMembershipRow
from vera_shared.db.models_mcp import McpAuditRow
from vera_shared.db.models_sources import GmailAccountRow
from vera_shared.hub import google as hub
from vera_shared.projects.rules import ACCOUNT_RULES

from ingestor_gmail.calendar_events import calendar_events

TOKEN_URL = "https://oauth2.googleapis.com/token"
API = "https://gmail.googleapis.com/gmail/v1/users/me/"
AUDIT_KIND = "google_hub"
BODY_LIMIT = 8000
HEADERS = ("From", "To", "Cc", "Subject", "Date")
OPERATIONS = ("accounts", "search", "read", "calendar_events")
Account = Annotated[str | None, Field(min_length=3, max_length=255)]


class Search(BaseModel):
    query: Annotated[str, Field(min_length=1, max_length=256)]
    limit: Annotated[int, Field(ge=1, le=20)] = 10
    account: Account = None


class Read(BaseModel):
    message_id: Annotated[str, Field(pattern=r"^[0-9a-fA-F]{1,32}$")]
    account: Account = None


def google_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=30, follow_redirects=False, trust_env=False)


async def _accounts() -> list[GmailAccountRow]:
    work_membership = select(ProjectMembershipRow.key).where(
        ProjectMembershipRow.project == "itstep",
        ProjectMembershipRow.kind == "account",
        func.lower(ProjectMembershipRow.key) == func.lower(GmailAccountRow.email),
    ).exists()
    personal_accounts = select(GmailAccountRow).where(
        GmailAccountRow.is_active.is_(True),
        GmailAccountRow.needs_reauth.is_(False),
        ~work_membership,
        *(GmailAccountRow.email.not_ilike(pattern) for pattern in ACCOUNT_RULES["itstep"]),
    ).order_by(GmailAccountRow.id)
    async with get_session() as db:
        return list((await db.scalars(personal_accounts)).all())


async def _account(email: str | None) -> GmailAccountRow:
    rows = await _accounts()
    if email is not None:
        rows = [r for r in rows if r.email.lower() == email.lower()]
    if len(rows) != 1:
        raise HTTPException(404, "account_not_found_or_ambiguous")
    return rows[0]


async def _grant(client: httpx.AsyncClient, row: GmailAccountRow) -> dict[str, Any]:
    try:
        response = await client.post(TOKEN_URL, data={
            "grant_type": "refresh_token", "refresh_token": decrypt(row.refresh_token_enc),
            "client_id": os.environ.get("GMAIL_CLIENT_ID", ""),
            "client_secret": os.environ.get("GMAIL_CLIENT_SECRET", "")})
    except httpx.RequestError:
        raise HTTPException(502, "google_unavailable") from None
    except (InvalidToken, ValueError):
        raise HTTPException(502, "google_declined") from None
    grant = response.json() if response.status_code == 200 else {}
    if not grant.get("access_token"):
        raise HTTPException(502, "google_declined")
    return grant


def _bearer(grant: dict[str, Any]) -> dict[str, str]:
    return {"Authorization": "Bearer " + grant["access_token"]}


async def _access(client: httpx.AsyncClient, row: GmailAccountRow) -> dict[str, str]:
    return _bearer(await _grant(client, row))


def _headers_of(message: dict[str, Any]) -> dict[str, str]:
    found = {h.get("name", "").title(): h.get("value", "")
             for h in (message.get("payload") or {}).get("headers", [])}
    return {k: found[k] for k in HEADERS if k in found}


def _text(node: dict[str, Any]) -> str:
    """Plain text of a MIME tree; HTML only when there is no plain part."""
    plain, html = [], []

    def walk(part: dict[str, Any]) -> None:
        data = (part.get("body") or {}).get("data")
        mime = part.get("mimeType", "")
        if data and mime in ("text/plain", "text/html"):
            raw = base64.urlsafe_b64decode(data + "=" * (-len(data) % 4)).decode("utf-8", "replace")
            (plain if mime == "text/plain" else html).append(raw)
        for child in part.get("parts") or []:
            walk(child)

    walk(node)
    if plain:
        return "\n".join(plain)
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", "\n".join(html))).strip()


async def _audit(agent: str, operation: str) -> None:
    async with get_session() as db:  # who and what only, never the query or the mail
        db.add(McpAuditRow(client=f"hub/{agent}", tool=operation, args={"hub": agent},
                           target_kind=AUDIT_KIND, target_id=None))


async def _get(client: httpx.AsyncClient, headers: dict[str, str], path: str,
               **params: Any) -> dict[str, Any]:
    try:
        response = await client.get(API + path, params=params, headers=headers)
    except httpx.RequestError:
        raise HTTPException(502, "google_unavailable") from None
    if response.status_code != 200:
        raise HTTPException(502, f"google_http_{response.status_code}")
    return response.json()


async def search(body: Search) -> dict[str, Any]:
    row = await _account(body.account)
    async with google_client() as client:
        headers = await _access(client, row)
        found = await _get(client, headers, "messages", q=body.query, maxResults=body.limit)
        out = []
        for item in found.get("messages", [])[:body.limit]:
            message = await _get(client, headers, f"messages/{item['id']}", format="metadata",
                                 metadataHeaders=list(HEADERS))
            out.append({"id": message["id"], "thread_id": message.get("threadId"),
                        "headers": _headers_of(message), "snippet": message.get("snippet", "")})
    return {"messages": out}


async def read(body: Read) -> dict[str, Any]:
    row = await _account(body.account)
    async with google_client() as client:
        message = await _get(client, await _access(client, row), f"messages/{body.message_id}",
                             format="full")
    text = _text(message.get("payload") or {})
    return {"id": message["id"], "thread_id": message.get("threadId"),
            "headers": _headers_of(message), "text": text[:BODY_LIMIT],
            "truncated": len(text) > BODY_LIMIT}


def router() -> APIRouter:
    routes = APIRouter()

    @routes.post("/hub/{operation}", include_in_schema=False)
    async def perform(operation: str, request: HttpRequest,
                      body: Annotated[dict[str, Any], Body()]) -> dict[str, Any]:
        if not internal_secret_ok(request.headers.get("x-internal-secret"),
                                  os.environ.get("INTERNAL_SECRET")):
            raise HTTPException(401, "invalid_grant")
        agent = request.headers.get("x-vera-hub-agent", "")
        if agent not in hub.HUB_AGENTS or operation not in OPERATIONS:
            raise HTTPException(403, "insufficient_scope")
        async with get_session() as db:  # the switch and the agent's rights, on every call
            if not await hub.hub_agent_may(db, agent):
                raise HTTPException(401, "invalid_grant")
        await _audit(agent, operation)
        if operation == "calendar_events":
            async with google_client() as client:
                return await calendar_events(client, body)
        if operation == "accounts":
            return {"accounts": [r.email for r in await _accounts()]}
        if operation == "search":
            return await search(Search.model_validate(body))
        return await read(Read.model_validate(body))

    return routes
