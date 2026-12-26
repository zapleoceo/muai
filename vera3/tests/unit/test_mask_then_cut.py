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
from brain_triage import prompts
from dashboard.console.department import listener, listener_repo
from dashboard.console.finance import obligations_api
from dashboard.console.inbox import context
from dashboard.console.inbox import policy as inbox_policy
from dashboard.console.inbox import repo as inbox_repo
from dashboard.console.inbox.policy import preview, shown_text
from media_worker import recognize
from vera_mcp import read_tools
from vera_mcp.room_event_tools import HISTORY_CHARS, room_inbox_event
from vera_shared import redact_cut
from vera_shared import redact_view as redact_view_module
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.graph.dedup_read import _msg_snippet
from vera_shared.graph.dossiers import _snippet
from vera_shared.ingest.envelope import message_body
from vera_shared.journal import proposals
from vera_shared.links import read as links_read
from vera_shared.llm.broker_errors import _short
from vera_shared.money.facts import EXCERPT_RADIUS, extract_facts
from vera_shared.redact import redact_secrets
from vera_shared.redact_cut import MaskedWindows, mask_then_cut, masked_line
from vera_shared.redact_view import MASK, redact_view
from vera_shared.search_client import SearchUnavailable, search_brain
from vera_shared.timeutil import utc_naive_now
from vera_shared.tools.http_client import HTTPTool

os.environ.setdefault("TELEGRAM_BOT_TOKEN", "1:test")
os.environ.setdefault("OWNER_TELEGRAM_ID", "169510539")

ROOT = Path(__file__).resolve().parents[2]
SECRET = "ghp_" + "Q" * 36
#: Столько знаков ключа остаётся до разреза: `ghp_` и восемь Q, меньше шаблона маски.
KEEP = 12
MASKS = frozenset({"redact_view", "redact_secrets", "redact_passwords", "redact_tree", "redact_fields"})
#: У этих срез самого аргумента — «первые N записей», а не обрезка текста.
TREE_MASKS = frozenset({"redact_tree", "redact_fields"})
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


def test_a_pem_header_does_not_open_the_rest_of_a_list():
    listed = "пароли:\nZq1synthetic77\nZq2synthetic88\n-----BEGIN CERTIFICATE-----"
    assert masked_line(listed) == redact_view(" ".join(listed.split()))
    assert "synthetic" not in masked_line(listed)
    assert "synthetic" not in MaskedWindows(listed).around(0, len(listed), 10)


def test_a_multiline_pem_is_hidden_before_the_line_breaks_go():
    assert "QQQQ" not in masked_line(f"вот ключ\n{PEM}\nконец")


def test_window_edge_inside_a_key_hides_the_whole_key():
    text = " " + SECRET + " " + "y" * 30 + " 100 USD rest"
    start = text.index("100 USD")
    radius = start - text.index(SECRET) - 30
    assert "Q" in text[start - radius:]
    got = MaskedWindows(text).around(start, start + len("100 USD"), radius)
    assert clean(got) and "100 USD" in got


def _cuts(node: ast.AST, skip: set[int] = frozenset()) -> bool:
    for sub in ast.walk(node):
        if id(sub) not in skip and isinstance(sub, ast.Subscript) and isinstance(sub.slice, ast.Slice):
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
    """Только то, что видно в самом вызове: срез, сделанный другой функцией, переменной
    выше или в SQL, этот тест не увидит — такие места проверяют тесты поведения."""
    tree = ast.parse(source)
    # len(mask(text[:at])) — подсчёт позиции, текст наружу не уходит
    counted = {id(arg) for node in ast.walk(tree) if isinstance(node, ast.Call) and _name(node.func) == "len"
               for arg in node.args}
    found = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or _name(node.func) not in MASKS or id(node) in counted:
            continue
        skip: set[int] = set()
        if _name(node.func) in TREE_MASKS:  # rows[:n] и «for row in rows[a:b]» — страница списка
            skip = {id(arg) for arg in node.args}
            skip |= {id(sub.iter) for sub in ast.walk(node) if isinstance(sub, ast.comprehension)}
        if any(_cuts(arg, skip) for arg in node.args):
            found.append(node.lineno)
    return found


def test_the_detector_sees_both_reverse_forms():
    assert _offenders("redact_view(text[:200])") == [1]
    assert _offenders("x = redact_secrets(evidence_excerpt(t, 9))") == [1]
    assert _offenders("redact_tree({'body': r.text[:300]})") == [1]
    assert _offenders("redact_fields(dict(text=text[:9]))") == [1]
    assert _offenders("redact_view(text)[:200]") == []
    assert _offenders("redact_tree(rows[:10])") == []
    assert _offenders("redact_tree({'items': [row(x) for x in rows[a:b]]})") == []
    assert _offenders("len(redact_view(text[:at]))") == []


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


