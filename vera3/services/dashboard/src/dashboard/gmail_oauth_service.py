"""Gmail OAuth без HTTP-слоя: ссылка на consent и обмен code → refresh-токен.

Зачем: refresh-токены Google в Testing-режиме истекают за 7 дней, и кнопка
«Переподключить» на /sources запускает consent заново.
"""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from typing import Literal
from urllib.parse import urlencode

import httpx
from vera_shared.crypto import encrypt
from vera_shared.hub.google_calendar import personal_calendar_account

from dashboard.gmail_oauth_repo import (
    load_gmail_mailbox,
    mask_address,
    save_gmail_refresh_token,
)

log = logging.getLogger(__name__)

CLIENT_ID = os.environ.get("GMAIL_CLIENT_ID", "")
CLIENT_SECRET = os.environ.get("GMAIL_CLIENT_SECRET", "")
BASE_URL = os.environ.get("DASHBOARD_BASE_URL", "https://dima.veranda.my")
REDIRECT_URI = f"{BASE_URL}/api/gmail/oauth/callback"
# Один Gmail-scope = одна галка на экране Google. modify включает чтение и нужен только для
# снятия UNREAD (`ingestor_gmail.mark_read`). Рабочий ящик IT STEP остаётся на чтении.
READONLY = "https://www.googleapis.com/auth/gmail.readonly"
MODIFY = "https://www.googleapis.com/auth/gmail.modify"

GmailOAuthKind = Literal["exchange_failed", "no_refresh_token", "no_gmail_scope", "userinfo_failed",
                         "google_unavailable", "wrong_mailbox", "work_mailbox", "connected"]


@dataclass(frozen=True)
class GmailOAuthOutcome:
    kind: GmailOAuthKind
    # exchange_failed/userinfo_failed — обрезок ответа Google; connected — email;
    # wrong_mailbox — сокращённый адрес ящика, который нужно выбрать.
    detail: str = ""
    status: int | None = None


def gmail_oauth_configured() -> bool:
    return bool(CLIENT_ID and CLIENT_SECRET)


async def gmail_scope_for(mailbox: int) -> str | None:
    """Какое право просить: рабочему ящику чтение, остальным modify. None — такого ящика нет."""
    if not mailbox:
        return MODIFY
    row = await load_gmail_mailbox(mailbox)
    if row is None:
        return None
    return MODIFY if await personal_calendar_account(row.email) else READONLY


def gmail_consent_url(state: str, scope: str = MODIFY) -> str:
    params = {
        "response_type": "code",
        "client_id": CLIENT_ID,
        "redirect_uri": REDIRECT_URI,
        "scope": f"{scope} https://www.googleapis.com/auth/userinfo.email openid",
        "access_type": "offline",
        "prompt": "select_account consent",  # выбор ящика и новый refresh_token
        "include_granted_scopes": "false",   # старые права к новому токену не добавляем
        "state": state,
    }
    return "https://accounts.google.com/o/oauth2/v2/auth?" + urlencode(params)


async def complete_gmail_oauth(code: str, mailbox: int = 0) -> GmailOAuthOutcome:
    """code → refresh-токен → email → сохранить ящик. До последнего шага старый токен не тронут."""
    try:
        return await _complete(code, mailbox)
    except httpx.RequestError as error:
        log.warning("Gmail OAuth: Google unavailable (%s)", type(error).__name__)
        return GmailOAuthOutcome("google_unavailable")


async def _complete(code: str, mailbox: int) -> GmailOAuthOutcome:
    async with httpx.AsyncClient(timeout=30) as c:
        r = await c.post("https://oauth2.googleapis.com/token", data={
            "grant_type": "authorization_code", "code": code,
            "client_id": CLIENT_ID, "client_secret": CLIENT_SECRET,
            "redirect_uri": REDIRECT_URI,
        })
    if r.status_code != 200:
        return GmailOAuthOutcome("exchange_failed", r.text[:300], r.status_code)
    tok = r.json()
    refresh = tok.get("refresh_token")
    if not refresh:
        return GmailOAuthOutcome("no_refresh_token")
    # КРИТИЧНО: без Gmail-scope токен бесполезен (читать письма нельзя).
    # Именно из-за этого demoniwwwe молча не опрашивался. Не сохраняем такой
    # токен — заставляем переподключить с галкой «Чтение писем».
    granted = set(tok.get("scope", "").split())
    if not granted & {READONLY, MODIFY}:
        return GmailOAuthOutcome("no_gmail_scope")

    async with httpx.AsyncClient(timeout=15) as c:
        r2 = await c.get("https://openidconnect.googleapis.com/v1/userinfo",
                         headers={"Authorization": f"Bearer {tok.get('access_token')}"})
    if r2.status_code != 200:
        return GmailOAuthOutcome("userinfo_failed", r2.text[:200], r2.status_code)
    email = r2.json().get("email") or ""
    if not email:
        return GmailOAuthOutcome("userinfo_failed", "нет адреса", r2.status_code)

    if mailbox:
        row = await load_gmail_mailbox(mailbox)
        if row is None or row.email.casefold() != email.casefold():
            return GmailOAuthOutcome("wrong_mailbox", mask_address(row.email) if row else "")
    if await personal_calendar_account(email):
        if MODIFY not in granted:
            return GmailOAuthOutcome("no_gmail_scope")
    elif MODIFY in granted:
        return GmailOAuthOutcome("work_mailbox")
    ident = await save_gmail_refresh_token(email, encrypt(refresh), can_mark=MODIFY in granted)
    log.info("Gmail re-auth OK: account %s", ident)
    return GmailOAuthOutcome("connected", email)
