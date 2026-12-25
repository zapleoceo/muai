"""Ранжирование кандидатов.

Косинус считает Postgres по колонке halfvec и отдаёт колонкой `vec_sim`;
строка без него (события без вектора, режимы без вектора запроса) получает 0.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from vera_shared.redact_cut import mask_then_cut
from vera_shared.timeutil import utc_naive_now

from brain_search.identifier_rows import IDENTIFIER_RANK
from brain_search.query_parse import BOT_AUTHOR_WEIGHT, source_weight
from brain_search.recency import recency_bonus
from brain_search.rows import Candidate
from brain_search.source_links import source_url

FOCUS_BONUS = 1.0
FOCUS_RECENCY_FACTOR = 3.0
#: Длина `content_preview` в ответе /search.
PREVIEW_CHARS = 400


def row_similarity(row: Any, q_vec: list[float] | None) -> float:
    """Косинус из БД (`vec_sim`); у строки без него — 0."""
    if not q_vec:
        return 0.0
    vec_sim = Candidate.of(row).vec_sim
    return 0.0 if vec_sim is None else float(vec_sim)


def _order_key(item: tuple[float, Candidate]) -> tuple[bool, float, float]:
    """Точные тикет-попадания выше всего и между собой по свежести: иначе при
    равном rank=100 лимит отрезает самое новое обновление тикета."""
    score, c = item
    exact = float(c.rank or 0.0) >= IDENTIFIER_RANK
    return (exact, c.occurred_at.timestamp() if exact else 0.0, score)


def score_candidates(rows, q_vec: list[float] | None, acc_words: list[str],
                     *, recency: float = 0.0, now: datetime | None = None,
                     focus: frozenset[int] = frozenset()) -> list[tuple[float, Candidate]]:
    """(score, строка) по убыванию. Слагаемые намеренно разной величины:
    ts_rank×2 — прямое текстовое совпадение, косинус — смысловая близость,
    importance/200 — лёгкий наклон в сторону важного, +1 за совпадение по
    account (иначе англоязычное письмо проекта с rank=0 не поднимется).
    Множитель — вес источника и вес автора-бота (query_parse).

    `focus` — события человека из вопроса (`person_search`): +FOCUS_BONUS, и свежесть
    тогда считается только у них, иначе свежее чужое обходит старое про него."""
    out: list[tuple[float, Candidate]] = []
    now = now or utc_naive_now()
    for row in rows:
        c = Candidate.of(row)
        score = float(c.rank or 0.0) * 2.0 + row_similarity(c, q_vec)
        if c.importance:
            score += c.importance / 200.0
        if focus and c.id in focus:
            score += FOCUS_BONUS
        if not focus:
            score += recency_bonus(c.occurred_at, recency, now)
        elif c.id in focus:
            # внутри событий человека «последний» значит последний: свежесть сильнее
            score += recency_bonus(c.occurred_at, recency * FOCUS_RECENCY_FACTOR, now)
        account_l = (c.account or "").lower()
        if account_l and any(w in account_l for w in acc_words):
            score += 1.0
        score *= source_weight(c.source) * (BOT_AUTHOR_WEIGHT if c.is_bot else 1.0)
        out.append((score, c))
    out.sort(key=_order_key, reverse=True)
    return out


def score_rows(rows, q_vec: list[float] | None, acc_words: list[str],
               *, recency: float = 0.0, focus: frozenset[int] = frozenset(),
               limit: int | None = None) -> list[tuple[float, dict[str, Any]]]:
    """(score, превью) для ответа /search: сначала первые `limit`, потом маска и вырезка
    превью только у них (`mask_then_cut`), остальные кандидаты не маскируются зря."""
    ranked = score_candidates(rows, q_vec, acc_words, recency=recency, focus=focus)
    return [(score, {
        "event_id": c.id,
        "source": c.source,
        "source_url": source_url(c.source, c.source_event_id, c.source_permalink),
        "occurred_at": str(c.occurred_at),
        "content_preview": mask_then_cut(c.content_text, PREVIEW_CHARS),
        "importance": c.importance,
    }) for score, c in ranked[:limit]]