# ─── метка и значение на разных строках ────────────────────────────────────

VALUE = "Zk9synthetic77Zk9synthetic77"
SPLIT = "Bearer\n" + VALUE


def test_line_break_between_label_and_value_is_collapsed_before_the_mask():
    assert VALUE in redact_view(SPLIT)
    assert VALUE not in _short(SPLIT)
    (fact,) = extract_facts("---\n" + SPLIT + " 100 USD")
    assert VALUE not in fact.excerpt and "100 USD" in fact.excerpt
    body = SPLIT + " списано $1500"
    assert VALUE not in tx_match._excerpt(body, tx_match.find_amount(body, Decimal("1500"), "usd"))


LABEL_SPLIT = "пароль\n" + VALUE
PEM = "-----BEGIN " + "PRIVATE KEY-----\n" + "\n".join(["QQQQ" * 16] * 3) + "\n-----END " + "PRIVATE KEY-----"


def _link_preview(text: str) -> str:
    return links_read._preview({"id": 1, "source": "gmail", "account": None, "occurred_at": utc_naive_now(),
                                "chat": None, "content_text": text, "importance": None,
                                "project": None})["content_preview"]


@pytest.mark.parametrize("snippet", [_msg_snippet, _snippet, _link_preview])
def test_message_samples_collapse_lines_before_the_mask(snippet):
    assert VALUE in redact_view(SPLIT) and VALUE in redact_view(LABEL_SPLIT)
    assert VALUE not in snippet(SPLIT) and VALUE not in snippet(LABEL_SPLIT)
    assert clean(snippet("ключ\n" + PEM + "\nконец")) and "конец" in snippet("ключ\n" + PEM + "\nконец")


def test_multiline_key_is_masked_in_one_line_texts():
    text = "ключ\n" + PEM + "\nсписано 100 USD"
    assert clean(_short(text)) and "100 USD" in _short(text)
    start = text.index("100 USD")
    around = MaskedWindows(text).around(start, start + 7, 60)
    assert clean(around) and around.endswith("списано 100 USD")


def test_the_event_is_masked_once_for_all_its_amounts(monkeypatch):
    calls = []
    monkeypatch.setattr(redact_cut, "redact_view", lambda text: calls.append(text) or redact_view(text))
    facts = extract_facts("---\n" + "оплата 100 USD и ещё 200 USD, потом 300 USD " * 3)
    assert len(facts) == 3 and len(calls) == 1


# ─── тела ответов сервисов ─────────────────────────────────────────────────


def _http(status: int, body: str) -> MagicMock:
    client = MagicMock()
    client.__aenter__.return_value.post = AsyncMock(return_value=MagicMock(status_code=status, text=body))
    return MagicMock(return_value=client)


@pytest.mark.asyncio
async def test_tool_and_search_error_bodies_mask_before_the_cut():
    spec = SimpleNamespace(name="tg.send")
    with patch("vera_shared.tools.http_client.httpx.AsyncClient", _http(500, straddle(500))):
        got = await HTTPTool(spec, "http://x").exec()
    assert clean(got["body"])
    with patch("vera_shared.search_client.httpx.AsyncClient", _http(500, straddle(300))), \
            pytest.raises(SearchUnavailable) as failed:
        await search_brain("http://x", "s", "q")
    assert clean(str(failed.value.detail))


@pytest.mark.asyncio
async def test_media_error_bodies_mask_before_the_cut(monkeypatch):
    monkeypatch.setattr(recognize, "get_agent", AsyncMock(return_value={"id": "a", "version": 1, "prompt": "p"}))
    with patch("media_worker.recognize.httpx.AsyncClient", _http(500, straddle(200))):
        _data, _mime, error = await recognize._download(1, 2)
        assert clean(error)
        with pytest.raises(RuntimeError) as failed:
            await recognize._recognize_audio(b"x", "audio/ogg")
    assert clean(str(failed.value))


# ─── модель: разбор, знания, основания долгов ──────────────────────────────


