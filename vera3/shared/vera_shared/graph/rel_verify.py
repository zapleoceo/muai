"""Проверка связи моделью: сказано ли это в сообщении прямым текстом.

Нужна для связей, у которых конец назван одним словом («Андрей»): правило
`weak_name` гасит и верные («Катя — дочь»), и выдуманные («Я переделал график»
→ «Дима босс Жени»). Решает модель, но принимается только «yes» с цитатой,
которая реально есть в тексте: без цитаты ответ считается «no». Сбой брокера —
вердикт `error`: чистка такую связь пропускает, а не гасит, запись отклоняет
(брейкер `llm.outage` отвечает мгновенно, повторов здесь нет).
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import unicodedata
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from typing import Any

from vera_shared.llm.client import LLMCallFailed, chat_async
from vera_shared.llm.redact_boundary import MaskedText, masked_json
from vera_shared.llm.templates_graph import TEMPLATES
from vera_shared.redact_view import redact_view

log = logging.getLogger(__name__)

YES, NO, UNCLEAR, ERROR = "yes", "no", "unclear", "error"
# Нет текста или в длинном тексте не нашлось ни одного из концов: проверять нечем,
# а значит и гасить нельзя.
UNVERIFIED = "unverified"
MAX_TEXT_CHARS = 2000
WINDOW_CHARS = 1000
MIN_QUOTE_CHARS = 3
DEFAULT_CONCURRENCY = 4

_MEANING = {
    "boss_of": "{s} — начальник, руководитель или куратор, в подчинении которого находится {o}",
    "reports_to": "{s} подчиняется {o} и отчитывается перед {o}",
    "coworker_of": "{s} и {o} работают вместе как коллеги",
    "co_founder_of": "{s} — соучредитель {o}",
    "works_at": "{s} работает в {o}",
    "client_of": "{s} — клиент или заказчик {o}",
    "vendor_of": "{s} — поставщик, продавец или подрядчик {o}",
    "spouse_of": "{s} и {o} — супруги или партнёры",
    "parent_of": "{s} — родитель {o}",
    "child_of": "{s} — ребёнок {o}",
    "friend_of": "{s} и {o} — друзья",
    "lives_in": "{s} живёт в {o}",
}

PROMPT = TEMPLATES["rel-verify"]

VERIFY_JSON_SCHEMA = {
    "type": "json_schema",
    "json_schema": {
        "name": "rel_verify", "strict": True,
        "schema": {
            "type": "object",
            "properties": {"verdict": {"type": "string", "enum": [YES, NO, UNCLEAR]},
                           "quote": {"type": "string"}},
            "required": ["verdict", "quote"], "additionalProperties": False,
        },
    },
}


@dataclass(frozen=True)
class EdgeQuery:
    event_id: int
    subject: str
    predicate: str
    object: str

    @property
    def key(self) -> str:
        return json.dumps([self.event_id, self.subject, self.predicate, self.object],
                          ensure_ascii=False)


@dataclass(frozen=True)
class Verdict:
    verdict: str
    quote: str = ""
    cost_usd: float = 0.0
    failure: LLMCallFailed | None = None   # при `error`: модель не ответила; None — ответ негодный


Cache = dict[str, Verdict]


@dataclass(frozen=True)
class JudgeJobs:
    """Задания Брокера прежних попыток: ключ связи → номер. Ключ — хэш, имён в нём не видно."""

    known: dict[str, int | str]
    save: Callable[[str, int | str | None], Awaitable[None]]   # None: ответ негодный, спросить заново

    @staticmethod
    def key(query: EdgeQuery) -> str:
        return hashlib.sha256(query.key.encode()).hexdigest()[:16]


def normalize(text: str) -> str:
    folded = unicodedata.normalize("NFKC", text).casefold()
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s]", " ", folded)).strip()


def quote_in_text(quote: str, text: str) -> bool:
    needle = normalize(quote)
    return len(needle) >= MIN_QUOTE_CHARS and needle in normalize(text)


def _name_tokens(name: str) -> list[str]:
    return re.findall(r"\w{3,}", name.casefold())


def _first_hit(text: str, name: str) -> int | None:
    folded = text.casefold()
    hits = [i for t in _name_tokens(name) if (i := folded.find(t)) >= 0]
    return min(hits) if hits else None


def excerpt(text: str, subject: str, object_: str) -> str | None:
    """Что показать модели. Короткий текст — целиком; длинный — окна ±1000
    знаков вокруг первого упоминания каждого конца (а не голова, где концов
    может не быть вовсе). None — ни одного конца в тексте нет."""
    if len(text) <= MAX_TEXT_CHARS:
        return text
    spans = sorted((max(0, i - WINDOW_CHARS), i + WINDOW_CHARS)
                   for name in (subject, object_) if (i := _first_hit(text, name)) is not None)
    if not spans:
        return None
    merged = [spans[0]]
    for start, end in spans[1:]:
        if start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return " … ".join(text[a:b] for a, b in merged)


def _parse(raw: str, text: str) -> Verdict:
    try:
        data = json.loads(raw)
        verdict, quote = str(data["verdict"]), str(data.get("quote") or "")
    except (ValueError, KeyError, TypeError, AttributeError):
        return Verdict(ERROR)
    if verdict == YES:
        return Verdict(YES, quote) if quote_in_text(quote, text) else Verdict(NO)
    return Verdict(UNCLEAR if verdict == UNCLEAR else NO)


async def verify_edge(query: EdgeQuery, text: str, *, cache: Cache | None = None,
                      poll_deadline_s: float | None = None,
                      jobs: JudgeJobs | None = None) -> Verdict:
    """Вердикт по одной связи; `error` не кэшируется — его стоит повторить."""
    if cache is not None and query.key in cache:
        return cache[query.key]
    shown = excerpt(text, query.subject, query.object)
    if not text.strip() or shown is None:
        return Verdict(UNVERIFIED)
    meaning = _MEANING.get(query.predicate, "Между {s} и {o} есть связь ({p})").format(
        s=query.subject, o=query.object, p=query.predicate)
    template_vars = {"text": masked_json(shown), "claim": redact_view(meaning)}
    prompt = MaskedText(PROMPT.format(**template_vars))
    resume: dict[str, Any] = {}
    if jobs is not None:
        edge, save = jobs.key(query), jobs.save

        async def submitted(job_id: int | str, _version: str) -> None:
            await save(edge, job_id)

        resume = {"resume_job_id": jobs.known.get(edge), "on_submitted": submitted}
    try:
        raw, meta = await chat_async(
            agent="rel-verify", template_vars=template_vars,
            messages=[{"role": "user", "content": prompt}], capability="structured",
            response_format=VERIFY_JSON_SCHEMA, max_tokens=150, temperature=0.0,
            workflow="rel_verify", event_id=query.event_id,
            poll_deadline_s=poll_deadline_s, **resume)
    except LLMCallFailed as e:
        log.warning("rel_verify event=%s: LLM не ответила: %s", query.event_id, e)
        return Verdict(ERROR, failure=e)
    verdict = _parse(raw, text)
    if verdict.verdict == ERROR and jobs is not None:
        await jobs.save(jobs.key(query), None)
    cost = float((meta or {}).get("cost_usd") or 0.0)
    verdict = Verdict(verdict.verdict, verdict.quote, cost)
    log.info("rel_verify event=%s %s: %s cost_usd=%.6f", query.event_id, query.predicate,
             verdict.verdict, cost)
    if verdict.verdict not in (ERROR, UNVERIFIED) and cache is not None:
        cache[query.key] = verdict
    return verdict


async def verify_many(
    items: Iterable[tuple[EdgeQuery, str]], *, cache: Cache | None = None,
    concurrency: int = DEFAULT_CONCURRENCY, poll_deadline_s: float | None = None,
    on_done: Callable[[EdgeQuery, Verdict], Awaitable[None]] | None = None,
    jobs: JudgeJobs | None = None,
) -> list[Verdict]:
    """Вердикты в порядке `items`, не больше `concurrency` вызовов одновременно.
    `on_done` вызывается по мере готовности — по нему пишется resumable-кэш."""
    gate = asyncio.Semaphore(concurrency)

    async def one(query: EdgeQuery, text: str) -> Verdict:
        async with gate:
            verdict = await verify_edge(query, text, cache=cache,
                                        poll_deadline_s=poll_deadline_s, jobs=jobs)
        if on_done is not None:
            await on_done(query, verdict)
        return verdict

    return list(await asyncio.gather(*(one(q, t) for q, t in items)))
