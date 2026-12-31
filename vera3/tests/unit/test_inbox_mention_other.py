"""Пульт, этап 3: a message to another member of a group chat is not a question to the owner.

One test per point of the card, for Telegram and Slack. All names, chats and texts are invented."""
import json
from dataclasses import replace
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from dashboard.console.studio_team import state as st
from golden_inbox_cases import Case, load_cases
from golden_inbox_kit import prepare_inbox, run_case, scripted_ports
from sqlalchemy import select, update
from test_inbox_addressing import GROUP, known, owner, row  # noqa: F401
from test_inbox_dispatch import add, event
from test_inbox_one_triage import said
from test_inbox_recovery import configure, lease
from test_server_dispatcher_core import Clock, FakeQueue, ok_result, ports
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.db.models_graph import EntityAliasRow, EntityRow, MembershipRow
from vera_shared.db.models_inbox import InboxItemRow
from vera_shared.db.models_room import RoomMessageRow, RoomTaskRow
from vera_shared.inbox import addressing, policy
from vera_shared.inbox import event_repo as repo
from vera_shared.inbox.clarification import KIND as QUESTION
from vera_shared.inbox.dispatch_core.decide_row import decide_row
from vera_shared.inbox.runtime_rapid import handover, rapid
from vera_shared.office.intake_common import office_room
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
# What the first triage says about a request to anybody: an action, a question.
ASKS = {"needs_action": True, "topics": [], "signals": [{"type": "question"}]}
TALK = {**GROUP, "chat_id": -5}
OUT = ("reply", "duet", "card", "question", "alarm", "no_department")


def body(text: str) -> str:
    return f"Author: @omega_writer [counterparty]\nChat: Тест (chat)\nDirection: received\n---\n{text}"


def stored(n: int, key: str, **meta) -> EventRow:
    return EventRow(id=n, source="telegram", source_event_id=key, content_text=body("Кто едет в субботу?"),
                    project="personal", occurred_at=utc_naive_now(), metadata_={**TALK, **meta},
                    triage_status="done", importance=40, triage_metadata=ASKS)


async def replying(sqlite_db, parent: dict | None) -> None:
    """Message 1 replies to message 10 of the same chat. `parent` is the meta of message 10, None: it is not stored."""
    rows = [stored(1, "tg:-5:11", msg_id=11, reply_to_msg_id=10)]
    if parent is not None:
        rows.append(stored(10, "tg:-5:10", msg_id=10, **parent))
    await add(sqlite_db, *rows)


# 0. Where the addressee was lost: the model asks the owner, and the triage saw a request, a question or a date.

@pytest.mark.parametrize("triage", [
    ASKS, {"needs_action": True, "topics": [], "signals": [{"type": "task"}]},
    {"needs_action": False, "topics": [], "signals": [{"type": "event", "date": "2027-01-10"}]}])
@pytest.mark.parametrize("reaction", ["needs_owner", "reply_needed"])
async def test_the_request_of_the_triage_no_longer_hides_the_addressee(owner, triage, reaction):  # noqa: F811
    item = row("@kappa_guest, пришлёшь фото с субботы?", triage=triage, importance=40)
    assert await addressing.addressee(item) == addressing.OTHER
    result = await addressing.apply(said(reaction), item)
    assert result["route"] == "memory" and not result["review"] and not result["question"]
    assert result["outcome"] == addressing.TO_OTHER and result["_dispatcher"]["reaction"] == "no_action"


# 1. An explicit mention of another member, or a reply to his message, without the owner: not to the owner.

