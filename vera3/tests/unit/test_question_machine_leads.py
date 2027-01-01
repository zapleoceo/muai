"""The live lead of a laptop is asked along with Duet and DOT. He advises and closes working questions, nothing more."""
from __future__ import annotations

from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from mcp.server.mcpserver.exceptions import ToolError
from sqlalchemy import select
from test_machine_leads import _enter
from test_question_owner_deadline import WINDOW, R, T, _pass
from test_room_inbox_event import ctx
from vera_mcp import room_tools
from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_room import RoomMessageRow as Message
from vera_shared.db.models_room import RoomTaskQuestionRow as Question
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.office import machine_leads, owner_text, pm_engine, question_handoff
from vera_shared.room import messages, questions, tasks
from vera_shared.room.source_kind import AGENT, writing_as
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
LEAD = "asus-opus-curator"


@pytest.fixture(autouse=True)
def _without_pm(monkeypatch):
    monkeypatch.setenv("PM_ENGINE", "off")


async def _ask(agent: str = "claude", text: str = "Какой формат даты?", session: str | None = None, **fields: object) -> int:
    issued = await questions_author(agent, session) if session else None
    claim = await tasks.claim(room=R, task_id=T, agent=agent, lease_seconds=600, instance=issued, session=session)
    asked = await questions.ask(room=R, task_id=T, agent=agent, fencing_token=claim["fencing_token"], question=text,
                                **({"instance": issued} if issued else {}))
    async with get_session() as db:
        for key, value in fields.items():
            setattr(await db.get(Task, (R, T)), key, value)
    return asked["qid"]


async def questions_author(agent: str, session: str) -> str:
    from vera_shared.room.lease_instances import register_instance
    return (await register_instance(principal=agent, session=session, label=session))["instance"]


async def _lead(sqlite_db, principal: str = "codex", session: str = LEAD, computer: str = "Asus") -> str:
    issued = await _enter(sqlite_db, session, computer, principal=principal)
    await machine_leads.assign(computer.casefold(), session)
    return issued["instance"]


async def _asked() -> dict[str, str]:
    async with get_session() as db:
        rows = await db.scalars(select(Message).where(Message.from_agent == pm_engine.PM))
        return {row.message_id: row.to_agent for row in rows}


async def _reply(instance: str, qid: int, status: str, body: str, principal: str = "codex", computer: str = "asus"):
    with writing_as(AGENT):
        return await room_tools.room_post(body, ctx(principal), in_reply_to=pm_engine.lead_request_id(qid, computer),
                                          status=status, instance=instance)


async def test_live_leads_are_asked_twice_along_with_duet_and_dot(sqlite_db, monkeypatch):
    await _lead(sqlite_db)
    qid, send, start = await _ask(), AsyncMock(return_value=101), utc_naive_now()
    assert not await _pass(monkeypatch, send, start)
    assert await _asked() == {f"pm-question-{qid}-claude-duet": "claude-duet", f"pm-question-{qid}-dot": "dot",
                              f"pm-question-{qid}-lead-asus": LEAD}
    assert pm_engine.lead_of(f"pm-question-{qid}-lead-asus-2") == "asus"
    assert pm_engine.lead_of(f"pm-question-{qid}-dot") is None


async def test_a_lead_is_not_asked_about_a_personal_card(sqlite_db, monkeypatch):
    await _lead(sqlite_db)
    await _ask(personal=True)
    await _pass(monkeypatch, AsyncMock(), utc_naive_now())
    assert set((await _asked()).values()) == {"claude-duet", "dot"}


async def test_a_lead_closes_a_working_question(sqlite_db, monkeypatch):
    instance = await _lead(sqlite_db)
    qid = await _ask()
    await _pass(monkeypatch, AsyncMock(), utc_naive_now())
    await _reply(instance, qid, "done", "ДД.ММ.ГГГГ")
    async with get_session() as db:
        assert (await db.get(Question, qid)).status != "open"


async def test_a_lead_does_not_decide_for_the_owner(sqlite_db, monkeypatch):
    instance = await _lead(sqlite_db)
    qid = await _ask(text="Можно оплатить подписку картой Димы?")
    async with get_session() as db:  # the route may send it to the owner at once: here only the limit of a lead matters
        question = await db.get(Question, qid)
        await question_handoff._request(db, question)
    with pytest.raises(ToolError, match="только Дима"):
        await _reply(instance, qid, "done", "Да, плати")
    async with get_session() as db:
        assert (await db.get(Question, qid)).status == "open"


