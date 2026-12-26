"""План 6.3: единый вход памяти — «запомни» (remember_fact) и «найди» (memory.find)."""
from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import AsyncMock, patch

os.environ.setdefault("INTERNAL_SECRET", "test-internal-secret")
os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///:memory:")

import pytest  # noqa: E402
import yaml  # noqa: E402
from fastapi import HTTPException  # noqa: E402
from vera_shared.llm import (  # noqa: E402
    broker_client,
    broker_errors,
    broker_job_calls,
    queue_route,
)
from vera_shared.llm.client import LLMCallFailed  # noqa: E402
from vera_shared.memory import find as mf  # noqa: E402
from vera_shared.memory import judge  # noqa: E402
from vera_shared.memory import model as memory_model  # noqa: E402
from vera_shared.memory import neighbour as neighbour_rules  # noqa: E402
from vera_shared.memory import remember as rem  # noqa: E402
from vera_shared.memory.neighbour import Neighbour  # noqa: E402


class _Session:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


def _near(similarity, text="старый факт"):
    return Neighbour(5, similarity, text)


def _flow(*, exact=None, neighbour=None, verdict=None, models=True, unchanged=True):
    """Подменяет SQL и модель; возвращает моки записи для проверки решения."""
    insert = AsyncMock(return_value=rem.RememberOutcome(10, False))
    update = AsyncMock(return_value=rem.RememberOutcome(5, True, "updated", 5, 0.95))
    hidden = AsyncMock(return_value=77)
    embed_search = AsyncMock(return_value=([1.0], neighbour))
    same = AsyncMock(return_value=verdict)
    patches = [
        patch.object(rem, "find_exact", AsyncMock(return_value=exact)),
        patch.object(rem, "get_session", _Session),
        patch.object(rem, "lock_facts", AsyncMock()),
        patch.object(rem, "find_neighbour", embed_search),
        patch.object(rem, "_unchanged", AsyncMock(return_value=unchanged)),
        patch.object(neighbour_rules, "models_ready", lambda: models),
        patch.object(judge, "same_fact", same),
        patch.object(rem, "_insert", insert),
        patch.object(rem, "_update", update),
        patch.object(rem, "insert_hidden", hidden),
    ]
    return patches, {"insert": insert, "update": update, "hidden": hidden,
                     "search": embed_search, "judge": same}


async def _run(text="Дима живёт в Джакарте", **kw):
    trusted = kw.pop("trusted", True)
    patches, mocks = _flow(**kw)
    for p in patches:
        p.start()
    try:
        outcome = await rem.remember_fact(text, trusted=trusted, confidence=0.7)
    finally:
        for p in patches:
            p.stop()
    return outcome, mocks


@pytest.mark.asyncio
async def test_exact_repeat_is_not_written():
    outcome, m = await _run(exact=(4, "done"))
    assert (outcome.event_id, outcome.dedup_reason) == (4, "exact")
    m["search"].assert_not_awaited()
    m["insert"].assert_not_awaited()
    m["update"].assert_not_awaited()


@pytest.mark.asyncio
async def test_same_words_are_updated_without_the_model():
    outcome, m = await _run(neighbour=_near(0.95, "дима живёт в Джакарте."))
    assert outcome.dedup_reason == "updated"
    m["judge"].assert_not_awaited()
    assert m["update"].await_args.args[1].event_id == 5
    m["insert"].assert_not_awaited()


@pytest.mark.asyncio
async def test_grey_zone_asks_the_model_and_updates_when_same():
    _outcome, m = await _run(neighbour=_near(0.85), verdict=True)
    m["judge"].assert_awaited_once_with("Дима живёт в Джакарте", "старый факт")
    m["update"].assert_awaited_once()
    m["insert"].assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("verdict", [False, None])
async def test_grey_zone_writes_a_new_fact_when_different_or_model_refused(verdict):
    outcome, m = await _run(neighbour=_near(0.85), verdict=verdict)
    m["update"].assert_not_awaited()
    assert m["insert"].await_args.kwargs.get("superseded_by") is None
    assert outcome.event_id == 10