def test_triage_prompt_masks_before_the_excerpt():
    text = straddle(prompts.BATCH_EVENT_CHARS // 2, " " + "b" * 20000)
    row = SimpleNamespace(id=1, source="gmail", account="a", content_text=text, metadata_={},
                          occurred_at=utc_naive_now(), category=None, triage_metadata=None)
    for messages in (prompts.build_single_prompt(row), prompts.build_batch_prompt([row])):
        assert "ghp_" not in str(messages)


@pytest.mark.asyncio
async def test_obligation_source_is_masked_when_stored(sqlite_db):
    async with get_session() as s:
        s.add(EventRow(id=1, source="telegram", source_event_id="1", account="acc", project="personal",
                       content_text=straddle(obligations_api.EXCERPT), occurred_at=utc_naive_now(),
                       triage_status="done"))
        await s.commit()
    async with get_session() as s:
        ((_ident, excerpt),) = await obligations_api._personal_events(s, [1])
    assert clean(excerpt)


# ─── Пульт: списки входящих и подписки ─────────────────────────────────────


@pytest.mark.asyncio
async def test_inbox_lists_cut_long_text_after_the_mask(sqlite_db):
    async with get_session() as s:
        s.add_all([_event(1, straddle(inbox_repo.LIST_CHARS), 5), _event(2, straddle(600), 6),
                   _event(3, "коротко password: abcdefgh", 7)])
        await s.commit()
    rows = {r["id"]: r for r in await inbox_repo.events(ids=[1, 2, 3], sources=("telegram",))}
    assert len(rows[1]["content"]) == inbox_repo.LIST_CHARS and clean(shown_text(rows[1]))
    assert rows[3]["content"] == "коротко password: abcdefgh"  # короткий текст читают разборщики как есть
    near = await inbox_repo.neighbours([rows[3]])
    assert len(near) == 2 and all(len(r["content"]) == inbox_repo.NEIGHBOUR_CHARS for r in near)
    assert all(clean(shown_text(r)) and clean(preview(r)[1]) for r in near)


def _count_masks(monkeypatch) -> list[str]:
    """Тексты, прошедшие через `redact_view`, каким бы именем её ни вызвали."""
    calls = []
    first = redact_view_module.redact_passwords
    monkeypatch.setattr(redact_view_module, "redact_passwords",
                        lambda text, mask: calls.append(text) or first(text, mask))
    return calls


@pytest.mark.asyncio
async def test_only_neighbours_sent_to_the_model_are_masked(sqlite_db, monkeypatch):
    async with get_session() as s:
        s.add_all([_event(i, "a" * 80 + straddle(520), 5) for i in range(1, 31)] + [_event(99, "новое", 6)])
        await s.commit()
    calls = _count_masks(monkeypatch)
    (row,) = await inbox_repo.events(ids=[99], sources=("telegram",))
    body, _links = await context.packet([row])
    assert sum(SECRET in text for text in calls) == 5
    sent = body["inputs"][0]["context"]
    assert len(sent) == 5 and clean(str(sent))


@pytest.mark.asyncio
async def test_events_leave_masking_to_the_shown_rows(sqlite_db, monkeypatch):
    async with get_session() as s:
        s.add_all([_event(i, straddle(inbox_repo.LIST_CHARS), 5) for i in range(1, 4)])
        await s.commit()
    calls = _count_masks(monkeypatch)
    rows = await inbox_repo.events(ids=[1, 2, 3], sources=("telegram",))
    assert calls == []
    assert clean(shown_text(rows[0])) and len(calls) == 1


@pytest.mark.asyncio
async def test_feed_without_text_reads_it_step_like_the_full_list(sqlite_db):
    long = "password: " + "Zk9synthetic77" * 40 + " " + "я" * 3700 + " IT STEP"
    assert long.index("IT STEP") > inbox_repo.LIST_CHARS > redact_view(long).index("IT STEP")
    async with get_session() as s:
        s.add(_event(1, long, 5))
        await s.commit()
    full, short = [(await inbox_repo.events(ids=[1], sources=("telegram",), text=text))[0]
                   for text in (True, False)]
    assert not inbox_policy.work(full, set()) and not inbox_policy.work(short, set())
    # Метки, которую не прочёл отбор, нет и в показанном тексте.
    assert "IT STEP" not in shown_text(full) and clean(shown_text(full))


@pytest.mark.asyncio
async def test_listener_preview_masks_the_whole_text(sqlite_db):
    token = "eyJ" + "a1B2" * 400 + ".eyJ" + "c3D4" * 100 + ".sign12345"
    head = "password: " + "Zk9synthetic77" * 2
    async with get_session() as s:
        s.add(_event(1, head + " " + token + " " + SECRET, 5))
        await s.commit()
    async with get_session() as s:
        (row,) = await listener_repo.page(s, "vera", "telegram", {"last": 0, "high": 1}, 5)
    body = listener._payload("vera", "telegram", row)
    assert clean(body["content_text"]) and "a1B2a1B2" not in body["content_text"]
