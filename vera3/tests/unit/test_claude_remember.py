"""gateway.claude — /v1/memory/remember (= /v1/claude/remember): exact + semantic dedup."""
# ruff: noqa: I001  # imports intentionally split around env setup
from __future__ import annotations

import os
from unittest.mock import AsyncMock, MagicMock, patch

# Set env BEFORE gateway imports — config reads at module load.
os.environ.setdefault("INTERNAL_SECRET", "test-internal-secret")
os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///:memory:")

import pydantic  # noqa: E402
import pytest  # noqa: E402
from fastapi import HTTPException  # noqa: E402

from gateway.auth import check_internal_secret  # noqa: E402
from gateway.claude import RememberRequest  # noqa: E402
from vera_shared.llm.client import LLMCallFailed  # noqa: E402
from vera_shared.memory.neighbour import (  # noqa: E402
    AMBIGUOUS_THRESHOLD,
    Neighbour,
    find_neighbour,
)
from vera_shared.memory.remember import MEMORY_SOURCES  # noqa: E402
from vera_shared.memory.store import content_hash as _content_hash  # noqa: E402


# ─── Pure functions ────────────────────────────────────────────────────────


def test_content_hash_stable():
    """Same input → same hash. Whitespace stripped."""
    assert _content_hash("hello") == _content_hash("hello")
    assert _content_hash("  hello  ") == _content_hash("hello")
    assert _content_hash("hello") != _content_hash("hello!")


def test_content_hash_length_16():
    assert len(_content_hash("any input here")) == 16


def test_content_hash_unicode_safe():
    """Cyrillic + emoji must hash without exception."""
    h = _content_hash("Дима живёт в Джакарте 🌴")
    assert len(h) == 16


# ─── Schema validation ─────────────────────────────────────────────────────


def test_remember_request_validates_kind():
    # valid kinds
    for k in ("fact", "decision", "todo", "preference"):
        RememberRequest(text="some fact", kind=k)
    # invalid
    with pytest.raises(pydantic.ValidationError):
        RememberRequest(text="some fact", kind="random")


def test_remember_request_min_text_length():
    with pytest.raises(pydantic.ValidationError):
        RememberRequest(text="x")


def test_remember_request_max_text_length():
    with pytest.raises(pydantic.ValidationError):
        RememberRequest(text="x" * 8001)


def test_remember_request_defaults():
    r = RememberRequest(text="hello world")
    assert r.kind == "fact"
    assert r.context is None
    assert r.tags == []


def test_remember_request_max_tags():
    with pytest.raises(pydantic.ValidationError):
        RememberRequest(text="hello world", tags=["t"] * 11)


# ─── Internal secret check ─────────────────────────────────────────────────


def test_check_internal_secret_accepts_correct():
    check_internal_secret("test-internal-secret")   # no raise


def test_check_internal_secret_rejects_wrong():
    with pytest.raises(HTTPException) as exc:
        check_internal_secret("wrong")
    assert exc.value.status_code == 401


def test_check_internal_secret_rejects_missing():
    with pytest.raises(HTTPException) as exc:
        check_internal_secret(None)
    assert exc.value.status_code == 401


def test_check_internal_secret_fails_closed_when_unconfigured(monkeypatch):
    """Security fix: an empty/unset INTERNAL_SECRET used to fail OPEN
    (any caller, even with no header, passed). Must now reject everyone —
    a misconfigured deployment should be locked down, not wide open."""
    from gateway import config as gw_config
    monkeypatch.setattr(gw_config, "_settings", None)
    monkeypatch.setenv("INTERNAL_SECRET", "")
    with pytest.raises(HTTPException) as exc:
        check_internal_secret(None)
    assert exc.value.status_code == 401
    with pytest.raises(HTTPException):
        check_internal_secret("anything")


# ─── Semantic neighbour finder ─────────────────────────────────────────────