@pytest.mark.parametrize("parent,text,to", [
    ({"sender_id": "501", "author_role": "counterparty"}, "Пришлёшь фото с субботы?", addressing.OTHER),
    ({"sender_id": "501", "author_role": "counterparty"}, "@kappa_guest, пришлёшь фото?", addressing.OTHER),
    ({"sender_id": "77", "author_role": "self", "direction": "sent"}, "Пришлёшь фото с субботы?", None),
    ({"sender_id": "501", "author_role": "counterparty"}, "@zeta_owner, пришлёшь фото?", addressing.OWNER),
    ({"sender_id": "501", "author_role": "counterparty"}, "Макс, а ты пришлёшь фото?", None),
    ({"sender_id": "501", "author_role": "counterparty"}, "Ребята, кто пришлёт фото?", None),
    ({"author_role": "counterparty"}, "Пришлёшь фото с субботы?", None),
    (None, "Пришлёшь фото с субботы?", None),
    # Review of PR 1060: the author is a group, a channel or a bot, or nobody known. The owner writes so on behalf
    # of a group or a channel too.
    ({"sender_id": "600", "author_role": "counterparty"}, "Пришлёшь фото с субботы?", None),
    ({"sender_id": "700", "author_role": "counterparty"}, "Пришлёшь фото с субботы?", None),
    ({"sender_id": "703", "author_role": "counterparty", "sender_username": "photo_saver_bot"}, "Пришлёшь фото?", None),
    ({"sender_id": "504", "author_role": "counterparty", "is_bot": True}, "Пришлёшь фото?", None),
    ({"sender_id": "-5", "author_role": "counterparty"}, "Пришлёшь фото с субботы?", None),
    ({"sender_id": "999", "author_role": "counterparty"}, "Пришлёшь фото с субботы?", None),
    ({"sender_id": "502", "author_role": "counterparty"}, "@kappa_guest, пришлёшь фото?", addressing.OTHER),
    ({"sender_id": "501", "author_role": "counterparty"}, "@max_second_nick, пришлёшь фото?", None)])
async def test_a_reply_is_addressed_to_the_author_of_the_message(owner, sqlite_db, parent, text, to):  # noqa: F811
    await replying(sqlite_db, parent)
    assert await addressing.addressee(row(text, meta={**TALK, "reply_to_msg_id": 10})) == to


@pytest.mark.parametrize("text", ["Пришли счёт за аренду?", "Скинешь пароль от wifi?"])
async def test_money_or_access_in_a_reply_alone_keeps_the_question(owner, sqlite_db, text):  # noqa: F811
    await replying(sqlite_db, {"sender_id": "501", "author_role": "counterparty"})
    item = row(text, meta={**TALK, "reply_to_msg_id": 10}, triage=ASKS, importance=40)
    assert await addressing.addressee(item) == addressing.OTHER
    asked = said()
    assert await addressing.apply(asked, item) is asked


async def test_a_reply_from_another_chat_is_not_read(owner, sqlite_db):  # noqa: F811
    await replying(sqlite_db, {"sender_id": "501", "author_role": "counterparty"})
    item = row("Пришлёшь фото?", meta={**TALK, "reply_to_msg_id": 10, "external_reply": True})
    assert await addressing.addressee(item) is None


async def test_the_owner_being_a_member_of_the_chat_does_not_make_him_the_addressee(owner, sqlite_db):  # noqa: F811
    async with get_session() as db:
        db.add(EntityRow(id=9, type="group", name="Тестовый чат"))
        await db.flush()
        db.add(MembershipRow(parent_entity_id=9, child_entity_id=3, source="telegram"))
    member = {**TALK, "owner_participates": True}
    assert await addressing.addressee(row("@kappa_guest, будешь завтра?", meta=member)) == addressing.OTHER
    await replying(sqlite_db, {"sender_id": "501", "author_role": "counterparty"})
    assert await addressing.addressee(row("Будешь завтра?", meta={**member, "reply_to_msg_id": 10})) == addressing.OTHER


async def test_a_reply_to_another_closes_the_question_on_the_live_path(owner, sqlite_db):  # noqa: F811
    await configure()
    await replying(sqlite_db, {"sender_id": "501", "author_role": "counterparty"})
    await add(sqlite_db, InboxItemRow(source_kind="event", source_ref="1", source="telegram", status="new",
                                      summary="Пришлёшь фото?"))
    verdict = ok_result(json.dumps({"reaction": "reply_needed", "needs_reply": True, "confidence": 0.9,
                                    "result": "Пришлю вечером."}))
    item = {**row("Пришлёшь фото с субботы?", meta={**TALK, "reply_to_msg_id": 10}, triage=ASKS, importance=40),
            "_project_choice": policy.ProjectChoice("personal", "verified", None, [])}
    found, _ = await decide_row(ports(FakeQueue(verdict), Clock(utc_naive_now())), {"fence": "f"}, item, 5)
    assert found["route"] == "memory" and not found["review"] and found["outcome"] == addressing.TO_OTHER


# 2. The owner is mentioned, alone or with another member, and private chats: as before.

