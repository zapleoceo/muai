"""Who works by the replaced answer can read the new one through `event_get`, with the rights of the message itself."""
from __future__ import annotations

from datetime import timedelta

import pytest
from mcp.server.mcpserver.exceptions import ToolError
from sqlalchemy import select
from test_new_answer import NEW, _brief, _by_agent, _owner_silence
from test_one_answer_rule import DUET, _answer, _body, _inbox
from test_open_pool import _join
from test_personal_mark import _call, _short
from vera_mcp.room_event_tools import room_inbox_event
from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_inbox import InboxItemRow
from vera_shared.db.models_room import RoomMessageRow, RoomTaskEventRow, RoomTaskRow
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow
from vera_shared.inbox.clarification import KIND, answer_author, answer_fields
from vera_shared.office.answer_rule import is_agent
from vera_shared.office.full_brief import whole_step
from vera_shared.office.pm_consent import owner_decides, question_needs_owner
from vera_shared.room import owner_task_actions, task_cancel, tasks
from vera_shared.room.queue_checks import _deps_done
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
OLD = "Ответ агента про XLSX"
SEATS = {"claude-duet": "Duet", "dot": "DOT", "claude": "Fresh", "broker-codex": "Run"}


@pytest.fixture(autouse=True)
def _rooms(monkeypatch):
    monkeypatch.setenv("ROOM_NAMES", "main")


async def _world(db, status="open", holder=None, *, card=None, personal=False, seat=None):
    """A card made by an agent's answer, held by `holder` when he is named, then the owner answers otherwise."""
    ident, key = await _by_agent(card, OLD, pm_preparing=False)
    joined = {name: await _join(db, name, session) for name, session in SEATS.items()}
    mine = joined.get(holder)
    async with get_session() as s:
        instance = await s.get(RoomLeaseInstanceRow, mine["instance_id"]) if mine else None
        s.add(RoomTaskRow(
            room="main", task_id=key, title="Выгрузка", created_by="office_dashboard", status=status, project="Vera",
            personal=personal, auto_pickup=True, fencing_token=1, lease_holder=holder,
            holder_instance=instance.instance_id if instance else None, holder_epoch=instance.epoch if instance else None,
            lease_until=utc_naive_now() + timedelta(minutes=10) if holder else None))
    assert await _answer(ident, NEW)
    return ident, key, joined


async def _card(key):
    async with get_session() as s:
        return await s.get(RoomTaskRow, ("main", key))


async def _public():
    """Everything the Room shows or logs about the cards."""
    async with get_session() as s:
        notes = [row.body for row in await s.scalars(select(RoomMessageRow))]
        events = [f"{row.text} {row.data}" for row in await s.scalars(select(RoomTaskEventRow))]
        cards = [f"{row.title} {row.next_action} {row.note}" for row in await s.scalars(select(RoomTaskRow))]
    return "\n".join([*notes, *events, *cards])


def _is_new(answer):
    assert answer["text"] == NEW and answer["by"] == "owner" and answer["at"] and answer["question"]
    assert answer["replaced"]["by"] == DUET and answer["replaced"]["at"] and OLD not in str(answer)


@pytest.mark.parametrize("status,holder", [("open", None), ("in_progress", "claude-duet"), ("in_progress", "dot"),
                                           ("in_progress", "claude"), ("done", None), ("cancelled", None)])
async def test_duet_and_dot_read_the_answer_in_force(sqlite_db, status, holder):
    ident, _, joined = await _world(sqlite_db, status, holder)
    for actor in ("claude-duet", "dot"):
        _is_new((await _short("event_get", joined[actor], actor, event_id=ident))["answer"])
        _is_new((await _call(room_inbox_event, joined[actor], actor, event_id=ident))["answer"])
    assert NEW not in await _public() and OLD not in await _public() and await _owner_silence()


@pytest.mark.parametrize("status,holder", [("open", None), ("in_progress", "dot"), ("in_progress", "broker-codex"), ("done", None)])
async def test_a_stranger_gets_a_refusal_without_the_text(sqlite_db, status, holder):
    ident, _, joined = await _world(sqlite_db, status, holder)
    for read in (_short("event_get", joined["claude"], "claude", event_id=ident),
                 _call(room_inbox_event, joined["claude"], "claude", event_id=ident)):
        with pytest.raises(ToolError, match="not_allowed") as refused:
            await read
        assert NEW not in str(refused.value) and OLD not in str(refused.value)


async def test_the_holder_of_the_card_reads_it_and_needs_nobody(sqlite_db):
    ident, key, joined = await _world(sqlite_db, "in_progress", "claude")
    _is_new((await _short("event_get", joined["claude"], "claude", event_id=ident))["answer"])
    assert await _card(f"inbox-answer-{ident}") is None and not (await _card(key)).depends_on
    async with get_session() as s:
        note, = await s.scalars(select(RoomMessageRow))
        assert note.to_agent == "claude" and f"event_get {ident}" in note.body
        (await s.get(RoomTaskRow, ("main", key))).lease_until = utc_naive_now() - timedelta(minutes=1)
    with pytest.raises(ToolError, match="not_allowed"):  # the right ends together with the lease
        await _short("event_get", joined["claude"], "claude", event_id=ident)


