"""Отправка человеку от имени владельца: проверка DOT или Claude Duet и журнал в карточке.

Порядок шагов одного сообщения: prepared → checked | refused → started → sent | failed | unknown.
Каждый шаг — событие карточки вида `metadata_updated` с `data.send` (новый вид потребовал бы
миграции). Проверка привязана к хэшу получателя и текста и расходуется одним `started`.
Текста сообщения и адреса в событиях нет. После `unknown` повтора нет, пока не выяснен исход.
"""
from __future__ import annotations

import hashlib
import json
import re
import secrets
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskAnswerRow as Answer
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskQuestionRow as Question
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.office.intake_common import CLOSED
from vera_shared.office.owner_task import OWNER, owner_words
from vera_shared.room.source_kind import AGENT
from vera_shared.room.task_errors import TaskNotFound
from vera_shared.room.task_events import record_event
from vera_shared.room.task_store import _locked
from vera_shared.timeutil import utc_naive_now

KIND = "metadata_updated"
DUET, DOT = "claude-duet", "dot"
CHECKERS = (DUET, DOT)
CHECK_LIFE = timedelta(hours=24)
PREPARED, CHECKED, REFUSED, STARTED = "prepared", "checked", "refused", "started"
SENT, FAILED, UNKNOWN = "sent", "failed", "unknown"
OUTCOMES = (SENT, FAILED, UNKNOWN)
MAX_LABEL, MAX_NOTE = 60, 300
_YES = frozenset({"да", "ок", "ok", "отправляй", "отправь", "отправляйте", "подтверждаю", "согласен", "можно"})
CHANNELS = {"telegram": "Telegram", "zalo": "Zalo", "email": "почта", "calendar": "календарь", "other": "другой канал"}


class SendRefused(RuntimeError):
    """Шаг отправки не принят; текст — код причины без содержания сообщения."""


@dataclass(frozen=True)
class Actor:
    """Учётка dot общая у нескольких исполнителей: проверяет только сессия DOT.

    Имя сессии исполнитель выбирает сам, поэтому письмо с учёток dot и codex DOT не проверяет.
    """
    agent: str
    session: str | None = None

    @property
    def name(self) -> str:
        if self.agent == DUET:
            return DUET
        if (self.session or "").casefold() == DOT and self.agent in ("dot", "codex"):
            return DOT
        return f"{self.agent}/{self.session or '-'}"


def _account(name: str) -> str:
    """DOT работает под двумя учётками, для независимости проверки это одна."""
    agent = name.removeprefix("hub/").partition("/")[0]
    return DOT if agent == "codex" else agent


@dataclass(frozen=True)
class Message:
    """Ключ сообщения в карточке, хэш получателя и текста, канал и короткое имя получателя."""
    key: str
    digest: str
    channel: str
    to: str
    owner_only: bool = False  # проверки агента мало: бот, обход хаба, деньги или доступы


@dataclass(frozen=True)
class Card:
    room: str
    task_id: str
    send: dict[str, Any]


def coordinator(agent: str) -> Actor:
    """DOT или Claude Duet, за которого поручился MCP-хаб."""
    return Actor(agent, "DOT" if agent == DOT else None)


def message_digest(channel: str, recipient: str, text: str) -> str:
    """Одинаков во всех карточках: иначе повтор под другой карточкой не виден."""
    raw = json.dumps([channel, recipient.strip().casefold(), text.strip()],
                     ensure_ascii=False)
    return hashlib.sha256(raw.encode()).hexdigest()


def telegram_link(chat_id: int, message_id: int | None) -> str | None:
    """Постоянная ссылка есть только у каналов и супергрупп."""
    if message_id is None or chat_id > -10**12:
        return None
    return f"https://t.me/c/{-chat_id - 10**12}/{message_id}"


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


async def _last(db: AsyncSession, room: str, task_id: str, key: str) -> dict[str, Any] | None:
    data = await db.scalar(select(Event.data).where(
        Event.room == room, Event.task_id == task_id, Event.kind == KIND,
        Event.data["send"]["key"].as_string() == key).order_by(Event.id.desc()).limit(1))
    return data["send"] if data else None


async def _uncertain(db: AsyncSession, room: str, task_id: str, key: str,
                     digest: str) -> list[dict[str, Any]]:
    """Другие попытки того же сообщения во всех карточках, чей последний шаг не выяснен."""
    rows = await db.execute(select(Event.room, Event.task_id, Event.data).where(
        Event.kind == KIND, Event.data["send"]["digest"].as_string() == digest).order_by(Event.id))
    latest = {(r.room, r.task_id, r.data["send"]["key"]): r.data["send"] for r in rows}
    latest.pop((room, task_id, key), None)
    return [{"task_id": card, "step": send["step"], "at": send["at"]}
            for (_, card, _), send in latest.items() if send["step"] in (STARTED, UNKNOWN)]


async def _settled(db: AsyncSession, digest: str) -> list[dict[str, Any]]:
    """Неясные попытки, которые автор объявил неотправленными, в этой карточке и в других."""
    rows = await db.execute(select(Event.task_id, Event.data).where(
        Event.kind == KIND, Event.data["send"]["digest"].as_string() == digest,
        Event.data["send"]["step"].as_string() == FAILED).order_by(Event.id))
    return [{"task_id": r.task_id, "step": UNKNOWN, "at": send["unclear_at"], "settled": FAILED}
            for r in rows if (send := r.data["send"]).get("unclear_at")]


