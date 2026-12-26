"""DLV-12: one rule for an answer of an agent and of the owner, for Office cards and for inbox questions."""
from __future__ import annotations

from datetime import timedelta
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import select
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_room import RoomMessageRow, RoomTaskAnswerRow, RoomTaskRow
from vera_shared.db.models_room import RoomTaskQuestionRow as Question
from vera_shared.inbox import policy
from vera_shared.inbox.clarification import (
    KIND,
    answer_author,
    answer_clarification,
    read_answer,
    request_clarification,
)
from vera_shared.office import agent_answer, answer_rule
from vera_shared.pult_bridge import ACTOR, SEAT
from vera_shared.room import questions, tasks
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
R, T = "main", "t"
DUET, OWNER = "claude-duet", "owner"
MONEY = "Оплатить счёт за хостинг?"


# ---- the rule itself


@pytest.mark.parametrize("prior,by,step", [
    (None, DUET, answer_rule.FIRST), (None, OWNER, answer_rule.FIRST),
    (DUET, OWNER, answer_rule.REPLACES), ("pm", OWNER, answer_rule.REPLACES), ("dot", "dot-attested", answer_rule.REPLACES),
    (OWNER, DUET, answer_rule.KEPT), (DUET, "dot", answer_rule.KEPT), (OWNER, OWNER, answer_rule.AGAIN)])
def test_the_verdict(prior, by, step):
    assert answer_rule.verdict(prior, by) == step


def test_the_owner_list_is_the_old_one():
    assert answer_rule.owner_matter(DUET, None, MONEY)
    assert answer_rule.owner_matter("codex", None, "Удалить старую базу?")
    assert not answer_rule.owner_matter(DUET, None, "Какой формат даты?")


# ---- Office cards


async def _ask(text="Какой формат даты?"):
    claim = await tasks.claim(room=R, task_id=T, agent="claude", lease_seconds=600)
    asked = await questions.ask(room=R, task_id=T, agent="claude", fencing_token=claim["fencing_token"], question=text)
    return asked["qid"], claim["fencing_token"]


async def _by_agent(qid, text="ДД.ММ", agent=DUET):
    await agent_answer.submit(R, T, qid, text, agent)


async def _by_owner(qid, text="ГГГГ-ММ-ДД"):
    return await questions.answer(room=R, task_id=T, qid=qid, text=text, by=OWNER)


async def _card_answers(qid):
    async with get_session() as db:
        rows = await db.scalars(select(RoomTaskAnswerRow).where(RoomTaskAnswerRow.qid == qid).order_by(RoomTaskAnswerRow.id))
        return [(a.answered_by, a.text) for a in rows]


async def _status(qid):
    async with get_session() as db:
        return (await db.get(Question, qid)).status


async def test_card_1_an_agent_answer_counts_at_once_under_its_name(sqlite_db):
    qid, _ = await _ask()
    await _by_agent(qid)
    assert await _status(qid) == "answered" and await _card_answers(qid) == [(DUET, "ДД.ММ")]


async def test_card_2_the_owner_replaces_an_acked_agent_answer_and_the_holder_sees_it(sqlite_db):
    qid, token = await _ask()
    await _by_agent(qid)
    await questions.ack(room=R, task_id=T, qid=qid, agent="claude", fencing_token=token)
    assert await _status(qid) == "acked"
    saved, changed = await _by_owner(qid)
    assert changed and await _status(qid) == "answered"
    assert await _card_answers(qid) == [(DUET, "ДД.ММ"), (OWNER, "ГГГГ-ММ-ДД")]  # the old one stays
    async with get_session() as db:
        note = (await db.scalars(select(RoomMessageRow).order_by(RoomMessageRow.id.desc()))).first()
    assert note.to_agent == "claude" and f"заменяет ответ {DUET}" in note.body and "ГГГГ-ММ-ДД" in note.body
    await questions.ack(room=R, task_id=T, qid=qid, agent="claude", fencing_token=token)  # he confirms the new one


async def test_card_2_the_same_words_of_the_owner_replace_too(sqlite_db):
    qid, _ = await _ask()
    await _by_agent(qid, "Да")
    assert (await _by_owner(qid, "Да"))[1]
    assert [by for by, _ in await _card_answers(qid)] == [DUET, OWNER]