@pytest.mark.parametrize("holder,card", [("broker-codex", None), ("claude", "another-card")])
async def test_a_holder_who_cannot_open_the_message_is_checked_by_duet_and_dot(sqlite_db, holder, card):
    """A run of the broker has no Office tools, a card with another number gives no right to the message."""
    ident, key, joined = await _world(sqlite_db, "in_progress", holder, card=card)
    assert (await _card(key)).holder_instance == joined[holder]["instance_id"]  # a real seat, not only a name
    follow = await _card(f"inbox-answer-{ident}")
    assert follow.status == "open" and follow.personal and key in follow.next_action and holder in follow.next_action
    assert f"event_get {ident}" in follow.next_action
    assert (await _card(key)).status == "in_progress" and not (await _card(key)).depends_on
    async with get_session() as s:
        note, = await s.scalars(select(RoomMessageRow))
    assert follow.task_id in note.body and "event_get" not in note.body
    assert NEW not in await _public() and await _owner_silence()
    _is_new((await _short("event_get", joined["dot"], "dot", event_id=ident))["answer"])


async def test_a_closed_message_is_not_opened_by_its_card(sqlite_db):
    ident, key = await _by_agent(None, OLD, pm_preparing=False)
    joined = await _join(sqlite_db, "claude", "Fresh")
    async with get_session() as s:
        s.add(InboxItemRow(source_kind="event", source_ref=str(ident), status="new", personal=True))
        seat = await s.get(RoomLeaseInstanceRow, joined["instance_id"])
        s.add(RoomTaskRow(room="main", task_id=key, title="Выгрузка", created_by="office_dashboard", status="in_progress",
                          project="Vera", personal=False, fencing_token=1, lease_holder="claude", holder_epoch=seat.epoch,
                          holder_instance=seat.instance_id, lease_until=utc_naive_now() + timedelta(minutes=10)))
    assert await _answer(ident, NEW)
    assert key in (await _card(f"inbox-answer-{ident}")).next_action
    with pytest.raises(ToolError, match="not_allowed"):
        await _short("event_get", joined, "claude", event_id=ident)


async def test_a_free_card_waits_for_the_check_and_then_goes_on(sqlite_db):
    """A run of the broker may take a free card, so nobody starts it by the old answer."""
    ident, key, joined = await _world(sqlite_db)
    follow = f"inbox-answer-{ident}"
    async with get_session() as s:
        card = await s.get(RoomTaskRow, ("main", key))
        assert card.depends_on == [follow] and card.auto_pickup and not await _deps_done(s, card)
    taken = await tasks.claim(room="main", task_id=follow, agent="dot", session="DOT", instance=joined["dot"]["instance"],
                              lease_seconds=120)
    _is_new((await _short("event_get", joined["dot"], "dot", event_id=ident))["answer"])
    await tasks.release(room="main", task_id=follow, agent="dot", fencing_token=taken["fencing_token"], status="done",
                        note="Сверено", instance=joined["dot"]["instance"])
    async with get_session() as s:
        assert await _deps_done(s, await s.get(RoomTaskRow, ("main", key)))


@pytest.mark.parametrize("by", ["dot", "owner"])
async def test_a_cancelled_check_lets_the_card_go(sqlite_db, by):
    ident, key, _ = await _world(sqlite_db)
    follow, longer = f"inbox-answer-{ident}", f"inbox-answer-{ident}0"
    async with get_session() as s:
        (await s.get(RoomTaskRow, ("main", key))).depends_on = ["another", longer, follow]
        s.add(RoomTaskRow(room="main", task_id="other", title="Другая", created_by="dot", status="open", fencing_token=0,
                          depends_on=[longer]))
        s.add(RoomTaskRow(room="main", task_id="closed", title="Закрытая", created_by="dot", status="done", fencing_token=0,
                          depends_on=[follow]))
    if by == "owner":
        await owner_task_actions.cancel_by_owner(room="main", task_id=follow, reason="Секретная причина")
    else:
        await task_cancel.cancel(room="main", task_id=follow, agent="office_dashboard", fencing_token=0,
                                 reason="Секретная причина")
    card = await _card(key)
    assert card.depends_on == ["another", longer] and card.status == "open" and card.auto_pickup
    assert (await _card("other")).depends_on == [longer] and (await _card("closed")).depends_on == [follow]
    async with get_session() as s:
        noted = [e for e in await s.scalars(select(RoomTaskEventRow)) if "отменена" in (e.text or "")]
    assert [e.task_id for e in noted] == [key] and follow in noted[0].text and noted[0].data == {"depends_on": ["another", longer]}
    assert "Секретная" not in noted[0].text


