"""The reaction loop: only new incoming messages, only by a rule, only to the owner, never read."""
from __future__ import annotations

import asyncio
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from bot_telegram import react_draft, react_loop, react_notify, react_prompt
from owner_mail_support import deliver
from sqlalchemy import select, update
from vera_shared.db import react_feed, react_log, react_rules
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.db.models_console import ConsoleStudioItemRow
from vera_shared.db.models_react import TelegramReactCursor, TelegramReactLog
from vera_shared.owner_mail import box, policy
from vera_shared.telegram_react import settings
from vera_shared.timeutil import utc_naive_now
from vera_shared.voice_help.send_policy import REPEAT_NOTE

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("digest_hours")]
OWNER = 123456
TEXT = "synthetic private line " + "x" * 300
SERVICES = Path(__file__).parents[2] / "services"


class BotDouble:
    """Has nothing but send_message: any other Telegram call would fail the test."""

    def __init__(self):
        self.sent = []

    async def send_message(self, chat_id, text, **options):
        self.sent.append((chat_id, text))
        return SimpleNamespace(message_id=len(self.sent))


@pytest.fixture
def digest_hours(monkeypatch):
    """Digests at any hour: the result does not depend on when the test runs."""
    monkeypatch.setattr(policy, "DIGEST_FROM", 0)
    monkeypatch.setattr(policy, "DIGEST_TO", 24)


@pytest.fixture
def on(monkeypatch):
    monkeypatch.setenv("TELEGRAM_REACT_ENABLED", "1")
    monkeypatch.setattr(react_feed, "SETTLE", timedelta(seconds=-5))


async def stored(text=TEXT, direction="received", source="telegram", chat_id=-5, kind="private",
                 age=timedelta(0), title="Synthetic chat", chat_type=None, msg_id=None):
    async with get_session() as db:
        row = EventRow(source=source, source_event_id=f"s:{chat_id}:{utc_naive_now().timestamp()}:{text[:20]}",
                       content_text=f"Author: @x [counterparty]\nChat: {title}\n---\n{text}",
                       occurred_at=utc_naive_now() - age,
                       metadata_={"direction": direction, "chat_id": chat_id, "chat_kind": kind,
                                  "chat_title": title, "sender_id": 9, "author_label": "@sender",
                                  **({"chat_type": chat_type} if chat_type else {}),
                                  **({"msg_id": msg_id} if msg_id else {})})
        db.add(row)
        await db.flush()
        return row.id


async def a_rule(**values):
    return await react_rules.set_rule(**({"name": "Synthetic rule", "action": "notify"} | values))


async def journal():
    async with get_session() as db:
        rows = (await db.scalars(select(TelegramReactLog).order_by(TelegramReactLog.id))).all()
        return [(row.event_id, row.action, row.outcome) for row in rows]


async def tick(bot, owner, *hook):
    outcomes = await react_loop.tick(owner, *hook)
    await deliver(bot, OWNER)
    return outcomes


async def started(bot):
    """First pass only parks the cursor on the newest event."""
    assert await tick(bot, OWNER) == [] and not bot.sent


async def test_switch_off_means_no_cursor_no_journal_no_message(monkeypatch, sqlite_db):
    monkeypatch.delenv("TELEGRAM_REACT_ENABLED", raising=False)
    bot = BotDouble()
    await a_rule()
    await stored()
    assert await tick(bot, OWNER) == []
    assert await react_log.cursor() is None and not await journal() and not bot.sent
    assert not settings.enabled()


async def test_history_before_the_first_start_is_never_reacted_to(sqlite_db, on):
    bot = BotDouble()
    await a_rule()
    old = await stored("history")
    await started(bot)
    assert await react_log.cursor() == old
    assert await tick(bot, OWNER) == [] and not bot.sent and not await journal()


async def test_without_a_matching_rule_the_loop_stays_silent(sqlite_db, on):
    bot = BotDouble()
    await a_rule(chat_ids=[-777])
    await a_rule(action="none", priority=1, chat_ids=[-6])
    await started(bot)
    plain, muted = await stored(), await stored(chat_id=-6)
    assert await tick(bot, OWNER) == []
    assert not bot.sent and not await journal() and await react_log.cursor() == muted > plain


async def test_notify_shows_sender_chat_and_the_first_200_characters_once(sqlite_db, on):
    bot = BotDouble()
    await a_rule()
    await started(bot)
    event_id = await stored()
    assert await tick(bot, OWNER) == [react_notify.NOTIFIED]
    (chat, html), = bot.sent
    assert chat == OWNER and "@sender" in html and "Synthetic chat" in html
    assert TEXT[:200] + "…" in html and TEXT[:201] not in html
    assert await journal() == [(event_id, "notify", "notified")]
    assert TEXT[:20] not in str(await journal())
    assert await tick(bot, OWNER) == [] and len(bot.sent) == 1


