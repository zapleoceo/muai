"""Полон ли текст поручения — отдельно от вопроса, чей это голос (`policy.source_trusted`).

Слушатель сомневается в тексте (`policy.TEXT_DOUBTS`): кодовая фраза прозвучала посреди
мысли, поручение из одного слова, запись оборвалась. Такой обрывок сначала соединяется с
соседними обрывками той же сессии, затем разбирается по смыслу:

    task     поручение ясно — дальше обычный путь
    clarify  поручение есть, не хватает предмета — один вопрос о содержании
    context  поручения нет — остаётся событием, без карточки, вопроса и сообщений

Источник здесь не решается: `task` от недоверенного источника по-прежнему удерживается.
"""
from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import select

from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.db.models_voice import VoiceCommandRow
from vera_shared.llm.client import LLMCallFailed, chat_async
from vera_shared.llm.prompt_json import prompt_json
from vera_shared.llm.templates_core import TEMPLATES
from vera_shared.voice_commands import EVENT_PREFIX
from vera_shared.voice_help.policy import source_trusted

log = logging.getLogger(__name__)

TASK, CLARIFY, CONTEXT = "task", "clarify", "context"
#: `help_state`: обрывок сохранён как информация; он же, но уже вошёл в поручение.
SAVED, JOINED = "context", "joined"
KEY = "completeness"
#: Столько секунд записи между обрывками — ещё одна мысль.
JOIN_GAP_S = 30.0
MAX_BEFORE = 3
JOINED_CHARS = 4000
QUESTION_CHARS = 200
DEADLINE_S = 8.0
DEFAULT_QUESTION = "Что именно нужно сделать?"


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


async def judge(text: str, event_id: int | None = None) -> Verdict:
    """Разбор по смыслу. Модель недоступна — `task`: лишняя карточка лучше потерянной просьбы."""
    try:
        raw, _ = await asyncio.wait_for(chat_async(
            messages=[{"role": "system", "content": TEMPLATES["voice-completeness"]},
                      {"role": "user", "content": prompt_json({"fragment": text})}],
            capability="chat:fast", max_tokens=200, temperature=0.0,
            workflow="voice_command", agent="voice-completeness", event_id=event_id,
            poll_deadline_s=DEADLINE_S), timeout=DEADLINE_S + 2)
        return _parse(raw or "")
    except (TimeoutError, LLMCallFailed, ValueError) as e:
        log.warning("voice-completeness: разбор не получен (%s)", type(e).__name__)
        return Verdict(TASK)


async def _before(row: VoiceCommandRow) -> list[tuple[str, str]]:
    """Сохранённые обрывки той же сессии вплотную перед этим. → [(command_id, текст)]."""
    src = row.source or {}
    start = src.get("start")
    if not src.get("session_id") or start is None:
        return []
    q = VoiceCommandRow
    async with get_session() as s:
        found = (await s.execute(
            select(q, EventRow.content_text).join(EventRow, EventRow.id == q.event_id)
            .where(q.help_state == SAVED, q.command_id != row.command_id,
                   q.spoken_at <= row.spoken_at,
                   q.spoken_at >= row.spoken_at - timedelta(minutes=10))
            .order_by(q.spoken_at.desc()))).all()
    parts: list[tuple[str, str]] = []
    trusted = source_trusted(row.confidence, src)
    for prior, content in found:
        old = prior.source or {}
        if (old.get("session_id") != src["session_id"] or old.get("end") is None
                or source_trusted(prior.confidence, old) != trusted):
            continue
        if start - old["end"] > JOIN_GAP_S or len(parts) == MAX_BEFORE:
            break
        parts.append((prior.command_id, content.removeprefix(EVENT_PREFIX)))
        start = old.get("start", start)
    return parts[::-1]


async def resolve(row: VoiceCommandRow, now: datetime) -> tuple[Verdict, str]:
    """→ (решение, поручение вместе с соседними обрывками). Решение пишется один раз."""
    if saved := (row.source or {}).get(KEY):
        return Verdict(saved["kind"], saved.get("question", "")), row.instruction
    before = await _before(row)
    text = " ".join([*(t for _, t in before), row.instruction])[-JOINED_CHARS:]
    verdict = await judge(text, row.event_id)
    async with get_session() as s:
        fresh = await s.get(VoiceCommandRow, row.command_id, with_for_update=True)
        if fresh is None:
            raise LookupError(row.command_id)
        fresh.source = {**(fresh.source or {}),
                        KEY: {"kind": verdict.kind, "question": verdict.question,
                              "joined": [cid for cid, _ in before]}}
        fresh.updated_at = now
        if verdict.kind == CONTEXT:
            fresh.help_state, fresh.status, fresh.instruction = SAVED, "done", ""
            event = await s.get(EventRow, row.event_id) if row.event_id else None
            if event is not None:
                event.metadata_ = {**(event.metadata_ or {}), "voice_outcome": CONTEXT}
        else:
            fresh.instruction = text
            for command_id, _ in before:
                prior = await s.get(VoiceCommandRow, command_id)
                if prior is not None:
                    prior.help_state = JOINED
    log.info("voice-completeness: %s → %s, соседних обрывков %d",
             row.command_id, verdict.kind, len(before))
    return verdict, text
