"""FIN-08 и FIN-15: о похожих операциях один вопрос с самого начала, одно указание в запросе. Данные выдуманные."""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from dashboard.console.department import roles
from dashboard.console.financier import (
    agent,
    engine_role,
    event_review,
    passes,
    suggestions,
)
from financier_support import NOW
from test_financier_backlog import (  # noqa: F401 — фикстуры
    DONE,
    _add,
    _model,
    clock,
    queue,
)
from test_financier_engine import QUESTION
from test_financier_passes import CTX

pytestmark = pytest.mark.asyncio
FRESH = NOW.strftime("%Y-%m-%d %H:%M:%S")


async def _shop(db, *ids):
    for ident in ids:
        await _add(db, ident, name="Shop One", at=FRESH)


async def _questions():
    return [(row["tx_id"], row["payload"]["similar"]["tx_ids"]) for row in await suggestions.open_list()
            if row["kind"] == "question"]


async def test_daily_pass_asks_once_about_similar_operations(queue):  # noqa: F811
    await _shop(queue, 1, 2, 3)
    ask, calls = _model(QUESTION, DONE)
    await passes.daily_pass(CTX, ask)
    assert await _questions() == [(1, [1, 2, 3])] and len(calls) == 2
    await _shop(queue, 4)
    await passes.daily_pass(CTX, ask)
    assert await _questions() == [(1, [1, 2, 3, 4])] and len(calls) == 2  # новая вошла в тот же вопрос без модели


async def test_engine_asks_once_about_similar_new_operations(queue):  # noqa: F811
    await _shop(queue, 1, 2)
    memo = await engine_role._begin({"tx_id": 1, "backlog": False}, CTX)
    assert memo["similar"]["tx_ids"] == [1, 2] and memo["group"]
    row = {"data": {"payload": {"tx_id": 1, "backlog": False}}, "memo": memo}
    again = await engine_role._apply_operation(row, QUESTION, CTX)
    done = await engine_role._apply_operation({**row, "memo": again.memo}, DONE, CTX)
    await done.effect()
    second = await engine_role._begin({"tx_id": 2, "backlog": False}, CTX)
    assert isinstance(second, roles.Done)
    await second.effect()
    assert await _questions() == [(1, [1, 2])]


async def test_each_path_says_once_when_to_ask():
    operation = agent.build_messages({}, "")[0]["content"]
    policy = SimpleNamespace(allowed=True, prompt="", receipt="r")
    row = {"operation": None, "business": False, "tx_id": None, "event_id": 1, "money": [{}], "project": "p", "source": "s",
           "revision": "v"}
    sent = []

    async def ask(messages):
        sent.extend(messages)
        return '{"decision":"exclude","reason":"Не трата"}', {}
    with pytest.MonkeyPatch.context() as patch:
        async def none(*_):
            return None
        patch.setattr(event_review, "owner_answer", none)
        patch.setattr(event_review, "event_fields", lambda *_, **__: {})
        await event_review._decide(row, policy, CTX, ask)
    for prompt in (operation, sent[0]["content"]):
        assert prompt.count(agent.ASK_ONLY) == 1 and prompt.count(agent.GOAL) == 1
        assert "данных не хватает" not in prompt and "недостатке данных" not in prompt