@pytest.mark.parametrize("text,over,to", [
    ("@zeta_owner, пришлёшь фото?", {}, addressing.OWNER),
    ("@kappa_guest и @zeta_owner, будете в субботу?", {}, addressing.OWNER),
    ("@kappa_guest, пришлёшь фото?", {"meta": {"chat_kind": "private"}}, None)])
async def test_the_owner_and_private_chats_stay_as_before(owner, text, over, to):  # noqa: F811
    item = row(text, triage=ASKS, importance=40, **over)
    assert await addressing.addressee(item) == to
    asked = said("reply_needed")
    assert await addressing.apply(asked, item) is asked


# 3. Nobody can tell who is meant: the decision of the model stays, the message is not lost.

@pytest.mark.parametrize("text,over", [
    ("@kappa_guest, а Макс пришлёт фото?", {}), ("@kappa_guest и остальные, будете?", {}),
    ("Пришлёшь фото с субботы?", {}), ("@mu_stranger, пришли счёт за аренду?", {}),
    ("@kappa_guest сказал, что ключи у тебя. Где они лежат?", {}), ("@durov_channel посмотри пост, согласен?", {}),
    ("@kappa_guest, будешь?", {"importance": 80}),
    ("@kappa_guest, будешь?", {"triage": {"needs_action": True, "signals": [{"type": "anomaly"}]}})])
async def test_a_doubt_keeps_the_decision_of_the_model(owner, text, over):  # noqa: F811
    asked = said()
    assert await addressing.apply(asked, row(text, **{"triage": ASKS, "importance": 40, **over})) is asked


# 4. The same question once more in the same chat joins the open card.

@pytest.fixture
def kv(monkeypatch):
    monkeypatch.setenv("INBOX_STORE", "kv")


async def asked(sqlite_db, n: int, text: str, meta: dict = TALK,
                *, topics: list[str] | None = None) -> dict:
    incoming = event(n, meta=meta, received_at=utc_naive_now())
    incoming.content_text = body(text)
    if topics is not None:
        incoming.triage_metadata = {**(incoming.triage_metadata or {}), "topics": topics}
    await add(sqlite_db, incoming)
    verdict = {**said(question="Кто заберёт ключи в субботу?"), "_dispatcher": {**said()["_dispatcher"], "item_id": n}}
    await rapid.process_event(await lease(n), agent=AsyncMock(return_value=verdict))
    return await st.find(repo.RECEIPT, str(n))


async def test_a_repeat_joins_the_open_card(sqlite_db, kv):
    await configure()
    first = await asked(sqlite_db, 1, "Кто заберёт ключи в субботу?")
    assert (first["task_id"], first["handover"]) == ("vera-inbox-1", handover.OWNER)
    again = await asked(sqlite_db, 2, "Кто  заберёт ключи в субботу?")
    assert (again["decision"], again["task_id"], again["repeat_of"]) == ("action", "vera-inbox-1", "vera-inbox-1")
    assert again["reason"].startswith(handover.REPEAT) and not again.get("review")
    async with get_session() as db:
        assert await db.get(RoomTaskRow, (office_room(), "vera-inbox-2")) is None
        facts = list(await db.scalars(select(RoomMessageRow.body).where(RoomMessageRow.task_id == "vera-inbox-1")))
    assert any("#event:2" in fact for fact in facts)
    assert not await st.find(QUESTION, "2")


@pytest.mark.parametrize("text,meta", [
    ("Кто заберёт ключи в воскресенье?", TALK), ("Кто заберёт ключи в субботу?", {**TALK, "chat_id": -6})])
async def test_another_question_or_another_chat_is_not_a_repeat(sqlite_db, kv, text, meta):
    await configure()
    await asked(sqlite_db, 1, "Кто заберёт ключи в субботу?")
    again = await asked(sqlite_db, 2, text, meta)
    assert again["task_id"] == "vera-inbox-2" and "repeat_of" not in again


async def test_a_bare_attachment_is_never_a_repeat(sqlite_db, kv):
    await configure()
    await asked(sqlite_db, 1, "[photo]")
    assert (await asked(sqlite_db, 2, "[photo]"))["task_id"] == "vera-inbox-2"


async def test_a_closed_card_is_not_joined(sqlite_db, kv):
    await configure()
    await asked(sqlite_db, 1, "Кто заберёт ключи в субботу?")
    async with get_session() as db:
        (await db.get(RoomTaskRow, (office_room(), "vera-inbox-1"))).status = "done"
    assert (await asked(sqlite_db, 2, "Кто заберёт ключи в субботу?"))["task_id"] == "vera-inbox-2"


