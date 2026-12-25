"""Маска, потом вырезка (`vera_shared.redact_cut`): секрет на границе обрезки скрыт целиком.

В каждом тесте ключ стоит поперёк места разреза. При обратном порядке обрубок
`ghp_QQQQQQQQ` короче шаблона маски и уходит наружу; при правильном не остаётся
ни префикса, ни хвоста. Ключ синтетический: буква Q встречается только в нём.
"""
from __future__ import annotations

import ast
import logging
import os
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from brain_search import agent_tools, scoring, synthesis
from brain_search.agent_tools import SearchEventsArgs
from brain_search.context import tx_match
from brain_search.evidence import OMISSION_MARKER, PRIMARY_CHARS, evidence_excerpt
from brain_search.models import SearchResult
from brain_search.rows import Candidate
from vera_mcp import read_tools
from vera_mcp.room_event_tools import HISTORY_CHARS, room_inbox_event
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.graph.dedup_read import _msg_snippet
from vera_shared.graph.dossiers import _snippet
from vera_shared.ingest.envelope import message_body
from vera_shared.journal import proposals
from vera_shared.llm.broker_errors import _short
from vera_shared.money.facts import EXCERPT_RADIUS, extract_facts
from vera_shared.redact import redact_secrets
from vera_shared.redact_cut import mask_then_cut, mask_window
from vera_shared.redact_view import MASK, redact_view
from vera_shared.timeutil import utc_naive_now

os.environ.setdefault("TELEGRAM_BOT_TOKEN", "1:test")
os.environ.setdefault("OWNER_TELEGRAM_ID", "169510539")

ROOT = Path(__file__).resolve().parents[2]
SECRET = "ghp_" + "Q" * 36
#: Столько знаков ключа остаётся до разреза: `ghp_` и восемь Q, меньше шаблона маски.
KEEP = 12
MASKS = frozenset({"redact_view", "redact_secrets", "redact_passwords"})
CUTTERS = frozenset({"evidence_excerpt", "llm_excerpt", "clip", "clip_content", "clip_transcript",
                     "shorten", "substr"})


def straddle(cut: int, tail: str = " tail") -> str:
    """Текст, где разрез на `cut` знаке проходит через ключ: до разреза `KEEP` знаков ключа."""
    return "a" * (cut - KEEP - 1) + " " + SECRET + tail


def clean(text: str) -> bool:
    return "ghp_" not in text and "Q" not in text


def cand(event_id: int, text: str, rank: float = 1.0) -> Candidate:
    return Candidate(id=event_id, source="gmail", source_event_id=f"s{event_id}",
                     occurred_at=utc_naive_now(), content_text=text, importance=50,
                     embedding=None, rank=rank, account="a")


# ─── общая функция ──────────────────────────────────────────────────────────


def test_reverse_order_leaks_the_key_prefix():
    text = straddle(100)
    assert "ghp_" in redact_view(text[:100])
    out = mask_then_cut(text, 100)
    assert clean(out) and MASK in out and len(out) <= 100


def test_cut_may_be_a_function_and_the_mask_may_be_the_room_one():
    text = straddle(50)
    assert mask_then_cut(text, lambda masked: masked[-20:]) == redact_view(text)[-20:]
    assert mask_then_cut(text, 50, mask=redact_secrets) == redact_secrets(text)[:50]
    assert mask_then_cut(None, 10) == ""


def test_window_edge_inside_a_key_hides_the_whole_key():
    text = " " + SECRET + " " + "y" * 30 + " 100 USD rest"
    start = text.index("100 USD")
    radius = start - text.index(SECRET) - 30
    assert "Q" in text[start - radius:]
    got = mask_window(text, start, start + len("100 USD"), radius)
    assert clean(got) and "100 USD" in got


def _cuts(node: ast.AST) -> bool:
    for sub in ast.walk(node):
        if isinstance(sub, ast.Subscript) and isinstance(sub.slice, ast.Slice):
            part = sub.slice
            if part.upper is not None or isinstance(part.lower, ast.UnaryOp):
                return True
        if isinstance(sub, ast.Call) and _name(sub.func) in CUTTERS:
            return True
    return False