@pytest.mark.asyncio
async def test_very_close_fact_about_another_person_is_not_overwritten():
    _outcome, m = await _run("Телефон Анны 111", neighbour=_near(0.98, "Телефон Ольги 111"),
                             verdict=False)
    m["judge"].assert_awaited_once()
    m["update"].assert_not_awaited()
    m["insert"].assert_awaited_once()


@pytest.mark.asyncio
async def test_no_neighbour_writes_new_without_the_model():
    _outcome, m = await _run(neighbour=None)
    m["judge"].assert_not_awaited()
    m["insert"].assert_awaited_once()


@pytest.mark.asyncio
async def test_busy_neighbour_falls_back_to_a_linked_record():
    patches, m = _flow(neighbour=_near(0.97, "Дима живёт в Джакарте!"))
    m["update"].return_value = None
    for p in patches:
        p.start()
    try:
        await rem.remember_fact("Дима живёт в Джакарте")
    finally:
        for p in patches:
            p.stop()
    assert m["insert"].await_args.kwargs["superseded_by"].event_id == 5


@pytest.mark.asyncio
async def test_untrusted_writer_never_touches_visible_facts_nor_calls_models():
    outcome, m = await _run(trusted=False, neighbour=_near(0.99), verdict=True)
    assert outcome.hidden and outcome.event_id == 77
    m["search"].assert_not_awaited()
    m["judge"].assert_not_awaited()
    m["update"].assert_not_awaited()
    meta = m["hidden"].await_args.args[2]
    assert meta["confidence"] == 0.7 and meta["kind"] == "fact"


@pytest.mark.asyncio
async def test_untrusted_exact_repeat_is_not_written():
    outcome, m = await _run(trusted=False, exact=(3, "hidden"))
    assert (outcome.event_id, outcome.deduped) == (3, True)
    m["hidden"].assert_not_awaited()


@pytest.mark.asyncio
async def test_trusted_repeat_of_hidden_own_fact_unhides_it():
    with patch.object(rem, "get_session", _Session), patch.object(rem, "lock_facts", AsyncMock()), \
         patch.object(rem, "find_exact", AsyncMock(return_value=(8, "hidden"))), \
         patch.object(rem, "_revive", AsyncMock(return_value=rem.RememberOutcome(
             8, True, "exact", unhidden=True))) as revive:
        outcome = await rem.remember_fact("текст")
    revive.assert_awaited_once()
    assert outcome.unhidden


@pytest.mark.asyncio
async def test_model_is_not_called_while_memory_models_are_off():
    _outcome, m = await _run(neighbour=_near(0.9), verdict=True, models=False)
    m["judge"].assert_not_awaited()
    m["update"].assert_not_awaited()
    m["insert"].assert_awaited_once()


@pytest.mark.asyncio
async def test_candidate_changed_while_the_model_was_thinking_is_not_overwritten():
    _outcome, m = await _run(neighbour=_near(0.9), verdict=True, unchanged=False)
    m["update"].assert_not_awaited()
    assert m["insert"].await_args.kwargs["superseded_by"] is None


# ─── judge ─────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize(("raw", "expected"), [
    ('{"same": true}', True), ('{"same": false}', False), ("```json\n{\"same\": true}\n```", True),
    ('{"same": "yes"}', None), ("not json", None), ("[]", None)])
async def test_judge_parses_only_a_strict_verdict(raw, expected):
    with patch.object(judge, "memory_chat", AsyncMock(return_value=(raw, {}))):
        assert await judge.same_fact("a", "b") is expected