async def test_only_the_asked_session_answers_the_request(sqlite_db, monkeypatch):
    await _lead(sqlite_db)
    other = (await _enter(sqlite_db, "Other", "Asus", principal="codex"))["instance"]
    qid = await _ask()
    await _pass(monkeypatch, AsyncMock(), utc_naive_now())
    for status in ("done", "info", "blocked"):
        with pytest.raises(ToolError, match="только дежурный"):
            await _reply(other, qid, status, "ДД.ММ")


@pytest.mark.parametrize("status", ["info", "blocked"])
async def test_the_advice_of_a_lead_reaches_the_owner_but_does_not_hurry_the_question(sqlite_db, monkeypatch, status):
    instance = await _lead(sqlite_db)
    qid, send, start = await _ask(), AsyncMock(return_value=101), utc_naive_now()
    assert not await _pass(monkeypatch, send, start)
    await _reply(instance, qid, status, "Лучше ДД.ММ")
    assert not await _pass(monkeypatch, send, start + WINDOW)
    assert await _pass(monkeypatch, send, start + 2 * WINDOW + timedelta(seconds=5))
    assert "Куратор Asus советует: Лучше ДД.ММ" in send.await_args.args[1]


async def test_the_text_of_pm_does_not_hide_the_words_of_a_curator(sqlite_db, monkeypatch):
    qid, send, start = await _ask(), AsyncMock(return_value=101), utc_naive_now()
    assert not await _pass(monkeypatch, send, start)
    await messages.post_message(room=R, message_id="need", from_agent="claude-duet", task_id=T, status=pm_engine.CONFIRMS,
                                body="Советую вариант 2", in_reply_to=pm_engine.request_id(qid, "claude-duet"))
    async with get_session() as db:
        db.add(Item(kind=owner_text.KIND, id=str(qid), body={
            "qid": qid, "state": owner_text.READY, "title": "Дата", "text": "Выберите формат.", "at": start.isoformat(),
            "until": start.isoformat()}))
    assert await _pass(monkeypatch, send, start)
    text = send.await_args.args[1]
    assert "Выберите формат." in text and "Советую вариант 2" in text and "Какой формат" not in text


async def test_replies_in_progress_do_not_hold_the_question_for_ever(sqlite_db, monkeypatch):
    qid, send, start = await _ask(), AsyncMock(return_value=101), utc_naive_now()
    at, sent = start, None
    for step in range(20):
        at = start + step * timedelta(minutes=5)
        posted, _ = await messages.post_message(
            room=R, message_id=f"busy-{step}", from_agent="claude-duet", task_id=T, status="ack", body="Разбираюсь",
            in_reply_to=pm_engine.request_id(qid, "claude-duet"))
        async with get_session() as db:
            (await db.get(Message, posted["id"])).created_at = at
        if await _pass(monkeypatch, send, at):
            sent = at
            break
    assert sent == start + pm_engine.ANSWER_LIMIT


@pytest.mark.parametrize(("author", "session", "asked"), [
    ("dot", "codex-dev", {"dot", "claude-duet"}), ("dot", "DOT", {"claude-duet"}), ("dot", None, {"claude-duet"}),
    ("claude-duet", "asus-dev", {"dot", "claude-duet"}), ("claude-duet", "Duet", {"dot"})])
async def test_a_developer_under_a_shared_account_does_not_hide_the_curator(sqlite_db, monkeypatch, author, session, asked):
    await _ask(author, session=session)
    await _pass(monkeypatch, AsyncMock(), utc_naive_now())
    assert set((await _asked()).values()) == asked


@pytest.mark.parametrize(("replier", "confirmed"), [("DOT", True), ("codex-dev", False)])
async def test_dot_confirms_a_question_of_a_developer_under_his_account(sqlite_db, monkeypatch, replier, confirmed):
    qid = await _ask("dot", session="codex-dev")
    await _pass(monkeypatch, AsyncMock(), utc_naive_now())
    await messages.post_message(room=R, message_id="need", from_agent="dot", from_session=replier, task_id=T,
                                status=pm_engine.CONFIRMS, body="Решает Дима", in_reply_to=pm_engine.request_id(qid, "dot"))
    async with get_session() as db:
        found = await db.scalar(select(pm_engine.confirmation()).where(Question.qid == qid))
    assert (found is not None) == confirmed
