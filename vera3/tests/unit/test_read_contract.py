"""Every point through which an agent reads cards, messages or events, in one table.

The set of points comes from the registered MCP tools, handlers and routes. A new one fails the test
until it is listed here as checked or as exempt with a reason. The rule of a card is personal.is_personal:
the mark, and without a mark the project. An incoming item is personal until its mark is cleared."""
import re
from pathlib import Path
from types import SimpleNamespace

import pytest
import read_contract_world as world
import vera_hub
from mcp.server.mcpserver.exceptions import ToolError
from sqlalchemy import select
from test_room_inbox_event import ctx
from vera_mcp import server
from vera_mcp.office_routes import office_app
from vera_shared.db.models_room_events import (
    RoomEventOutboxRow,
    RoomEventSubscriptionRow,
)
from vera_shared.room import event_outbox, privacy
from vera_shared.timeutil import utc_naive_now

# Tools that name a card. Each must refuse a personal one before its body runs.
NAMED = """post task_open task_claim task_finish ask_owner task_get task_update room_post room_inbox
room_history room_task_open room_task_claim room_task_update room_task_progress room_task_state
room_task_history room_task_wait room_task_release room_task_cancel room_task_image room_task_qa_submit
room_task_qa_take room_task_qa_verdict room_task_qa_no_code room_task_ask room_task_answer_ack
room_task_questions room_task_handoff room_task_handoff_accept room_task_handoff_decline room_task_attest
room_task_attested_complete room_task_personal room_task_outgoing room_closure_notice
room_task_metadata_correct""".split()
# Tools that list without being told what: the argument sets, and an ordinary card the answer must hold,
# so that an empty answer cannot pass for a clean one.
LISTS = {
    "hello": ([{"model": "fixture-1"}], "plain-own"),
    "task_list": ([{}, {"queue": "all"}, {"queue": "mine"}], "plain-"),
    "task_next": ([{}], "plain-"), "room_task_next": ([{}], "plain-"),
    "inbox": ([{}], "plain"), "room_inbox": ([{}], "plain"), "room_inbox_wait": ([{"timeout_s": 0}], "plain"),
    "room_history": ([{}], "plain"), "room_tasks": ([{}, {"queue": "open"}], "plain-"),
    "room_task_inventory": ([{}], "plain-"), "room_task_changes": ([{"after_id": 0}], "plain-"),
    "room_task_qa_available": ([{}], "plain-"),
}
NEXT = ("task_next", "room_task_next")
BY_MESSAGE = {"inbox": "message_id", "room_message_get": "id"}
BY_EVENT = ("event_get", "room_inbox_event")
ROOM_EXEMPT = {
    "room_ack": "moves the caller's own cursor",
    "room_task_intake": "answers about the card this caller itself submitted",
    "room_instance_hello": "instance handle and passport request",
    "room_executor_register": "instance handle and rules",
    "room_executor_report": "receipt of the caller's own passport",
    "room_rules_ack": "rules version",
    "office_guard_check": "verdict of pure rules over the caller's facts, reads no card",
    "room_family_add": "write only, answers with id and rev",
    "office_hello": "enrolment and rules", "office_report": "receipt of the caller's own passport",
    "office_wait": "offers carry only id, epoch and expiry", "office_probe_result": "probe verdict",
    "office_state": "the caller's own status", "office_accept": "task id and fencing token, no card text",
    "office_decline": "offer state", "office_access_probe": "nonce and path of a probe",
    "office_access_result": "project and expiry of the caller's attestation",
}
# The owner's memory has no «личное» filter: the whole realm is closed to Room tokens and grants
# (test_mcp_room_auth.py, test_claude_ai_connector.py). Whoever holds a memory token reads all of it.
MEMORY = """search find recent_events get_event list_sources entity_find entity_context graph_neighbours
timeline sql_query audit_log event_participants co_occurrence remember update_event hide_event unhide_event
entity_rename entity_add_alias relationship_set relationship_retire entity_merge entity_unmerge undo
voice_speaker_set entity_add_nickname family_tree family_save pult_catalog pult_call"""
OTHER_REALMS = {
    "owner's memory, memory realm only": MEMORY,
    "trusted review worker: ids, PR and SHA, no card text": "qa_pending qa_check qa_delivery",
    "owner's Telegram, no cards; own realm": """telegram_chats telegram_history telegram_search
        telegram_send_status telegram_send_prepare telegram_send telegram_send_check telegram_rules_list
        telegram_rule_set telegram_rule_delete""",
    "owner's Gmail and calendar, no cards; own realm": "gmail_accounts gmail_search gmail_read calendar_events",
}
# MCP methods beside the tools. Subscriptions lead to the outbox, checked below.
METHODS = {"events/subscribe", "events/unsubscribe", "events/list"}
OFFICE_ROUTES = {  # service principals of the intake: only the cards each of them submitted
    "/tasks", "/tasks/{task_id}/answers", "/tasks/{task_id}/delivered", "/tasks/{task_id}/images/{index}"}


