"""Text of personal, family and unproven incoming cards stays with those who may work on them."""
import json
from datetime import timedelta
from types import SimpleNamespace

import pytest
from dashboard.console.inbox import delivery, jobs
from test_inbox_dispatch import add
from test_open_pool import _grant, _join, _offer
from vera_mcp import room_handoff_tools, room_question_tools, room_tools
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_inbox import InboxItemRow
from vera_shared.db.models_room import (
    RoomMessageRow,
    RoomTaskEventRow,
    RoomTaskQuestionRow,
    RoomTaskRow,
)
from vera_shared.office import card_sources, common_pool
from vera_shared.office.dispatcher_names import SERVER_DISPATCHER
from vera_shared.room import task_queue, tasks
from vera_shared.room.event_outbox import build_body
from vera_shared.room.task_errors import TaskBusy
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
SECRET = "SYNTHETIC-PRIVATE-TEXT"
CARDS = [("home", "family"), ("mine", "personal"), ("vera-inbox-7", "Vera"), ("vera-inbox-8", "SIM"),
         ("vera-inbox-9", None)]


def ctx(client):
    return SimpleNamespace(request_context=SimpleNamespace(
        request=SimpleNamespace(scope={"mcp_client": client})))


@pytest.fixture(autouse=True)
def _rooms(monkeypatch):
    monkeypatch.setenv("ROOM_NAMES", "main")
    monkeypatch.setenv("OFFICE_ROOM", "main")


async def _card(sqlite_db, key, project, **kw):
    fields = {"responsible": SERVER_DISPATCHER, "status": "open", "auto_pickup": True} | kw
    await add(sqlite_db, RoomTaskRow(
        room="main", task_id=key, title=SECRET, note=SECRET, next_action=SECRET, last_progress_text=SECRET,
        refs=[{"kind": "url", "ref": SECRET, "excerpt": SECRET}], paths=[SECRET], created_by="office_dashboard",
        project=project, **fields),
        RoomTaskEventRow(room="main", task_id=key, kind="created", agent="office_dashboard", text=SECRET,
                         data={"title": SECRET}),
        RoomMessageRow(room="main", message_id=f"note-{key}", from_agent="vera", to_agent=None, task_id=key,
                       status="info", body=SECRET),
        RoomTaskQuestionRow(room="main", task_id=key, asked_by="vera", question=SECRET, status="acked"))


async def _reads(key, principal, handle):
    """Every tool that returns something about a card."""
    who = {"ctx": ctx(principal), "instance": handle}
    listed = await room_tools.room_tasks(**who)
    note = next(m for m in (await room_tools.room_history(**who))["messages"] if m["message_id"] == f"note-{key}")
    inbox = await room_tools.room_inbox(ctx(principal), instance=handle)
    return {
        "tasks": next(t for t in listed["tasks"] if t["task_id"] == key),
        "inventory": next(t for t in (await room_tools.room_task_inventory(**who))["tasks"] if t["task_id"] == key),
        "history": (await room_tools.room_task_history(key, **who))["events"],
        "questions": (await room_question_tools.room_task_questions(key, **who))["questions"],
        "room": note,
        "inbox": next(m for m in inbox["messages"] if m["message_id"] == f"note-{key}"),
        "message": (await room_tools.room_message_get(note["id"], **who))["message"],
        "open": (await room_tools.room_task_open(key, ctx(principal), instance=handle))["task"],
    }


@pytest.mark.parametrize(("key", "project"), CARDS)
@pytest.mark.parametrize("name", ["Fresh", "Acer_Vera"])
async def test_every_reader_hides_the_text_from_an_outsider(sqlite_db, key, project, name):
    principal = "dot" if name in common_pool.DIRECTORY else "claude"
    joined = await _join(sqlite_db, principal, name)
    await _card(sqlite_db, key, project)
    found = await _reads(key, principal, joined["instance"])
    assert SECRET not in json.dumps(found, ensure_ascii=False)
    for reader in ("tasks", "inventory", "open"):
        assert found[reader]["private"] and found[reader]["status"] == "open"
        assert found[reader]["project"] == project and "title" not in found[reader]
    assert found["history"][0]["kind"] == "created" and found["questions"][0]["status"] == "acked"
    # The cursor of the inbox must be able to pass a closed message.
    assert found["inbox"]["truncated"] is False


@pytest.mark.parametrize(("key", "project"), CARDS)
@pytest.mark.parametrize(("principal", "name"), [("claude-duet", "Duet"), ("codex", "DOT")])
async def test_duet_and_dot_read_everything(sqlite_db, key, project, principal, name):
    joined = await _join(sqlite_db, principal, name)
    await _card(sqlite_db, key, project)
    found = await _reads(key, principal, joined["instance"])
    assert all(SECRET in json.dumps(part) for part in found.values())


