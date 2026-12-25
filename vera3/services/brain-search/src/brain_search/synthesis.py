"""Сборка промпта и получение ответа — либо агентом, либо прямым синтезом."""
from __future__ import annotations

import asyncio
import logging
from functools import partial

from sqlalchemy import text
from vera_shared.db.engine import get_session
from vera_shared.events.visibility import NOT_HIDDEN_SQL
from vera_shared.hub.connector_reads import Observation, read_context
from vera_shared.llm.client import LLMCallFailed, chat_async
from vera_shared.llm.redact_boundary import MaskedText
from vera_shared.llm.templates_search import TEMPLATES
from vera_shared.memory.model import memory_chat
from vera_shared.redact_view import redact_fields, redact_tree, redact_view

from brain_search.agent import run_agent
from brain_search.authorship import author_tag
from brain_search.evidence import (
    PRIMARY_CHARS,
    SECONDARY_CHARS,
    evidence_excerpt,
    excerpt_terms,
)
from brain_search.identifiers import (
    exact_identifiers,
    identifier_hits,
    identifier_miss_note,
    identifier_note,
)
from brain_search.models import AnswerResponse, HistoryItem, SearchQuery, SearchResult
from brain_search.prompt_messages import data_tag, masked, owner_message, system_message
from brain_search.recency import recency_weight
from brain_search.rows import Candidate
from brain_search.scoring import score_rows
from brain_search.self_context import self_context

log = logging.getLogger(__name__)

#: Сколько событий кладём в промпт. В режиме сводки больше — иначе полсотни
#: рабочих сообщений не влезают и синтез выходит куцым.
CONTEXT_EVENTS = 10
CONTEXT_EVENTS_SUMMARY = 30

_SUMMARY_NOTE = (
    "\n\nЭто запрос на СВОДКУ. Синтезируй ПО СУТИ: сгруппируй по темам "
    "(должники, расписание/группы, найм, продажи, переписка с командой), "
    "укажи факты и имена. НЕ перечисляй запросы Димы к тебе как «сделанное». "
    "Если событий мало — скажи что день ещё не закончен / данных пока мало, "
    "но НЕ выдумывай."
)


async def fetch_conversation_history(chat_id: int,
                                     limit_pairs: int = 8) -> list[HistoryItem]:
    """Последние N пар user/vera из events (source='vera_chat').

    Из БД, а не из памяти процесса: контекст переживает рестарт бота,
    доступен с любого устройства и сам попадает в FTS.
    """
    async with get_session() as s:
        rows = (await s.execute(text(f"""
            SELECT category, content_text, occurred_at
            FROM events
            WHERE source = 'vera_chat' AND {NOT_HIDDEN_SQL}
              AND (metadata->>'chat_id')::bigint = :chat_id
              AND content_text != ''
            ORDER BY occurred_at DESC
            LIMIT :n
        """), {"chat_id": chat_id, "n": limit_pairs * 2})).all()
    # выборка шла DESC — возвращаем в хронологическом порядке
    return [HistoryItem(role=r[0], content=r[1]) for r in reversed(rows)]


def _history_block(history: list[HistoryItem], question: str) -> MaskedText:
    recent = [h for h in history if h.content.strip() != question.strip()]
    if not recent:
        return MaskedText("")
    lines = ["### Предыдущий разговор (понимай контекст уточняющих вопросов):"]
    for h in recent[-16:]:
        who = "Дима" if h.role == "user" else "Вера (ты)"
        lines.append(f"{who}: {redact_view(h.content)[:600]}")
    return MaskedText("\n".join(lines) + "\n\n")


def build_prompt(*, question: str, self_ctx: str, context: str,
                 history_block: str, notes: str, evidence: str = "") -> list[dict[str, str]]:
    """Системное: шаблон и правила спереди (prompt cache), затем конфигурация.
    Пользователь: вопрос, найденное (история, события, коннектор) блоком данных, notes — после блока."""
    data = MaskedText(f"{masked(history_block)}### Найденные события:\n{masked(context)}\n{masked(evidence)}")
    return [
        system_message(TEMPLATES["search"],
                       f"### Твоя конфигурация (твоя реальная, не из писем!)\n{self_ctx}"),
        owner_message(question, data, data_tag(), notes),
    ]


def build_context(results: list[SearchResult], by_id: dict[int, Candidate],
                  question: str = "") -> MaskedText:
    """Блоки событий; автор и направление — из metadata, не из владельца ящика."""
    blocks = []
    terms = excerpt_terms(question)
    for i, r in enumerate(results):
        c = by_id[r.event_id]
        tag = author_tag(c)
        limit = PRIMARY_CHARS if i < 3 else SECONDARY_CHARS
        blocks.append(
            f"[event:{r.event_id} | {r.occurred_at[:16]} UTC | {r.source} | "
            f"{redact_view(r.source_url or 'original link unavailable')}"
            f"{' | ' + redact_view(tag) if tag else ''}] "
            f"{evidence_excerpt(redact_view(c.content_text or ''), limit, terms)}")  # маска до вырезки
    return MaskedText("\n\n".join(blocks) if blocks else "(нет данных)")


