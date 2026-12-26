"""brain-search `/search` с `retrieve_only`: та же выборка и ранжирование, но без синтеза
ответа LLM и без отчётов — найденные события сразу (SIM: память СимДимы ждёт секунды, а
синтез идёт десятки секунд). Данные синтетические."""
from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest
from brain_search import app, budget, search_service
from brain_search.models import SearchQuery
from brain_search.retrieval_select import Candidates
from brain_search.rows import Candidate
from brain_search.synthesis import ranked_results

_WHEN = datetime(2026, 10, 9, 9, tzinfo=UTC)


def _cand(event_id: int, text: str, *, rank: float) -> Candidate:
    return Candidate(id=event_id, source="telegram", source_event_id=f"s{event_id}",
                     occurred_at=_WHEN, content_text=text, importance=50,
                     embedding=None, rank=rank, account="a")


def _wire(monkeypatch, rows):
    monkeypatch.setattr(app, "check_internal_secret", lambda _s: None)
    report = AsyncMock(return_value=None)
    monkeypatch.setattr(search_service, "try_report", report)
    monkeypatch.setattr(search_service, "embed_query", AsyncMock(return_value=None))
    fetch = AsyncMock(return_value=Candidates(rows, "fts"))
    monkeypatch.setattr(search_service, "fetch_candidates", fetch)
    synth = AsyncMock()
    monkeypatch.setattr(search_service, "synthesize", synth)
    return report, fetch, synth


@pytest.mark.asyncio
async def test_retrieve_only_returns_the_ranked_events_without_synthesis(monkeypatch):
    rows = [_cand(1, "пицца с ананасом", rank=0.2), _cand(2, "люблю фо бо", rank=0.9),
            _cand(3, "суп", rank=0.5)]
    report, fetch, synth = _wire(monkeypatch, rows)

    resp = await app.search(SearchQuery(q="что я люблю есть", limit=2, retrieve_only=True,
                                        filters={"author_ids": [18]}), "s")

    assert resp.answer == "" and resp.provider is None and resp.cost_usd == 0.0
    assert [r.event_id for r in resp.results] == [
        r.event_id for r in ranked_results(rows, None, [], 2)]
    assert len(resp.results) == 2
    synth.assert_not_awaited()
    report.assert_not_awaited()
    assert fetch.await_args.kwargs["links"].flt.author_ids == (18,)
    assert fetch.await_args.kwargs["budget"] is budget.DEFAULT,         "retrieve_only без budget — полная выдача, без потолков времени"


@pytest.mark.asyncio
async def test_without_the_flag_the_answer_is_still_synthesized(monkeypatch):
    rows = [_cand(1, "люблю фо бо", rank=0.9)]
    _report, fetch, synth = _wire(monkeypatch, rows)
    synth.return_value = "sentinel"

    assert await app.search(SearchQuery(q="что я люблю есть", use_agent=False), "s") == "sentinel"
    synth.assert_awaited_once()
    assert fetch.await_args.kwargs["budget"] is budget.DEFAULT


def test_ranked_results_cut_to_the_limit_and_redact_secrets():
    rows = [_cand(1, "токен ghp_" + "a" * 36, rank=0.9), _cand(2, "обычный текст", rank=0.1)]

    results = ranked_results(rows, None, None, 1)

    assert len(results) == 1 and results[0].event_id == 1
    assert "ghp_" + "a" * 36 not in results[0].content_preview


@pytest.mark.asyncio
async def test_live_budget_only_on_explicit_request(monkeypatch):
    """Звонок SIM просит budget="live": потолки 2 с; остальные retrieve_only — нет."""
    _report, fetch, _synth = _wire(monkeypatch, [_cand(1, "люблю фо бо", rank=0.9)])

    await app.search(SearchQuery(q="что я люблю есть", retrieve_only=True,
                                 budget="live"), "s")

    assert fetch.await_args.kwargs["budget"] is budget.LIVE
    assert budget.LIVE.fts_timeout_ms and budget.LIVE.ann_timeout_ms
    assert budget.DEFAULT.fts_timeout_ms > budget.LIVE.fts_timeout_ms and budget.DEFAULT.ann_timeout_ms is None


def test_unknown_budget_is_rejected():
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        SearchQuery(q="x", budget="fast")