async def test_the_newest_cards_are_looked_at_first(sqlite_db, kv, monkeypatch):
    """Review of PR 1060: with room for one card only, the newest one of the same chat is found, not the oldest."""
    await configure()
    await asked(sqlite_db, 1, "Кто заберёт ключи в субботу?", {**TALK, "chat_id": -6})
    await asked(sqlite_db, 2, "Кто заберёт ключи в субботу?")
    async with get_session() as db:
        (await db.get(RoomTaskRow, (office_room(), "vera-inbox-1"))).created_at = utc_naive_now() - timedelta(hours=1)
    monkeypatch.setattr(handover, "REPEAT_CARDS", 1)
    assert (await asked(sqlite_db, 3, "Кто заберёт ключи в субботу?"))["repeat_of"] == "vera-inbox-2"


class _Racing:
    """A session where another worker closes the card between the search and the lock."""

    def __init__(self, db, task_id: str) -> None:
        self.db, self.task_id = db, task_id

    async def scalars(self, *args, **kwargs):
        return await self.db.scalars(*args, **kwargs)

    async def get(self, model, key, **kwargs):
        if model is EventRow:
            await self.db.execute(update(RoomTaskRow).where(RoomTaskRow.task_id == self.task_id)
                                  .values(status="done").execution_options(synchronize_session=False))
        return await self.db.get(model, key, **kwargs)


async def test_a_card_closed_before_the_lock_is_not_joined(sqlite_db, kv):
    await configure()
    await asked(sqlite_db, 1, "Кто заберёт ключи в субботу?")
    again = event(2, meta=TALK, received_at=utc_naive_now())
    again.content_text = body("Кто заберёт ключи в субботу?")
    await add(sqlite_db, again)
    item = {"id": 2, "source": "telegram", "account": again.account, "meta": TALK, "content": again.content_text}
    async with get_session() as db:
        assert (await handover.open_repeat(db, item)).task_id == "vera-inbox-1"
    async with get_session() as db:
        assert await handover.open_repeat(_Racing(db, "vera-inbox-1"), item) is None


# The same points through the golden inbox kit, with the owner's username in the graph. Slack is work by its source:
# it never reaches the model and never asks the owner, mentioned or not.

def case(name: str, text: str, expect: list[str], **over) -> Case:
    base = {"group": "owner_request", "source": "telegram", "sender": "Участник группы", "action": True,
            "importance": 50, "signals": [{"type": "question"}], "meta": {"chat_kind": "group"},
            "never": [o for o in ("closed", *OUT) if o not in expect],
            "why": "pult-r3-mention-other-person-20261226"}
    return Case(id=name, text=text, expect=expect, **{**base, **over})


REPLY = {"reaction": "reply_needed", "needs_reply": True, "result": "Пришлю вечером."}
ASK = {"reaction": "needs_owner", "question": "Кто заберёт ключи?"}
SLACK = {"source": "slack", "project": None, "sender": "Коллега", "calls": 0,
         "meta": {"channel_kind": "channel", "channel_name": "general"}}
