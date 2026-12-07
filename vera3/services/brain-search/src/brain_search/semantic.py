"""Смысловой шаг целиком: ANN по векторам событий и по кускам — параллельно.

Замер на проде 08.12.2026 (фильтр author_ids=[18], холодный кэш): индекс
событий 2.7 с, индекс кусков ещё 1.0 с — одним UNION ALL они шли друг за
другом. Каждый шаг в своей сессии, и общее время — максимум, а не сумма.
"""
from __future__ import annotations

import asyncio
from typing import Any

from vera_shared.db.chunk_vectors import chunk_ann_available
from vera_shared.db.engine import get_session

from brain_search.ann import ANN_POOL, fetch_ann_rows
from brain_search.rows import Candidate


async def _leg(q_vec: list[float], where: str, params: dict[str, Any], *,
               scoped: bool, chunks: bool, timeout_ms: int | None,
               scoped_k: int | None) -> list[Any]:
    async with get_session() as s:
        return await fetch_ann_rows(s, q_vec, where, params, scoped=scoped,
                                    chunks=chunks, timeout_ms=timeout_ms, scoped_k=scoped_k)


def merge_legs(*legs: list[Any]) -> list[Any]:
    """Одна строка на событие с лучшим косинусом, по убыванию, не больше ANN_POOL —
    то же, что делал `MAX(sim) … GROUP BY event_id` общего запроса."""
    best: dict[int, Any] = {}
    for rows in legs:
        for r in rows:
            sim = Candidate.of(r).vec_sim or 0.0
            kept = best.get(r[0])
            if kept is None or sim > (Candidate.of(kept).vec_sim or 0.0):
                best[r[0]] = r
    ranked = sorted(best.values(), key=lambda r: Candidate.of(r).vec_sim or 0.0,
                    reverse=True)
    return ranked[:ANN_POOL]


async def fetch_semantic(q_vec: list[float], where: str, params: dict[str, Any], *,
                         scoped: bool = False, timeout_ms: int | None = None,
                         scoped_k: int | None = None) -> list[Any]:
    kinds = [False, True] if await chunk_ann_available() else [False]
    legs = await asyncio.gather(*(
        _leg(q_vec, where, params, scoped=scoped, chunks=chunks,
             timeout_ms=timeout_ms, scoped_k=scoped_k)
        for chunks in kinds))
    return merge_legs(*legs)
