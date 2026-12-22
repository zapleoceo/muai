"""The «личное» mark: ordinary agents read nothing of a personal card or item through any Room tool."""
from datetime import timedelta

import pytest
from console_kit import client, console_app, seed_tasks
from mcp.server.mcpserver.exceptions import ToolError
from sqlalchemy import select, update
from test_inbox_dispatch import add, event
from test_open_pool import _join
from test_room_inbox_event import ctx
from vera_mcp import qa_tools, room_event_tools, room_question_tools
from vera_mcp import room_tools as r
from vera_mcp.room_admission import require_executor
from vera_mcp.short_task_read import READ_TASK_TOOLS
from vera_mcp.short_task_tools import WORK_TASK_TOOLS
from vera_mcp.short_task_update import UPDATE_TASK_TOOLS
from vera_mcp.short_tools import MESSAGE_TOOLS, own_cards
from vera_shared.db.models import EventRow
from vera_shared.db.models_inbox import InboxItemRow
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.room import messages, privacy, task_lifecycle, tasks
from vera_shared.room.task_errors import PersonalCard, TaskBusy, TaskNotFound
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
CARD, TEXT = "closed-card", "PRIVATE-TEXT"
LISTS = [(r.room_tasks, {}), (r.room_task_inventory, {}), (r.room_task_changes, {"after_id": 0}),
         (r.room_history, {}), (r.room_inbox, {})]
NAMED = [(r.room_task_history, {}), (r.room_task_claim, {}), (r.room_history, {}), (r.room_inbox, {}),
         (r.room_task_open, {}), (r.room_post, {"body": "note"}),
         (r.room_task_cancel, {"fencing_token": 0, "reason": "x"}),
         (room_question_tools.room_task_questions, {}),
         (qa_tools.room_task_qa_no_code, {"reason": "x"}),
         (room_event_tools.room_task_personal, {"personal": False})]
MARK = room_event_tools.room_task_personal
EVENT = room_event_tools.room_inbox_event
SHORT = {tool.__name__: tool for tool in (
    *MESSAGE_TOOLS, *READ_TASK_TOOLS, *WORK_TASK_TOOLS, *UPDATE_TASK_TOOLS)}
SHORT_NAMED = [
    ("task_get", {}), ("task_claim", {}), ("ask_owner", {}), ("post", {"body": "note"}),
    ("task_finish", {"fencing_token": 0}), ("task_update", {"fencing_token": 1, "progress": "x"}),
    ("task_open", {"title": "x", "project": "Vera", "responsible": "editor", "next_action": "x"})]


@pytest.fixture(autouse=True)
def _rooms(monkeypatch):
    monkeypatch.setenv("ROOM_NAMES", "main")


async def _call(tool, joined, actor, **arguments):
    return await require_executor(tool)(
        ctx=ctx(actor), instance=joined["instance"], **arguments)


async def _open(key, project, ref=None, **extra):
    refs = [{"kind": "event", "ref": str(ref)}] if ref else None
    card, _ = await tasks.open_task(
        room="main", task_id=key, agent="office_dashboard", title=TEXT, paths=None,
        project=project, next_action=TEXT, refs=refs, **extra)
    return card


async def _world(sqlite_db) -> int:
    now = utc_naive_now()
    async with sqlite_db() as db:
        db.add_all([
            EventRow(id=ident, source="telegram", source_event_id=str(ident), account="a",
                     content_text=f"{TEXT} {ident}", triage_status="done",
                     occurred_at=now - timedelta(minutes=9 - ident),
                     metadata_={"chat_id": 7, "chat_type": "user"}) for ident in (6, 7)])
        db.add(InboxItemRow(source_kind="event", source_ref="7", status="new"))
    await _open(CARD, "personal", 7)
    await tasks.open_task(room="main", task_id="plain-card", agent="office_dashboard",
                          title="Plain", paths=None, project="Vera")
    for key, body in ((CARD, TEXT), ("plain-card", "plain note")):
        await messages.post_message(room="main", message_id=f"m-{key}", body=body,
                                    from_agent="office_dashboard", task_id=key)
    return (await messages.history(room="main", limit=1, task_id=CARD))[0]["id"]