MINE = [
    case("tg-other-photo", "@kappa_guest, пришлёшь фото с субботы?", ["closed"], model=REPLY),
    case("tg-other-keys-date", "@kappa_guest, сможешь завтра в 15:00 забрать ключи?", ["closed"], model=ASK,
         signals=[{"type": "task", "date": "2027-01-10"}]),
    case("tg-owner-photo", "@owner_primer, пришлёшь фото с субботы?", ["reply", "duet"], model=REPLY),
    case("tg-both-keys", "@kappa_guest и @owner_primer, кто заберёт ключи?", ["duet", "reply"], model=ASK),
    case("tg-private-other", "@kappa_guest, пришлёшь фото?", ["reply", "duet"], model=REPLY,
         meta={"chat_kind": "private"}),
    case("tg-unclear-name", "@kappa_guest, а Макс заберёт ключи?", ["duet", "reply"], model=ASK),
    # Review of PR 1060: money to a known person is his; to a username nobody knows the question stays.
    case("tg-other-money", "@kappa_guest, пришли счёт за аренду?", ["closed"], model=ASK),
    case("tg-other-rent", "@kappa_guest, переведи аренду", ["closed"], model=ASK),
    case("tg-unknown-money", "@max_second_nick, пришли счёт за аренду?", ["duet", "reply"], model=ASK),
    case("tg-told-about", "@kappa_guest сказал, что ключи у тебя. Где они лежат?", ["duet", "reply"], model=ASK),
    case("tg-instead-of", "@kappa_guest не отвечает. Сможешь забрать ключи вместо него?", ["duet", "reply"],
         model=ASK),
    case("tg-channel", "@durov_channel посмотри последний пост, согласен?", ["reply", "duet"], model=REPLY),
    case("tg-bot", "@helper_vera_bot не запускается, посмотришь?", ["duet", "reply"], model=ASK),
    case("tg-second-nick", "@max_second_nick, пришлёшь фото?", ["reply", "duet"], model=REPLY),
    case("slack-other", "@Kappa Guest, посмотришь смету?", ["jira"], **SLACK),
    case("slack-owner", "@Owner Primer, посмотришь смету?", ["jira"], **SLACK),
    case("slack-both", "@Kappa Guest и @Owner Primer, посмотрите смету?", ["jira"], **SLACK),
    case("slack-dm", "Посмотришь смету?", ["jira"], **{**SLACK, "meta": {"channel_kind": "im"}}),
    case("slack-unclear", "@Kappa Guest, а Максим посмотрит смету?", ["jira"], **SLACK),
    case("slack-told-about", "@Kappa Guest сказал, что смета у тебя. Где она?", ["jira"], **SLACK),
    case("slack-other-money", "@Kappa Guest, переведи аренду", ["jira"], **SLACK),
    case("slack-bot", "@helper_bot не запускается, посмотришь?", ["jira"], **SLACK),
]


@pytest_asyncio.fixture
async def named_owner(sqlite_db, monkeypatch):
    """The owner of the golden inbox (`@owner_primer`) as the graph knows him."""
    monkeypatch.setenv("OWNER_TELEGRAM_ID", "77")
    async with get_session() as db:
        db.add(EntityRow(id=3, type="person", name="Максим Пробный", attributes={"username": "Owner_Primer"}))
        await db.flush()
        db.add(EntityAliasRow(entity_id=3, source="telegram", identifier="user:77"))
        await known(db)


@pytest.mark.parametrize("mine", MINE, ids=lambda mine: mine.id)
async def test_each_point_in_telegram_and_slack(named_owner, mine):
    await prepare_inbox()
    seen = await run_case(mine, 1, scripted_ports(mine))
    assert seen.outcome in mine.expect and seen.calls == mine.calls


async def test_a_repeat_in_slack_asks_nobody(named_owner):
    await prepare_inbox()
    mine = next(mine for mine in MINE if mine.id == "slack-other")
    assert [(await run_case(mine, n, scripted_ports(mine))).outcome for n in (1, 2)] == ["jira", "jira"]
    async with get_session() as db:
        assert not list(await db.scalars(select(RoomTaskRow.task_id)))
    assert not await st.find(QUESTION, "1") and not await st.find(QUESTION, "2")


def _grouped(golden: Case) -> Case:
    """A Telegram group of the golden set marked as the ingestor marks it, so the addressee is checked there too."""
    if golden.source == "telegram" and golden.meta.get("is_group"):
        return replace(golden, meta={**golden.meta, "chat_kind": "group"})
    return golden


async def test_the_golden_inbox_asks_the_owner_no_more_and_loses_nothing(named_owner):
    """Every golden case with one model call keeps an allowed outcome, now that the owner's username is known.

    A case marked `xfail` is a known defect of master that test_golden_inbox.py keeps failing on purpose. None of
    them is a group chat, so the addressee never touches them, and they are left out here."""
    single = [golden for golden in load_cases()
              if golden.calls == 1 and isinstance(golden.model, dict) and not golden.later and not golden.answer]
    known = [golden for golden in single if golden.xfail]
    assert not [golden.id for golden in known if _grouped(golden) is not golden]
    judged = [_grouped(golden) for golden in single if not golden.xfail]
    await prepare_inbox()
    seen = {golden.id: (await run_case(golden, n, scripted_ports(golden))).outcome for n, golden in enumerate(judged, 1)}
    assert {name: got for name, got in seen.items()
            if got not in next(golden.expect for golden in judged if golden.id == name)} == {}
    loud = [golden.id for golden in judged if golden.action and "closed" in golden.never]
    assert loud and not [name for name in loud if seen[name] == "closed"]


