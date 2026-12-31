"""Исходящие владельцу: одна запись на постоянный ключ, пока Telegram не подтвердит доставку.

Записи лежат в `console_studio_items` рядом с квитанциями вопросов Офиса, отдельной таблицы нет.
Запись создаётся в одной транзакции с тем, о чём она сообщает: перезапуск её не теряет и не повторяет.

pending → sending → sent | rejected (точный отказ, повтор по времени) | unknown (исход неясен: сверка
с чатом, затем один повтор с пометкой, а тревога раз в час) | failed (сутки отказов; тревога повторяется и дальше)
| dropped (повторы больше не нужны).
"""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from hashlib import sha256
from typing import Any

from sqlalchemy import and_, case, delete, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.owner_mail.policy import OUTCOMES, Outcome, Topic, digest_time
from vera_shared.telegram_send import classify_send_error
from vera_shared.voice_help.chat_echo import times_shown, visible_text
from vera_shared.voice_help.send_policy import (
    CLAIM_TIMEOUT,
    MAX_RESULT_AGE,
    REPEAT_AFTER,
    REPEAT_NOTE,
    retry_delay,
    stamp,
)

KIND = "owner_mail"
KEEP = timedelta(days=90)
UNCONFIRMED_AFTER = timedelta(days=1)  # не подтверждённое за сутки видно в Пульте, сколько бы ни шли повторы
ALARM_EVERY = timedelta(hours=1)  # редкий дубль тревоги лучше её потери
_TEXT = ("html", "plain")
_WAITING = ("pending", "rejected", "unknown")


@dataclass(frozen=True)
class Mail:
    key: str
    html: str
    plain: str
    reply_to: int | None = None  # номер сообщения, на которое это отвечает
    edit_id: int | None = None


@dataclass(frozen=True)
class Letter:
    """Готовое сообщение для тех, кто пишет его вместе со своей записью."""
    key: str
    topic: Topic
    html: str


async def post_all(db: AsyncSession, letters: Iterable[Letter], now: datetime) -> None:
    for letter in letters:
        await post(db, letter.key, letter.topic, letter.html, now)


async def post(db: AsyncSession, key: str, topic: Topic, html: str, now: datetime, *,
               plain: str | None = None, task_id: str | None = None,
               reply_key: str | None = None, edit_id: int | None = None,
               original_id: int | None = None) -> bool:
    """Записать в транзакции вызывающего. False: сообщение с этим ключом уже есть."""
    if OUTCOMES[topic] is Outcome.SILENT:
        return False
    insert = pg_insert if db.get_bind().dialect.name == "postgresql" else sqlite_insert
    made = await db.scalar(insert(Item).values(kind=KIND, id=key, body={
        "state": "pending", "topic": topic.value, "html": html, "plain": plain or visible_text(html),
        "task_id": task_id, "at": now.isoformat(), "attempts": 0,
        **({"reply_key": reply_key} if reply_key else {}),
        **({"edit_id": edit_id, "original_id": original_id} if edit_id else {}),
    }).on_conflict_do_nothing(index_elements=["kind", "id"]).returning(Item.id))
    return made is not None


async def posted(key: str) -> bool:
    async with get_session() as db:
        return await db.get(Item, (KIND, key)) is not None


async def claim(now: datetime) -> Mail | None:
    """Отметить отправку до обращения к Telegram. Неотложное идёт первым, сводка и её повтор только в свои часы."""
    body = Item.body
    topic, state = body["topic"].as_string(), body["state"].as_string()
    async with get_session() as db:
        item = await db.scalar(select(Item).where(
            Item.kind == KIND,
            topic.not_in([each.value for each, result in OUTCOMES.items() if result is Outcome.SILENT
                          or (result is Outcome.DIGEST and not digest_time(now))]),
            or_(state == "pending",
                and_(state == "rejected", body["retry_at"].as_string() <= now.isoformat())),
        ).order_by(case((topic.in_([each.value for each in Topic if OUTCOMES[each] is Outcome.FIRST]), 0), else_=1),
                   body["at"].as_string(), Item.id).limit(1).with_for_update(skip_locked=True))
        if item is None:
            return None
        note = REPEAT_NOTE if item.body.get("repeated") and not item.body.get("edit_id") else ""
        item.body = {**item.body, "state": "sending", "claimed_at": now.isoformat(),
                     "attempts": item.body["attempts"] + 1}
        first = await db.get(Item, (KIND, item.body["reply_key"])) if item.body.get("reply_key") else None
        return Mail(item.id, note + item.body["html"], note + item.body["plain"],
                    first.body.get("message_id") if first else item.body.get("original_id"), item.body.get("edit_id"))


def _print(body: dict[str, Any]) -> str:
    return sha256(visible_text(body["html"]).encode()).hexdigest()


def _closed(body: dict[str, Any], state: str, now: datetime, **facts: Any) -> dict[str, Any]:
    """Итог без текста: он больше не нужен, остаётся отпечаток."""
    return {**{k: v for k, v in body.items() if k not in (*_TEXT, "retry_at", "repeat_at")},
            "state": state, "print": _print(body), "closed_at": now.isoformat(), **facts}