async def test_replay_of_an_already_handled_event_does_nothing(sqlite_db, on):
    bot = BotDouble()
    await a_rule()
    await started(bot)
    event_id = await stored()
    await tick(bot, OWNER)
    await react_log.advance(event_id)
    async with get_session() as db:
        await db.execute(update(TelegramReactCursor).values(last_event_id=event_id - 1))
    assert await tick(bot, OWNER) == []
    assert len(bot.sent) == 1 and len(await journal()) == 1


@pytest.mark.parametrize("event", [{"direction": "sent"}, {"source": "slack"},
                                   {"age": timedelta(hours=3)}])
async def test_own_messages_other_sources_and_backfilled_history_are_ignored(sqlite_db, on, event):
    bot = BotDouble()
    await a_rule()
    await started(bot)
    await stored(**event)
    assert await tick(bot, OWNER) == [] and not bot.sent and not await journal()


@pytest.mark.parametrize("action", ["notify", "digest"])
async def test_one_message_stored_as_two_events_gets_one_action(sqlite_db, on, action):
    bot = BotDouble()
    await a_rule(action=action, digest_minutes=15)
    await started(bot)
    first = await stored("same message", chat_id=11, kind="group", chat_type="chat", msg_id=7)
    await stored("same message", chat_id=-11, kind="group", msg_id=7)
    other = await stored("next message", chat_id=-11, kind="group", msg_id=8)
    await stored("same number, other chat", chat_id=-12, kind="group", msg_id=7)
    done = "notified" if action == "notify" else "queued"
    assert await tick(bot, OWNER) == [done] * 3
    rows = await journal()
    assert [event_id for event_id, _, _ in rows][:2] == [first, other] and len(rows) == 3
    assert len(bot.sent) == (3 if action == "notify" else 0)
    assert await tick(bot, OWNER) == []


async def test_live_row_and_its_backfilled_twin_without_chat_type_notify_once(sqlite_db, on):
    """Astra's reproduction (#9330): tg:11:7 from the live path, tg:-11:7 from the backfill."""
    bot = BotDouble()
    await a_rule()
    await started(bot)
    await stored("same", chat_id=11, kind="group", chat_type="chat", msg_id=7)
    await stored("same", chat_id=-11, kind="group", msg_id=7)
    await tick(bot, OWNER)
    assert len(bot.sent) == 1 and len(await journal()) == 1


async def test_events_without_a_message_id_fall_back_to_the_event_id(sqlite_db, on):
    bot = BotDouble()
    await a_rule()
    await started(bot)
    await stored("no id, first")
    await stored("no id, second")
    assert await tick(bot, OWNER) == ["notified", "notified"] and len(bot.sent) == 2


async def test_two_workers_on_one_event_act_once(sqlite_db, on):
    bot = BotDouble()
    await a_rule()
    await started(bot)
    event_id = await stored()
    (event,) = await react_feed.new_events(event_id - 1, 10)
    rules = await react_rules.enabled_rules()
    hook = react_draft.handle
    done = await asyncio.gather(*(react_loop._react(OWNER, event, rules, hook)
                                  for _ in range(5)))
    assert sorted(map(str, done)) == ["None"] * 4 + ["notified"]
    await deliver(bot, OWNER)
    assert len(bot.sent) == 1 and await journal() == [(event_id, "notify", "notified")]
    assert await asyncio.gather(react_loop.tick(OWNER), react_loop.tick(OWNER)) == [[], []]
    await deliver(bot, OWNER)
    assert len(bot.sent) == 1


async def test_a_letter_with_an_unknown_result_is_repeated_once_with_a_note(monkeypatch, sqlite_db, on):
    bot = BotDouble()
    await a_rule()
    await started(bot)
    event_id = await stored()
    working = bot.send_message

    async def accepted_then_lost(chat_id, text, **options):
        await working(chat_id, text, **options)
        raise RuntimeError("synthetic timeout after Telegram accepted the message")

    bot.send_message = accepted_then_lost
    assert await tick(bot, OWNER) == ["notified"]
    assert await tick(bot, OWNER) == [] and len(bot.sent) == 1
    monkeypatch.setattr(box, "REPEAT_AFTER", timedelta(0))
    async with get_session() as db:
        item = await db.get(ConsoleStudioItemRow, (box.KIND, f"react:{event_id}"))
        item.body = {**item.body, "repeat_at": utc_naive_now().isoformat()}
    for _ in range(3):
        await deliver(bot, OWNER)
    assert len(bot.sent) == 2 and REPEAT_NOTE in bot.sent[1][1]
    assert await journal() == [(event_id, "notify", "notified")]