def _name(func: ast.expr) -> str | None:
    if isinstance(func, ast.Name):
        return func.id
    return func.attr if isinstance(func, ast.Attribute) else None


def _offenders(source: str) -> list[int]:
    return [node.lineno for node in ast.walk(ast.parse(source))
            if isinstance(node, ast.Call) and _name(node.func) in MASKS
            and any(_cuts(arg) for arg in node.args)]


def test_the_detector_sees_both_reverse_forms():
    assert _offenders("redact_view(text[:200])") == [1]
    assert _offenders("x = redact_secrets(evidence_excerpt(t, 9))") == [1]
    assert _offenders("redact_view(text)[:200]") == []
    assert _offenders("redact_tree(rows[:10])") == []


def test_no_mask_is_applied_to_already_cut_text():
    """Маска на уже обрезанном тексте запрещена: режут только через `mask_then_cut`."""
    found = []
    for base in (ROOT / "services", ROOT / "shared"):
        for path in sorted(base.rglob("*.py")):
            if "tests" in path.relative_to(ROOT).parts:
                continue
            found += [f"{path.relative_to(ROOT)}:{line}"
                      for line in _offenders(path.read_text(encoding="utf-8"))]
    assert found == []


# ─── brain-search ───────────────────────────────────────────────────────────


def _result(event_id: int) -> SearchResult:
    return SearchResult(score=1.0, event_id=event_id, source="gmail", source_url=None,
                        occurred_at="2026-10-09 09:00:00", content_preview="", importance=50)


def _excerpt_text() -> str:
    head = (PRIMARY_CHARS - len(OMISSION_MARKER)) * 2 // 3
    return straddle(head, " " + "b" * PRIMARY_CHARS)


def test_build_context_masks_the_event_before_the_excerpt():
    text = _excerpt_text()
    assert "ghp_" in redact_view(evidence_excerpt(text, PRIMARY_CHARS))
    out = synthesis.build_context([_result(7)], {7: cand(7, text)})
    assert clean(out) and MASK in out


@pytest.mark.asyncio
async def test_agent_search_preview_masks_before_the_excerpt(monkeypatch):
    monkeypatch.setattr(agent_tools, "search_ranked",
                        AsyncMock(return_value=(None, [(1.0, cand(7, _excerpt_text()))])))
    res = await agent_tools._exec_search_events(SearchEventsArgs(q="x"))
    assert clean(res["events"][0]["preview"])


@pytest.mark.asyncio
async def test_agent_tool_error_masks_before_the_cut(monkeypatch):
    message = straddle(300 - len("RuntimeError: "))
    monkeypatch.setattr(agent_tools, "_dispatch", AsyncMock(side_effect=RuntimeError(message)))
    res = await agent_tools.execute_tool(SimpleNamespace(name="tg", invoker="x"), {})
    assert clean(res["error"]) and len(res["error"]) <= 300


def test_search_preview_masks_before_the_cut():
    ((_score, info),) = scoring.score_rows([cand(7, straddle(scoring.PREVIEW_CHARS))], None, [])
    assert clean(info["content_preview"]) and len(info["content_preview"]) <= scoring.PREVIEW_CHARS


def test_only_the_first_limit_previews_are_masked(monkeypatch):
    calls = []

    def spy(text, cut, **kw):
        calls.append(text)
        return mask_then_cut(text, cut, **kw)

    monkeypatch.setattr(scoring, "mask_then_cut", spy)
    rows = [cand(1, "low", rank=0.1), cand(2, straddle(scoring.PREVIEW_CHARS), rank=0.9),
            cand(3, "mid", rank=0.5)]
    ranked = scoring.score_rows(rows, None, [], limit=1)
    assert [info["event_id"] for _s, info in ranked] == [2] and len(calls) == 1
    assert clean(ranked[0][1]["content_preview"])
    assert [r.event_id for r in synthesis.ranked_results(rows, None, None, 2)] == [2, 3]