@pytest.mark.parametrize(("actor", "session"), [("claude", "Fresh"), ("dot", "Dev")])
async def test_an_ordinary_agent_reads_nothing_of_a_personal_card(sqlite_db, actor, session):
    message = await _world(sqlite_db)
    joined = await _join(sqlite_db, actor, session)
    for tool, arguments in LISTS:
        seen = str(await _call(tool, joined, actor, **arguments))
        assert "plain-card" in seen and CARD not in seen and TEXT not in seen, tool.__name__
    page = await _call(r.room_task_inventory, joined, actor)
    assert page["complete"] and page["expected_count"] == 1
    for tool, arguments in NAMED:
        with pytest.raises(PersonalCard):
            await _call(tool, joined, actor, task_id=CARD, **arguments)
    with pytest.raises(ValueError, match="not found"):
        await _call(r.room_message_get, joined, actor, id=message)
    with pytest.raises(ToolError, match="not_allowed"):
        await _call(EVENT, joined, actor, event_id=7)
    with pytest.raises(ToolError, match="not_allowed"):
        await _call(MARK, joined, actor, event_id=7, personal=False)


@pytest.mark.parametrize(("actor", "session"), [
    ("claude-duet", "Duet"), ("dot", "DOT"), ("codex", "DOT")])
async def test_duet_and_dot_read_everything(sqlite_db, actor, session):
    message = await _world(sqlite_db)
    joined = await _join(sqlite_db, actor, session)
    for tool, arguments in LISTS:
        assert CARD in str(await _call(tool, joined, actor, **arguments)), tool.__name__
    assert TEXT in str(await _call(r.room_task_history, joined, actor, task_id=CARD))
    assert TEXT in str(await _call(r.room_message_get, joined, actor, id=message))
    seen = await _call(EVENT, joined, actor, event_id=7)
    assert seen["text"] == f"{TEXT} 7" and [e["id"] for e in seen["history"]] == [6]
    assert (await _call(r.room_task_claim, joined, actor, task_id=CARD))["ok"]


async def _short(name, joined, actor, **arguments):
    return await SHORT[name](ctx=ctx(actor), instance=joined["instance"], **arguments)


@pytest.mark.parametrize(("actor", "session"), [("claude", "Fresh"), ("dot", "Dev")])
async def test_the_short_names_refuse_an_ordinary_agent_too(sqlite_db, actor, session):
    message = await _world(sqlite_db)
    joined = await _join(sqlite_db, actor, session)
    for queue in ("open", "unclaimed", "all"):
        seen = str(await _short("task_list", joined, actor, queue=queue))
        assert "plain-card" in seen and CARD not in seen and TEXT not in seen, queue
    seen = str(await _short("inbox", joined, actor))
    assert "plain note" in seen and TEXT not in seen
    for name, arguments in SHORT_NAMED:
        with pytest.raises(ToolError, match="not_allowed"):
            await _short(name, joined, actor, task_id=CARD, **arguments)
    with pytest.raises(ValueError, match="not found"):
        await _short("inbox", joined, actor, message_id=message)
    with pytest.raises(ToolError, match="not_allowed"):
        await _short("event_get", joined, actor, event_id=7)


async def test_a_held_card_marked_personal_leaves_the_short_list_of_its_holder(sqlite_db):
    fresh = await _join(sqlite_db, "claude", "Fresh")
    await tasks.claim(room="main", task_id="held", agent="claude", lease_seconds=120,
                      session="Fresh", instance=fresh["instance"])
    assert "held" in str(await _short("task_list", fresh, "claude", queue="mine"))
    await privacy.mark_card(room="main", task_id="held", personal=True, agent="owner")
    assert (await _short("task_list", fresh, "claude", queue="mine"))["tasks"] == []
    with privacy.reading_as(await privacy.reader("claude", fresh["instance"])):
        assert await own_cards("claude", fresh["instance"], "Fresh") == []


@pytest.mark.parametrize(("actor", "session"), [("claude-duet", "Duet"), ("dot", "DOT")])
async def test_duet_and_dot_read_personal_cards_by_the_short_names(sqlite_db, actor, session):
    message = await _world(sqlite_db)
    joined = await _join(sqlite_db, actor, session)
    assert TEXT in str(await _short("task_list", joined, actor))
    assert TEXT in str(await _short("task_get", joined, actor, task_id=CARD))
    assert TEXT in str(await _short("inbox", joined, actor, message_id=message))
    assert TEXT in str(await _short("event_get", joined, actor, event_id=7))


