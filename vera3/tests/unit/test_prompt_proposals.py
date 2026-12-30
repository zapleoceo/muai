"""Explicit approval, conflicts, duplicate and external recovery paths."""
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from console_kit import client, console_app
from dashboard.console import prompt_catalog as catalog
from dashboard.console import prompt_feedback_collect as collector
from dashboard.console import prompt_feedback_effect as measure
from dashboard.console import prompt_proposals as review
from dashboard.console.studio_team import state
from fastapi import HTTPException
from sqlalchemy import event
from vera_shared.db.engine import get_engine
from vera_shared.timeutil import utc_naive_now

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


async def test_outdated_proposal_is_marked_and_stays_in_the_queue(sqlite_db):
    key = "tool:vera:translate"
    source = await catalog.get_prompt(key)
    fresh = await review.propose(key=key, rev=source["rev"], after=source["text"] + "\nКратко.",
                                 reason="Уточнение", evidence=[])
    async with client(console_app()) as owner:
        assert [i["stale"] for i in (await owner.get(URL)).json()["items"]] == [False]
        await catalog.save_prompt(key, source["rev"], source["text"] + "\nДругое.")
        item, = (await owner.get(URL)).json()["items"]
        assert (item["id"], item["status"], item["stale"]) == (fresh, "pending", True)
        assert (await owner.post(f"{URL}/{fresh}", json={"action": "accept"})).status_code == 409
        assert (await owner.get(URL)).json()["items"][0]["stale"] is True
        assert (await owner.post(f"{URL}/{fresh}", json={"action": "reject"})).json() == {"status": "rejected"}
        assert not (await owner.get(URL)).json()["items"]


async def test_external_retry_checks_actual_result_before_resending(sqlite_db, monkeypatch):
    key = "tool:sniffer:collect"
    ident = await _proposal(key)
    current = {"key": key, "text": "Старое", "rev": "1"}
    monkeypatch.setattr(catalog, "get_prompt", AsyncMock(return_value=current))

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
    now = utc_naive_now()
    rows = await collector.collect_feedback(now - timedelta(minutes=2), now + timedelta(minutes=2))
    assert [(r["kind"], r["agents"]) for r in rows] == [("nightly_accepted", ["sniffer"])]


async def test_accepted_proposal_returns_as_a_signal_with_before_and_after(sqlite_db, monkeypatch):
    monkeypatch.setattr(catalog, "save_prompt", AsyncMock())
    start = utc_naive_now() - timedelta(minutes=1)
    accepted, edited, declined = await _proposal(), await _proposal("project:office"), await _proposal("role:vera:pm")
    assert await review.decide(accepted, review.Decision(action="accept")) == {"status": "accepted"}
    assert await review.decide(edited, review.Decision(action="accept", text="Своё")) == {"status": "accepted"}
    assert await review.decide(declined, review.Decision(action="reject")) == {"status": "rejected"}
    await review.note_accepted(await state.require(review.KIND, accepted), edited=False)  # a repeat adds nothing
    rows = await collector.collect_feedback(start, utc_naive_now() + timedelta(minutes=1))
    assert sorted(r["feedback"] for r in rows) == [
        "Владелец принял ночное предложение · без изменений · обработка входящих",
        "Владелец принял ночное предложение · с правкой владельца · обработка входящих"]
    assert {r["kind"] for r in rows} == {"nightly_accepted"}
    assert {r["evidence"] for r in rows} == {"#prompt-proposals"}
    assert "Своё" not in str(rows) and "Новое" not in str(rows)
    app = console_app()
    async with client(app, signed_in=False) as guest:
        assert (await guest.get(f"{URL}/accepted")).status_code in (401, 403)
    async with client(app) as owner:
        items = (await owner.get(f"{URL}/accepted")).json()["items"]
    assert {item["id"] for item in items} == {accepted, edited}
    for item in items:
        assert item["status"] == "accepted" and "after" not in item
        assert item["effect"]["questions"]["text"] == measure.LITTLE
        assert item["effect"]["rejections"]["text"] == measure.LITTLE
    assert next(i for i in items if i["id"] == edited)["effect"]["project"] == "office"


async def test_accepted_reads_every_window_in_one_query(sqlite_db, monkeypatch):
    monkeypatch.setattr(catalog, "save_prompt", AsyncMock())
    for n in range(review.RECENT + 2):
        ident = await review.propose(key=f"project:p{n}", rev="1", after="Новое", reason="Уточнение",
                                     evidence=["#inbox:5"], prompt={"key": f"project:p{n}", "rev": "1",
                                                                    "text": "Старое", "label": "Правила"})
        await review.decide(ident, review.Decision(action="accept"))
        row = await state.require(review.KIND, ident)
        past = utc_naive_now() - timedelta(days=n + 1)
        await state.put(review.KIND, ident, {**row, "decided_at": past.isoformat()})
    calls = []

    def capture(_conn, _cursor, statement, *_rest):
        if "room_task_events" in statement.lower():
            calls.append(statement)

    engine = get_engine().sync_engine
    event.listen(engine, "before_cursor_execute", capture)
    try:
        async with client(console_app()) as owner:
            items = (await owner.get(f"{URL}/accepted")).json()["items"]
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    assert len(items) == review.RECENT and len(calls) == 1
    assert all(item["effect"]["days"] > 0 for item in items)
    assert {item["effect"]["project"] for item in items} == {f"p{n}" for n in range(review.RECENT)}


async def test_an_undone_change_has_no_numbers(sqlite_db):
    key = "tool:vera:translate"
    source = await catalog.get_prompt(key)
    ident = await review.propose(key=key, rev=source["rev"], after=source["text"] + "\nКратко.",
                                 reason="Уточнение", evidence=[])
    await review.decide(ident, review.Decision(action="accept"))
    async with client(console_app()) as owner:
        item, = (await owner.get(f"{URL}/accepted")).json()["items"]
        assert item["status"] == "accepted" and item["effect"]
        undo = {"kind": "tool", "id": "translate", "action": "undo",
                "expected_version": int((await catalog.get_prompt(key))["rev"])}
        assert (await owner.post("/console/api/agents/prompts/choice", json=undo)).status_code == 200
        item, = (await owner.get(f"{URL}/accepted")).json()["items"]
    assert (item["status"], item["effect"]) == ("reverted", None)


async def test_the_screen_and_the_text_show_the_same_percent():
    for whole in range(measure.EFFECT_MIN, 201):
        for part in range(whole + 1):
            side = {"cards": whole, "asked": part}
            share = measure._compare(side, side, "asked", "cards")
            shown = int(share["before"] * 100 + 0.5)  # Math.round in prompt-proposals.js
            assert share["text"] == f"До {shown}% из {whole}, после {shown}% из {whole}"


async def test_instruction_history_includes_older_accepted_changes(sqlite_db, monkeypatch):
    monkeypatch.setattr(catalog, "save_prompt", AsyncMock())
    ident = await _proposal("policy:atlas")
    await review.decide(ident, review.Decision(action="accept"))
    row = await state.require(review.KIND, ident)
    await state.put(review.KIND, ident, {**row, "decided_at": (utc_naive_now() - timedelta(days=30)).isoformat()})
    for n in range(review.RECENT + 1):
        other = await _proposal(f"project:p{n}")
        await review.decide(other, review.Decision(action="accept"))
    async with client(console_app()) as owner:
        recent = (await owner.get(f"{URL}/accepted")).json()["items"]
        history = (await owner.get(f"{URL}/accepted", params={"key": "policy:atlas"})).json()["items"]
    assert ident not in {item["id"] for item in recent}
    assert [item["id"] for item in history] == [ident]
