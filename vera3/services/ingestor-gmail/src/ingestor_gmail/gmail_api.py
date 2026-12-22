"""HTTP-транспорт Gmail: обновление access-токена и выборка писем."""
from __future__ import annotations

import asyncio
import base64
import os
from collections.abc import AsyncIterator
from time import monotonic

import httpx

CLIENT_ID = os.environ["GMAIL_CLIENT_ID"]
CLIENT_SECRET = os.environ["GMAIL_CLIENT_SECRET"]


class TokenRevoked(Exception):
    """Refresh-токен отозван Google (invalid_grant) — нужен повторный consent."""


class ScopeInsufficient(Exception):
    """Токен валиден, но без Gmail-scope (403). При consent сняли галку
    «Чтение писем» → нужен повторный consent с полным доступом."""


async def refresh_access(refresh_token: str) -> dict:
    async with httpx.AsyncClient(timeout=30) as c:
        r = await c.post(
            "https://oauth2.googleapis.com/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
                "client_id": CLIENT_ID,
                "client_secret": CLIENT_SECRET,
            },
        )
    if r.status_code == 400 and "invalid_grant" in r.text:
        raise TokenRevoked("invalid_grant")
    r.raise_for_status()
    return r.json()


ROOT = "https://gmail.googleapis.com/gmail/v1/users/me/"
# At 60 units per full GET this leaves headroom below 6000 units/min/mailbox.
FULL_INTERVAL = 0.8


class HistoryExpired(Exception):
    """Start a snapshot scan only for a 404 on the history resource."""


async def _get(client, token, path, **params):
    response = await client.get(ROOT + path, params=params,
                                headers={"Authorization": f"Bearer {token}"})
    if response.status_code == 403 and "insufficient" in response.text.lower():
        raise ScopeInsufficient("insufficient permissions")
    if response.status_code == 404:
        if path == "history":
            raise HistoryExpired
        if path.startswith("messages/"):
            return None  # permanently deleted between listing and retrieval
    response.raise_for_status()
    return response.json()


def _cursor(body: dict) -> str:
    value = body["historyId"]
    if not isinstance(value, str) or not value.isdecimal() or len(value) > 50:
        raise ValueError("invalid historyId")
    return value


async def snapshot_id(token: str) -> str:
    async with httpx.AsyncClient(timeout=30) as client:
        return _cursor(await _get(client, token, "profile", fields="historyId"))


async def _pages(token, path, **params) -> AsyncIterator[dict]:
    seen = set()
    async with httpx.AsyncClient(timeout=30) as client:
        while True:
            body = await _get(client, token, path, maxResults=500, **params)
            yield body
            page = body.get("nextPageToken")
            if not page:
                return
            if page in seen:
                raise ValueError("Gmail repeated a page token")
            seen.add(page)
            params["pageToken"] = page
            await asyncio.sleep(0.1)


async def list_pages(token: str, query: str) -> AsyncIterator[list[str]]:
    async for body in _pages(token, "messages", q=query):
        yield [m["id"] for m in body.get("messages", [])]


async def history_pages(token: str, start: str) -> AsyncIterator[tuple[list[str], str | None]]:
    # An UNREAD label change is not an arrival. Include restores from spam/trash.
    async for body in _pages(token, "history", startHistoryId=start):
        ids = []
        for change in body.get("history", []):
            ids.extend(item["message"]["id"] for item in change.get("messagesAdded", []))
            ids.extend(item["message"]["id"] for item in change.get("labelsRemoved", [])
                       if {"SPAM", "TRASH", "DRAFT"}.intersection(item["labelIds"]))
        end = None if body.get("nextPageToken") else _cursor(body)
        if end and int(end) < int(start):
            raise ValueError("historyId moved backwards")
        yield ids, end


async def fetch_message_ids(access_token: str, query: str, cap: int) -> list[str]:
    """Compatibility helper for bounded callers. Recovery itself walks all pages."""
    ids: list[str] = []
    async for page in list_pages(access_token, query):
        ids.extend(page)
        if len(ids) >= cap:
            break
    return ids[:cap]


async def fetch_full_messages(access_token: str, ids: list[str]) -> list[dict]:
    """Only a deleted message can be skipped. Failures must pin the cursor."""
    messages = []
    async with httpx.AsyncClient(timeout=30) as client:
        next_full = 0.0
        for mid in ids:
            if next_full:
                await asyncio.sleep(max(0, next_full - monotonic()))
            next_full = monotonic() + FULL_INTERVAL
            msg = await _get(client, access_token, "messages/" + mid, format="full")
            if msg is not None:
                if msg.get("id") != mid or not isinstance(msg.get("payload"), dict):
                    raise ValueError("incomplete Gmail response")
                messages.append(msg)
    return messages


async def fetch_headers(client: httpx.AsyncClient, access_token: str, mid: str,
                        headers: tuple[str, ...]) -> dict | None:
    """Only threadId and the named headers: 5 quota units instead of 60 for format=full."""
    return await _get(client, access_token, "messages/" + mid, format="metadata",
                      metadataHeaders=list(headers), fields="id,threadId,payload/headers")


async def fetch_attachment(client: httpx.AsyncClient, access_token: str, mid: str,
                           attachment_id: str) -> bytes | None:
    """Байты вложения (Gmail отдаёт base64url). Удалённое вложение — None."""
    body = await _get(client, access_token, f"messages/{mid}/attachments/{attachment_id}")
    data = (body or {}).get("data")
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4)) if data else None


async def fetch_messages(access_token: str, query: str, max_total: int = 500) -> list[dict]:
    ids = await fetch_message_ids(access_token, query, cap=max_total)
    return await fetch_full_messages(access_token, ids)
