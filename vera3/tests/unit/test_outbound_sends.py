"""Отправка от имени владельца: чья карточка, одна проверка вторым координатором, журнал без текста."""
from __future__ import annotations

import json
from contextlib import contextmanager
from datetime import timedelta
from types import SimpleNamespace

import pytest
from dashboard.console import activity_repo, studio_tasks
from dashboard.console import office_pm as pm
from dashboard.console.department import adapters
from office_pm_helpers import pm_turn, subscription
from sqlalchemy import select, update
from test_inbox_dispatch import add
from test_inbox_routing import here
from vera_mcp import room_outgoing_tool
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomMessageRow, RoomTaskEventRow, RoomTaskRow
from vera_shared.db.models_voice import VoiceCommandRow
from vera_shared.office import (
    outbound,
    outbound_journal,
    outbound_message,
    outbound_owner,
    task_intake,
)
from vera_shared.office.acl import OfficePrincipal
from vera_shared.office.outbound_message import DOT, DUET, Actor, Message, SendRefused
from vera_shared.office.owner_task import console_origin, owner_acts
from vera_shared.pult_bridge import VIA_MCP
from vera_shared.room import questions, tasks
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


async def test_one_check_by_the_other_coordinator_allows_one_send():
    task_id = await card()
    assert await outbound.prepare(ROOM, task_id, MESSAGE, DUET_ACTOR)
    assert await outbound.prepare(ROOM, task_id, MESSAGE, DUET_ACTOR), "a repeat adds nothing"
    with pytest.raises(SendRefused, match="check_required"):
        await outbound.start(ROOM, task_id, "k1", DUET_ACTOR)
    for checker, digest, reason in ((DUET_ACTOR, "d1", "author_cannot_check"),
                                    (Actor("dot", "Helper"), "d1", "only_dot_or"),
                                    (AUTHOR, "d1", "only_dot_or"),
                                    (DOT_ACTOR, "other", "not_waiting")):
        with pytest.raises(SendRefused, match=reason):
            await outbound.check(ROOM, task_id, "k1", digest, checker, ok=True)
    await outbound.check(ROOM, task_id, "k1", "d1", DOT_ACTOR, ok=True)
    with pytest.raises(SendRefused, match="only_author_sends"):
        await outbound.start(ROOM, task_id, "k1", DOT_ACTOR)
    await outbound.start(ROOM, task_id, "k1", DUET_ACTOR)
    with pytest.raises(SendRefused, match="check_required"):
        await outbound.start(ROOM, task_id, "k1", DUET_ACTOR)
    with pytest.raises(SendRefused, match="only_author_sends"):
        await outbound.finish(ROOM, task_id, "k1", DOT_ACTOR, "sent")
    await outbound.finish(ROOM, task_id, "k1", DUET_ACTOR, "sent", "https://t.me/c/1/2")
    events = await journal(task_id)
    assert [e.data["send"]["step"] for e in events] == ["prepared", "checked", "started", "sent"]
    assert events[-1].text == "Отправлено: Иван, почта. https://t.me/c/1/2"
    assert events[-1].data["send"]["checker"] == DOT


async def test_unknown_outcome_blocks_a_repeat_until_settled():
    task_id = await card()
    await outbound.prepare(ROOM, task_id, MESSAGE, AUTHOR)
    await outbound.check(ROOM, task_id, "k1", "d1", DUET_ACTOR, ok=True)
    await outbound.start(ROOM, task_id, "k1", AUTHOR)
    await outbound.finish(ROOM, task_id, "k1", AUTHOR, "unknown")
    with pytest.raises(SendRefused, match="unknown"):
        await outbound.prepare(ROOM, task_id, MESSAGE, AUTHOR)
    again = Message("k2", "d1", "email", "Иван")
    assert not await outbound.prepare(ROOM, task_id, again, AUTHOR), "the owner decides on a repeat"
    await outbound.finish(ROOM, task_id, "k1", AUTHOR, "failed")
    with pytest.raises(ValueError):
        await outbound.finish(ROOM, task_id, "k1", AUTHOR, "maybe")
    assert await outbound.prepare(ROOM, task_id, MESSAGE, AUTHOR)