async def _shown(db: AsyncSession, item: Item, since: datetime) -> bool:
    """Есть ли в чате это сообщение, а не такое же другое.

    Номера сообщений у бота и у владельца разные, поэтому сравнивается количество: одинаковых в чате должно быть
    больше, чем попыток у уже доставленных с тем же текстом. Ошибка здесь даёт лишний повтор, а не потерю."""
    body = Item.body
    others = await db.scalars(select(body["attempts"].as_integer()).where(
        Item.kind == KIND, Item.id != item.id, body["state"].as_string().in_(("sent", "dropped")),
        body["print"].as_string() == _print(item.body),
        body["closed_at"].as_string() >= (since - CLAIM_TIMEOUT).isoformat()))
    texts = (visible_text(item.body["html"]), item.body["plain"])
    return await times_shown(since, *texts, *(REPEAT_NOTE + each for each in texts)) > sum(others)


async def settle(key: str, receipt: int | None, error: Exception | None, now: datetime) -> None:
    async with get_session() as db:
        item = await db.get(Item, (KIND, key), with_for_update=True)
        if item is None or item.body["state"] != "sending":
            return
        body = item.body
        if type(receipt) is int and receipt > 0:
            item.body = _closed(body, "sent", now, message_id=receipt)
        elif error is None or classify_send_error(error) != "error":
            wait = ALARM_EVERY if body["topic"] == Topic.ALARM and body.get("repeated") else REPEAT_AFTER
            item.body = {**body, "state": "unknown", "repeat_at": (now + wait).isoformat()}
        elif body["topic"] != Topic.ALARM and now - (stamp(body["at"]) or now) > MAX_RESULT_AGE:
            item.body = _closed(body, "failed", now, reason=f"Telegram отказывал сутки: {type(error).__name__}")
        else:
            retry = now + retry_delay(error, body["attempts"])
            item.body = {**body, "state": "rejected", "retry_at": retry.isoformat()}


async def settle_unclear(now: datetime) -> None:
    """Отправки без исхода: дошедшие закрыть по чату, остальные вернуть в очередь с пометкой: один раз, тревогу раз в час."""
    body = Item.body
    state = body["state"].as_string()
    async with get_session() as db:
        rows = await db.scalars(select(Item).where(Item.kind == KIND, or_(
            and_(state == "sending", body["claimed_at"].as_string() <= (now - CLAIM_TIMEOUT).isoformat()),
            and_(state == "unknown", body["repeat_at"].as_string() <= now.isoformat()),
        )).with_for_update(skip_locked=True))
        for item in rows.all():
            claimed = stamp(item.body["claimed_at"]) or now
            if item.body["topic"] == Topic.CLOSURE:
                item.body = _closed(item.body, "dropped", now, reason="Сводки закрытий выключены")
                continue
            alarm = item.body["topic"] == Topic.ALARM
            # A late echo of any earlier attempt also ends the repeats of an alarm.
            since = (stamp(item.body["at"]) or claimed) if alarm else claimed
            if item.body.get("edit_id") and now - (stamp(item.body["at"]) or claimed) <= MAX_RESULT_AGE:
                # Reapplying identical text to the same message is idempotent.
                item.body = {**item.body, "state": "pending"}
            elif await _shown(db, item, since):
                item.body = _closed(item.body, "sent", now)
            elif not alarm and (item.body.get("repeated") or now - claimed > MAX_RESULT_AGE):
                item.body = _closed(item.body, "unknown", now, reason="Telegram не подтвердил доставку")
            else:
                item.body = {**item.body, "state": "pending", "repeated": True}


async def unsent(topic: Topic) -> dict[str, bool]:
    """Ключи ждущих отправки или повтора → был ли неясный исход, который чат не подтвердил."""
    body = Item.body
    async with get_session() as db:
        rows = await db.execute(select(Item.id, Item.body).where(
            Item.kind == KIND, body["topic"].as_string() == topic.value,
            body["state"].as_string().in_(_WAITING)))
        return {key: bool(saved.get("repeated")) for key, saved in rows}


async def drop(key: str, now: datetime, reason: str) -> None:
    async with get_session() as db:
        item = await db.get(Item, (KIND, key), with_for_update=True)
        if item is not None and item.body["state"] in _WAITING and "html" in item.body:
            item.body = _closed(item.body, "dropped", now, reason=reason)


async def undelivered(topic: Topic, now: datetime) -> dict[str, bool]:
    """Доставка не подтверждена дольше суток или повторов больше не будет. → могло ли сообщение всё же дойти."""
    body = Item.body
    async with get_session() as db:
        rows = await db.execute(select(Item.id, Item.body).where(
            Item.kind == KIND, body["topic"].as_string() == topic.value, body["state"].as_string() != "sent",
            or_(body["state"].as_string() == "dropped",
                body["at"].as_string() <= (now - UNCONFIRMED_AFTER).isoformat())).order_by(Item.id))
        return {key: saved["state"] == "unknown" or bool(saved.get("repeated")) for key, saved in rows}


async def by_message(db: AsyncSession, message_id: int) -> tuple[str, dict[str, Any]] | None:
    """Ключ и запись сообщения, на которое ответил владелец."""
    item = await db.scalar(select(Item).where(
        Item.kind == KIND, Item.body["message_id"].as_integer() == message_id).limit(1))
    return (item.id, item.body) if item else None


async def forget_old(now: datetime) -> None:
    async with get_session() as db:
        await db.execute(delete(Item).where(
            Item.kind == KIND, Item.body["state"].as_string().in_(("sent", "failed", "unknown", "dropped")),
            Item.body["at"].as_string() < (now - KEEP).isoformat()))