async def test_a_cleared_card_opens_and_its_incoming_item_opens_separately(sqlite_db):
    await _world(sqlite_db)
    duet, fresh = await _join(sqlite_db, "claude-duet", "Duet"), await _join(sqlite_db, "claude", "Fresh")
    assert (await _call(MARK, duet, "claude-duet", task_id=CARD, personal=False))["ok"]
    listed = (await _call(r.room_tasks, fresh, "claude"))["tasks"]
    card = next(row for row in listed if row["task_id"] == CARD)
    assert card["project"] == "personal" and card["personal"] is False
    assert TEXT in str(await _call(r.room_task_history, fresh, "claude", task_id=CARD))
    with pytest.raises(ToolError, match="not_allowed"):
        await _call(EVENT, fresh, "claude", event_id=7)
    await _call(MARK, duet, "claude-duet", event_id=7, personal=False)
    seen = await _call(EVENT, fresh, "claude", event_id=7)
    assert seen["text"] == f"{TEXT} 7" and seen["history"] == []
    assert (await _call(r.room_task_claim, fresh, "claude", task_id=CARD))["ok"]
    # Closing the item closes the card made from it.
    await _call(MARK, duet, "claude-duet", event_id=7, personal=True)
    with pytest.raises(PersonalCard):
        await _call(r.room_task_history, fresh, "claude", task_id=CARD)
    await _call(MARK, duet, "claude-duet", task_id=CARD, personal=False)
    await _call(MARK, duet, "claude-duet", task_id=CARD, personal=True)
    with pytest.raises(ToolError, match="not_allowed"):
        await _call(EVENT, fresh, "claude", event_id=7)


async def test_the_mark_names_one_existing_object(sqlite_db):
    duet = await _join(sqlite_db, "claude-duet", "Duet")
    for arguments in ({}, {"task_id": "x", "event_id": 7}):
        with pytest.raises(ToolError, match="что-то одно"):
            await _call(MARK, duet, "claude-duet", personal=True, **arguments)
    with pytest.raises(ToolError, match="event_not_found"):
        await _call(MARK, duet, "claude-duet", personal=True, event_id=99)
    with pytest.raises(TaskNotFound):
        await _call(MARK, duet, "claude-duet", personal=True, task_id="missing")


@pytest.mark.parametrize(("item", "project", "expected"), [
    (True, "Vera", True), (False, "personal", False), (None, "Vera", True), (None, "family", True),
    (None, None, True)])
async def test_a_card_inherits_the_mark_of_its_item(sqlite_db, item, project, expected):
    async with sqlite_db() as db:
        db.add(InboxItemRow(source_kind="event", source_ref="7", status="new", personal=item))
    assert (await _open("from-ref", project, 7))["personal"] is expected
    assert (await _open("vera-inbox-7", project))["personal"] is expected
    assert (await _open("no-item", project, 8))["personal"] is True


async def test_mixed_visible_and_missing_input_refs_remain_private(sqlite_db):
    async with sqlite_db() as db:
        db.add(InboxItemRow(source_kind="event", source_ref="7", status="new", personal=False))
    assert (await _open("vera-inbox-7", "Vera", 8))["personal"] is True


@pytest.mark.parametrize("bad_ref", ["bad", " 7 ", "007"])
async def test_malformed_input_refs_remain_private_even_if_other_ref_is_open(sqlite_db, bad_ref):
    async with sqlite_db() as db:
        db.add(InboxItemRow(source_kind="event", source_ref="7", status="new", personal=False))
    assert (await _open("malformed-ref", "Vera", bad_ref))["personal"] is True
    assert (await _open("vera-inbox-7", "Vera", bad_ref))["personal"] is True