@pytest.fixture(autouse=True)
def _surface(monkeypatch):
    """Everything optional is switched on, so no tool hides behind a flag."""
    monkeypatch.setenv("ROOM_NAMES", "main")
    monkeypatch.setenv("ROOM_METADATA_ENABLED", "1")
    monkeypatch.setattr(server, "executor_tools_enabled", lambda: True)
    monkeypatch.setattr(server, "access_tools_enabled", lambda: True)


def _tools(mcp) -> dict:
    return mcp._tool_manager._tools


def _realm(*registrations):
    mcp = server._server("contract", "contract")
    for register in registrations:
        register(mcp)
    return mcp


def test_every_registered_tool_is_in_the_table():
    room = _tools(server.build_room_mcp())
    assert set(room) == {*NAMED, *LISTS, *BY_MESSAGE, *BY_EVENT, *ROOM_EXEMPT}
    # A tool that takes a card id is checked as such, being a list as well is not enough.
    named = {name for name, tool in room.items() if "task_id" in tool.parameters["properties"]}
    assert named - set(ROOM_EXEMPT) - set(BY_MESSAGE) - {"room_task_next"} <= set(NAMED)
    others = [server.build_mcp(), _realm(server.register_telegram_tools, server.register_rules_tools),
              _realm(server.register_telegram_hub_tools), _realm(server.register_google_hub_tools),
              _realm(lambda qa: [qa.tool()(tool) for tool in server.QA_WORKER_TOOLS])]
    listed = {name for names in OTHER_REALMS.values() for name in names.split()}
    assert {name for mcp in others for name in _tools(mcp)} == listed


def test_every_route_and_method_beside_the_tools_is_known():
    vera, room = server.build_mcp(), server.build_room_mcp()
    custom = set(room._lowlevel_server._request_handlers) - set(vera._lowlevel_server._request_handlers)
    assert custom == METHODS
    assert {route.path for mcp in (vera, room) for route in mcp._custom_starlette_routes} == {"/healthz"}
    assert {route.path for route in office_app().routes} == OFFICE_ROUTES


async def _answer(tool, joined, actor, **arguments) -> tuple[bool, str]:
    """The registered function itself, with its guards. False means a refusal, not a broken call."""
    if "instance" in tool.parameters["properties"]:
        arguments.setdefault("instance", joined["instance"])
    try:
        return True, str(await tool.fn(ctx=ctx(actor), **arguments))
    except (ToolError, ValueError) as refusal:
        return False, str(refusal)


def test_the_hub_reads_nothing_of_its_own():
    """The hub only forwards to upstreams, and Vera's upstreams are the realms above."""
    sources = Path(vera_hub.__file__).parent.rglob("*.py")
    own_reads = re.compile(r"vera_shared\.(room|events|db\.models_room|db\.models_inbox)\b|\bEventRow\b")
    assert [path.name for path in sources if own_reads.search(path.read_text(encoding="utf-8"))] == []