async def test_an_unknown_outcome_settled_by_the_author_stays_visible():
    task_id, other = await card(), await card("c2")
    digest = outbound_message.message_digest("zalo", "user:202", TEXT)
    message = Message(digest, digest, "zalo", "Лан")
    await attempt(task_id, message)
    await outbound.finish(ROOM, task_id, digest, AUTHOR, "failed")
    assert "до этого исход был неизвестен" in (await journal(task_id))[-1].text
    assert await outbound.prepare(ROOM, task_id, message, AUTHOR), "a retry is still allowed"
    for where in (task_id, other):
        seen = await outbound_journal.earlier_uncertain(ROOM, where, digest, digest)
        assert [(s["task_id"], s["step"], s["settled"]) for s in seen] == [(task_id, "unknown", "failed")]
    await outbound.check(ROOM, task_id, digest, digest, DUET_ACTOR, ok=True)
    await outbound.start(ROOM, task_id, digest, AUTHOR)
    await outbound.finish(ROOM, task_id, digest, AUTHOR, "failed")
    assert len(await outbound_journal.earlier_uncertain(ROOM, task_id, digest, digest)) == 1, "an ordinary failure adds nothing"


async def attempt(task_id, message, *, ok=True):
    await outbound.prepare(ROOM, task_id, message, AUTHOR)
    if ok:
        await outbound.check(ROOM, task_id, message.key, message.digest, DUET_ACTOR, ok=True)
        await outbound.start(ROOM, task_id, message.key, AUTHOR)
        await outbound.finish(ROOM, task_id, message.key, AUTHOR, "unknown")


async def test_a_later_prepare_does_not_hide_an_unknown_attempt():
    task_id = await card()
    await attempt(task_id, MESSAGE)
    second, third = (Message(k, "d1", "email", "Иван") for k in ("k2", "k3"))
    assert not await outbound.prepare(ROOM, task_id, second, AUTHOR)
    assert not await outbound.prepare(ROOM, task_id, third, AUTHOR)
    with pytest.raises(SendRefused, match="earlier_attempt_unknown"):
        await outbound.check(ROOM, task_id, "k3", "d1", DUET_ACTOR, ok=True)
    seen = await outbound_journal.earlier_uncertain(ROOM, task_id, "k3", "d1")
    assert [(s["task_id"], s["step"]) for s in seen] == [(task_id, "unknown")]


async def test_a_message_prepared_or_checked_before_the_unknown_one_stops_too():
    task_id = await card()
    waiting, checked = (Message(k, "d1", "email", "Иван") for k in ("k2", "k3"))
    assert await outbound.prepare(ROOM, task_id, waiting, AUTHOR)
    assert await outbound.prepare(ROOM, task_id, checked, AUTHOR)
    await outbound.check(ROOM, task_id, "k3", "d1", DUET_ACTOR, ok=True)
    await attempt(task_id, MESSAGE)
    with pytest.raises(SendRefused, match="earlier_attempt_unknown"):
        await outbound.check(ROOM, task_id, "k2", "d1", DUET_ACTOR, ok=True)
    with pytest.raises(SendRefused, match="earlier_attempt_unknown"):
        await outbound.start(ROOM, task_id, "k3", AUTHOR)


async def test_the_same_message_under_another_card_needs_the_owner():
    first, second = await card(), await card("c2")
    digest = outbound_message.message_digest("email", ADDRESS, TEXT)
    message = Message(digest, digest, "email", "Иван")
    await attempt(first, message)
    assert not await outbound.prepare(ROOM, second, message, AUTHOR)
    with pytest.raises(SendRefused, match="earlier_attempt_unknown"):
        await outbound.check(ROOM, second, digest, digest, DUET_ACTOR, ok=True)
    await outbound.finish(ROOM, first, digest, AUTHOR, "failed")
    await outbound.check(ROOM, second, digest, digest, DUET_ACTOR, ok=True)


async def test_dot_accounts_do_not_check_themselves():
    task_id = await card()
    for ix, author in enumerate((Actor("dot", "Helper"), Actor("codex", "Dev"), Actor("hub/dot"))):
        message = Message(f"a{ix}", f"x{ix}", "email", "Иван")
        await outbound.prepare(ROOM, task_id, message, author)
        for checker in (DOT_ACTOR, Actor("codex", "DOT")):
            with pytest.raises(SendRefused, match="author_cannot_check"):
                await outbound.check(ROOM, task_id, message.key, message.digest, checker, ok=True)
        await outbound.check(ROOM, task_id, message.key, message.digest, DUET_ACTOR, ok=True)


