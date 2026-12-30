"""Полон ли текст поручения — отдельно от вопроса, чей это голос (`policy.source_trusted`).

Слушатель сомневается в тексте (`policy.TEXT_DOUBTS`): кодовая фраза прозвучала посреди
мысли, поручение из одного слова, запись оборвалась. Такой обрывок сначала соединяется с
соседними обрывками той же сессии, затем разбирается по смыслу:

    task     поручение ясно — дальше обычный путь
    clarify  поручение есть, не хватает предмета — один вопрос о содержании
    context  поручения нет — остаётся событием, без карточки, вопроса и сообщений

Модель не ответила — решения нет: обрывок ждёт в очереди без карточки, вопроса и
сообщений, разбор повторяется с растущей паузой, следующие обрывки ждут его.

Источник здесь не решается: `task` от недоверенного источника по-прежнему удерживается.
"""
from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import and_, or_, select

from vera_shared.backoff import exp_backoff
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.db.models_voice import VoiceCommandRow
from vera_shared.llm.client import chat_async
from vera_shared.llm.redact_boundary import masked_json
from vera_shared.llm.templates_core import TEMPLATES
from vera_shared.timeutil import utc_naive_now
from vera_shared.voice_commands import EVENT_PREFIX
from vera_shared.voice_help.policy import (
    DEFAULT_QUESTION,
    IRREVERSIBLE_KEY,
    source_trusted,
    text_incomplete,
)
from vera_shared.voice_help.reversible import irreversible_request

log = logging.getLogger(__name__)

TASK, CLARIFY, CONTEXT = "task", "clarify", "context"
#: `help_state`: обрывок сохранён как информация; он же, но уже вошёл в поручение.
SAVED, JOINED = "context", "joined"
KEY = "completeness"
#: В `source`: разбор уже начинали или обрывок ждёт соседа. Строка в очереди, решения нет.
WAIT = "completeness_wait"
#: Строки, по которым карточка ещё не открыта (`confirm` — от прежней версии).
OPENABLE = ("ready", "confirm")
#: Пауза между разборами при сбое модели: 30 с, минута, две… не реже раза в 15 минут.
RETRY_S, RETRY_CAP_S = 30.0, 900.0
#: Столько секунд записи между обрывками — ещё одна мысль.
JOIN_GAP_S = 30.0
MAX_BEFORE = 3
JOINED_CHARS = 4000
QUESTION_CHARS = 200
DEADLINE_S = 8.0


@dataclass(frozen=True)
class Verdict:
    kind: str
    question: str = ""


def _parse(raw: str) -> Verdict:
    text = raw[raw.find("{"):raw.rfind("}") + 1]
    data = json.loads(text)
    kind = data.get("kind") if isinstance(data, dict) else None
    if kind not in (TASK, CLARIFY, CONTEXT):
        raise ValueError("unknown kind")
    if kind != CLARIFY:
        return Verdict(kind)
    question = " ".join(str(data.get("question") or "").split())[:QUESTION_CHARS]
    return Verdict(kind, question or DEFAULT_QUESTION)


async def judge(text: str, event_id: int | None = None) -> Verdict | None:
    """Разбор по смыслу. None — модель не ответила или ответила неразборчиво: решения нет."""
    try:
        raw, _ = await asyncio.wait_for(chat_async(
            messages=[{"role": "system", "content": TEMPLATES["voice-completeness"]},
                      {"role": "user", "content": masked_json({"fragment": text})}],
            capability="chat:fast", max_tokens=200, temperature=0.0,
            workflow="voice_command", agent="voice-completeness", event_id=event_id,
            poll_deadline_s=DEADLINE_S), timeout=DEADLINE_S + 2)
        return _parse(raw or "")
    except Exception as e:                                  # noqa: BLE001
        # Любой сбой вызова — «решения нет», а не решение. Текст ошибки может цитировать
        # реплику, поэтому в журнал идёт только тип.
        log.warning("voice-completeness: разбор не получен (%s)", type(e).__name__)
        return None


def undecided(row: VoiceCommandRow) -> bool:
    """Обрывок ещё не разобран: ни карточки, ни решения."""
    src = row.source or {}
    return row.help_state in OPENABLE and not row.task_id and text_incomplete(src) and KEY not in src


def waited(row: VoiceCommandRow) -> bool:
    """Обрывок ждал разбора: задержка наша, срок давности к нему не применяется."""
    return WAIT in (row.source or {})


def _voice_known(row: VoiceCommandRow) -> bool:
    """Доверие к голосу и устройству, без порога уверенности: порог зависит от целой просьбы."""
    return source_trusted(1.0, row.source)