@pytest.mark.asyncio
async def test_judge_refusal_is_none_and_goes_to_the_memory_queue(monkeypatch):
    call = AsyncMock(side_effect=LLMCallFailed("down"))
    monkeypatch.setenv("MEMORY_AGENT_QUEUE", "agent.memory.custom")
    monkeypatch.setenv("AGENT_QUEUES", "agent.memory.custom")
    monkeypatch.setenv("MEMORY_MODELS", "on")
    queue_route.reset_absent()
    with patch.object(memory_model, "chat_async", call):
        assert await judge.same_fact("a", "b") is None
    kwargs = call.await_args.kwargs
    assert kwargs["queue"] == "agent.memory.custom" and kwargs["require_queue"] is True and kwargs["agent"] == "memory-judge"
    # без потолков: ни бесплатного пула, ни своего лимита ожидания
    assert "free_only" not in kwargs and "poll_deadline_s" not in kwargs
    assert kwargs["messages"][0]["content"].startswith(judge.PROMPT)


def test_memory_queue_defaults_from_settings(monkeypatch):
    monkeypatch.delenv("MEMORY_AGENT_QUEUE", raising=False)
    assert memory_model.memory_queue() == "agent.memory"


@pytest.fixture
def broker(monkeypatch):
    """Настоящий путь до POST /v1/jobs; ответ Брокера задаёт тест."""
    from vera_shared.llm import circuit, client

    for key, value in {"AGENT_QUEUES": "agent.memory", "MEMORY_MODELS": "on"}.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("MEMORY_AGENT_QUEUE", raising=False)
    queue_route.reset_absent()
    post = AsyncMock(return_value={"job_id": 1})
    monkeypatch.setattr(broker_job_calls, "_post", post)
    monkeypatch.setattr(broker_client, "_client", AsyncMock())
    monkeypatch.setattr(broker_client, "prepare_payload",
                        AsyncMock(return_value={"labels": {"prompt_version": "1"}}))
    monkeypatch.setattr(broker_client, "_poll_job", AsyncMock(return_value=('{"same": true}', {})))
    monkeypatch.setattr(client, "_require_broker", lambda: None)
    post.precheck = AsyncMock(return_value=0)
    post.note = AsyncMock()
    monkeypatch.setattr(circuit, "llm_cooldown_remaining_s", post.precheck)
    monkeypatch.setattr(circuit, "note_llm_failure", post.note)
    monkeypatch.setattr(circuit, "reset_llm_cooldown", AsyncMock())
    yield post
    queue_route.reset_absent()


@pytest.mark.asyncio
async def test_judge_reaches_the_broker_only_by_the_memory_queue(broker):
    assert await judge.same_fact("a", "b") is True
    assert [c.args[2] for c in broker.await_args_list] == [{"queue": "agent.memory"}]
    broker.precheck.assert_awaited_once_with("agent.memory")


@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "reason"), [(404, "queue_absent"), (503, "queues_off")])
async def test_refused_memory_queue_never_falls_back_to_a_capability(broker, status, reason):
    broker.side_effect = broker_errors.BrokerCallFailed(
        "refused", status, {"type": reason, "stage": "before_job"})
    assert await judge.same_fact("a", "b") is None
    assert await judge.same_fact("a", "b") is None  # отказ запомнен, второго запроса нет
    assert [c.args[2] for c in broker.await_args_list] == [{"queue": "agent.memory"}]
    broker.note.assert_not_awaited()
    assert mf.resolve_mode("почему отменили встречу") == "search"


@pytest.mark.asyncio
@pytest.mark.parametrize("queues", ["off", "agent.triage"])
async def test_memory_queue_switched_off_makes_no_call(broker, monkeypatch, queues):
    monkeypatch.setenv("AGENT_QUEUES", queues)
    assert not memory_model.models_ready()
    assert await judge.same_fact("a", "b") is None
    assert mf.resolve_mode("почему отменили встречу", "answer") == "search"
    broker.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("queues", ["agent.memory", "on"])