async def _one_at_a_time(db: AsyncSession, digest: str) -> None:
    """Две карточки не начнут одно сообщение вместе. Берётся после строки карточки, до конца транзакции."""
    if db.get_bind().dialect.name == "postgresql":
        await db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                         {"key": f"outbound:{digest}"})


async def _agent_may(db: AsyncSession, row: RoomTaskRow, send: dict[str, Any]) -> None:
    """Проверки хватит, только если карточка владельца, получатель не бот и нет неясной попытки."""
    if send.get("owner_only") or await _open_words(db, row) is None:
        raise SendRefused("owner_confirmation_required")
    await _one_at_a_time(db, send["digest"])
    if await _uncertain(db, row.room, row.task_id, send["key"], send["digest"]):
        raise SendRefused("earlier_attempt_unknown_owner_decides")


async def _owner_said_yes(db: AsyncSession, row: RoomTaskRow, send: dict[str, Any]) -> bool:
    """Владелец сам ответил «да» на вопрос с кодом этой подготовки и ни с каким другим.

    В журнале рабочей карточки текста нет, поэтому слова берём из самих записей вопроса и ответа."""
    events = (await db.scalars(select(Event).where(
        Event.room == row.room, Event.task_id == row.task_id,
        Event.kind.in_(("question", "answered", KIND))).order_by(Event.id))).all()
    others = {s.get("code") for e in events if (s := (e.data or {}).get("send"))
              and s["key"] != send["key"]} - {None}
    here = (Question.room == row.room, Question.task_id == row.task_id)
    asks = {r.qid: r.question for r in await db.execute(select(Question.qid, Question.question).where(*here))}
    replies = {r.id: r.text for r in await db.execute(
        select(Answer.id, Answer.text).join(Question, Question.qid == Answer.qid).where(*here))}
    asked: set[int] = set()
    said = False
    for event in events:
        data = event.data or {}
        if event.kind == "question":
            question = asks.get(data["qid"], event.text or "")
            if send["code"] in question and not any(code in question for code in others):
                asked.add(data["qid"])
        elif event.kind == "answered" and data.get("qid") in asked:
            answer = replies.get(data.get("answer_id"), event.text or "")
            words = set(re.findall(r"\w+", answer.casefold()))
            said = (event.agent == OWNER and not data.get("via_mcp") and bool(words) and words <= _YES)
    return said


async def confirm_code(room: str, task_id: str, key: str) -> str | None:
    """Код в вопросе владельцу. У каждой подготовки свой, поэтому прежнее «да» к ней не подходит."""
    async with get_session() as db:
        last = await _last(db, room, task_id, key)
        return last.get("code") if last else None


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


async def _open_words(db: AsyncSession, row: RoomTaskRow) -> str | None:
    return None if row.status in CLOSED else await owner_words(db, row)


def _new(message: Message, author: Actor) -> dict[str, Any]:
    return {"key": message.key, "digest": message.digest, "channel": message.channel,
            "to": " ".join(message.to.split())[:MAX_LABEL] or "получатель", "author": author.name,
            "owner_only": message.owner_only or None}


def _fresh(send: dict[str, Any]) -> bool:
    return send["at"] >= (utc_naive_now() - CHECK_LIFE).isoformat()


async def find(key: str) -> Card | None:
    """Карточка, к которой привязано сообщение, и его последний шаг."""
    async with get_session() as db:
        found = (await db.execute(select(Event.room, Event.task_id, Event.data).where(
            Event.kind == KIND, Event.at >= utc_naive_now() - 2 * CHECK_LIFE,
            Event.data["send"]["key"].as_string() == key).order_by(Event.id.desc()).limit(1))).first()
    return Card(found.room, found.task_id, found.data["send"]) if found else None


async def words_of(room: str, task_id: str) -> str | None:
    """Исходная просьба владельца для проверяющего; None — карточка не его или закрыта."""
    async with get_session() as db:
        row = await db.get(RoomTaskRow, (room, task_id))
        return await _open_words(db, row) if row else None


async def earlier_uncertain(room: str, task_id: str, key: str, digest: str) -> list[dict[str, Any]]:
    """Показать проверяющему прежние попытки с неизвестным исходом.

    Если автор сам уточнил неясный исход до «не отправлено», повтор разрешён, но попытка остаётся
    видна с `settled`: подтверждает её только слово автора.
    """
    async with get_session() as db:
        return await _uncertain(db, room, task_id, key, digest) + await _settled(db, digest)


async def earlier_sent(digest: str) -> list[dict[str, Any]]:
    """Показать проверяющему, что тот же текст этому получателю уже ушёл."""
    async with get_session() as db:
        rows = await db.execute(select(Event.task_id, Event.data).where(
            Event.kind == KIND, Event.data["send"]["digest"].as_string() == digest,
            Event.data["send"]["step"].as_string() == SENT).order_by(Event.id))
        return [{"task_id": r.task_id, "at": r.data["send"]["at"]} for r in rows]


async def exists(room: str, task_id: str) -> bool:
    async with get_session() as db:
        return await db.get(RoomTaskRow, (room, task_id)) is not None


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
