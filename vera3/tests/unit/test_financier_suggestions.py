"""F8: предложения владельцу — повтор и отказ не создают их снова; операция, платёж и чек заняты не дважды."""
import pytest
from dashboard.console import actions
from dashboard.console.financier import api, suggestions
from dashboard.console.financier.deps import Unavailable
from fastapi import FastAPI
from financier_support import create_tables
from httpx import ASGITransport, AsyncClient

pytestmark = pytest.mark.asyncio


async def test_without_journal_nothing_is_written(sqlite_db):
    assert isinstance(await suggestions.suggest("question", "1", {}), Unavailable)
    assert isinstance(await suggestions.open_list(), Unavailable)
    assert isinstance(await suggestions.reject(1), Unavailable)
    assert await suggestions.count() == 0
    assert await suggestions.seen("tx:1") is None
    await suggestions.remember("tx:1", "p", "done")  # без 108 — тихо ничего
    with pytest.raises(ValueError):
        await suggestions.suggest("mark_paid", "1", {})


async def test_reject_endpoint_before_and_after_journal_is_available(sqlite_db):
    app = FastAPI()
    app.include_router(api.router)
    app.dependency_overrides[actions.require_same_origin] = lambda: None
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        endpoint = "/financier/suggestions/1/reject"
        unread = {"seen": "x"}
        assert (await client.post(endpoint)).status_code == 422
        missing = await client.post(endpoint, json=unread)
        assert missing.status_code == 503
        assert "после обновления хранилища" in missing.json()["detail"]
        await create_tables()
        assert (await client.post(endpoint, json=unread)).status_code == 404
        assert await suggestions.suggest("question", "1", {})
        assert (await client.post(endpoint, json=unread)).status_code == 409
        (row,) = await suggestions.open_list()
        read = {"seen": suggestions.content_mark(row)}
        assert (await client.post(endpoint, json=read)).status_code == 200
        assert (await client.post(endpoint, json=read)).status_code == 404


async def test_guards_and_owner_rejection(sqlite_db):
    await create_tables()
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


async def test_seen_memory_and_attempts(sqlite_db):
    await create_tables()
    assert not suggestions.settled(None, "p")
    await suggestions.remember("tx:1", "p", "error")
    await suggestions.remember("tx:1", "p", "error")
    assert (await suggestions.seen("tx:1"))["attempts"] == 2
    assert not suggestions.settled(await suggestions.seen("tx:1"), "p")
    await suggestions.remember("tx:1", "p", "error")
    assert suggestions.settled(await suggestions.seen("tx:1"), "p")  # сдались после MAX_ATTEMPTS
    await suggestions.remember("tx:1", "q", "done")
    memory = await suggestions.seen("tx:1")
    assert memory["attempts"] == 0 and suggestions.settled(memory, "q") and not suggestions.settled(memory, "new")
    assert suggestions.fingerprint(1, "a") == suggestions.fingerprint(1, "a") != suggestions.fingerprint(2, "a")