@pytest.mark.parametrize(("principal", "name"), [("codex", "Other"), ("dot", "DOT")])
async def test_the_name_or_the_account_alone_is_not_dot(sqlite_db, principal, name):
    joined = await _join(sqlite_db, principal, name)
    await _card(sqlite_db, "home", "family")
    assert SECRET not in json.dumps(await _reads("home", principal, joined["instance"]))


@pytest.mark.parametrize("project", ["family", "Vera"])
async def test_only_the_holding_session_reads_not_its_account(sqlite_db, project):
    mine, other = await _join(sqlite_db, "claude", "Fresh"), await _join(sqlite_db, "claude", "Second")
    key = "vera-inbox-7"
    await _card(sqlite_db, key, project, status="in_progress", lease_holder="claude", holder_session="Fresh",
                holder_instance=mine["instance_id"], holder_epoch=1, fencing_token=1,
                lease_until=utc_naive_now() + timedelta(hours=1))
    assert SECRET in json.dumps((await _reads(key, "claude", mine["instance"]))["tasks"])
    assert SECRET not in json.dumps(await _reads(key, "claude", other["instance"]))
    # my_tasks is collected for the whole account.
    [entry] = (await room_tools.room_inbox(ctx("claude"), instance=other["instance"]))["my_tasks"]
    assert entry == {"task_id": key, "private": True}
    [entry] = (await room_tools.room_inbox(ctx("claude"), instance=mine["instance"]))["my_tasks"]
    assert entry["title"] == SECRET
    with pytest.raises(LookupError):
        await room_tools.room_task_image(key, 0, ctx("claude"), instance=other["instance"])


async def test_an_expired_lease_closes_the_card_again(sqlite_db):
    mine = await _join(sqlite_db, "claude", "Fresh")
    await _card(sqlite_db, "home", "family", lease_holder="claude", holder_instance=mine["instance_id"],
                lease_until=utc_naive_now() - timedelta(seconds=1))
    assert SECRET not in json.dumps(await _reads("home", "claude", mine["instance"]))


async def test_named_responsible_reads_an_incoming_card(sqlite_db):
    own, twin = await _join(sqlite_db, "dot", "Acer_Vera"), await _join(sqlite_db, "claude", "Acer_Vera")
    await _card(sqlite_db, "vera-inbox-7", "Vera", responsible="Acer_Vera")
    assert SECRET in json.dumps((await _reads("vera-inbox-7", "dot", own["instance"]))["tasks"])
    assert SECRET not in json.dumps(await _reads("vera-inbox-7", "claude", twin["instance"]))


@pytest.mark.parametrize("by_owner", [True, False])
async def test_a_private_card_needs_the_owners_assignment(sqlite_db, by_owner):
    joined = await _join(sqlite_db, "claude", "Fresh")
    await _card(sqlite_db, "home", "family", responsible="Fresh")
    await add(sqlite_db, RoomTaskEventRow(
        room="main", task_id="home", kind="metadata_updated", agent="owner",
        source_kind="human" if by_owner else "agent",
        data={"before": {"responsible": SERVER_DISPATCHER}, "after": {"responsible": "Fresh"}}))
    assert (SECRET in json.dumps((await _reads("home", "claude", joined["instance"]))["tasks"])) is by_owner


@pytest.mark.parametrize(("principal", "opens"), [("claude", True), ("dot", False)])
async def test_a_grant_opens_a_private_card_but_never_to_the_shared_account(sqlite_db, principal, opens):
    joined = await _join(sqlite_db, principal, "Helper")
    await add(sqlite_db, _grant("family", "claude", "dot"))
    await _card(sqlite_db, "home", "family")
    assert (SECRET in json.dumps((await _reads("home", principal, joined["instance"]))["tasks"])) is opens


async def test_ordinary_cards_are_read_as_before(sqlite_db):
    joined = await _join(sqlite_db, "claude", "Fresh")
    await _card(sqlite_db, "work", "Vera")
    found = await _reads("work", "claude", joined["instance"])
    assert all(SECRET in json.dumps(part) for part in found.values())
    # A request without a caller cannot open a closed card.
    await _card(sqlite_db, "home", "family")
    assert SECRET not in json.dumps(next(
        t for t in (await room_tools.room_tasks())["tasks"] if t["task_id"] == "home"))