async def test_a_failed_write_leaves_neither_a_journal_row_nor_a_letter(monkeypatch, sqlite_db, on):
    bot = BotDouble()
    await a_rule()
    await started(bot)
    event_id = await stored()
    write = react_feed.post_all

    async def broken(*_args):
        raise RuntimeError("synthetic database outage")

    monkeypatch.setattr(react_feed, "post_all", broken)
    with pytest.raises(RuntimeError):
        await react_loop.tick(OWNER)
    assert not await journal() and await react_log.cursor() < event_id
    monkeypatch.setattr(react_feed, "post_all", write)
    assert await tick(bot, OWNER) == ["notified"] and await tick(bot, OWNER) == []
    assert len(bot.sent) == 1 and await react_log.cursor() == event_id


async def test_digest_is_taken_together_with_its_letter(monkeypatch, sqlite_db, on):
    bot = BotDouble()
    rule = await a_rule(action="digest", digest_minutes=15)
    await started(bot)
    for n in range(2):
        await stored(f"line {n}")
    await tick(bot, OWNER)
    async with get_session() as db:
        await db.execute(update(TelegramReactLog).values(
            created_at=utc_naive_now() - timedelta(minutes=16)))
    write = react_feed.post_all

    async def broken(*_args):
        raise RuntimeError("synthetic outage")

    monkeypatch.setattr(react_feed, "post_all", broken)
    assert await react_notify.post_due_digests([rule]) == 0
    assert [outcome for _, _, outcome in await journal()] == ["queued", "queued"]
    monkeypatch.setattr(react_feed, "post_all", write)
    posted = await asyncio.gather(*(react_notify.post_due_digests([rule]) for _ in range(3)))
    await deliver(bot, OWNER)
    assert sum(posted) == 1 and len(bot.sent) == 1


async def test_ordinary_message_comes_at_night_and_the_digest_on_its_schedule_once(monkeypatch, sqlite_db, on):
    bot = BotDouble()
    await a_rule()
    await a_rule(action="digest", digest_minutes=15, chat_ids=[-6], priority=1)
    await started(bot)
    monkeypatch.setattr(policy, "DIGEST_TO", 0)  # night all day long
    await stored()
    await stored(chat_id=-6)
    assert await tick(bot, OWNER) == ["notified", "queued"] and len(bot.sent) == 1
    async with get_session() as db:
        await db.execute(update(TelegramReactLog).values(created_at=utc_naive_now() - timedelta(minutes=16)))
    await tick(bot, OWNER)
    assert len(bot.sent) == 1 and [outcome for *_, outcome in await journal()] == ["notified", "queued"]
    monkeypatch.setattr(policy, "DIGEST_TO", 24)
    for _ in range(2):
        await tick(bot, OWNER)
    assert len(bot.sent) == 2


async def test_notify_limit_says_so_once_and_then_keeps_quiet(monkeypatch, sqlite_db, on):
    monkeypatch.setenv("TELEGRAM_REACT_NOTIFY_PER_HOUR", "1")
    bot = BotDouble()
    await a_rule()
    await started(bot)
    for n in range(3):
        await stored(f"line {n}")
    assert await tick(bot, OWNER) == ["notified", "rate_limited", "rate_limited"]
    (_, note), = bot.sent[1:]
    assert "больше 1" in note and "line 1" in note and "Действий не требуется" in note


async def test_digest_waits_for_its_window_then_sends_one_summary(sqlite_db, on):
    bot = BotDouble()
    rule = await a_rule(action="digest", digest_minutes=15, chat_kinds=["group"])
    await started(bot)
    for n in range(3):
        await stored(f"alpha {n}\nsecond line", chat_id=-10, kind="group", title="Alpha")
    await stored("beta 0", chat_id=-11, kind="group", title="Beta")
    assert await tick(bot, OWNER) == ["queued"] * 4 and not bot.sent
    async with get_session() as db:
        await db.execute(update(TelegramReactLog).values(
            created_at=utc_naive_now() - timedelta(minutes=16)))
    await tick(bot, OWNER)
    (chat, html), = bot.sent
    assert chat == OWNER and "Сообщений — 4\nЧатов — 2" in html
    assert "Alpha — 3: alpha 0" in html and "second line" not in html and "Beta — 1: beta 0" in html
    assert {outcome for _, _, outcome in await journal()} == {"digested"}
    await tick(bot, OWNER)
    assert len(bot.sent) == 1 and rule.digest_minutes == 15