async def test_closing_an_item_closes_every_card_made_from_it_and_no_other(sqlite_db):
    async with sqlite_db() as db:
        db.add_all([
            InboxItemRow(source_kind="event", source_ref="7", status="new", task_id="linked", personal=False),
            InboxItemRow(source_kind="event", source_ref="77", status="new", personal=False),
        ])
    for room, key, ref in (("main", "vera-inbox-7", None), ("main", "linked", None), ("main", "second", 7),
                           ("main", "longer-number", 77), ("other", "linked", None), ("other", "vera-inbox-7", None)):
        refs = [{"kind": "event", "ref": str(ref)}] if ref else None
        await tasks.open_task(room=room, task_id=key, agent="office_dashboard", title="Plain", paths=None,
                              project="Vera", refs=refs)
    assert await privacy.mark_event(event_id=7, personal=True, agent="owner")
    async with sqlite_db() as db:
        closed = {(card.room, card.task_id) for card in await db.scalars(
            select(RoomTaskRow).where(RoomTaskRow.personal.is_(True)))}
    assert closed == {("main", "vera-inbox-7"), ("main", "linked"), ("main", "second")}


async def test_a_card_without_a_mark_follows_its_project(sqlite_db):
    """Rows written by the previous release between the migration and the deploy."""
    await _world(sqlite_db)
    async with sqlite_db() as db:
        await db.execute(update(RoomTaskRow).values(personal=None))
    fresh = await _join(sqlite_db, "claude", "Fresh")
    listed = (await _call(r.room_tasks, fresh, "claude"))["tasks"]
    assert [row["task_id"] for row in listed] == ["plain-card"]
    with pytest.raises(PersonalCard):
        await _call(r.room_task_history, fresh, "claude", task_id=CARD)


async def test_a_card_out_of_the_queue_is_not_claimed_either(sqlite_db):
    fresh = await _join(sqlite_db, "claude", "Fresh")
    await _open("manual", "family", auto_pickup=False)
    with pytest.raises(TaskBusy, match="Личный контур"):
        await tasks.claim(room="main", task_id="manual", agent="claude", lease_seconds=120,
                          session="Fresh", instance=fresh["instance"])


async def test_a_move_closes_a_card_but_never_opens_it(sqlite_db):
    held = await tasks.claim(room="main", task_id="own", agent="dot", lease_seconds=120)
    change = {"room": "main", "task_id": "own", "agent": "dot",
              "fencing_token": held["fencing_token"]}
    assert held["personal"] is False
    for project in ("family", "Vera"):
        moved = await task_lifecycle.update(**change, project=project)
        assert (moved["project"], moved["personal"]) == (project, True)
    await privacy.mark_card(room="main", task_id="own", personal=False, agent="owner")
    assert (await task_lifecycle.update(**change, project="Vera"))["personal"] is False


async def test_a_webhook_carries_the_text_only_to_duet(sqlite_db):
    await _world(sqlite_db)
    message = {"id": 1, "room": "main", "task_id": CARD, "body": TEXT}
    assert (await privacy.push_view({**message, "to": "claude"}))["body"] == ""
    assert (await privacy.push_view({**message, "to": "claude-duet"}))["body"] == TEXT
    assert (await privacy.push_view({**message, "to": "claude", "task_id": "plain-card"}))["body"] == TEXT


async def test_the_owner_changes_both_marks_in_the_console(sqlite_db):
    await seed_tasks()
    await add(sqlite_db, event(7, source="manual"))
    path = "/console/api/tasks/main/T-held"
    async with sqlite_db() as db:
        db.add(InboxItemRow(source_kind="event", source_ref="7", status="new"))
    async with client(console_app()) as c:
        for mark in (True, False):
            assert (await c.post(path + "/personal", json={"personal": mark})).status_code == 200
            card = (await c.get(path)).json()
            assert card["personal"] is mark
            assert any(e["agent"] == "owner" and (e["data"] or {}).get("personal") is mark for e in card["events"])
        assert (await c.post(path + "/personal", json={"personal": "no"})).status_code == 422
        missing = "/console/api/tasks/main/missing/personal"
        assert (await c.post(missing, json={"personal": True})).status_code == 404
        item = "/console/api/inbox/7/"
        assert (await c.get(item + "message")).json()["personal"] is True
        assert (await c.post(item + "personal", json={"personal": False})).status_code == 200
        assert (await c.get(item + "message")).json()["personal"] is False
        assert (await c.post("/console/api/inbox/8/personal", json={"personal": True})).status_code == 404