async def test_reply_chain_keeps_three_sources_in_one_live_card(sqlite_db, kv):
    await configure()
    first = await asked(sqlite_db, 1, "Кто заберёт ключи в субботу?", {**TALK, "msg_id": 101}, topics=["ключи"])
    second = await asked(sqlite_db, 2, "Забрать можно после обеда.",
                         {**TALK, "msg_id": 102, "reply_to_msg_id": 101}, topics=["ключи"])
    third = await asked(sqlite_db, 3, "Ключи оставили на стойке.",
                        {**TALK, "msg_id": 103, "reply_to_msg_id": 102, "media_kind": "voice"},
                        topics=["ключи"])
    assert first["task_id"] == second["task_id"] == third["task_id"] == "vera-inbox-1"
    async with get_session() as db:
        card = await db.get(RoomTaskRow, (office_room(), "vera-inbox-1"))
        assert [(ref["kind"], ref["ref"]) for ref in card.refs] == [
            ("event", str(n)) for n in (1, 2, 3)
        ]
        assert card.status != "done"
        await handover.link_repeat(db, card, {"id": 3})
        assert len(card.refs) == 3
        assert await db.get(RoomTaskRow, (office_room(), "vera-inbox-3")) is None


@pytest.mark.parametrize("over", [
    {"account": "another"}, {"sender_id": "another"}, {"message_thread_id": 8},
    {"telegram_slot": "another"}, {"chat_id": -99},
])
async def test_reply_edge_never_crosses_participant_scope(sqlite_db, kv, over):
    await configure()
    await asked(sqlite_db, 1, "Кто заберёт ключи в субботу?", {**TALK, "msg_id": 101}, topics=["ключи"])
    item = event(2, meta={**TALK, "msg_id": 102, "reply_to_msg_id": 101, **over},
                 received_at=utc_naive_now())
    item.content_text = body("Ключи оставили на стойке.")
    item.triage_metadata = {**(item.triage_metadata or {}), "topics": ["ключи"]}
    if "account" in over:
        item.account = over["account"]
    await add(sqlite_db, item)
    async with get_session() as db:
        assert await handover.open_repeat(db, {"id": 2, "source": "telegram", "account": item.account,
                                              "meta": item.metadata_, "content": item.content_text,
                                              "triage": item.triage_metadata}) is None


async def test_reply_arriving_before_parent_can_join_on_confirmed_edge(sqlite_db, kv):
    await configure()
    first = await asked(sqlite_db, 2, "Ключи на стойке.",
                        {**TALK, "msg_id": 102, "reply_to_msg_id": 101}, topics=["ключи"])
    late = await asked(sqlite_db, 1, "Кто заберёт ключи в субботу?", {**TALK, "msg_id": 101}, topics=["ключи"])
    assert first["task_id"] == late["task_id"] == "vera-inbox-2"


async def test_forum_thread_alone_does_not_merge_different_topics(sqlite_db, kv):
    await configure()
    meta = {**TALK, "message_thread_id": 9}
    await asked(sqlite_db, 1, "Кто заберёт ключи в субботу?", {**meta, "msg_id": 101})
    other = await asked(sqlite_db, 2, "Как оформить отпуск?", {**meta, "msg_id": 102})
    assert other["task_id"] == "vera-inbox-2"


@pytest.mark.parametrize("text", ["Как оформить отпуск?", "Кто заберёт ключи в субботу?"])
async def test_topic_change_does_not_join_even_a_reply_or_literal_repeat(sqlite_db, kv, text):
    await configure()
    await asked(sqlite_db, 1, "Кто заберёт ключи в субботу?",
                {**TALK, "msg_id": 101}, topics=["ключи"])
    other = await asked(sqlite_db, 2, text,
                        {**TALK, "msg_id": 102, "reply_to_msg_id": 101}, topics=["отпуск"])
    assert other["task_id"] == "vera-inbox-2" and "repeat_of" not in other


async def test_unknown_topic_does_not_confirm_a_new_reply_case(sqlite_db, kv):
    await configure()
    await asked(sqlite_db, 1, "Кто заберёт ключи в субботу?",
                {**TALK, "msg_id": 101}, topics=["ключи"])
    other = await asked(sqlite_db, 2, "Забрать можно после обеда.",
                        {**TALK, "msg_id": 102, "reply_to_msg_id": 101}, topics=[])
    assert other["task_id"] == "vera-inbox-2" and "repeat_of" not in other
