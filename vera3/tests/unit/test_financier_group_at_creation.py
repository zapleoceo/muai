"""FIN-08 и FIN-15: похожие операции разбираются один раз и ждут владельца вместе, одно указание в запросе. Данные выдуманные."""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from dashboard.console.department import roles
from dashboard.console.financier import (
    agent,
    engine_role,
    event_review,
)
from financier_support import NOW, sql
from test_financier_backlog import (  # noqa: F401 — фикстуры
    DONE,
    _add,
    _asked,
    _daily,
    _model,
    _run,
    clock,
    queue,
)
from test_financier_engine import QUESTION
from test_financier_passes import CTX
from vera_shared.llm.agent_registry import TEMPLATES

pytestmark = pytest.mark.asyncio
FRESH = NOW.strftime("%Y-%m-%d %H:%M:%S")


async def _shop(db, *ids, description=None):
    for ident in ids:
        await _add(db, ident, name="Shop One", at=FRESH)
        if description:
            await sql(db, "UPDATE fin_transactions SET description=:d WHERE id=:i",
                      {"d": description, "i": ident})


@pytest.mark.parametrize("description", [None, "Покупка по карте · Shop One"])
async def test_daily_pass_asks_once_about_similar_operations(queue, description):  # noqa: F811
    await _shop(queue, 1, 2, 3, description=description)
    ask, calls = _model(QUESTION, DONE)
    await _daily(CTX, ask)
    assert await _asked() == [1, 2, 3] and len(calls) == 2
    await _shop(queue, 4, description=description)
    await _daily(CTX, ask)
    assert await _asked() == [1, 2, 3, 4] and len(calls) == 2  # новая встала в тот же вопрос без модели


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
    assert await _asked() == [1, 2]


@pytest.mark.parametrize("explain", ["on", "off"])
async def test_recipient_answered_without_a_rule_is_reviewed_again(queue, monkeypatch, explain):  # noqa: F811
    """Владелец ответил только об этих операциях: группа его не ждёт, новая операция разбирается."""
    monkeypatch.setenv("FINANCE_EXPLAIN", explain)
    await _shop(queue, 1, 2)
    ask, calls = _model(QUESTION, DONE)
    await _daily(CTX, ask)
    await sql(queue, "UPDATE fin_transactions SET status='explained', explained_by='owner', explanation='Кофе'")
    spent = len(calls)
    await _shop(queue, 3)
    again, more = _model(QUESTION, DONE)
    await _daily(CTX, again)
    assert len(calls) == spent and len(more) == 2 and await _asked() == [3]


async def test_recipient_that_waits_for_the_owner_takes_new_operations_without_the_model(queue):  # noqa: F811
    await _shop(queue, 1, 2)
    ask, calls = _model(DONE)
    await _daily(CTX, ask)
    await _shop(queue, 3)
    memo = await engine_role._begin({"tx_id": 3, "backlog": False}, CTX)
    assert isinstance(memo, roles.Done)
    await memo.effect()
    await _shop(queue, 4)
    await _daily(CTX, ask)
    assert await _asked() == [1, 2, 3, 4] and len(calls) == 1


async def test_backlog_asks_when_the_first_review_did_not(queue, clock):  # noqa: F811
    for ident in (1, 2, 3):
        await _add(queue, ident, name="Shop One")
    ask, calls = _model(DONE)
    await _run(CTX, ask)
    assert len(calls) == 1
    assert await _asked() == [1, 2, 3]


async def test_each_path_says_once_when_to_ask():
    operation = agent.build_messages({}, "")[0]["content"]
    policy = SimpleNamespace(allowed=True, prompt="", receipt="r")
    row = {"operation": None, "business": False, "tx_id": None, "event_id": 1, "money": [{}], "project": "p", "source": "s",
           "revision": "v"}
    with pytest.MonkeyPatch.context() as patch:
        async def none(*_):
            return {}
        patch.setattr(event_review, "read_answer", none)
        patch.setattr(event_review, "event_fields", lambda *_, **__: {})
        sent = await event_review.question(row, policy, CTX)
    for prompt in (operation, sent[0]["content"]):
        assert prompt.count(agent.ASK_ONLY) == 1 and TEMPLATES["finance"] not in prompt  # цель добавляет движок
        assert "данных не хватает" not in prompt and "недостатке данных" not in prompt
