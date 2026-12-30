"""Голосовые поручения владельца: запись (шлюз) и очередь исполнения (бот).

Шина — та же Postgres-таблица-очередь, что у сессий Claude Code
(`claude_session_queue`): шлюз и бот уже оба ходят в одну базу, а второй
брокер (Redis, HTTP-колбэк в бот) означал бы второй путь доставки, который
надо отдельно поднимать, мониторить и защищать. Поручение одновременно
пишется событием — чтобы было видно в истории и в поиске, как любая реплика.

Одна транзакция на оба INSERT: событие без строки очереди — поручение, на
которое никто не ответит, строка без события — ответ, которого нет в истории.
"""
from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import and_, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import load_only

from vera_shared.backoff import exp_backoff
from vera_shared.db.engine import get_session
from vera_shared.db.models_voice import VoiceCommandRow
from vera_shared.ingest.writer import add_event, storable
from vera_shared.timeutil import utc_naive_now
from vera_shared.voice_command_audio import AUDIO_KEY
from vera_shared.voice_help.policy import IRREVERSIBLE_KEY, source_trusted
from vera_shared.voice_help.reversible import irreversible_request

log = logging.getLogger(__name__)

SOURCE = "voice_command"
#: Три попытки, потом error: гонять поиск по кругу на ядовитом поручении
#: дороже, чем один раз не ответить — владелец увидит, что ответа нет.
MAX_ATTEMPTS = 3
#: Первая пауза между попытками; дальше удваивается.
RETRY_BASE_S = 30
#: Бот перезапустили посреди ответа. Поиск отвечает до 120с — порог выше.
STALE_MINUTES = 10
#: Колонки, по которым `claim_command(skip=…)` решает, брать ли строку (`completeness.undecided`).
SKIP_COLUMNS = ("command_id", "help_state", "task_id", "source")


#: Начало текста события; дальше — поручение дословно.
EVENT_PREFIX = "Голосовое поручение Вере: "


def event_text(instruction: str) -> str:
    if not instruction:
        return "Голосовое обращение к Вере: поручение не расслышано"
    return f"{EVENT_PREFIX}{instruction}"


def author_for(confidence: float | None, source: dict[str, Any] | None) -> tuple[str, str]:
    """(author_role, author_label) события. «Я» — только `policy.source_trusted`:
    подписать чужой голос из динамиков или чужое устройство именем владельца
    значит выдать их за владельца в истории."""
    return ("self", "Я") if source_trusted(confidence, source) else (
        "unverified", "не подтверждено")


def help_state_for(kind: str, confidence: float | None) -> str | None:
    """Куда идёт просьба: None — только ответ мозга (переспрос или старый
    слушатель без уверенности), ready — сразу срочная задача в комнате.
    Сомнения (`doubts`) маршрут не меняют: они помечают задачу при открытии
    (`policy.source_trusted`), подтверждения кнопкой нет."""
    if kind != "command" or confidence is None:
        return None
    return "ready"


async def create_command(command_id: str, instruction: str, spoken_at: datetime,
                         *, app: str | None, window_title: str | None,
                         kind: str = "command", confidence: float | None = None,
                         doubts: list[str] | None = None,
                         guard: str | None = None,
                         guard_version: int | None = None,
                         source: dict[str, Any] | None = None,
                         fragment: list[dict[str, Any]] | None = None,
                         audio: dict[str, Any] | None = None,
                         device: dict[str, str] | None = None,
                         ) -> tuple[int | None, bool]:
    """→ (event_id, повтор ли это). Повтор той же команды ничего не пишет.

    Событие пишет общий писатель (`vera_shared.ingest.writer.add_event`) в той же
    транзакции, что и строку очереди. Строка очереди получает те же текст и
    источник без NUL: Postgres отверг бы из-за него обе вставки сразу."""
    instruction = storable(instruction)
    async with get_session() as s:
        existing = (await s.execute(
            select(VoiceCommandRow.event_id)
            .where(VoiceCommandRow.command_id == command_id)
        )).first()
        if existing is not None:
            return existing[0], True
        full_source = storable({**(source or {}), "app": app, "window_title": window_title,
                                "doubts": list(doubts or []), "guard": guard,
                                "guard_version": guard_version,
                                IRREVERSIBLE_KEY: irreversible_request(instruction),
                                **({"device": device} if device else {}),
                                **({AUDIO_KEY: audio} if audio else {})})
        role, label = author_for(confidence, full_source)
        # Параллельный повтор той же команды упирается в уникальный ключ события
        # первым: ON CONFLICT ждёт чужую транзакцию и отдаёт None.
        event_id = await add_event(s, {
            "source": SOURCE, "source_event_id": command_id, "account": "laptop",
            "category": "command", "content_text": event_text(instruction),
            "occurred_at": spoken_at,
            "metadata_": {"app": app, "window_title": window_title,
                          "author_role": role, "author_label": label,
                          "guard": guard, "guard_version": guard_version,
                          "kind": kind, "confidence": confidence,
                          "fragment": fragment or []},
            "triage_status": "pending",
        })
        if event_id is None:
            return await _winner(s, command_id)
        try:
            s.add(VoiceCommandRow(command_id=command_id, event_id=event_id,
                                  instruction=instruction, spoken_at=spoken_at,
                                  status="pending", kind=kind, confidence=confidence,
                                  source=full_source,
                                  help_state=help_state_for(kind, confidence)))
            await s.flush()
        except IntegrityError:
            await s.rollback()
            return await _winner(s, command_id)
        return event_id, False


async def _winner(s: Any, command_id: str) -> tuple[int | None, bool]:
    """Поручение записал параллельный повтор — отдаём его событие."""
    winner = await s.get(VoiceCommandRow, command_id)
    if winner is None:
        raise RuntimeError(f"voice command {command_id}: event exists without its queue row")
    return winner.event_id, True