async def test_change_feed_and_webhook_carry_no_text(sqlite_db):
    await _card(sqlite_db, "home", "family")
    page = await room_tools.room_task_changes(after_id=0)
    assert set(page["changes"][0]) == {"task_id", "revision", "kind"}
    row = RoomTaskEventRow(room="main", task_id="home", kind="created", agent="vera", text=SECRET,
                           data={"title": SECRET})
    assert SECRET not in build_body(event_id="1", name="ready", row=row, revision=1, causation_id=None)


@pytest.mark.parametrize(("to", "opens"), [("claude", False), ("claude-duet", True)])
async def test_push_hides_the_text_from_other_accounts(sqlite_db, monkeypatch, to, opens):
    sent = []
    monkeypatch.setattr(room_tools.room_push, "schedule_push", sent.append)
    await _card(sqlite_db, "home", "family")
    await room_tools.room_post(SECRET, ctx("vera"), to=to, task_id="home")
    assert (SECRET in json.dumps(sent)) is opens and sent[0]["task_id"] == "home"


async def test_pickup_request_still_reaches_its_session(sqlite_db):
    joined = await _join(sqlite_db, "dot", "Acer_SIM")
    await _card(sqlite_db, "home", "family")
    await add(sqlite_db, RoomMessageRow(
        room="main", message_id="inbox-issue-abc-0", from_agent="office_dashboard", to_agent="dot",
        task_id="home", status="request", body="Acer_SIM, карточка назначена вам."))
    messages = (await room_tools.room_inbox(ctx("dot"), instance=joined["instance"]))["messages"]
    [request] = [m for m in messages if m["status"] == "request"]
    assert request["body"].startswith("Acer_SIM") and request["task_id"] == "home"


async def test_a_declined_handoff_returns_no_text(sqlite_db):
    joined = await _join(sqlite_db, "claude", "Fresh")
    await _card(sqlite_db, "home", "family", status="in_progress", lease_holder="claude-duet", fencing_token=1,
                pending_handoff_to="claude", lease_until=utc_naive_now() + timedelta(hours=1))
    await add(sqlite_db, RoomTaskEventRow(
        room="main", task_id="home", kind="handoff_offer", agent="claude-duet", fencing_token=1,
        data={"action": "offer", "to": "claude", "offer_id": "offer-1"}))
    reply = await room_handoff_tools.room_task_handoff_decline(
        "home", ctx("claude"), offer_id="offer-1", instance=joined["instance"])
    assert SECRET not in json.dumps(reply)


# --- the lease ---


async def _claim(joined, key, agent, session):
    return await tasks.claim(room="main", task_id=key, agent=agent, session=session,
                             instance=joined["instance"], lease_seconds=120)


@pytest.mark.parametrize("project", ["aibroker", "SIM", "veranda", "sniffer", "Vera", None])
async def test_incoming_card_is_closed_to_other_sessions_in_every_project(sqlite_db, project):
    fresh, own = await _join(sqlite_db, "claude", "Fresh"), await _join(sqlite_db, "dot", "Acer_Inbox")
    await _card(sqlite_db, "vera-inbox-7", project)
    with pytest.raises(TaskBusy, match="common_pool_closed.*сообщение") as refused:
        await _claim(fresh, "vera-inbox-7", "claude", "Fresh")
    assert SECRET not in str(refused.value)
    assert not await task_queue.next_task(room="main", agent="claude", project=None, session="Fresh",
                                          account=None, instance=fresh["instance"], lease_seconds=120)
    assert (await _claim(own, "vera-inbox-7", "dot", "Acer_Inbox"))["lease_holder"] == "dot"


async def test_a_grant_or_the_owner_opens_an_incoming_card(sqlite_db):
    fresh = await _join(sqlite_db, "claude", "Fresh")
    await add(sqlite_db, _grant("sim", "claude"))
    await _card(sqlite_db, "vera-inbox-7", "SIM")
    assert (await _claim(fresh, "vera-inbox-7", "claude", "Fresh"))["title"] == SECRET
    await _card(sqlite_db, "vera-inbox-8", "sniffer", responsible="Fresh")
    await add(sqlite_db, RoomTaskEventRow(
        room="main", task_id="vera-inbox-8", kind="metadata_updated", agent="owner", source_kind="human",
        data={"before": {"responsible": SERVER_DISPATCHER}, "after": {"responsible": "Fresh"}}))
    assert (await _claim(fresh, "vera-inbox-8", "claude", "Fresh"))["title"] == SECRET


