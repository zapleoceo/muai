"""Telegram account routing. The configured userbot keeps its old row and event namespace."""
from __future__ import annotations

import hashlib
import os
import re
import secrets
from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import timedelta

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.crypto import encrypt
from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_sources import TelegramSessionRow as Session
from vera_shared.timeutil import utc_naive_now

_KIND = "telegram_account"
SLOT = r"^(primary|[a-f0-9]{16})$"


def _digits(value: str) -> str:
    return re.sub(r"[\s()+-]", "", value)


def _revision(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()[:24]


def telegram_account(slot: str) -> str:
    if not re.fullmatch(SLOT, slot):
        raise ValueError("invalid slot")
    return "userbot" if slot == "primary" else "tg:" + slot


@dataclass(frozen=True)
class TelegramSlot:
    id: str
    name: str
    state: str
    active: bool
    revision: str
    row_id: int
    encrypted: str = field(repr=False)

    def public(self) -> dict:
        return {"id": self.id, "name": self.name, "state": self.state, "active": self.active,
                **({"revision": self.revision} if self.active else {})}


async def _rows(db, *, lock=False):
    stmt = select(Session).order_by(Session.id)
    if lock:
        stmt = stmt.with_for_update()
    rows = list(await db.scalars(stmt))
    profiles = {p.id: p for p in await db.scalars(select(Item).where(Item.kind == _KIND))}
    configured = _digits(os.getenv("TELEGRAM_PHONE", ""))
    primary = next((r for r in rows if r.phone == os.getenv("TELEGRAM_PHONE")), None)
    if primary is None and configured:
        primary = next((r for r in rows if _digits(r.phone) == configured), None)
    for row in rows:
        doc = profiles.get(str(row.id))
        # Never activate other historic credentials just because they exist in the database.
        if doc is not None:
            yield row, doc.body
        elif row is primary:
            yield row, {"id": "primary", "name": "Основной"}


async def telegram_slots(session: AsyncSession | None = None) -> list[TelegramSlot]:
    """`session` — прочитать в уже открытой транзакции."""
    result = []
    async with nullcontext(session) if session else get_session() as db:
        async for row, profile in _rows(db):
            state = "inactive"
            if row.is_active:
                state = "connecting"
                if row.last_polled_at:
                    fresh = row.last_polled_at > utc_naive_now() - timedelta(seconds=90)
                    state = "connected" if fresh else "disconnected"
                elif profile.get("error"):
                    state = "error"
            result.append(TelegramSlot(profile["id"], profile["name"], state, row.is_active,
                                       _revision(row.session_string_enc), row.id, row.session_string_enc))
    return sorted(result, key=lambda a: a.id != "primary")


def _target(rows, phone: str, slot: str, name: str) -> tuple:
    number = _digits(phone)
    if not re.fullmatch(r"[0-9]{6,15}", number):
        raise ValueError("Проверьте номер телефона")
    configured = _digits(os.getenv("TELEGRAM_PHONE", ""))
    if slot == "new":
        if not name or not re.fullmatch(r"[\w .-]{1,40}", name) or sum(c.isdigit() for c in name) > 4:
            raise ValueError("Укажите короткое имя без номера телефона")
        if number == configured or any(_digits(r.phone) == number for r, _ in rows):
            raise ValueError("Этот номер уже есть. Откройте его строку для повторного входа")
        if name.casefold() == "основной" or any(p["name"].casefold() == name.casefold() for _, p in rows):
            raise ValueError("Выберите другое имя")
        return None, {"id": secrets.token_hex(8), "name": name}
    for row, profile in rows:
        if profile["id"] == slot and _digits(row.phone) == number:
            return row, profile
    if slot == "primary" and number == configured and not any(p["id"] == slot for _, p in rows):
        return None, {"id": "primary", "name": "Основной"}
    raise ValueError("Номер не соответствует выбранному аккаунту")


async def check_telegram_target(phone: str, slot: str, name: str) -> str:
    async with get_session() as db:
        rows = [pair async for pair in _rows(db)]
        row, _ = _target(rows, phone, slot, name)
        return _revision(row.session_string_enc) if row else ""


async def save_telegram_slot(phone: str, slot: str, name: str, revision: str, uid: int, session: str) -> None:
    """Recheck under lock after Telegram verifies the supplied code and optional password."""
    identity = hashlib.sha256(str(uid).encode()).hexdigest()
    try:
        async with get_session() as db:
            rows = [pair async for pair in _rows(db, lock=True)]
            row, profile = _target(rows, phone, slot, name)
            if revision != (_revision(row.session_string_enc) if row else ""):
                raise ValueError("Подключение изменилось. Обновите список")
            if profile.get("identity", identity) != identity or any(
                p.get("identity") == identity and r is not row for r, p in rows
            ):
                raise ValueError("Проверьте выбранный аккаунт")
            if row is None:
                row = Session(phone=os.environ["TELEGRAM_PHONE"] if slot == "primary" else "+" + _digits(phone))
                db.add(row)
            row.session_string_enc = encrypt(session)
            row.last_polled_at = None
            row.is_active = True
            await db.flush()
            await db.merge(Item(kind=_KIND, id=str(row.id), body={**profile, "identity": identity, "error": False}))
    except IntegrityError:
        raise ValueError("Аккаунт уже зарегистрирован") from None


async def revoke_telegram_slot(slot: str, revision: str) -> bool:
    async with get_session() as db:
        async for row, profile in _rows(db, lock=True):
            if profile["id"] == slot and row.is_active and _revision(row.session_string_enc) == revision:
                row.is_active = False
                row.session_string_enc = ""
                row.last_polled_at = None
                return True
    return False


async def telegram_active(slot: TelegramSlot) -> bool:
    async with get_session() as db:
        return bool(await db.scalar(select(Session.is_active).where(
            Session.id == slot.row_id, Session.session_string_enc == slot.encrypted)))


async def telegram_pulse(slot: TelegramSlot, ok: bool) -> None:
    async with get_session() as db:
        result = await db.execute(update(Session).where(
            Session.id == slot.row_id, Session.session_string_enc == slot.encrypted, Session.is_active.is_(True)
        ).values(last_polled_at=utc_naive_now() if ok else None))
        if not ok and result.rowcount:
            doc = await db.get(Item, (_KIND, str(slot.row_id)))
            body = doc.body if doc else {"id": slot.id, "name": slot.name}
            await db.merge(Item(kind=_KIND, id=str(slot.row_id), body={**body, "error": True}))


async def foreign_accounts(ids: list[str]) -> bool:
    """Whether some connected account has a Telegram id that is not among these, or no saved id at all."""
    known = {hashlib.sha256(ident.encode()).hexdigest() for ident in ids}
    async with get_session() as db:
        bodies = await db.scalars(select(Item.body).where(Item.kind == _KIND))
        return any(body.get("identity") not in known for body in bodies)