async def test_the_hub_prefix_does_not_make_a_second_account():
    task_id = await card()
    message = Message("h1", "h1", "email", "Иван")
    await outbound.prepare(ROOM, task_id, message, Actor("hub/claude-duet"))
    with pytest.raises(SendRefused, match="author_cannot_check"):
        await outbound.check(ROOM, task_id, "h1", "h1", DUET_ACTOR, ok=True)
    assert (await outbound.check(ROOM, task_id, "h1", "h1", DOT_ACTOR, ok=True))["checker"] == DOT


async def ask_and_answer(task_id, question, answer, qid):
    async with get_session() as db:
        await record_event(db, room=ROOM, task_id=task_id, kind="question", agent="claude",
                           text=question, data={"qid": qid})
        await record_event(db, room=ROOM, task_id=task_id, kind="answered", agent="owner",
                           text=answer, data={"qid": qid})


async def test_only_the_owners_own_yes_to_this_message_replaces_a_check():
    task_id = await card("inbox", {"channel": "inbox", "message": "77"})
    message = Message("abcdef0123456789", "d1", "email", "Иван")
    await outbound.prepare(ROOM, task_id, message, AUTHOR)

    async def question():
        return f"Отправить Ивану? Код {await outbound_journal.confirm_code(ROOM, task_id, message.key)}"

    ask = await question()

    async def refused():
        with pytest.raises(SendRefused, match="owner_answer_not_found"):
            await outbound.start(ROOM, task_id, message.key, AUTHOR, by_answer=True)

    await refused()
    await ask_and_answer(task_id, "Другой вопрос", "да", 1)
    await refused()
    await ask_and_answer(task_id, ask, "да, но поменяй текст", 2)
    await refused()
    with through_pult_mcp():
        await ask_and_answer(task_id, ask, "да", 3)
    await refused()
    await ask_and_answer(task_id, ask, "Да, отправляй", 4)
    await outbound.check(ROOM, task_id, message.key, "d1", DUET_ACTOR, ok=False, note="не то")
    with pytest.raises(SendRefused, match="check_required"):
        await outbound.start(ROOM, task_id, message.key, AUTHOR, by_answer=True)
    await outbound.prepare(ROOM, task_id, message, AUTHOR)
    await refused()
    await ask_and_answer(task_id, ask, "да", 5)
    await refused()
    assert await question() != ask, "a new preparation needs a new question"
    await ask_and_answer(task_id, await question(), "да", 6)
    await outbound.start(ROOM, task_id, message.key, AUTHOR, by_answer=True)


@pytest.mark.parametrize("words,sent", [("да", True), ("нет", False), ("да, но поменяй текст", False)])
async def test_a_yes_on_a_work_card_counts_and_its_text_stays_hidden(words, sent):
    await tasks.open_task(room=ROOM, task_id="work", agent="claude", title="Письмо", project="Vera", paths=None,
                          refs=[{"kind": "jira", "ref": "X-1"}])
    held = await tasks.claim(room=ROOM, task_id="work", agent="claude", lease_seconds=900)
    await outbound.prepare(ROOM, "work", MESSAGE, AUTHOR)
    code = await outbound_journal.confirm_code(ROOM, "work", MESSAGE.key)
    asked = await questions.ask(room=ROOM, task_id="work", agent="claude", fencing_token=held["fencing_token"],
                                question=f"Отправить Ивану? Код {code}")
    await questions.answer(room=ROOM, task_id="work", qid=asked["qid"], text=words)
    async with get_session() as db:
        shown = str(list(await db.scalars(select(RoomTaskEventRow.text))) + list(await db.scalars(select(RoomMessageRow.body))))
    assert code not in shown and "Отправить Ивану?" not in shown
    if sent:
        await outbound.start(ROOM, "work", MESSAGE.key, AUTHOR, by_answer=True)
    else:
        with pytest.raises(SendRefused, match="owner_answer_not_found"):
            await outbound.start(ROOM, "work", MESSAGE.key, AUTHOR, by_answer=True)


