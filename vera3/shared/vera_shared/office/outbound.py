"""Отправка человеку от имени владельца: проверка DOT или Claude Duet и журнал в карточке.

Порядок шагов одного сообщения: prepared → checked | refused → started → sent | failed | unknown.
Каждый шаг — событие карточки вида `metadata_updated` с `data.send` (новый вид потребовал бы
миграции). Проверка привязана к хэшу получателя и текста и расходуется одним `started`.
Текста сообщения и адреса в событиях нет. После `unknown` повтора нет, пока не выяснен исход.

Здесь только шаги отправки. Данные сообщения — `outbound_message.py`, чтение журнала —
`outbound_journal.py`, допуск и слова владельца — `outbound_owner.py`.
"""
from __future__ import annotations

import secrets
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.office.outbound_journal import _last
from vera_shared.office.outbound_message import (
    CHANNELS,
    CHECK_LIFE,
    CHECKED,
    CHECKERS,
    DOT,
    FAILED,
    KIND,
    MAX_LABEL,
    MAX_NOTE,
    OUTCOMES,
    PREPARED,
    REFUSED,
    SENT,
    STARTED,
    UNKNOWN,
    Actor,
    Message,
    SendRefused,
)
from vera_shared.office.outbound_owner import _agent_may, _one_at_a_time, _owner_said_yes
from vera_shared.room.source_kind import AGENT
from vera_shared.room.task_errors import TaskNotFound
from vera_shared.room.task_events import record_event
from vera_shared.room.task_store import _locked
from vera_shared.timeutil import utc_naive_now


def _account(name: str) -> str:
    """DOT работает под двумя учётками, для независимости проверки это одна."""
    agent = name.removeprefix("hub/").partition("/")[0]
    return DOT if agent == "codex" else agent


def _text(send: dict[str, Any]) -> str:
    whom = f"{send['to']}, {CHANNELS[send['channel']]}"
    note = f". {send['note']}" if send.get("note") else ""
    by = send.get("checker")
    return {
        PREPARED: f"Готово к отправке: {whom}. " + (send.get("note") or "Нужна проверка DOT или Дуэта"),
        CHECKED: f"Отправка проверена: {whom}. Проверил {by}{note}",
        REFUSED: f"Отправка возвращена автору: {whom}. Проверил {by}{note}",
        STARTED: f"Отправка начата: {whom}{note}",
        SENT: f"Отправлено: {whom}" + (f". {send['link']}" if send.get("link") else ""),
        FAILED: f"Не отправлено: {whom}{note}",
        UNKNOWN: f"Исход отправки неизвестен: {whom}. Не повторять, проверить переписку",
    }[send["step"]]


async def _row(db: AsyncSession, room: str, task_id: str) -> RoomTaskRow:
    row = await _locked(db, room, task_id)
    if row is None:
        raise TaskNotFound(room, task_id)
    return row


async def _write(db: AsyncSession, row: RoomTaskRow, actor: Actor, send: dict[str, Any]) -> dict[str, Any]:
    send = {k: v for k, v in send.items() if v is not None}
    send["at"] = utc_naive_now().isoformat()
    await record_event(db, room=row.room, task_id=row.task_id, kind=KIND, agent=actor.agent,
                       session=actor.session, text=_text(send), data={"send": send}, source_kind=AGENT)
    return send


def _new(message: Message, author: Actor) -> dict[str, Any]:
    return {"key": message.key, "digest": message.digest, "channel": message.channel,
            "to": " ".join(message.to.split())[:MAX_LABEL] or "получатель", "author": author.name,
            "owner_only": message.owner_only or None}


def _fresh(send: dict[str, Any]) -> bool:
    return send["at"] >= (utc_naive_now() - CHECK_LIFE).isoformat()


