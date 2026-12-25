"""Two messages of a group in a row: the question belongs to the one that names the owner. All names are invented."""
import json

import pytest
import pytest_asyncio
from dashboard.console.inbox import addressing, doubts
from dashboard.console.studio_team import state as st
from server_dispatcher import live
from test_inbox_dispatch import add, event
from test_inbox_one_triage import said
from test_inbox_recovery import configure
from test_server_dispatcher_core import Clock, FakeQueue, ok_result, ports
from vera_shared.db.engine import get_session
from vera_shared.db.models_graph import EntityAliasRow, EntityRow
from vera_shared.db.models_inbox import InboxItemRow
from vera_shared.inbox import policy
from vera_shared.inbox.clarification import KIND
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
GROUP = {"chat_id": 5, "chat_type": "chat", "chat_kind": "group", "direction": "received", "author_role": "counterparty"}


@pytest_asyncio.fixture
async def owner(sqlite_db, monkeypatch):
    monkeypatch.setenv("OWNER_TELEGRAM_ID", "77")
    async with get_session() as db:
        db.add(EntityRow(id=3, type="person", name="Тест", attributes={"username": "Zeta_Owner"}))
        await db.flush()
        db.add(EntityAliasRow(entity_id=3, source="telegram", identifier="user:77"))


def row(text, **over):
    meta = {**GROUP, **over.pop("meta", {})}
    return {"id": 1, "source": "telegram", "meta": meta,
            "content": f"Author: @omega_writer [counterparty]\nChat: Тест (chat)\nDirection: received\n---\n{text}", **over}


@pytest.mark.parametrize("text,over,to", [
    ("@zeta_owner, будешь завтра?", {}, "owner"), ("@Kappa_Guest, будешь завтра?", {}, "other"),
    ("@kappa_guest и @zeta_owner, будете?", {}, "owner"), ("Кто будет завтра?", {}, None),
    ("@kappa_guest, будешь?", {"meta": {"chat_kind": "private"}}, None),
    ("@kappa_guest, будешь?", {"meta": {"reply_to_msg_id": 4}}, None),
    ("@kappa_guest, будешь?", {"source": "slack"}, None)])
async def test_the_name_in_the_text_decides(owner, text, over, to):
    assert await addressing.addressee(row(text, **over)) == to


async def test_a_second_account_of_the_owner_is_known_by_his_own_messages(owner):
    async with get_session() as db:
        db.add(event(9, meta={**GROUP, "direction": "sent", "author_role": "self", "sender_username": "Zeta_Second"}))
    assert await addressing.addressee(row("@zeta_second, будешь завтра?")) == "owner"


async def test_without_the_name_of_the_owner_nothing_changes(sqlite_db, monkeypatch):
    monkeypatch.delenv("OWNER_TELEGRAM_ID", raising=False)
    result = said()
    assert await addressing.apply(result, row("@kappa_guest, будешь завтра?")) is result


@pytest.mark.parametrize("reaction", ["needs_owner", "reply_needed"])
async def test_a_question_to_another_member_is_not_the_owners(owner, reaction):
    result = await addressing.apply(said(reaction, own=True), row("@kappa_guest, будешь завтра?"))
    assert result["route"] == "memory" and not result["review"] and not result["question"] and not result["own"]
    assert result["_dispatcher"]["reaction"] == "no_action"


async def test_a_question_to_the_owner_is_not_closed_silently(owner):
    calm = {**said("no_action"), "low_confidence": True}
    result = await addressing.apply(calm, row("@zeta_owner, будешь завтра?"))
    assert result["review"] and result["_dispatcher"]["reaction"] == "needs_owner" and "low_confidence" not in result
    thanks = said("no_action")
    assert await addressing.apply(thanks, row("@zeta_owner, спасибо")) is thanks
    task, answered = said("assign", route="ops"), row("@kappa_guest, будешь?", owner_answer="да")
    assert await addressing.apply(task, row("@kappa_guest, подготовь отчёт")) is task
    asked = said()
    assert await addressing.apply(asked, answered) is asked
    waiting = doubts.wait_triage(asked)
    assert await addressing.apply(waiting, row("@zeta_owner, будешь?")) is waiting


async def test_a_threat_a_doubt_and_money_are_not_closed_by_the_name(owner):
    other = row("@kappa_guest, будешь завтра?")
    for kept, item in ((said("security_alert"), other), (said(by="rule:low_confidence"), other),
                       (said(), row("@kappa_guest, пришли счёт и оплату?"))):
        assert await addressing.apply(kept, item) is kept


async def test_two_messages_in_a_row_give_one_question_from_the_right_one(owner, sqlite_db):
    """The model is asked about each message apart and here gives both the same answer about the owner."""
    await configure()
    texts = {1: "@zeta_owner, ты с нами завтра?", 2: "@kappa_guest, а ты с нами завтра?"}
    await add(sqlite_db, *(event(n, meta=GROUP) for n in texts),
              *(InboxItemRow(source_kind="event", source_ref=str(n), source="telegram", status="new", summary=text)
                for n, text in texts.items()))
    found = {}
    for n, text in texts.items():
        verdict = ok_result(json.dumps({"reaction": "needs_owner", "question": "Участвуете завтра?", "confidence": 0.9}))
        choice = policy.ProjectChoice("personal", "verified", None, [])
        found[n], _ = await live.decide_row(ports(FakeQueue(verdict), Clock(utc_naive_now())), {"fence": "f"},
                                            {**row(text), "id": n, "_project_choice": choice}, 5)
    assert found[1]["review"] and found[1]["question"] and not found[2]["review"]
    assert found[2]["route"] == "memory" and not await st.find(KIND, "2")