def _leaks(text: str) -> list[str]:
    return [mark for mark in (world.SECRET, *world.HIDDEN) if mark in text]


FOREIGN = [("claude", "Fresh"), ("dot", "Dev")]


@pytest.mark.asyncio
@pytest.mark.parametrize(("actor", "session"), FOREIGN)
async def test_a_named_personal_card_is_refused(sqlite_db, actor, session):
    joined, _ = await world.build(sqlite_db, actor, session)
    tools = _tools(server.build_room_mcp())
    for name in NAMED:
        # The mark is changed only by those who read it: refused by its own check.
        extra = {"personal": False} if name == "room_task_personal" else {}
        for key in world.HIDDEN:
            ok, text = await _answer(tools[name], joined, actor, task_id=key, **extra)
            assert not ok and ("личн" in text.lower() or "not_allowed" in text), (name, key, text)


@pytest.mark.asyncio
@pytest.mark.parametrize(("actor", "session"), FOREIGN)
@pytest.mark.parametrize("name", LISTS)
async def test_a_list_holds_nothing_personal(sqlite_db, name, actor, session):
    joined, _ = await world.build(sqlite_db, actor, session)
    if name in NEXT:
        await world.free_every_card(sqlite_db)
    variants, ordinary = LISTS[name]
    for arguments in variants:
        if name == "hello":  # its own cards are those of the instance it resumes
            arguments = {**arguments, "resume": joined["instance"]}
        ok, text = await _answer(_tools(server.build_room_mcp())[name], joined, actor, **arguments)
        assert not _leaks(text), text
        # Only the two reviewers have a review queue at all.
        if name == "room_task_qa_available" and actor != "dot":
            assert not ok, text
        else:
            assert ok and ordinary in text, text


@pytest.mark.asyncio
@pytest.mark.parametrize(("actor", "session"), FOREIGN)
async def test_a_message_or_item_by_number_is_refused(sqlite_db, actor, session):
    joined, messages_of = await world.build(sqlite_db, actor, session)
    tools = _tools(server.build_room_mcp())
    for name, argument in BY_MESSAGE.items():
        for key, ident in messages_of.items():
            ok, text = await _answer(tools[name], joined, actor, **{argument: ident})
            assert not ok and "not found" in text and world.SECRET not in text, (name, key, text)
    for name in BY_EVENT:
        for ident in world.CLOSED_EVENTS:
            ok, text = await _answer(tools[name], joined, actor, event_id=ident)
            assert not ok and "not_allowed" in text, (name, ident, text)
        ok, text = await _answer(tools[name], joined, actor, event_id=world.OPEN_EVENT)
        assert ok and "cleared" in text and world.SECRET not in text, (name, text)


@pytest.mark.asyncio
async def test_no_delivery_carries_a_personal_card(sqlite_db):
    """MCP Events outbox and the webhook push, the two ways a card reaches an agent unasked."""
    await world.build(sqlite_db, "claude", "Fresh")
    async with sqlite_db() as db:
        db.add(RoomEventSubscriptionRow(
            id="sub", principal="claude", room="main", event_name="ready", kinds=[], status="active",
            callback_url="https://example.invalid", encrypted_secret="x",
            expires_at=utc_naive_now().replace(year=2099)))
        for number, key in enumerate((world.PLAIN, *world.HIDDEN), start=1000):
            await event_outbox.enqueue_task_event(
                db, SimpleNamespace(id=number, room="main", task_id=key, kind="released", agent="dot"))
        await db.flush()
        assert list(await db.scalars(select(RoomEventOutboxRow.task_id))) == [world.PLAIN]
        for key in world.HIDDEN:
            # The second check, made right before sending, for a mark set after queueing.
            assert not await event_outbox.may_notify(db, "claude", "main", key), key
    for key in world.HIDDEN:
        pushed = await privacy.push_view({"room": "main", "task_id": key, "to": "claude",
                                          "body": world.SECRET})
        assert pushed["body"] == "", key