async def test_models_off_make_no_call_even_with_the_queue_on(broker, monkeypatch, queues):
    from brain_search import agent

    monkeypatch.setenv("AGENT_QUEUES", queues)
    monkeypatch.setenv("MEMORY_MODELS", "off")
    monkeypatch.setattr(agent, "collect_tools", AsyncMock(return_value=[]))
    assert await judge.same_fact("a", "b") is None
    with pytest.raises(LLMCallFailed):
        await agent.run_agent(user_query="почему", initial_context="", self_context="",
                              history_block="", allow_connectors=False, memory_only=True)
    broker.assert_not_awaited()


@pytest.mark.asyncio
async def test_ordinary_agent_loop_never_takes_the_memory_queue(broker, monkeypatch):
    from brain_search import agent

    monkeypatch.setattr(agent, "collect_tools", AsyncMock(return_value=[]))
    broker_client._poll_job.return_value = ('{"action": "answer", "text": "да"}', {})
    trace = await agent.run_agent(user_query="почему", initial_context="", self_context="",
                                  history_block="", allow_connectors=False)
    assert trace.answer == "да"
    assert [c.args[2] for c in broker.await_args_list] == [{"capability": "chat:smart"}]


# ─── find ──────────────────────────────────────────────────────────────────


@pytest.fixture
def memory_models_on(monkeypatch):
    monkeypatch.setenv("MEMORY_MODELS", "on")
    monkeypatch.setenv("AGENT_QUEUES", "agent.memory")
    queue_route.reset_absent()


@pytest.mark.parametrize("mode", ["auto", "answer"])
def test_find_never_calls_the_model_while_memory_models_are_off(monkeypatch, mode):
    monkeypatch.delenv("MEMORY_MODELS", raising=False)
    assert mf.resolve_mode("почему отменили встречу", mode) == "search"


@pytest.mark.usefixtures("memory_models_on")
@pytest.mark.parametrize("query", ["телефон Анны", "договор аренды виллы", "Bali visa", "какой пароль wifi"])
def test_simple_lookups_skip_the_model(query):
    assert mf.resolve_mode(query) == "search"


@pytest.mark.usefixtures("memory_models_on")
@pytest.mark.parametrize("query", [
    "почему отменили встречу с Игорем", "как мы решили вопрос с арендой",
    "сколько мы заплатили за визу", "сравни предложения двух подрядчиков",
    "что решили по Veranda на прошлой неделе и кто отвечает", "summarize the Bali trip"])
def test_complex_questions_go_to_the_model(query):
    assert mf.resolve_mode(query) == "answer"


@pytest.mark.usefixtures("memory_models_on")
def test_explicit_mode_wins():
    assert mf.resolve_mode("почему", "search") == "search"
    assert mf.resolve_mode("телефон", "answer") == "answer"


@pytest.mark.usefixtures("memory_models_on")
@pytest.mark.asyncio
@pytest.mark.parametrize(("query", "agent", "retrieve"), [
    ("телефон Анны", False, True), ("почему отменили встречу", True, False)])
async def test_find_calls_search_once_with_the_chosen_path(query, agent, retrieve):
    call = AsyncMock(return_value={"results": [], "answer": "ответ" if agent else ""})
    with patch.object(mf, "search_brain", call):
        out = await mf.find("http://s", "k", query, 5)
    assert call.await_args.kwargs == {"use_agent": agent, "retrieve_only": retrieve, "memory_only": agent}
    assert out["mode"] == ("answer" if agent else "search")


@pytest.mark.usefixtures("memory_models_on")
@pytest.mark.asyncio
async def test_find_without_a_model_answer_is_a_plain_search():
    with patch.object(mf, "search_brain", AsyncMock(return_value={"results": [1], "answer": ""})):
        out = await mf.find("http://s", "k", "почему отменили встречу", 5)
    assert out == {"results": [1], "answer": "", "mode": "search"}


