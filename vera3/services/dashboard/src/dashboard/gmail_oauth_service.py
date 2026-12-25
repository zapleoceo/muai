"""Gmail OAuth без HTTP-слоя: ссылка на consent и обмен code → refresh-токен.

Вход начинает кнопка «Переподключить» в пульте. Общая с Календарём часть — `google_consent`.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Literal

import httpx
from vera_shared.crypto import encrypt
from vera_shared.hub.google_calendar import personal_calendar_account
from vera_shared.inbox.own_grants import remember_grant

from dashboard import google_consent as consent
from dashboard.gmail_oauth_repo import (
    load_gmail_mailbox,
    mask_address,
    save_gmail_refresh_token,
)

log = logging.getLogger(__name__)

# Один Gmail-scope = одна галка на экране Google. modify включает чтение и нужен только для
# снятия UNREAD (`ingestor_gmail.mark_read`). Рабочий ящик IT STEP остаётся на чтении.
READONLY = "https://www.googleapis.com/auth/gmail.readonly"
MODIFY = "https://www.googleapis.com/auth/gmail.modify"

GmailOAuthKind = Literal["exchange_failed", "no_refresh_token", "no_gmail_scope", "userinfo_failed",
                         "google_unavailable", "wrong_mailbox", "work_mailbox", "superseded", "connected"]


@dataclass(frozen=True)
class GmailOAuthOutcome:
    kind: GmailOAuthKind
    # exchange_failed — обрезок ответа Google; connected — сокращённый адрес;
    # wrong_mailbox — сокращённый адрес ящика, который нужно выбрать.
    detail: str = ""
    status: int | None = None


def gmail_oauth_configured() -> bool:
    return consent.configured()


async def gmail_scope_for(mailbox: int) -> str | None:
    """Какое право просить: рабочему ящику чтение, остальным modify. None — такого ящика нет."""
    if not mailbox:
        return MODIFY
    row = await load_gmail_mailbox(mailbox)
    if row is None:
        return None
    return MODIFY if await personal_calendar_account(row.email) else READONLY


def gmail_scopes(scope: str) -> str:
    return f"{scope} https://www.googleapis.com/auth/userinfo.email openid"


async def complete_gmail_oauth(code: str, granted: consent.Consent) -> GmailOAuthOutcome:
    """code → refresh-токен → email → сохранить ящик. До последнего шага старый токен не тронут."""
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            return await _complete(client, code, granted)
    except (httpx.RequestError, ValueError) as error:  # ValueError — ответ Google не разобрать
        log.warning("Gmail OAuth: Google unavailable (%s)", type(error).__name__)
        return GmailOAuthOutcome("google_unavailable")


async def _complete(client: httpx.AsyncClient, code: str, granted: consent.Consent) -> GmailOAuthOutcome:
    answer = await consent.exchange_code(client, code, granted.verifier)
    if answer.status_code != 200:
        return GmailOAuthOutcome("exchange_failed", answer.text[:300], answer.status_code)
    token = answer.json()
    if not isinstance(token, dict) or not isinstance(token.get("scope", ""), str):
        raise ValueError("unexpected token response")
    access, refresh = token.get("access_token"), token.get("refresh_token")
    if not all(isinstance(value, str) and value for value in (access, refresh)):
        return GmailOAuthOutcome("no_refresh_token")
    # Без Gmail-scope токен бесполезен: ящик молча перестал бы опрашиваться.
    rights = set(token.get("scope", "").split())
    if not rights & {READONLY, MODIFY}:
        return GmailOAuthOutcome("no_gmail_scope")
    status, email = await consent.verified_email(client, access)
    if email is None:
        return GmailOAuthOutcome("userinfo_failed", status=status)

    if granted.subject:
        row = await load_gmail_mailbox(granted.subject)
        if row is None or row.email.casefold() != email.casefold():
            return GmailOAuthOutcome("wrong_mailbox", mask_address(row.email) if row else "")
    if await personal_calendar_account(email):
        if MODIFY not in rights:
            return GmailOAuthOutcome("no_gmail_scope")
    elif MODIFY in rights:
        return GmailOAuthOutcome("work_mailbox")
    # Поколение уже увеличено при приёме state: другой вход, начатый позже, отменяет этот.
    ident = await save_gmail_refresh_token(email, encrypt(refresh), can_mark=MODIFY in rights,
                                           generation=granted.generation + 1)
    if ident is None:
        return GmailOAuthOutcome("superseded")
    log.info("Gmail re-auth OK: account %s", ident)
    await remember_grant(email, "gmail")
    return GmailOAuthOutcome("connected", mask_address(email))