def retry_delay(attempts: int) -> timedelta:
    """Пауза перед следующей попыткой: 30 с, минута, две. Три подряд без паузы
    — это три отказа одного и того же упавшего поиска за секунду."""
    return timedelta(seconds=exp_backoff(attempts, RETRY_BASE_S, cap=900, max_exponent=5))


async def claim_command(
        skip: Callable[[VoiceCommandRow], bool] | None = None) -> VoiceCommandRow | None:
    """Взять старшее поручение, которому пора. `skip` — какие строки сейчас не брать:
    они остаются `pending` нетронутыми и не заслоняют следующие.

    Кандидат читается по одному и только в колонках `SKIP_COLUMNS` (`skip` видит только их),
    целиком — лишь взятая строка."""
    now = utc_naive_now()
    q = VoiceCommandRow
    due = and_(q.status == "pending",
               or_(q.attempts < MAX_ATTEMPTS, q.error == "BrainError HTTP 429"),
               or_(q.next_attempt_at.is_(None), q.next_attempt_at <= now))
    narrow = load_only(*(getattr(q, name) for name in SKIP_COLUMNS), raiseload=True)
    async with get_session() as s:
        passed: list[str] = []
        while True:
            look = (await s.execute(
                select(q).options(narrow)
                .where(due, q.command_id.not_in(passed))
                .order_by(q.created_at)
                .limit(1)
                .with_for_update(skip_locked=True)
            )).scalar_one_or_none()
            if look is None:
                return None
            if skip is None or not skip(look):
                break
            passed.append(look.command_id)
        row = (await s.execute(select(q).where(q.command_id == look.command_id)
                               .execution_options(populate_existing=True))).scalar_one()
        row.status, row.attempts, row.updated_at = "processing", row.attempts + 1, now
        await s.flush()
        return row


async def _set(command_id: str, **values: object) -> None:
    async with get_session() as s:
        await s.execute(
            update(VoiceCommandRow)
            .where(VoiceCommandRow.command_id == command_id)
            .values(updated_at=utc_naive_now(), **values)
        )


async def mark_acked(command_id: str) -> None:
    await _set(command_id, acked_at=utc_naive_now())


async def mark_answered(command_id: str) -> None:
    """Ответ ушёл в Telegram. Отдельной записью сразу после отправки: упади
    процесс до finish — перезапуск увидит признак и второй раз не ответит."""
    await _set(command_id, answered_at=utc_naive_now())


async def finish_command(command_id: str) -> None:
    # Текст поручения живёт в событии; в очереди он больше не нужен.
    await _set(command_id, status="done", instruction="", error=None)


async def fail_command(command_id: str, reason: str, attempts: int) -> str:
    """`reason` — только тип или код ошибки: текст исключения может цитировать
    поручение (pydantic, ответ поиска), а колонка error — не место для него.

    На error текст поручения ещё нужен — сказать владельцу, ЧТО не вышло;
    стирается он в `mark_notified`.
    """
    if attempts >= MAX_ATTEMPTS and reason != "BrainError HTTP 429":
        await _set(command_id, status="error", error=reason[:200])
        return "error"
    await _set(command_id, status="pending", error=reason[:200],
               next_attempt_at=utc_naive_now() + retry_delay(attempts))
    return "pending"


async def revive_stale() -> int:
    """Вернуть зависшие в processing. → сколько ушло в error.

    Зависает поручение, если процесс упал посреди него. Если падает он на нём
    каждый раз, без счёта попыток оно крутилось бы вечно — поэтому исчерпавшее
    попытки уходит в error, а владельцу сообщит `pending_notifications`.
    """
    now = utc_naive_now()
    stale = and_(VoiceCommandRow.status == "processing",
                 VoiceCommandRow.updated_at < now - timedelta(minutes=STALE_MINUTES))
    async with get_session() as s:
        # Обычно возвращать нечего: один лёгкий SELECT вместо двух UPDATE по таблице.
        found = await s.execute(select(VoiceCommandRow.command_id).where(stale).limit(1))
        if found.first() is None:
            return 0
        exhausted = (await s.execute(
            update(VoiceCommandRow)
            .where(stale, VoiceCommandRow.attempts >= MAX_ATTEMPTS)
            .values(status="error", updated_at=now, error="crash-loop")
        )).rowcount or 0
        await s.execute(
            update(VoiceCommandRow)
            .where(stale)
            .values(status="pending", updated_at=now,
                    next_attempt_at=now + retry_delay(1))
        )
    return exhausted


async def pending_notifications() -> list[tuple[str, str, bool]]:
    """Поручения в error, о которых владелец ещё не знает.

    → (id, текст поручения, ушёл ли уже ответ). Отдельным проходом, а не в
    момент ошибки: отправка сообщения об ошибке тоже может упасть, и тогда
    владелец остался бы и без ответа, и без объяснения.
    """
    async with get_session() as s:
        rows = (await s.execute(
            select(VoiceCommandRow.command_id, VoiceCommandRow.instruction,
                   VoiceCommandRow.answered_at)
            .where(VoiceCommandRow.status == "error",
                   VoiceCommandRow.notified_at.is_(None))
            .order_by(VoiceCommandRow.created_at)
        )).all()
    return [(r[0], r[1], r[2] is not None) for r in rows]


async def mark_notified(command_id: str) -> None:
    # Сообщили — текст поручения в очереди больше не нужен (он есть в событии).
    await _set(command_id, notified_at=utc_naive_now(), instruction="")


async def get_command(command_id: str) -> VoiceCommandRow | None:
    async with get_session() as s:
        return await s.get(VoiceCommandRow, command_id)