async def test_waiting_incoming_card_shows_the_reason(sqlite_db):
    await _join(sqlite_db, "claude", "Fresh")
    assert await _offer(sqlite_db, "vera-inbox-7", "SIM") == (SERVER_DISPATCHER, "waiting_executor")
    async with sqlite_db() as db:
        assert common_pool.INCOMING in (await db.get(Item, (jobs.DELIVERY, "vera-inbox-7"))).body["reason"]


async def test_manual_private_card_is_not_a_way_around(sqlite_db):
    fresh, duet = await _join(sqlite_db, "claude", "Fresh"), await _join(sqlite_db, "claude-duet", "Duet")
    await _card(sqlite_db, "home", "family", auto_pickup=False)
    with pytest.raises(TaskBusy, match="Личный контур"):
        await _claim(fresh, "home", "claude", "Fresh")
    assert (await _claim(duet, "home", "claude-duet", "Duet"))["title"] == SECRET


def _link(how):
    if how == "receipt":
        return InboxItemRow(source_kind="event", source_ref="42", task_id="work", steps=[])
    if how == "ci":
        return InboxItemRow(source_kind="event", source_ref="42", task_id="work", steps=[],
                            kv_receipt={"ci_key": "main"})
    if how == "studio":
        return InboxItemRow(source_kind="request", source_ref="studio-1", task_id="work", steps=[])
    if how == "brief":
        return Item(kind="office_pm", id="work", body={"sources": ["studio-1", "42"]})
    return RoomMessageRow(room="main", message_id="inbox-fact-1", from_agent="office_dashboard", task_id="work",
                          status="info", body="https://my.zapleo.com/#event:42")


@pytest.mark.parametrize(("how", "closes"), [
    ("receipt", True), ("brief", True), ("fact", True), ("ci", False), ("studio", False)])
async def test_a_linked_message_closes_an_ordinary_card_for_the_pool(sqlite_db, how, closes):
    fresh, own = await _join(sqlite_db, "claude", "Fresh"), await _join(sqlite_db, "dot", "Acer_Vera")
    await _card(sqlite_db, "work", "Vera")
    await add(sqlite_db, _link(how))
    if not closes:
        assert (await _claim(fresh, "work", "claude", "Fresh"))["lease_holder"] == "claude"
        return
    with pytest.raises(TaskBusy, match="common_pool_closed"):
        await _claim(fresh, "work", "claude", "Fresh")
    assert (await _claim(own, "work", "dot", "Acer_Vera"))["lease_holder"] == "dot"


async def test_a_message_that_arrives_after_the_offer_withdraws_it(sqlite_db):
    await _join(sqlite_db, "claude", "Fresh")
    assert await _offer(sqlite_db) == ("Fresh", "sent")
    await add(sqlite_db, _link("fact"))
    async with sqlite_db() as db:
        row, item = await db.get(RoomTaskRow, ("main", "work")), await db.get(Item, (jobs.DELIVERY, "work"))
        await delivery._advance(db, item, row, utc_naive_now() + timedelta(seconds=5), server_dispatcher=True)
        assert (row.responsible, item.body["state"]) == (SERVER_DISPATCHER, "waiting_executor")


async def test_a_holder_keeps_the_card_when_a_message_is_linked(sqlite_db):
    fresh = await _join(sqlite_db, "claude", "Fresh")
    await _card(sqlite_db, "work", "Vera")
    await _claim(fresh, "work", "claude", "Fresh")
    await add(sqlite_db, _link("fact"))
    assert (await _claim(fresh, "work", "claude", "Fresh"))["lease_holder"] == "claude"


# --- readers inside the server ---


async def test_dispatcher_and_dashboard_readers_keep_the_full_text(sqlite_db):
    from dashboard.console.queue_view import board_view

    await _card(sqlite_db, "vera-inbox-7", "Vera")
    [row] = await task_queue.list_tasks(room="main", status=None, limit=10)
    assert row["title"] == SECRET and row["refs"][0]["ref"] == SECRET
    assert any(item.task_id == "vera-inbox-7" for item in (await board_view()).items)
    async with sqlite_db() as db:
        assert await card_sources.unproven_message(db, "main", "vera-inbox-7")


async def test_voice_route_still_leases_its_card(sqlite_db):
    await tasks.open_task(room="main", task_id="help-vc-1", agent="vera", project="Vera", title="Проверь звук",
                          paths=None, priority=1, auto_pickup=True, refs=[{"kind": "event", "ref": "42"}])
    held = await task_queue.next_task(
        room="main", agent="vera", project="Vera", session=None, account=None, lease_seconds=60,
        created_by="vera", skip_origin=("office_dashboard", "vera-inbox-"), skip_office_intake=True)
    assert held and held["task_id"] == "help-vc-1"
