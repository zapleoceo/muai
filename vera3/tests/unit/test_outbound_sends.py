"""Отправка от имени владельца: чья карточка, одна проверка вторым координатором, журнал без текста."""
from __future__ import annotations

import json
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from dashboard.console import activity_repo, studio_tasks
from dashboard.console import office_pm as pm
from dashboard.console.department import adapters
from office_pm_helpers import pm_turn, subscription
from sqlalchemy import select
from test_inbox_dispatch import add
from test_inbox_routing import here
from vera_mcp import room_outgoing_tool
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskEventRow
from vera_shared.db.models_voice import VoiceCommandRow
from vera_shared.office import (
    outbound,
    outbound_journal,
    outbound_message,
    outbound_owner,
    task_intake,
)
from vera_shared.office.acl import OfficePrincipal
from vera_shared.office.outbound_message import DUET, Actor, Message, SendRefused
from vera_shared.office.owner_task import console_origin, owner_acts
from vera_shared.pult_bridge import VIA_MCP
from vera_shared.room import tasks
from vera_shared.room.task_errors import TaskNotFound
from vera_shared.room.task_events import record_event
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
ROOM = "main"
OWNER_ID = "123456"
BODY = "Напиши Ивану, что встреча в пять"
TEXT = "Иван, встреча в пять"
ADDRESS = "ivan@example.org"
AUTHOR = Actor("claude", "dev")
DUET_ACTOR, DOT_ACTOR = Actor(DUET), Actor("dot", "DOT")
MESSAGE = Message("k1", "d1", "email", "Иван")


@pytest.fixture(autouse=True)
def _env(monkeypatch, sqlite_db):
    monkeypatch.setenv("ROOM_NAMES", ROOM)
    monkeypatch.delenv("OFFICE_ROOM", raising=False)
    monkeypatch.setenv("OWNER_TELEGRAM_ID", OWNER_ID)


@contextmanager
def through_pult_mcp():
    marker = VIA_MCP.set(True)
    try:
        yield
    finally:
        VIA_MCP.reset(marker)


async def card(key="c1", origin=None, principal=("office_dashboard", "Vera"), recipient=None):
    with owner_acts():
        origin = origin or console_origin()
    made = await task_intake.submit(
        OfficePrincipal(*principal), key=key, title="Встреча", body=BODY,
        origin=origin, result_recipient=recipient or {"channel": "console"})
    return made["task_id"]


async def journal(task_id):
    async with get_session() as db:
        rows = await db.scalars(select(RoomTaskEventRow).where(
            RoomTaskEventRow.task_id == task_id, RoomTaskEventRow.kind == outbound_message.KIND)
            .order_by(RoomTaskEventRow.id))
        return [r for r in rows if (r.data or {}).get("send")]


async def voice(suffix, *, confidence=0.99, guard="own", **source):
    task_id = f"help-{suffix}"
    await tasks.open_task(room=ROOM, task_id=task_id, agent="vera", title="Голос", project="Vera",
                          paths=None)
    async with get_session() as db:
        db.add(VoiceCommandRow(command_id=suffix, task_id=task_id, instruction=BODY,
                               spoken_at=utc_naive_now(), confidence=confidence,
                               source={"guard": guard, "guard_version": 2, **source}))
    return task_id


async def test_cards_the_owner_set_himself():
    assert BODY in await outbound_owner.words_of(ROOM, await card())
    telegram = {"channel": "telegram", "chat": OWNER_ID}
    veranda = await card("v1", {**telegram, "message": "5", "from_id": int(OWNER_ID)},
                         ("veranda_bot", "Veranda"), {**telegram, "reply_to": "5"})
    assert BODY in await outbound_owner.words_of(ROOM, veranda)
    assert await outbound_owner.words_of(ROOM, await voice("sure")) == BODY


async def test_other_cards_need_the_owner():
    with through_pult_mcp():
        by_agent = await card("pult")
    incoming = await card("inbox", {"channel": "inbox", "message": "77"})
    telegram = {"channel": "telegram", "chat": OWNER_ID}
    stranger = await card("v2", {**telegram, "message": "6", "from_id": 7},
                          ("veranda_bot", "Veranda"), {**telegram, "reply_to": "6"})
    await tasks.open_task(room=ROOM, task_id="own", agent="dot", title="Своя", project="Vera", paths=None)
    unsure = await voice("unsure", confidence=0.2)
    device = await voice("device", device={"state": "rejected"})
    cut = await voice("cut", doubts=["short"], device={"state": "trusted"})
    fake = "help-nobody"
    await tasks.open_task(room=ROOM, task_id=fake, agent="vera", title="x", project="Vera", paths=None)
    for task_id in (by_agent, incoming, stranger, "own", unsure, device, cut, fake, "missing"):
        assert await outbound_owner.words_of(ROOM, task_id) is None, task_id


async def test_an_unsure_voice_counts_after_the_owner_himself_confirms_it():
    task_id = await voice("asked", confidence=0.2)
    async with get_session() as db:
        await record_event(db, room=ROOM, task_id=task_id, kind="progress", agent="vera",
                           source_kind="service", data={"ref": "source_confirmed"})
    assert await outbound_owner.words_of(ROOM, task_id) == BODY
    with through_pult_mcp():
        async with get_session() as db:
            await record_event(db, room=ROOM, task_id=task_id, kind="answered", agent="owner",
                               data={"qid": 1})
    assert await outbound_owner.words_of(ROOM, task_id) is None, "an agent answered for the owner"


