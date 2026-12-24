"""SQL переподключения Gmail: новый refresh-токен ящика, его право и список ящиков для пульта."""
from __future__ import annotations

import hashlib

from sqlalchemy import func, select
from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleSecretRow
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_sources import GmailAccountRow
from vera_shared.hub.google_calendar import personal_calendar_account

CONSENT = "gmail_consent"  # console_secrets: только счётчик начатых входов, значения там нет
_KIND = "gmail_grant"  # id — строка gmail_accounts, body.token — отпечаток токена с правом modify


def _print(refresh_enc: str) -> str:
    return hashlib.sha256(refresh_enc.encode()).hexdigest()[:24]


def mask_address(email: str) -> str:
    """Владелец узнаёт свой ящик, полного адреса в ответе пульта нет."""
    local, at, domain = email.partition("@")
    return f"{local[:2]}…{local[-1:]}{at}{domain}"


async def load_gmail_mailbox(mailbox: int) -> GmailAccountRow | None:
    async with get_session() as s:
        return await s.get(GmailAccountRow, mailbox)


async def save_gmail_refresh_token(email: str, refresh_enc: str, *, can_mark: bool,
                                   generation: int) -> int | None:
    """Токен и его право меняются вместе, ящик снова активен. None — принят более поздний вход."""
    async with get_session() as s:
        current = await s.scalar(select(ConsoleSecretRow.generation).where(
            ConsoleSecretRow.name == CONSENT).with_for_update())
        if (current or 0) != generation:
            return None
        row = await s.scalar(select(GmailAccountRow).where(
            func.lower(GmailAccountRow.email) == email.lower()).with_for_update())
        if row is None:
            row = GmailAccountRow(email=email)
            s.add(row)
        elif row.needs_reauth or not row.is_active:
            row.last_polled_at = None  # перепрокачать новые письма; живой ящик идёт со своего курсора
        row.refresh_token_enc = refresh_enc
        row.is_active, row.needs_reauth, row.last_error = True, False, None
        await s.flush()
        await s.merge(Item(kind=_KIND, id=str(row.id),
                           body={"token": _print(refresh_enc) if can_mark else None}))
        return row.id


async def list_gmail_mailboxes() -> list[dict]:
    """Строки ящиков для «Коннекторов»: без полного адреса, токена и текста ошибки."""
    async with get_session() as s:
        rows = list(await s.scalars(select(GmailAccountRow).order_by(GmailAccountRow.id)))
        grants = {g.id: g.body.get("token") for g in await s.scalars(
            select(Item).where(Item.kind == _KIND))}
    result = []
    for row in rows:
        usable = row.is_active and not row.needs_reauth
        personal = await personal_calendar_account(row.email)
        result.append({
            "id": row.id, "name": mask_address(row.email), "work": not personal,
            "state": "connected" if usable else "expired" if row.is_active else "inactive",
            "can_mark": grants.get(str(row.id)) == _print(row.refresh_token_enc),
            # Рабочему ящику новый вход нужен, только если старый доступ больше не действует.
            "reconnect": personal or not usable})
    return result