@pytest.mark.asyncio
async def test_find_semantic_neighbour_returns_none_on_embed_fail():
    """If broker is down, semantic check must skip gracefully (return None),
    NOT crash the endpoint — exact dedup still works."""
    with patch("vera_shared.memory.neighbour.embed",
               AsyncMock(side_effect=LLMCallFailed("broker down"))):
        result = await find_neighbour("hello", MEMORY_SOURCES, "claude")
    assert result == (None, None)


@pytest.mark.asyncio
async def test_find_semantic_neighbour_returns_none_on_empty_vectors():
    with patch("vera_shared.memory.neighbour.embed", AsyncMock(return_value=[])):
        result = await find_neighbour("hello", MEMORY_SOURCES, "claude")
    assert result == (None, None)


class _FakeSessionCtx:
    def __init__(self, session):
        self._session = session

    async def __aenter__(self):
        return self._session

    async def __aexit__(self, *exc):
        return False


def _db_session(best):
    """Единственный execute — ближайший по halfvec (.first())."""
    result = MagicMock()
    result.first.return_value = best
    session = MagicMock()
    session.execute = AsyncMock(return_value=result)
    return session


async def _neighbour(session, vector=None):
    with patch("vera_shared.memory.neighbour.embed",
               AsyncMock(return_value=[vector or [1.0, 0.0]])),          patch("vera_shared.memory.neighbour.get_session",
               MagicMock(return_value=_FakeSessionCtx(session))):
        return await find_neighbour("hello", MEMORY_SOURCES, "claude")


@pytest.mark.asyncio
async def test_find_semantic_neighbour_takes_the_database_cosine():
    q_vec, match = await _neighbour(_db_session((2, 0.97, "hi")))
    assert q_vec == [1.0, 0.0]                     # вектор отдаётся для записи
    assert match == Neighbour(2, 0.97, "hi")


@pytest.mark.asyncio
async def test_find_semantic_neighbour_none_when_below_threshold():
    q_vec, match = await _neighbour(_db_session((1, 0.10, "hi")))
    assert q_vec == [1.0, 0.0]   # даже без матча вектор идёт в event_embeddings
    assert match is None


@pytest.mark.asyncio
async def test_find_semantic_neighbour_none_when_no_candidates():
    _q, match = await _neighbour(_db_session(None))
    assert match is None


@pytest.mark.asyncio
async def test_semantic_dedup_queries_only_the_vector_column():
    """Без JSONB-перебора: один запрос по halfvec. Каст запроса — без
    размерности: pgvector сверяет её с колонкой при сравнении. 13.09.2026
    зашитая `halfvec(1024)` уронила CI — интеграционный тест держит колонку
    `halfvec(3)`, и сравнение отказалось работать."""
    session = _db_session((1, 0.97, "hi"))
    await _neighbour(session)
    assert session.execute.await_count == 1
    sql = str(session.execute.await_args_list[0].args[0])
    assert "CAST(:q AS halfvec)" in sql and "halfvec(" not in sql
    assert "ee.embedding," not in sql and "jsonb" not in sql.lower()


# ─── Constants ─────────────────────────────────────────────────────────────


def test_unrelated_facts_stay_below_the_threshold():
    assert 0.7 < AMBIGUOUS_THRESHOLD < 0.94


@pytest.mark.asyncio
async def test_neighbour_in_grey_zone_is_returned_for_the_judge():
    _q, match = await _neighbour(_db_session((3, 0.85, "hi")))
    assert match == Neighbour(3, 0.85, "hi")


@pytest.mark.asyncio
async def test_similar_facts_are_searched_among_all_memory_without_a_time_limit():
    """Похожее ищем среди всех фактов памяти (claude и vera_memory), без срока,
    и мимо общего ANN-индекса: он отфильтровал бы факты памяти до пустоты."""
    session = _db_session(None)
    await _neighbour(session)
    query, params = session.execute.await_args_list[0].args
    sql = str(query)
    assert params["sources"] == ["claude", "vera_memory"]
    assert "e.account = :scope" in sql and params["scope"] == "claude"
    assert "received_at" not in sql and ":since" not in sql
    assert params["skipped"] == ["hidden", "superseded"]
    assert ") + 0" in sql