async def _before(row: VoiceCommandRow) -> tuple[list[tuple[str, str]], VoiceCommandRow | None]:
    """Обрывки той же сессии вплотную перед этим.

    → ([(command_id, текст)], ближайший ещё не разобранный). Пока он не разобран, этот
    обрывок ждёт: порядок реплик не нарушается."""
    src = row.source or {}
    start = src.get("start")
    if not src.get("session_id") or start is None:
        return [], None
    q = VoiceCommandRow
    async with get_session() as s:
        found = (await s.execute(
            select(q, EventRow.content_text).join(EventRow, EventRow.id == q.event_id)
            .where(q.command_id != row.command_id,
                   or_(q.help_state == SAVED,
                       and_(q.help_state.in_(OPENABLE), q.task_id.is_(None),
                            q.status.in_(("pending", "processing")))),
                   q.spoken_at <= row.spoken_at + timedelta(minutes=10),
                   q.spoken_at >= row.spoken_at - timedelta(minutes=10)))).all()
    known = _voice_known(row)
    near = [(prior, content) for prior, content in found
            if (prior.source or {}).get("session_id") == src["session_id"]
            and prior.source.get("start") is not None and prior.source.get("end") is not None
            and prior.source["start"] < start
            and _voice_known(prior) == known
            and (prior.help_state == SAVED or undecided(prior))]
    parts: list[tuple[str, str]] = []
    for prior, content in sorted(near, key=lambda x: x[0].source["start"], reverse=True):
        if start - prior.source["end"] > JOIN_GAP_S or len(parts) == MAX_BEFORE:
            break
        if prior.help_state != SAVED:
            return [], prior
        parts.append((prior.command_id, content.removeprefix(EVENT_PREFIX)))
        start = prior.source["start"]
    return parts[::-1], None


async def _wait(command_id: str, tries: int, until: datetime, now: datetime,
                status: str = "pending") -> None:
    """Обрывок остаётся в очереди. Попытки обнуляются: ожидание модели — не отказ поручения."""
    async with get_session() as s:
        row = await s.get(VoiceCommandRow, command_id, with_for_update=True)
        if row is None or not undecided(row):
            return
        row.source = {**(row.source or {}), WAIT: {"tries": tries}}
        row.status, row.attempts, row.next_attempt_at, row.updated_at = status, 0, until, now


async def resolve(row: VoiceCommandRow, now: datetime) -> Verdict | None:
    """Разобрать обрывок вместе с соседними и записать решение (один раз).

    None — решения нет: строка осталась в очереди и будет разобрана позже.
    `task` и `clarify` возвращают строку в очередь: карточку откроет голосовой цикл.
    """
    before, earlier = await _before(row)
    tries = ((row.source or {}).get(WAIT) or {}).get("tries", 0)
    if earlier is not None:
        # Сосед в processing — его разбор оборвал перезапуск, строку вернёт `revive_stale`.
        pause = RETRY_S if earlier.status == "processing" else 1
        due = max(earlier.next_attempt_at or now, now) + timedelta(seconds=pause)
        await _wait(row.command_id, tries, due, now)
        return None
    # Отметка до вызова: падение процесса посреди разбора не сжигает попытки и срок.
    await _wait(row.command_id, tries + 1, now, now, status="processing")
    # The join budget may trim earlier context, never the current recording.
    budget = max(JOINED_CHARS, len(row.instruction))
    text = " ".join([*(t for _, t in before), row.instruction])[-budget:]
    verdict = await judge(text, row.event_id)
    done = utc_naive_now()
    if verdict is None:
        pause = exp_backoff(tries + 1, RETRY_S, cap=RETRY_CAP_S, max_exponent=10)
        await _wait(row.command_id, tries + 1, done + timedelta(seconds=pause), done)
        log.warning("voice-completeness: %s ждёт разбора, попытка %d, следующая через %.0f с",
                    row.command_id, tries + 1, pause)
        return None
    async with get_session() as s:
        fresh = await s.get(VoiceCommandRow, row.command_id, with_for_update=True)
        if fresh is None or not undecided(fresh):
            return None
        # Порог считается по целой просьбе, уверенность берётся у самого слабого обрывка.
        fresh.source = {**(fresh.source or {}), IRREVERSIBLE_KEY: irreversible_request(text),
                        KEY: {"kind": verdict.kind, "question": verdict.question,
                              "joined": [cid for cid, _ in before]}}
        fresh.updated_at, fresh.attempts, fresh.next_attempt_at = done, 0, None
        if verdict.kind == CONTEXT:
            fresh.help_state, fresh.status, fresh.instruction = SAVED, "done", ""
            event = await s.get(EventRow, row.event_id) if row.event_id else None
            if event is not None:
                event.metadata_ = {**(event.metadata_ or {}), "voice_outcome": CONTEXT}
        else:
            fresh.status, fresh.instruction = "pending", text
            for command_id, _ in before:
                prior = await s.get(VoiceCommandRow, command_id)
                if prior is not None:
                    prior.help_state = JOINED
                    fresh.confidence = min(fresh.confidence or 0.0, prior.confidence or 0.0)
    log.info("voice-completeness: %s → %s, соседних обрывков %d",
             row.command_id, verdict.kind, len(before))
    return verdict


def decision(row: VoiceCommandRow) -> Verdict:
    """Записанное решение; полная команда разбора не требует."""
    saved = (row.source or {}).get(KEY)
    return Verdict(saved["kind"], saved.get("question", "")) if saved else Verdict(TASK)