async def test_a_console_card_prepared_by_the_pm(sqlite_db, monkeypatch):
    subscription(monkeypatch)
    await add(sqlite_db, here("Acer_Panel"))
    key = (await studio_tasks.create_owner_task(studio_tasks.NewTask(
        title="Исправить пульт", goal="Проверить на телефоне", project="Vera",
        client_id="a" * 32)))["task_id"]
    await pm_turn()
    assert "Исправить пульт" in await outbound_owner.words_of(ROOM, key)
    item = await pm.st.require(pm.KIND, key)
    await pm.st.put(pm.KIND, key, {**item, "by_owner": False})
    assert await outbound_owner.words_of(ROOM, key) is None


async def test_a_department_agent_does_not_speak_for_the_owner(sqlite_db, monkeypatch):
    subscription(monkeypatch)
    await add(sqlite_db, here("Acer_Panel"))
    key = (await adapters.create_task(request_id="r1", title="Исправить пульт", project="Vera",
                                      goal="Проверить на телефоне"))["task_id"]
    await pm_turn()
    assert (await pm.st.require(pm.KIND, key))["state"] == "ready"
    assert await outbound_owner.words_of(ROOM, key) is None
    assert "from_id" not in console_origin()



async def test_prepared_message_starts_without_a_check_or_owner_answer():
    task_id = await card()
    assert await outbound.prepare(ROOM, task_id, MESSAGE, AUTHOR)
    await outbound.start(ROOM, task_id, MESSAGE.key, AUTHOR)
    await outbound.finish(ROOM, task_id, MESSAGE.key, AUTHOR, "sent")
    assert [e.data["send"]["step"] for e in await journal(task_id)] == ["prepared", "started", "sent"]


@pytest.mark.parametrize("text", [TEXT, "Переведи 500 долларов", "Please pay the invoice", "Gửi em 500k nhé"])
async def test_agent_records_a_delivered_message_without_any_prior_step(text):
    task_id = await card()
    ctx = SimpleNamespace(request_context=SimpleNamespace(
        request=SimpleNamespace(scope={"mcp_client": "claude"})))
    done = await room_outgoing_tool.room_task_outgoing(task_id, "sent", "email", ADDRESS, text, ctx, to="Иван")
    assert done["step"] == "sent"
    events = await journal(task_id)
    assert len(events) == 1 and events[0].data["send"]["to"] == "Иван"
    assert events[0].data["send"]["key"] == outbound_message.message_digest("email", ADDRESS, text)
    stored = json.dumps([[e.text, e.data] for e in events], ensure_ascii=False)
    assert text not in stored and ADDRESS not in stored


async def test_a_card_from_an_agent_no_longer_requires_owner_confirmation():
    await tasks.open_task(room=ROOM, task_id="own", agent="claude", title="Письмо", project="muai", paths=None)
    assert await outbound.prepare(ROOM, "own", Message("b1", "d1", "telegram", "Иван", owner_only=True), AUTHOR)
    await outbound.start(ROOM, "own", "b1", AUTHOR)
    await outbound.finish(ROOM, "own", "b1", AUTHOR, "sent")


async def attempt(task_id, message, *, ok=True):
    await outbound.prepare(ROOM, task_id, message, AUTHOR)
    if ok:
        await outbound.start(ROOM, task_id, message.key, AUTHOR)
        await outbound.finish(ROOM, task_id, message.key, AUTHOR, "unknown")


async def test_unknown_outcome_is_not_resent_automatically():
    task_id = await card()
    await attempt(task_id, MESSAGE)
    with pytest.raises(SendRefused, match="unknown"):
        await outbound.prepare(ROOM, task_id, MESSAGE, AUTHOR)
    await outbound.finish(ROOM, task_id, MESSAGE.key, AUTHOR, "failed")
    assert await outbound.prepare(ROOM, task_id, MESSAGE, AUTHOR)
    await outbound.start(ROOM, task_id, MESSAGE.key, AUTHOR)
    assert (await outbound_journal.earlier_uncertain(ROOM, task_id, MESSAGE.key, MESSAGE.digest))[0]["settled"] == "failed"


async def test_unknown_attempt_under_another_card_remains_visible():
    first, second = await card(), await card("second")
    await attempt(first, MESSAGE)
    with pytest.raises(SendRefused, match="unknown"):
        await outbound.prepare(ROOM, second, MESSAGE, AUTHOR)
    seen = await outbound_journal.earlier_uncertain(ROOM, second, MESSAGE.key, MESSAGE.digest)
    assert seen[0]["task_id"] == first


async def test_missing_card_is_reported():
    with pytest.raises(TaskNotFound):
        await outbound.prepare(ROOM, "missing", MESSAGE, AUTHOR)


async def test_the_console_feed_shows_the_send_text(sqlite_db):
    task_id = await card()
    await outbound.record_direct(ROOM, task_id, MESSAGE, AUTHOR, "sent")
    async with sqlite_db() as db:
        rows = [r async for page in activity_repo.event_pages(db, ROOM, [outbound_message.KIND]) for r in page
                if r[3] == task_id]
    assert any("Отправлено: Иван" in (r[-1] or "") for r in rows)


async def test_link_only_for_channels_and_supergroups():
    assert outbound_message.telegram_link(-1001234567890, 7) == "https://t.me/c/1234567890/7"
    assert outbound_message.telegram_link(42, 7) is None