@pytest.mark.parametrize("acked", [False, True])
async def test_card_3_an_agent_never_replaces_the_owner(sqlite_db, acked):
    qid, token = await _ask()
    await _by_owner(qid)
    if acked:
        await questions.ack(room=R, task_id=T, qid=qid, agent="claude", fencing_token=token)
    for agent in (DUET, "pm"):
        with pytest.raises(questions.QuestionState):
            await questions.answer(room=R, task_id=T, qid=qid, text="Иначе", by=agent)
    assert await _card_answers(qid) == [(OWNER, "ГГГГ-ММ-ДД")]


async def test_card_3_the_owner_after_the_owner_keeps_the_old_rule(sqlite_db):
    qid, token = await _ask()
    await _by_owner(qid)
    await questions.ack(room=R, task_id=T, qid=qid, agent="claude", fencing_token=token)
    with pytest.raises(questions.QuestionState):  # an acked answer of the owner is final as before
        await _by_owner(qid, "Иначе")


@pytest.mark.parametrize("text", [MONEY, "Разрешаете выдать подрядчику доступ к серверу?",
                                  "Удалить старую базу?", "Можно ли отправить письмо новому клиенту?"])
async def test_card_4_what_waits_for_the_owner_stays_open(sqlite_db, text):
    qid, _ = await _ask(text)
    with pytest.raises(questions.QuestionState, match="решает только Дима"):
        await _by_agent(qid, "Да")
    assert await _status(qid) == "open" and await _card_answers(qid) == []
    assert (await _by_owner(qid, "Да"))[1]


@pytest.mark.parametrize("owner_first", [False, True])
async def test_card_5_the_owner_wins_in_either_order(sqlite_db, owner_first):
    qid, _ = await _ask()
    if owner_first:
        await _by_owner(qid)
        with pytest.raises(questions.QuestionState):
            await _by_agent(qid)
        assert await _card_answers(qid) == [(OWNER, "ГГГГ-ММ-ДД")]
    else:
        await _by_agent(qid)
        await _by_owner(qid)
        assert await _card_answers(qid) == [(DUET, "ДД.ММ"), (OWNER, "ГГГГ-ММ-ДД")]


# ---- inbox questions


async def _inbox(question="К какому проекту отнести этот разговор?", **body):
    now = utc_naive_now()
    async with get_session() as db:
        event = EventRow(source="telegram", source_event_id=uuid4().hex, metadata_={"chat_id": "15"}, received_at=now,
                         occurred_at=now, importance=90, triage_metadata={"needs_action": True}, triage_status="done",
                         project="personal")
        db.add(event)
        await db.flush()
        ident = event.id
        db.add(Item(kind="inbox_job", id=str(ident), body={"id": str(ident), "state": "decided"}))
        db.add(Item(kind="inbox_receipt", id=str(ident), body={"decision": "memory", "review": True}))
        assert await request_clarification(db, ident, question, project="personal")
        if body:
            item = await db.get(Item, (KIND, str(ident)))
            item.body = {**item.body, **body}
    return ident


async def _answer(ident, text, by=None):
    async with get_session() as db:
        return await answer_clarification(db, ident, text, by=by)


async def _body(ident, kind=KIND):
    async with get_session() as db:
        return (await db.get(Item, (kind, str(ident)))).body


async def _requeue(ident):
    async with get_session() as db:
        (await db.get(Item, ("inbox_job", str(ident)))).body = {"state": "decided"}


async def test_inbox_1_an_agent_answer_counts_at_once_under_its_name(sqlite_db, monkeypatch):
    learn = AsyncMock(return_value=None)
    monkeypatch.setattr(policy, "record_answer", learn)
    ident = await _inbox()
    assert await _answer(ident, "Вера", DUET)
    body = await _body(ident)
    assert body["status"] == "answered" and body["answered_by"] == DUET and answer_author(body) == DUET
    assert (await read_answer(ident))["owner_answer"] == "Вера" and (await _body(ident, "inbox_job"))["state"] == "queued"
    learn.assert_not_awaited()  # an agent's words bind no project and no source
    assert await _answer(ident, "Вера")
    learn.assert_awaited_once()


async def test_inbox_1_the_agent_of_the_pult_request_is_the_author(sqlite_db):
    ident = await _inbox()
    mark = ACTOR.set("hub/claude-duet")
    try:
        assert await _answer(ident, "Вера")
    finally:
        ACTOR.reset(mark)
    assert (await _body(ident))["answered_by"] == DUET


