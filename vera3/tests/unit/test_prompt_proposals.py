"""Explicit approval, conflicts, duplicate and external recovery paths."""
from unittest.mock import AsyncMock

import pytest
from console_kit import client, console_app
from dashboard.console import prompt_catalog as catalog
from dashboard.console import prompt_proposals as review
from dashboard.console.studio_team import state
from fastapi import HTTPException

pytestmark = pytest.mark.asyncio
URL = "/console/api/prompt-proposals"


async def _proposal(key="tool:vera:dispatcher"):
    prompt = {"key": key, "rev": "1", "text": "Старое", "label": "Диспетчер"}
    return await review.propose(key=key, rev="1", after="Новое", reason="Уточнение",
                                evidence=["#inbox:5", "javascript:bad", "#inbox:5"], prompt=prompt)


async def test_decision_requires_owner_and_review(sqlite_db, monkeypatch):
    save = AsyncMock()
    monkeypatch.setattr(catalog, "save_prompt", save)
    app = console_app()
    ident = await _proposal()
    assert ident and await _proposal() is None
    path = f"{URL}/{ident}"
    async with client(app, signed_in=False) as guest:
        assert (await guest.get(URL)).status_code in (401, 403)
    async with client(app) as owner:
        item, = (await owner.get(URL)).json()["items"]
        assert (item["before"], item["after"], item["evidence"]) == ("Старое", "Новое", ["#inbox:5"])
        assert (await owner.post(path, json={"action": "accept"},
                                 headers={"origin": "https://bad.invalid"})).status_code == 403
        assert (await owner.post(path, json={"action": "accept", "text": " "})).status_code == 422
        save.assert_not_awaited()
        assert (await owner.post(path, json={"action": "accept", "text": "Мой вариант"})).json() == {
            "status": "accepted"}
        save.assert_awaited_once_with("tool:vera:dispatcher", "1", "Мой вариант")
        assert (await owner.post(path, json={"action": "reject"})).status_code == 409
        assert not (await owner.get(URL)).json()["items"]


async def test_changed_prompt_cannot_be_overwritten(sqlite_db, monkeypatch):
    save = AsyncMock(side_effect=HTTPException(409, "Новая версия"))
    monkeypatch.setattr(catalog, "save_prompt", save)
    ident = await _proposal()
    with pytest.raises(HTTPException) as error:
        await review.decide(ident, review.Decision(action="accept"))
    assert error.value.status_code == 409
    assert (await state.require(review.KIND, ident))["state"] == "pending"
    assert await review.decide(ident, review.Decision(action="reject")) == {"status": "rejected"}
    assert await _proposal() is None
    assert save.await_count == 1


async def test_external_retry_checks_actual_result_before_resending(sqlite_db, monkeypatch):
    key = "tool:sniffer:collect"
    ident = await _proposal(key)
    current = {"key": key, "text": "Старое", "rev": "1"}
    monkeypatch.setattr(catalog, "list_prompts", AsyncMock(return_value=[current]))

    async def uncertain(*_args):
        assert state._tx.get() is None
        current.update(text="Новое", rev="2")
        raise TimeoutError

    save = AsyncMock(side_effect=uncertain)
    monkeypatch.setattr(catalog, "save_prompt", save)
    with pytest.raises(TimeoutError):
        await review.decide(ident, review.Decision(action="accept"))
    assert await review.decide(ident, review.Decision(action="accept")) == {"status": "accepted"}
    save.assert_awaited_once()