async def test_raw_and_marked_ids_of_one_channel_are_one_chat_for_rules_and_digest(sqlite_db, on):
    bot = BotDouble()
    await a_rule(action="digest", digest_minutes=15, chat_ids=[-1000000000777])
    await started(bot)
    await stored("live row", chat_id=777, kind="channel", chat_type="channel", title="News")
    await stored("backfilled row", chat_id=-1000000000777, kind="channel", title="News")
    await stored("another channel", chat_id=778, kind="channel", chat_type="channel")
    assert await tick(bot, OWNER) == ["queued", "queued"]
    async with get_session() as db:
        await db.execute(update(TelegramReactLog).values(
            created_at=utc_naive_now() - timedelta(minutes=16)))
    await tick(bot, OWNER)
    (_, html), = bot.sent
    assert "Сообщений — 2\nЧатов — 1" in html and "News — 2: live row" in html


async def test_backlog_of_a_switched_off_digest_rule_is_dropped(sqlite_db, on):
    bot = BotDouble()
    rule = await a_rule(action="digest", digest_minutes=15)
    await started(bot)
    await stored()
    await tick(bot, OWNER)
    await react_rules.delete_rule(rule.id)
    async with get_session() as db:
        await db.execute(update(TelegramReactLog).values(
            created_at=utc_naive_now() - timedelta(hours=1)))
    await tick(bot, OWNER)
    assert not bot.sent and [outcome for _, _, outcome in await journal()] == ["dropped"]


async def test_draft_goes_to_the_hook_and_its_outcome_is_journalled(sqlite_db, on):
    bot, seen = BotDouble(), []
    rule = await a_rule(action="draft")
    await started(bot)
    event_id = await stored()

    async def hook(owner_id, item, hook_rule):
        seen.append((owner_id, item.event_id, hook_rule.id))
        return "drafted", []

    assert await tick(bot, OWNER, hook) == ["drafted"]
    assert seen == [(OWNER, event_id, rule.id)] and not bot.sent
    assert await journal() == [(event_id, "draft", "drafted")]

    second = await stored("second")
    assert await tick(bot, OWNER) == ["notified_no_llm"]
    assert len(bot.sent) == 1 and "Synthetic rule" in bot.sent[0][1]
    assert (await journal())[-1] == (second, "draft", "notified_no_llm")


@pytest.mark.parametrize("failure", ["journal", "after_model"])
async def test_failure_after_the_model_call_never_pays_for_the_model_twice(
        monkeypatch, sqlite_db, on, failure):
    """The claim is written before the model is asked, so no retry reaches the model again."""
    bot, model_calls, saves = BotDouble(), [], []

    async def model(messages, **options):
        model_calls.append(len(messages))
        return "synthetic draft", {}

    async def open_circuit(_capability):
        return 0.0

    async def save(rule_id, incoming, reply_to, text):
        saves.append(incoming.chat_id)
        if failure == "after_model":
            raise RuntimeError("synthetic crash between the model and the journal")
        return "draft_saved"

    async def broken(*_args):
        raise RuntimeError("synthetic database outage")

    monkeypatch.setenv("DUET_APPROVAL_SECRET", "synthetic-approval-secret")
    monkeypatch.setattr(react_prompt, "chat_async", model)
    monkeypatch.setattr(react_prompt, "llm_cooldown_remaining_s", open_circuit)
    monkeypatch.setattr(react_draft, "save_in_chat", save)
    await a_rule(action="draft", allow_llm=True)
    await started(bot)
    event_id = await stored()
    if failure == "journal":
        settle = react_feed.settle
        monkeypatch.setattr(react_feed, "settle", broken)
        with pytest.raises(RuntimeError):
            await tick(bot, OWNER)
        monkeypatch.setattr(react_feed, "settle", settle)
        left = "claimed"
    else:
        assert await tick(bot, OWNER) == ["unknown"]
        left = "unknown"
    assert len(model_calls) == 1 and saves == [-5]
    for _ in range(3):
        assert await tick(bot, OWNER) == []
    assert len(model_calls) == 1 and saves == [-5]
    assert await journal() == [(event_id, "draft", left)] and await react_log.cursor() == event_id


async def test_refuses_to_run_without_the_owner_id(sqlite_db, on):
    with pytest.raises(RuntimeError):
        await react_loop.tick(0)


async def test_nothing_in_the_bot_or_the_userbot_marks_messages_read():
    for service in ("bot-telegram", "ingestor-telegram"):
        for path in (SERVICES / service / "src").rglob("*.py"):
            source = path.read_text(encoding="utf-8")
            assert not [word for word in settings.READ_ACK_FORBIDDEN if word in source], path