def test_transaction_excerpt_masks_before_the_window():
    word = " списано "
    lead = "z" * 10 + " " + SECRET + " "
    body = lead + "y" * (tx_match.EXCERPT_RADIUS - KEEP - 1 - len(word)) + word + "$1500 за хостинг"
    hit = tx_match.find_amount(body, Decimal("1500"), "usd")
    key = body.index(SECRET)
    assert key < hit.start - tx_match.EXCERPT_RADIUS < key + len(SECRET)
    got = tx_match._excerpt(body, hit)
    assert clean(got) and "$1500" in got


def test_money_fact_excerpt_masks_before_the_window():
    content = "---\n" + "z" * 10 + " " + SECRET + " " + "y" * (EXCERPT_RADIUS - KEEP - 2) + " 100 USD"
    body = message_body(content)
    key = body.index(SECRET)
    assert key < body.index("100 USD") - EXCERPT_RADIUS < key + len(SECRET)
    (fact,) = extract_facts(content)
    assert clean(fact.excerpt) and "100 USD" in fact.excerpt


# ─── MCP ────────────────────────────────────────────────────────────────────


def _event(ident: int, text: str, minutes: int) -> EventRow:
    return EventRow(id=ident, source="telegram", source_event_id=str(ident), account="acc",
                    content_text=text, transcript_text=text,
                    occurred_at=utc_naive_now() - timedelta(minutes=minutes), triage_status="done",
                    metadata_={"chat_id": 7, "chat_type": "user"})


@pytest.mark.asyncio
async def test_get_event_masks_before_max_chars(sqlite_db):
    async with get_session() as s:
        s.add(_event(1, straddle(100), 5))
        await s.commit()
    got = await read_tools.get_event(1, max_chars=100)
    assert clean(got["content_text"]) and clean(got["transcript_text"]) and got["content_truncated"]


@pytest.mark.asyncio
async def test_inbox_event_and_its_dialog_mask_before_the_cut(sqlite_db):
    async with get_session() as s:
        s.add_all([_event(1, straddle(HISTORY_CHARS), 10), _event(2, straddle(100), 5)])
        await s.commit()
    ctx = SimpleNamespace(request_context=SimpleNamespace(
        request=SimpleNamespace(scope={"mcp_client": "claude-duet"})))
    got = await room_inbox_event(2, ctx, max_chars=100)
    assert clean(got["text"]) and clean(got["transcript"]) and got["truncated"]
    (earlier,) = got["history"]
    assert earlier["id"] == 1 and clean(earlier["text"]) and earlier["truncated"]
    assert len(earlier["text"]) <= HISTORY_CHARS


# ─── досье, ошибки брокера, бот, предложения ───────────────────────────────


@pytest.mark.parametrize("snippet", [_msg_snippet, _snippet])
def test_dossier_samples_mask_before_the_cut(snippet):
    got = snippet("Author: A\n---\n" + straddle(160))
    assert clean(got) and len(got) <= 160


def test_broker_error_body_masks_before_the_cut():
    got = _short(straddle(200))
    assert clean(got) and len(got) <= 200


@pytest.mark.asyncio
async def test_bot_save_event_log_masks_before_the_cut(caplog):
    from bot_telegram.brain import save_event
    http = MagicMock()
    http.__aenter__.return_value.post = AsyncMock(
        return_value=MagicMock(status_code=500, text=straddle(200)))
    with patch("bot_telegram.brain.httpx.AsyncClient", return_value=http), \
            caplog.at_level(logging.WARNING):
        await save_event(1, 1, "user", "hi")
    assert "HTTP 500" in caplog.text and clean(caplog.text)


@pytest.mark.asyncio
async def test_hide_proposal_excerpt_masks_before_the_cut(sqlite_db):
    async with get_session() as s:
        s.add(_event(1, straddle(proposals.PREVIEW_CHARS), 5))
        await s.commit()
    preview = await proposals._check_target("hide_event", {"event_id": 1})
    assert clean(preview["excerpt"]) and len(preview["excerpt"]) <= proposals.PREVIEW_CHARS
