"""F8: предложения владельцу — повтор и отказ не создают их снова; операция, платёж и чек заняты не дважды."""
from datetime import timedelta

import pytest
from dashboard.console import actions
from dashboard.console.financier import api, review_memory, suggestions
from fastapi import FastAPI
from financier_support import create_tables
from httpx import ASGITransport, AsyncClient

pytestmark = pytest.mark.asyncio


async def test_reject_endpoint(sqlite_db):
    await create_tables()
    app = FastAPI()
    app.include_router(api.router)
    app.dependency_overrides[actions.require_same_origin] = lambda: None
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        endpoint = "/financier/suggestions/1/reject"
        unread = {"seen": "x"}
        assert (await client.post(endpoint)).status_code == 422
        assert (await client.post(endpoint, json=unread)).status_code == 404
        assert await suggestions.suggest("question", "1", {})
        assert (await client.post(endpoint, json=unread)).status_code == 409
        (row,) = await suggestions.open_list()
        read = {"seen": suggestions.content_mark(row)}
        assert (await client.post(endpoint, json=read)).status_code == 200
        assert (await client.post(endpoint, json=read)).status_code == 404


async def test_guards_and_owner_rejection(sqlite_db):
    await create_tables()
    with pytest.raises(ValueError):
        await suggestions.suggest("mark_paid", "1", {})
    assert await suggestions.suggest("plan_paid", "1:31", {}, tx_id=1, target_id=31) is True
    assert await suggestions.suggest("plan_paid", "1:31", {}, tx_id=1, target_id=31) is False  # повтор
    assert await suggestions.suggest("plan_paid", "1:32", {}, tx_id=1, target_id=32) is False  # операция — один платёж
    assert await suggestions.suggest("plan_paid", "2:31", {}, tx_id=2, target_id=31) is False  # платёж — одна операция
    assert await suggestions.suggest("event_link", "1:77", {}, tx_id=1, target_id=77) is True
    assert await suggestions.suggest("event_link", "2:77", {}, tx_id=2, target_id=77) is False  # чек — одна операция
    first = next(r for r in await suggestions.open_list() if r["kind"] == "plan_paid")
    assert await suggestions.reject(first["id"]) is True
    assert await suggestions.reject(first["id"]) is False
    assert await suggestions.suggest("plan_paid", "1:31", {}, tx_id=1, target_id=31) is False  # отказ помнится
    assert await suggestions.suggest("plan_paid", "1:32", {}, tx_id=1, target_id=32) is True  # другой — можно
    assert await suggestions.count("plan_paid") == 1 and await suggestions.count() == 2


async def test_seen_memory_and_pause_after_failures(sqlite_db):
    await create_tables()
    assert not review_memory.settled(None, "p")
    await review_memory.remember("tx:1", "p", "error")
    await review_memory.remember("tx:1", "p", "error")
    assert (await review_memory.seen("tx:1"))["attempts"] == 2
    assert not review_memory.settled(await review_memory.seen("tx:1"), "p")
    for _ in range(8):
        await review_memory.remember("tx:1", "p", "error")
    failed = await review_memory.seen("tx:1")
    assert failed["attempts"] == 10 and not review_memory.settled(failed, "p")  # сбой разбор не заканчивает
    since = failed["updated_at"]
    assert review_memory.failing(failed, since + timedelta(minutes=29))
    assert not review_memory.failing(failed, since + timedelta(minutes=30))  # пауза растёт до получаса
    assert [review_memory.pause(n) for n in (1, 2, 3)] == [timedelta(minutes=m) for m in (1, 2, 4)]
    assert not review_memory.resting(0, since, since)
    await review_memory.remember("tx:1", "q", "done")
    memory = await review_memory.seen("tx:1")
    assert memory["attempts"] == 0 and review_memory.settled(memory, "q") and not review_memory.settled(memory, "new")
    assert suggestions.fingerprint(1, "a") == suggestions.fingerprint(1, "a") != suggestions.fingerprint(2, "a")