async def prepare(room: str, task_id: str, message: Message, author: Actor) -> bool:
    """Записать сообщение в карточку. True — хватит проверки, False — нужно «да» владельца."""
    async with get_session() as db:
        row = await _row(db, room, task_id)
        last = await _last(db, room, task_id, message.key)
        if last and last["step"] in (STARTED, UNKNOWN):
            raise SendRefused("send_outcome_unknown_check_history")
        try:
            await _agent_may(db, row, _new(message, author))
            checkable = True
        except SendRefused:
            checkable = False
        waiting = last and last["step"] in (PREPARED, CHECKED) and _fresh(last)
        if not waiting or last["author"] != author.name:
            await _write(db, row, author, {
                **_new(message, author), "step": PREPARED, "code": secrets.token_hex(4),
                "note": None if checkable else "Нужно подтверждение владельца"})
        return checkable


async def check(room: str, task_id: str, key: str, digest: str, checker: Actor, *, ok: bool,
                note: str | None = None) -> dict[str, Any]:
    """Одна проверка точного сообщения вторым координатором."""
    if checker.name not in CHECKERS:
        raise SendRefused("only_dot_or_claude_duet_checks")
    async with get_session() as db:
        row = await _row(db, room, task_id)
        last = await _last(db, room, task_id, key)
        if last is None or last["step"] != PREPARED or last["digest"] != digest:
            raise SendRefused("not_waiting_for_check")
        if _account(last["author"]) == _account(checker.name):
            raise SendRefused("author_cannot_check")
        if ok:
            await _agent_may(db, row, last)
        return await _write(db, row, checker, {
            **last, "step": CHECKED if ok else REFUSED, "checker": checker.name,
            "note": " ".join((note or "").split())[:MAX_NOTE] or None})


async def start(room: str, task_id: str, key: str, author: Actor, *,
                owner_approved: bool = False, by_answer: bool = False) -> dict[str, Any]:
    """Израсходовать проверку прямо перед отправкой.

    `owner_approved` — владелец нажал кнопку в боте, это знает сервер. `by_answer` — его «да»
    ищется среди ответов в карточке, словам автора веры нет.
    """
    async with get_session() as db:
        row = await _row(db, room, task_id)
        last = await _last(db, room, task_id, key)
        if last is None or last["step"] != (PREPARED if owner_approved or by_answer else CHECKED):
            raise SendRefused("check_required")
        if last["author"] != author.name:
            raise SendRefused("only_author_sends")
        if by_answer and not await _owner_said_yes(db, row, last):
            raise SendRefused("owner_answer_not_found")
        approved = owner_approved or by_answer
        if not approved:
            if not _fresh(last):
                raise SendRefused("check_expired_prepare_again")
            await _agent_may(db, row, last)
        else:
            await _one_at_a_time(db, last["digest"])
        return await _write(db, row, author, {
            **last, "step": STARTED, "note": "Подтвердил владелец" if approved else None})


def _unclear(last: dict[str, Any], outcome: str) -> dict[str, Any]:
    """След прежнего неясного исхода, когда автор уточняет его до «не отправлено»."""
    if last["step"] != UNKNOWN or outcome != FAILED:
        return {"note": None}
    return {"note": "Уточнил автор, до этого исход был неизвестен", "unclear_at": last["at"]}


async def finish(room: str, task_id: str, key: str, author: Actor, outcome: str,
                 link: str | None = None) -> dict[str, Any]:
    """Итог начатой отправки; `unknown` можно позже уточнить до `sent` или `failed`."""
    if outcome not in OUTCOMES:
        raise ValueError(f"unknown send outcome {outcome!r}")
    async with get_session() as db:
        row = await _row(db, room, task_id)
        last = await _last(db, room, task_id, key)
        ready = (STARTED, UNKNOWN, CHECKED) if outcome == FAILED else (STARTED, UNKNOWN)
        if last is None or last["step"] not in ready or last["step"] == outcome:
            raise SendRefused("send_not_started")
        if last["author"] != author.name:
            raise SendRefused("only_author_sends")
        return await _write(db, row, author, {
            **last, "step": outcome, "link": link, **_unclear(last, outcome)})


async def record_direct(room: str, task_id: str, message: Message, author: Actor, outcome: str,
                        link: str | None = None) -> dict[str, Any]:
    """Журнал отправки по отдельному разрешению владельца (`telegram:send.direct`), без проверки."""
    async with get_session() as db:
        row = await _row(db, room, task_id)
        return await _write(db, row, author, {**_new(message, author), "step": outcome, "link": link})
