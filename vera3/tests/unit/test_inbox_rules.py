"""I2: правила диспетчера — повтор, откат, поздняя запись, лимит и отсутствие эха секретов."""
from __future__ import annotations

import pytest
from console_kit import client, console_app
from dashboard.console.inbox import dispatch
from dashboard.console.studio_team import state as st

pytestmark = pytest.mark.asyncio
URL = "/console/api/inbox/rules"


async def test_repeated_save_changes_nothing(sqlite_db):
    await dispatch.set_owner_rules("Рассылки в шум")
    await dispatch.set_owner_rules("Банк важно")
    before = await st.find("inbox", "rules")
    await dispatch.set_owner_rules(" Банк важно ")
    assert await st.find("inbox", "rules") == before


async def test_later_save_wins_and_keeps_one_previous(sqlite_db):
    await dispatch.set_owner_rules("первое")
    await dispatch.set_owner_rules("второе")
    await dispatch.set_owner_rules("третье")
    row = await st.find("inbox", "rules")
    assert (row["text"], row["previous"]) == ("третье", "второе")


async def test_revert_restores_exact_previous_rules_and_back(sqlite_db):
    await dispatch.set_owner_rules("старое")
    await dispatch.set_owner_rules("новое")
    async with client(console_app()) as owner:
        assert (await owner.post(URL + "/revert")).json() == {"text": "старое"}
        assert await dispatch.owner_rules() == "старое"
        assert (await owner.post(URL + "/revert")).json() == {"text": "новое"}
        foreign = await owner.post(URL + "/revert", headers={"origin": "https://evil.example"})
        assert foreign.status_code == 403
    assert await dispatch.owner_rules() == "новое"


async def test_revert_without_previous_is_conflict(sqlite_db):
    async with client(console_app()) as owner:
        assert (await owner.post(URL + "/revert")).status_code == 409


async def test_rules_limit_and_errors_do_not_echo_text(sqlite_db):
    secret = "sk-live-" + "x" * 2000
    async with client(console_app()) as owner:
        answer = await owner.put(URL, json={"text": secret})
        assert answer.status_code == 422
        assert "sk-live" not in answer.text
        wrong = await owner.put(URL, json={"text": ["sk-live-1"]})
        assert wrong.status_code == 422
        assert "sk-live" not in wrong.text
    assert await st.find("inbox", "rules") is None