@pytest.mark.parametrize("personal", [False, True])
async def test_the_note_leaves_ordinary_questions_to_pm(sqlite_db, personal):
    """The step is read by the words of `pm_consent`, so the note itself names no matter of the owner."""
    _, key, _ = await _world(sqlite_db, personal=personal)
    step = (await _card(key)).next_action
    assert "решено иначе" in step
    for check in (question_needs_owner, owner_decides):
        assert not check("Какой формат файла выбрать?", "Выгрузка", step)
        assert not check("Какой вариант взять?", "Выгрузка", step)
        assert check("Удалить базу клиентов?", "Выгрузка", step)


async def test_a_free_personal_card_needs_no_second_one(sqlite_db):
    """Only DOT and Duet take it, and both read the message."""
    ident, key, _ = await _world(sqlite_db, personal=True)
    assert await _card(f"inbox-answer-{ident}") is None and not (await _card(key)).depends_on


async def test_the_answer_of_an_agent_names_him_and_an_open_question_has_none(sqlite_db):
    ident, _ = await _by_agent(None, OLD)
    duet = await _join(sqlite_db, DUET, "Duet")
    answer = (await _short("event_get", duet, DUET, event_id=ident))["answer"]
    assert (answer["text"], answer["by"], answer["replaced"]) == (OLD, DUET, None)
    assert "answer" not in await _short("event_get", duet, DUET, event_id=await _inbox("В каком формате?"))


# ---- The card itself says that the answer was replaced


@pytest.mark.parametrize("personal", [False, True])
async def test_who_takes_the_card_later_learns_of_the_new_answer(sqlite_db, personal):
    """Neither `task_claim` nor a run of the broker shows the messages of the Room, only the step."""
    ident, key, joined = await _world(sqlite_db, personal=personal)
    async with get_session() as s:  # DOT and Duet have finished the check
        for follow in await s.scalars(select(RoomTaskRow).where(RoomTaskRow.task_id == f"inbox-answer-{ident}")):
            follow.status = "done"
    taken = (await _short("task_claim", joined["dot"], "dot", task_id=key))["task"]
    shown = await _short("task_get", joined["dot"], "dot", task_id=key)
    where = f"event_get {ident}" if personal else f"inbox-answer-{ident}"
    assert where in taken["next_step"] and "иначе" in taken["next_step"]
    assert where in shown["task"]["next_action"] and any(where in (e.get("text") or "") for e in shown["events"])
    assert NEW not in str(taken) + str(shown) and OLD not in str(taken) + str(shown)


async def test_a_long_step_keeps_all_of_its_text(sqlite_db):
    ident, key = await _by_agent(None, OLD, pm_preparing=False)
    step = "Начало. " + "работа " * 280 + "Конец."
    async with get_session() as s:
        s.add(RoomTaskRow(room="main", task_id=key, title="Выгрузка", created_by="office_dashboard", status="open",
                          project="Vera", personal=False, fencing_token=0, next_action=step))
    assert await _answer(ident, NEW)
    async with get_session() as s:
        card = await s.get(RoomTaskRow, ("main", key))
        whole = await whole_step(s, "main", key, card.next_action)
    assert f"inbox-answer-{ident}" in card.next_action and card.next_action.endswith(step) and whole.endswith(step)


# ---- The author of the answer


async def test_an_old_answer_through_mcp_is_an_agents_one(sqlite_db):
    """Before the names were recorded only `via_mcp` told an agent from the owner."""
    ident = await _inbox("В каком формате?")
    async with get_session() as s:
        row = await s.get(Item, (KIND, str(ident)))
        row.body = {**row.body, "status": "answered", "answer": OLD, "answered_at": "2026-12-01T10:00:00", "via_mcp": True}
        assert is_agent(answer_author(row.body)) and answer_fields(row.body)["answer_agent"]
        assert answer_author({**row.body, "via_mcp": False}) == "owner"
    assert await _answer(ident, NEW)
    row = await _body(ident)
    assert row["answer"] == NEW and row["answered_by"] == "owner" and is_agent(row["history"][0]["answered_by"])


@pytest.mark.parametrize("status", [None, "open", "in_progress", "done"])
async def test_the_same_words_of_the_owner_only_change_the_author(sqlite_db, status):
    """None: there is no card yet, PM writes the brief."""
    ident, key = await _by_agent(None, OLD)
    if status:
        async with get_session() as s:
            s.add(RoomTaskRow(room="main", task_id=key, title="Выгрузка", created_by="office_dashboard", status=status,
                              project="Vera", personal=False, fencing_token=1, next_action="Сделать"))
    else:
        await _brief(ident, key)
    before = await _brief_body(key), await _body(ident, "inbox_receipt"), await _body(ident, "inbox_job")
    assert await _answer(ident, f" {OLD.upper()}. ")
    row = await _body(ident)
    assert row["answered_by"] == "owner" and row["history"][0]["answered_by"] == DUET and row["delivered"]
    assert before == (await _brief_body(key), await _body(ident, "inbox_receipt"), await _body(ident, "inbox_job"))
    async with get_session() as s:
        assert not list(await s.scalars(select(RoomMessageRow)))
        assert [card.next_action for card in await s.scalars(select(RoomTaskRow))] == (["Сделать"] if status else [])


async def _brief_body(key):
    async with get_session() as s:
        row = await s.get(Item, ("office_pm", key))
        return row and row.body