_PREVIEW = frozenset({"content_preview"})


def _redacted(r: SearchResult) -> SearchResult:
    return r.model_copy(update=redact_fields(r.model_dump(include=_PREVIEW), text_keys=_PREVIEW))


def ranked_results(rows, q_vec, acc_words: list[str] | None, limit: int,
                   *, recency: float = 0.0,
                   focus: frozenset[int] = frozenset()) -> list[SearchResult]:
    """Скоринг и первые `limit`, превью без секретов: общее у синтеза и `retrieve_only`."""
    return [_redacted(SearchResult(score=score, **info))
            for score, info in score_rows(rows, q_vec, acc_words or [], recency=recency,
                                         focus=focus)[:limit]]


async def answer(
    query: SearchQuery, rows, q_vec, *,
    acc_words: list[str] | None = None,
    summary: bool = False,
    eff_limit: int | None = None,
    project: str | None = None,
    focus: frozenset[int] = frozenset(),
) -> AnswerResponse:
    """Скоринг → промпт → ответ. Общий хвост всех retrieval-веток."""
    results = ranked_results(rows, q_vec, acc_words, eff_limit or query.limit,
                             recency=recency_weight(query.q), focus=focus)
    full_text_by_id = {c.id: c.content_text for c in (Candidate.of(row) for row in rows)}

    self_ctx = await self_context()
    ctx_n = CONTEXT_EVENTS_SUMMARY if summary else CONTEXT_EVENTS
    context = build_context(results[:ctx_n], {c.id: c for c in map(Candidate.of, rows)},
                           query.q)
    identifiers = exact_identifiers(query.q)
    hits = identifier_hits(identifiers,
                           {r.event_id: full_text_by_id[r.event_id] for r in results})

    history: list[HistoryItem] = []
    if query.conversation:
        history = await fetch_conversation_history(query.conversation.chat_id)
    if not history and query.history:
        history = list(query.history)
    history_block = _history_block(history, query.q)

    notes = (_SUMMARY_NOTE if summary else "") + identifier_note(hits) + identifier_miss_note(identifiers, hits)
    if project:
        notes += (f"\n\nВопрос про проект «{project}». Все события в блоке данных уже "
                  f"отобраны как относящиеся к нему (рабочие ящики + чаты). "
                  f"Отвечай по ним.")

    # project/summary: события уже отобраны точно (account+chats / окно).
    # Агенту нечего доискивать — он только зациклится, прямой синтез надёжнее.
    if query.use_agent and not project and not summary:
        try:
            trace = await run_agent(
                user_query=query.q,
                initial_context=context,
                self_context=self_ctx,
                history_block=history_block,
                notes=notes,
                max_steps=query.max_steps,
                allow_connectors=not (query.filters or query.memory_only),
                memory_only=query.memory_only,
                timeout_s=query.time_left(),
            )
        except (TimeoutError, LLMCallFailed) as e:  # only with memory_only
            log.warning("Memory queue gave no answer: %s", type(e).__name__)
            return AnswerResponse(answer="", results=results, provider=None, cost_usd=0.0)
        return AnswerResponse(
            answer=redact_view(trace.answer or "(пусто)"),
            results=results,
            provider=trace.provider_last,
            cost_usd=trace.cost_usd,
            history_used=len(history),
            agent_steps=trace.final_step or len(trace.steps),
            agent_trace=redact_tree(trace.steps),
        )

    scoped = project or summary or query.filters or query.memory_only
    ask = memory_chat if query.memory_only else partial(chat_async, capability="chat:smart")
    evidence = Observation() if scoped else await read_context("tool:vera:search", query.q)
    messages = build_prompt(question=query.q, self_ctx=self_ctx, context=context,
                            history_block=history_block, notes=notes, evidence=evidence.context())
    try:
        answer_text, meta = await asyncio.wait_for(
            ask(messages=messages, max_tokens=900,
                temperature=0.5, workflow="search", agent="search", no_shell=bool(evidence.text)),
            timeout=query.time_left(),
        )
        provider, cost = meta.get("provider"), meta.get("cost_usd") or 0.0
    except (TimeoutError, LLMCallFailed) as e:
        log.warning("Synth failed: %s", e)
        answer_text = "" if query.memory_only else (
            f"Не могу обратиться к LLM (провайдеры заняты или таймаут). Нашёл {len(results)} событий.")
        provider, cost = None, 0.0

    return AnswerResponse(answer=redact_view(answer_text), results=results,
                          provider=provider, cost_usd=cost + evidence.cost,
                          history_used=len(history))
