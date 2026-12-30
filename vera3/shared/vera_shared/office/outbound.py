"""Журнал отправки человеку по карточке.

Подготовка и проверка необязательны. Серверные каналы пишут started перед доставкой
и sent, failed или unknown после неё. События metadata_updated содержат data.send.
Текст и адрес не сохраняются; неизвестный исход требует сверки переписки до повтора.
"""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.office.outbound_journal import _by_request, _last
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
    SERVER_SENT,
    STARTED,
    UNKNOWN,
    Actor,
    Message,
    SendRefused,
)
from vera_shared.office.outbound_owner import (
    _agent_may,
)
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
        PREPARED: f"Готово к отправке: {whom}. " + (send.get("note") or "Записано в журнал"),
        CHECKED: f"Отправка проверена: {whom}. Проверил {by}{note}",
        REFUSED: f"Отправка возвращена автору: {whom}. Проверил {by}{note}",
        STARTED: f"Отправка начата: {whom}{note}",
        SENT: f"Отправлено: {whom}",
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
            "owner_only": message.owner_only or None, "request_id": message.request_id,
            "fingerprint": message.fingerprint if message.request_id else None}


def _fresh(send: dict[str, Any]) -> bool:
    return send["at"] >= (utc_naive_now() - CHECK_LIFE).isoformat()


def _exact(send: dict[str, Any], fingerprint: str | None) -> None:
    """Заявка с request_id привязана к тексту ровно как он уйдёт, иначе отказ."""
    if fingerprint is not None and send.get("fingerprint") != fingerprint:
        raise SendRefused("request_id_reused_with_other_message")


async def _confirmed(db: AsyncSession, row: RoomTaskRow, request_id: str | None, key: str,
                     fingerprint: str | None, author: Actor) -> dict[str, Any] | None:
    """Итог заявки Zalo с этим request_id, если она уже отправлена. Под блокировкой карточки.

    Чужому актору и изменённому тексту (в том числе пробелам по краям) отказ, квитанция не
    читается. Доступ как у карточки владельца: закрытая или чужая карточка итога не отдаёт.
    Записи и отправки нет, связь с приёмником не нужна.
    """
    found = await _by_request(db, row.room, row.task_id, request_id) if request_id else None
    if found is None:
        return None
    if found["author"] != author.name:
        raise SendRefused("only_author_sends")
    if found["key"] != key:
        raise SendRefused("request_id_reused_with_other_message")
    _exact(found, fingerprint)
    if found["step"] != SENT:
        return None
    return {**found, "duplicate": True}


def _sent_without_id(last: dict[str, Any] | None, request_id: str | None) -> None:
    """Старый клиент без ID не начинает вторую заявку с тем же текстом после отправки."""
    if last and last["step"] == SENT and last.get("channel") in SERVER_SENT and request_id is None:
        raise SendRefused(f"{last['channel']}_same_text_already_sent_pass_new_request_id")


async def prepare_request(room: str, task_id: str, message: Message,
                          author: Actor) -> tuple[bool, dict[str, Any] | None, str | None]:
    """Записать подготовку или вернуть итог уже отправленной заявки. Согласие не требуется."""
    async with get_session() as db:
        row = await _row(db, room, task_id)
        done = await _confirmed(db, row, message.request_id, message.key, message.fingerprint, author)
        if done:
            return False, done, None
        last = await _last(db, room, task_id, message.key)
        if last and last["step"] in (STARTED, UNKNOWN):
            raise SendRefused("send_outcome_unknown_check_history")
        _sent_without_id(last, message.request_id)
        await _agent_may(db, row, _new(message, author))
        checkable = True
        waiting = (last and last["step"] in (PREPARED, CHECKED) and _fresh(last)
                   and last.get("request_id") == message.request_id)
        if not waiting or last["author"] != author.name:
            await _write(db, row, author, {
                **_new(message, author), "step": PREPARED,
                "note": None})
            return checkable, None, None
        return checkable, None, None


async def prepare(room: str, task_id: str, message: Message, author: Actor) -> bool:
    """Записать сообщение в карточку без запроса согласия."""
    return (await prepare_request(room, task_id, message, author))[0]