async def test_one_yes_covers_one_message():
    task_id = await card("inbox", {"channel": "inbox", "message": "77"})
    codes = []
    for key in ("m1", "m2"):
        await outbound.prepare(ROOM, task_id, Message(key, key, "email", "Иван"), AUTHOR)
        codes.append(await outbound_journal.confirm_code(ROOM, task_id, key))
    await ask_and_answer(task_id, f"Отправить оба? Коды {codes[0]} и {codes[1]}", "да", 1)
    for key in ("m1", "m2"):
        with pytest.raises(SendRefused, match="owner_answer_not_found"):
            await outbound.start(ROOM, task_id, key, AUTHOR, by_answer=True)
    await ask_and_answer(task_id, f"Отправить? Код {codes[0]}", "да", 2)
    with pytest.raises(SendRefused, match="owner_answer_not_found"):
        await outbound.start(ROOM, task_id, "m2", AUTHOR, by_answer=True)
    await outbound.start(ROOM, task_id, "m1", AUTHOR, by_answer=True)


async def test_a_repeated_yes_after_a_reject_is_recorded_for_the_new_question():
    await tasks.open_task(room=ROOM, task_id="own", agent="dot", title="Своя", project="Vera", paths=None)
    held = await tasks.claim(room=ROOM, task_id="own", agent="dot", lease_seconds=900)
    for attempt in range(2):
        await outbound.prepare(ROOM, "own", MESSAGE, AUTHOR)
        code = await outbound_journal.confirm_code(ROOM, "own", MESSAGE.key)
        asked = await questions.ask(room=ROOM, task_id="own", agent="dot",
                                    question=f"Отправить? Код {code}",
                                    fencing_token=held["fencing_token"])
        await questions.answer(room=ROOM, task_id="own", qid=asked["qid"], text="да")
        if attempt == 0:
            await outbound.check(ROOM, "own", MESSAGE.key, MESSAGE.digest, DUET_ACTOR, ok=False)
    await outbound.start(ROOM, "own", MESSAGE.key, AUTHOR, by_answer=True)


async def test_a_bot_needs_the_owner_even_on_his_card():
    task_id = await card()
    message = Message("b1", "b1", "telegram", "Касса", owner_only=True)
    assert not await outbound.prepare(ROOM, task_id, message, AUTHOR)
    with pytest.raises(SendRefused, match="owner_confirmation"):
        await outbound.check(ROOM, task_id, "b1", "b1", DUET_ACTOR, ok=True)


@pytest.mark.parametrize("recipient", ["@wallet", "123456789", "https://t.me/ivan"])
async def test_the_room_tool_sends_telegram_to_the_hub_or_the_owner(recipient):
    ctx = SimpleNamespace(request_context=SimpleNamespace(
        request=SimpleNamespace(scope={"mcp_client": "claude"})))
    ready = await room_outgoing_tool.room_task_outgoing(
        await card(), "prepare", "telegram", recipient, TEXT, ctx, to="Иван")
    assert not ready["check_enough"] and "telegram_send_prepare" in ready["next"]


async def test_refusal_closed_card_and_old_check():
    task_id = await card()
    await outbound.prepare(ROOM, task_id, MESSAGE, AUTHOR)
    await outbound.check(ROOM, task_id, "k1", "d1", DOT_ACTOR, ok=False, note="не тот получатель")
    assert "не тот получатель" in (await journal(task_id))[-1].text
    assert await outbound.prepare(ROOM, task_id, MESSAGE, AUTHOR)
    await outbound.check(ROOM, task_id, "k1", "d1", DOT_ACTOR, ok=True)
    row = (await journal(task_id))[-1]
    old = (utc_naive_now() - outbound_message.CHECK_LIFE - timedelta(minutes=1)).isoformat()
    async with get_session() as db:
        await db.execute(update(RoomTaskEventRow).where(RoomTaskEventRow.id == row.id).values(
            data={"send": {**row.data["send"], "at": old}}))
    with pytest.raises(SendRefused, match="expired"):
        await outbound.start(ROOM, task_id, "k1", AUTHOR)
    assert await outbound.prepare(ROOM, task_id, MESSAGE, AUTHOR)
    await outbound.check(ROOM, task_id, "k1", "d1", DOT_ACTOR, ok=True)
    async with get_session() as db:
        await db.execute(update(RoomTaskRow).where(RoomTaskRow.task_id == task_id).values(
            status="cancelled"))
    with pytest.raises(SendRefused, match="owner_confirmation"):
        await outbound.start(ROOM, task_id, "k1", AUTHOR)
    with pytest.raises(TaskNotFound):
        await outbound.prepare(ROOM, "missing", MESSAGE, AUTHOR)