@pytest.mark.asyncio
@pytest.mark.parametrize("question", ["почему отменили встречу", "итоги за вчера"])
async def test_memory_only_answer_uses_the_queue_or_nothing(monkeypatch, question):
    """И агентный цикл, и прямой ответ: общая capability и коннекторы не зовутся."""
    from brain_search import agent, synthesis
    from brain_search.models import SearchQuery

    general, connectors = AsyncMock(), AsyncMock()
    memory = AsyncMock(side_effect=LLMCallFailed("queue is off"))
    for module in (agent, synthesis):
        monkeypatch.setattr(module, "chat_async", general)
        monkeypatch.setattr(module, "read_context", connectors)
        monkeypatch.setattr(module, "memory_chat", memory)
    monkeypatch.setattr(agent, "collect_tools", AsyncMock(return_value=[]))
    monkeypatch.setattr(synthesis, "self_context", AsyncMock(return_value=""))
    out = await synthesis.answer(SearchQuery(q=question, memory_only=True), [], None,
                                 summary=question.startswith("итоги"))
    assert out.answer == "" and out.provider is None
    memory.assert_awaited_once()
    general.assert_not_awaited()
    connectors.assert_not_awaited()


# ─── обходы remember закрыты ───────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["claude", "vera_memory", "Vera_Memory"])
async def test_raw_ingest_refuses_memory_sources(source):
    from gateway.events import ingest_event
    from vera_shared.events.schema import RawEvent

    event = RawEvent(source=source, source_event_id="x", content_text="факт",
                     occurred_at="2026-12-22T00:00:00")
    with patch("gateway.events.ingest_raw_event", AsyncMock()) as ingest, \
         pytest.raises(HTTPException) as exc:
        await ingest_event(source, event, "test-internal-secret")
    assert exc.value.status_code == 400 and "/v1/memory/remember" in exc.value.detail
    ingest.assert_not_awaited()


@pytest.mark.asyncio
async def test_search_agent_writes_through_remember_as_untrusted():
    from brain_search import agent_tools

    outcome = rem.RememberOutcome(12, False, hidden=True)
    with patch.object(agent_tools, "remember_fact", AsyncMock(return_value=outcome)) as call:
        obs = await agent_tools._exec_memory_remember(
            agent_tools.RememberArgs(fact="X", tags=["a"], confidence=0.4))
    assert call.await_args.kwargs["trusted"] is False
    assert obs["saved"] and obs["pending_owner_review"]
    with patch.object(agent_tools, "remember_fact",
                      AsyncMock(return_value=rem.RememberOutcome(3, True, "exact"))):
        dup = await agent_tools._exec_memory_remember(agent_tools.RememberArgs(fact="X"))
    assert dup["saved"] is False and dup["already_known"]


def test_no_other_writer_creates_memory_rows():
    """Строки источников памяти создаются только в memory/store.py и memory/remember.py."""
    import pathlib
    import re

    root = pathlib.Path(__file__).resolve().parents[2]
    pattern = re.compile(r"source\s*=\s*(?:AGENT_MEMORY_SOURCE|CLAUDE_SOURCE|[\"'](?:claude|vera_memory)[\"'])"
                         r"|[\"']source[\"']\s*:\s*[\"'](?:claude|vera_memory)[\"']")
    allowed = {"shared/vera_shared/memory/store.py", "shared/vera_shared/memory/remember.py"}
    offenders = []
    for path in (*root.glob("shared/**/*.py"), *root.glob("services/**/*.py"), *root.glob("scripts/*.py")):
        rel = path.relative_to(root).as_posix()
        if rel not in allowed and pattern.search(path.read_text(encoding="utf-8")):
            offenders.append(rel)
    assert offenders == []


def test_every_service_that_remembers_gets_the_model_switch():
    compose = Path(__file__).resolve().parents[2] / "infra" / "docker-compose.yml"
    services = yaml.safe_load(compose.read_text(encoding="utf-8"))["services"]
    for name in ("gateway", "mcp", "brain-search"):
        env = services[name]["environment"]
        assert env["MEMORY_MODELS"] == "${MEMORY_MODELS:-off}", name
        assert env["AGENT_QUEUES"] == "${AGENT_QUEUES:-off}", name
        assert env["MEMORY_AGENT_QUEUE"] == "${MEMORY_AGENT_QUEUE:-agent.memory}", name