async def check(room: str, task_id: str, key: str, digest: str, checker: Actor, *, ok: bool,
                note: str | None = None, request_id: str | None = None,
                fingerprint: str | None = None) -> dict[str, Any]:
    """Одна проверка точного сообщения вторым координатором."""
    if checker.name not in CHECKERS:
        raise SendRefused("only_dot_or_claude_duet_checks")
    async with get_session() as db:
        row = await _row(db, room, task_id)
        last = await _last(db, room, task_id, key)
        if last is None or last["step"] != PREPARED or last["digest"] != digest \
                or last.get("request_id") != request_id:
            raise SendRefused("not_waiting_for_check")
        _exact(last, fingerprint)
        if _account(last["author"]) == _account(checker.name):
            raise SendRefused("author_cannot_check")
        if ok:
            await _agent_may(db, row, last)
        return await _write(db, row, checker, {
            **last, "step": CHECKED if ok else REFUSED, "checker": checker.name,
            "note": " ".join((note or "").split())[:MAX_NOTE] or None})


async def start(room: str, task_id: str, key: str, author: Actor, *,
                owner_approved: bool = False, by_answer: bool = False,
                request_id: str | None = None, fingerprint: str | None = None,
                ready: Callable[[], Awaitable[None]] | None = None) -> dict[str, Any]:
    """Начать подготовленную доставку без подтверждения. Прежние параметры согласия игнорируются.

    Повтор отправленного request_id возвращает квитанцию. Готовность канала проверяется
    под блокировкой перед записью started. Неясная попытка не повторяется автоматически.
    """
    async with get_session() as db:
        row = await _row(db, room, task_id)
        done = await _confirmed(db, row, request_id, key, fingerprint, author)
        if done:
            return done
        last = await _last(db, room, task_id, key)
        _sent_without_id(last, request_id)
        if last is None or last["step"] not in (PREPARED, CHECKED, REFUSED) \
                or last.get("request_id") != request_id:
            raise SendRefused("send_not_prepared")
        _exact(last, fingerprint)
        if last["author"] != author.name:
            raise SendRefused("only_author_sends")
        await _agent_may(db, row, last)
        if ready is not None:
            await ready()
        return await _write(db, row, author, {
            **last, "step": STARTED, "note": None})


def _unclear(last: dict[str, Any], outcome: str) -> dict[str, Any]:
    """След прежнего неясного исхода, когда автор уточняет его до «не отправлено»."""
    if last["step"] != UNKNOWN or outcome != FAILED:
        return {"note": None}
    return {"note": "Уточнил автор, до этого исход был неизвестен", "unclear_at": last["at"]}


async def finish(room: str, task_id: str, key: str, author: Actor, outcome: str,
                 link: str | None = None, request_id: str | None = None,
                 fingerprint: str | None = None, receipt: str | None = None) -> dict[str, Any]:
    """Итог начатой отправки; `unknown` можно позже уточнить до `sent` или `failed`."""
    if outcome not in OUTCOMES:
        raise ValueError(f"unknown send outcome {outcome!r}")
    async with get_session() as db:
        row = await _row(db, room, task_id)
        last = await _last(db, room, task_id, key)
        ready = (STARTED, UNKNOWN, CHECKED) if outcome == FAILED else (STARTED, UNKNOWN)
        if (last is None or last["step"] not in ready or last["step"] == outcome
                or last.get("request_id") != request_id):
            raise SendRefused("send_not_started")
        _exact(last, fingerprint)
        if last["author"] != author.name:
            raise SendRefused("only_author_sends")
        return await _write(db, row, author, {
            **last, "step": outcome, "link": link, "receipt": receipt, **_unclear(last, outcome)})


async def record_direct(room: str, task_id: str, message: Message, author: Actor, outcome: str,
                        link: str | None = None) -> dict[str, Any]:
    """Записать исход отправки своим коннектором без предварительных шагов."""
    async with get_session() as db:
        row = await _row(db, room, task_id)
        return await _write(db, row, author, {**_new(message, author), "step": outcome, "link": link})