async def test_inbox_legacy_answer_without_author_is_the_owner(sqlite_db):
    ident = await _inbox()
    assert await _answer(ident, "Вера")
    body = await _body(ident)
    assert body["answered_by"] == OWNER
    async with get_session() as db:
        item = await db.get(Item, (KIND, str(ident)))
        item.body = {k: v for k, v in item.body.items() if k != "answered_by"}
    assert answer_author(await _body(ident)) == OWNER and not await _answer(ident, "Иное", DUET)


async def test_inbox_2_the_owner_replaces_an_agent_answer(sqlite_db):
    ident = await _inbox()
    assert await _answer(ident, "Вера", DUET)
    await _requeue(ident)  # the dispatcher already worked by it
    assert await _answer(ident, "Это SIM")
    body = await _body(ident)
    assert body["answer"] == "Это SIM" and body["answered_by"] == OWNER
    assert [(h["answer"], h["answered_by"]) for h in body["history"]] == [("Вера", DUET)]
    assert (await read_answer(ident))["owner_answer"] == "Это SIM"
    assert (await _body(ident, "inbox_job"))["state"] == "queued"  # the dispatch reads the new answer
    assert (await _body(ident, "inbox_receipt"))["decision"] == "pending"


async def test_inbox_2_the_holder_of_a_card_made_by_the_agent_answer_is_told(sqlite_db):
    ident = await _inbox()
    assert await _answer(ident, "Вера", DUET)
    async with get_session() as db:
        db.add(RoomTaskRow(room=R, task_id=f"vera-inbox-{ident}", title="Входящее", created_by="vera",
                           status="in_progress", fencing_token=1, lease_holder="claude",
                           lease_until=utc_naive_now() + timedelta(minutes=10)))
        receipt = await db.get(Item, ("inbox_receipt", str(ident)))
        receipt.body = {**receipt.body, "task_id": f"vera-inbox-{ident}", "decision": "action"}
    await _requeue(ident)
    assert await _answer(ident, "Это SIM")
    async with get_session() as db:
        note, = await db.scalars(select(RoomMessageRow))
    assert note.to_agent == "claude" and f"заменяет ответ {DUET}" in note.body and "Это SIM" not in note.body
    assert (await _body(ident, "inbox_job")) == {"state": "decided"}  # no second dispatch, no second card
    assert (await _body(ident))["answered_by"] == OWNER


@pytest.mark.parametrize("second", [DUET, "dot", "pm"])
async def test_inbox_3_an_agent_never_replaces_an_answer(sqlite_db, second):
    ident = await _inbox()
    assert await _answer(ident, "Это SIM")
    assert not await _answer(ident, "Вера", second)
    body = await _body(ident)
    assert body["answer"] == "Это SIM" and body["answered_by"] == OWNER and "history" not in body
    other = await _inbox()
    assert await _answer(other, "Вера", "dot")
    assert not await _answer(other, "Иное", second)


async def test_inbox_3_the_owner_after_the_owner_keeps_the_old_rule(sqlite_db):
    ident = await _inbox()
    assert await _answer(ident, "Это SIM")
    assert not await _answer(ident, "Иное")
    assert (await _body(ident))["answer"] == "Это SIM"


@pytest.mark.parametrize("question,body", [
    ("Подтвердить перенос встречи?", {"owner_decision": True}), (MONEY, {}),
    ("Разрешаете выдать подрядчику доступ к серверу?", {}), ("Удалить архив переписки?", {})])
async def test_inbox_4_what_waits_for_the_owner_stays_open(sqlite_db, question, body):
    ident = await _inbox(question, **body)
    with pytest.raises(ValueError, match="решает только Дима"):
        await _answer(ident, "Да", DUET)
    seat = SEAT.set({"session": "DOT", "instance": "i"})
    try:
        with pytest.raises(ValueError, match="решает только Дима"):
            await _answer(ident, "Да", "dot")
    finally:
        SEAT.reset(seat)
    assert (await _body(ident))["status"] == "open" and (await read_answer(ident))["owner_answer"] is None
    assert await _answer(ident, "Да")


@pytest.mark.parametrize("owner_first", [False, True])
async def test_inbox_5_the_owner_wins_in_either_order(sqlite_db, owner_first):
    ident = await _inbox()
    if owner_first:
        assert await _answer(ident, "Это SIM") and not await _answer(ident, "Вера", DUET)
    else:
        assert await _answer(ident, "Вера", DUET) and await _answer(ident, "Это SIM")
    body = await _body(ident)
    assert body["answer"] == "Это SIM" and body["answered_by"] == OWNER
    assert [h["answered_by"] for h in body.get("history", [])] == ([] if owner_first else [DUET])
