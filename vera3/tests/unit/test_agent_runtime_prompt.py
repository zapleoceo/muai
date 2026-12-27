"""H2: широкий промпт — четыре блока, неизменная часть первой и побайтно стабильна (T1 §18.3)."""
from __future__ import annotations

from datetime import UTC, datetime

import pytest
from vera_shared.agent_runtime.prompt import (
    AgentBrief,
    DISPATCHER,
    FINANCE,
    SOURCES_HINT,
    build_prompt,
    prompt_messages,
)
from vera_shared.agent_runtime.usage import cache_share
from vera_shared.llm import broker_usage as usage

CATALOG = {"categories": [{"id": "money", "title": "Деньги", "connectors": [
    {"id": "vera/finance", "summary": "Счета", "direct_for": ["остатки"], "state": "ok",
     "tools": 18, "helps_with": ["сколько на bybit"]}]}]}
RULES = "Рабочие сообщения по SinOS и IT STEP: разбирать и показывать во Входящих."
T1 = datetime(2026, 12, 19, 9, 0, tzinfo=UTC)
T2 = datetime(2026, 12, 19, 9, 1, tzinfo=UTC)


def test_stable_part_is_byte_identical_between_events_and_time():
    one = build_prompt(DISPATCHER, {"event_id": 1, "text": "привет"}, catalog=CATALOG, rules=RULES, now=T1)
    two = build_prompt(DISPATCHER, {"text": "другое", "event_id": 2}, catalog=dict(CATALOG),
                       rules=RULES, now=T2)
    assert one["stable"].encode() == two["stable"].encode()
    assert one["variable"] != two["variable"]
    assert "2026-12-19T09:00:00+00:00" in one["variable"] and "2026" not in one["stable"]


def test_four_blocks_owner_rules_verbatim_and_no_prohibition_lists():
    stable = build_prompt(FINANCE, "x", catalog=CATALOG, rules=RULES, now=T1)["stable"]
    titles = [line for line in stable.splitlines() if line.startswith("## ")]
    assert titles == ["## Цель", "## Что у тебя есть", "## Хороший результат", "## Правила владельца"]
    assert RULES in stable and SOURCES_HINT in stable and '"direct_for":["остатки"]' in stable
    lowered = stable.lower()
    assert not any(word in lowered for word in ("запрещ", "нельзя", "никогда не"))


def test_local_tool_catalog_does_not_advertise_hub_calls():
    finance = AgentBrief("financier", "Цель", "Итог", sources_hint="")
    stable = build_prompt(finance, "x", catalog={"financier": ["balance"]}, now=T1)["stable"]
    assert '"financier":["balance"]' in stable
    assert "hub_tools" not in stable and "hub_call" not in stable


def test_catalog_change_changes_stable_part_and_agents_differ():
    base = build_prompt(FINANCE, "x", catalog=CATALOG, rules=RULES, now=T1)["stable"]
    other = {"categories": []}
    assert build_prompt(FINANCE, "x", catalog=other, rules=RULES, now=T1)["stable"] != base
    assert build_prompt(DISPATCHER, "x", catalog=CATALOG, rules=RULES, now=T1)["stable"] != base
    assert "Инструментов нет" in build_prompt(DISPATCHER, "x", now=T1)["stable"]
    assert "Отдельных правил нет" in build_prompt(DISPATCHER, "x", rules="  ", now=T1)["stable"]


def test_secrets_are_masked_in_both_parts():
    token = "ghp_" + "a" * 36
    prompt = build_prompt(FINANCE, {"text": f"ключ {token}"}, rules=f"токен {token}", now=T1)
    assert token not in prompt["stable"] and token not in prompt["variable"]


def test_messages_put_stable_part_first_as_single_system_message():
    prompt = build_prompt(DISPATCHER, "e", catalog=CATALOG, rules=RULES, now=T1)
    messages = prompt_messages(prompt)
    assert [m["role"] for m in messages] == ["system", "user"]
    assert messages[0]["content"] == prompt["stable"]


@pytest.mark.parametrize(("metas", "share"), [
    ([{"tokens_in": 1000, "cache_read_tokens": 800}, {"tokens_in": 1000, "cache_read_tokens": 600}], 0.7),
    ([{"tokens_in": 0}], 0.0),
    ([], 0.0),
])
def test_cache_share_from_broker_usage(metas, share):
    assert cache_share(metas)["share"] == share


def test_broker_meta_carries_cache_tokens():
    meta = usage._chat_meta({"tokens_in": 10, "cache_read_tokens": 7, "cache_write_tokens": None})
    assert (meta["cache_read_tokens"], meta["cache_write_tokens"]) == (7, 0)


@pytest.mark.parametrize(("raw", "count"), [("12", 12), (7.9, 7), ("n/a", 0), ([1], 0), (-5, 0),
                                            (float("inf"), 0)])
def test_broker_cache_counts_tolerate_garbage(raw, count):
    assert usage._chat_meta({"cache_read_tokens": raw})["cache_read_tokens"] == count