async def test_room_tool_keeps_neither_text_nor_address(monkeypatch):
    sessions = {"d": "DOT", "c": "dev"}

    async def profile(principal, handle):
        return {"session": sessions[handle]}

    monkeypatch.setattr(room_outgoing_tool, "instance_profile", profile)

    def step(name, task_id, agent="claude", instance="c", text=TEXT, **extra):
        ctx = SimpleNamespace(request_context=SimpleNamespace(
            request=SimpleNamespace(scope={"mcp_client": agent})))
        return room_outgoing_tool.room_task_outgoing(
            task_id, name, "email", ADDRESS, text, ctx, to="Иван", instance=instance, **extra)

    task_id = await card()
    ready = await step("prepare", task_id)
    assert ready["check_enough"] and BODY in ready["owner_request"]
    with pytest.raises(SendRefused, match="not_waiting"):
        await step("ok", task_id, "dot", "d", text="другой текст")
    assert (await step("ok", task_id, "dot", "d"))["checker"] == DOT
    await step("start", task_id)
    assert (await step("sent", task_id, link="https://example.org/m/1"))["step"] == "sent"
    again = await step("prepare", task_id)
    shown = await step("show", task_id, "dot", "d")
    assert [s["task_id"] for s in shown["earlier_sent"]] == [task_id] and again["earlier_sent"]
    stored = json.dumps([[e.text, e.data] for e in await journal(task_id)], ensure_ascii=False)
    assert "Иван" in stored and TEXT not in stored and ADDRESS not in stored

    await tasks.open_task(room=ROOM, task_id="own", agent="dot", title="Своя", project="Vera", paths=None)
    assert not (await step("prepare", "own"))["check_enough"]
    with pytest.raises(SendRefused, match="owner_confirmation"):
        await step("ok", "own", "dot", "d")
    with pytest.raises(SendRefused, match="check_required"):
        await step("start", "own")
    with pytest.raises(SendRefused, match="owner_answer_not_found"):
        await step("start", "own", owner_confirmed=True)
    code = (await step("prepare", "own"))["confirm_code"]
    held = await tasks.claim(room=ROOM, task_id="own", agent="dot", lease_seconds=900)
    asked = await questions.ask(room=ROOM, task_id="own", agent="dot", question=f"Отправить? Код {code}",
                                fencing_token=held["fencing_token"])
    await questions.answer(room=ROOM, task_id="own", qid=asked["qid"], text="да")
    await step("start", "own", owner_confirmed=True)
    assert "Подтвердил владелец" in (await journal("own"))[-1].text


async def test_the_console_feed_shows_the_send_text(sqlite_db):
    task_id = await card()
    await outbound.prepare(ROOM, task_id, MESSAGE, AUTHOR)
    async with sqlite_db() as db:
        rows = [r async for r in activity_repo.task_events(db, ROOM, [task_id], [outbound_message.KIND])]
    assert any("Готово к отправке: Иван" in (r[-1] or "") for r in rows)


async def test_link_only_for_channels_and_supergroups():
    assert outbound_message.telegram_link(-1001234567890, 7) == "https://t.me/c/1234567890/7"
    assert outbound_message.telegram_link(42, 7) is None and outbound_message.telegram_link(-1001234567890, None) is None


async def test_money_in_the_text_waits_for_the_owner():
    ctx = SimpleNamespace(request_context=SimpleNamespace(
        request=SimpleNamespace(scope={"mcp_client": "claude"})))
    text = "Переведи 500 долларов"
    task_id = await card()
    ready = await room_outgoing_tool.room_task_outgoing(
        task_id, "prepare", "email", ADDRESS, text, ctx, to="Иван")
    assert not ready["check_enough"] and ready["confirm_code"]
    key = outbound_message.message_digest("email", ADDRESS, text)
    with pytest.raises(SendRefused, match="owner_confirmation"):
        await outbound.check(ROOM, task_id, key, key, DUET_ACTOR, ok=True)
