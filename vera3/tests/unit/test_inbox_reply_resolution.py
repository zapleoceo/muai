"""Explicit no-reply action: no dispatch, no outgoing reply and no change to the source."""
import pytest
from console_kit import client, console_app
from dashboard.console.inbox import reply_resolution
from dashboard.console.studio_team import state as st
from sqlalchemy import select, text
from test_inbox_dispatch import add
from test_inbox_undecided import card, message
from vera_shared.db.models import EventRow
from vera_shared.db.models_inbox import InboxItemRow
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.inbox import event_repo as repo
from vera_shared.inbox import jobs
from vera_shared.inbox.clarification import request_clarification
from vera_shared.pult_bridge import ACTOR, VIA_MCP

pytestmark = pytest.mark.asyncio
PATH = "/console/api/inbox"


async def _version(api) -> str:
    page = (await api.get(PATH, params={"decision": "undecided"})).json()
    return next(item["reply_revision"] for item in page["items"] if item["id"] == "1")


async def test_owner_dismisses_one_reply_without_touching_other_messages(sqlite_db):
    await add(sqlite_db, *message(1, "reply_needed", project="veranda"),
              *message(2, "security_alert"), *message(3, "needs_owner"))
    async with client(console_app()) as api:
        page = (await api.get(PATH, params={"decision": "undecided"})).json()
        assert {row["id"] for row in page["items"] if row.get("reply_revision")} == {"1"}
        token = await _version(api)
        assert (await api.post(f"{PATH}/1/dismiss-reply", json={"revision": token})).json() == {
            "dismissed": True}
        assert (await api.post(f"{PATH}/1/dismiss-reply", json={"revision": token})).status_code == 409
    receipt = await st.find(repo.RECEIPT, "1")
    assert receipt["dispatcher_reaction"] == "no_action" and receipt["decision"] == "memory"
    assert receipt["owner_resolved"] and receipt["reply_dismissal"]["by"] == "owner"
    assert receipt["reply_dismissal"]["previous_reason"] == "Проверка"
    assert (await st.find(repo.RECEIPT, "2"))["dispatcher_reaction"] == "security_alert"
    assert (await st.find(repo.RECEIPT, "3"))["dispatcher_reaction"] == "needs_owner"
    assert not await st.rows(jobs.INPUT) and not await st.rows("inbox_clarification")
    async with sqlite_db() as db:
        event = await db.get(EventRow, 1)
        assert event.content_text == "private 1" and event.project == "veranda"
        assert not list(await db.scalars(select(RoomTaskRow)))


@pytest.mark.parametrize("guard", [
    "receipt-change", "open-question", "active-job", "mirror-expected", "mirror-security",
    "financial-link", "card-link", "hidden", "triage-alarm",
])
async def test_dismiss_rechecks_locks_and_refuses_stale_or_protected_input(sqlite_db, guard):
    await add(sqlite_db, *message(1, "reply_needed"))
    original = await st.find(repo.RECEIPT, "1")
    async with client(console_app()) as api:
        token = await _version(api)
        if guard == "receipt-change":
            await st.put(repo.RECEIPT, "1", {**original, "reason": "Новое решение"})
        elif guard == "open-question":
            async with sqlite_db() as db:
                assert await request_clarification(db, 1, "Какой срок?")
        elif guard == "active-job":
            await st.put(jobs.INPUT, "1", {"state": "queued", "fence": "fixture", "due": "future"})
        elif guard == "card-link":
            await add(sqlite_db, card("development", "1"))
        elif guard in ("hidden", "triage-alarm"):
            async with sqlite_db() as db:
                event = await db.get(EventRow, 1)
                if guard == "hidden":
                    event.triage_status = "hidden"
                else:
                    event.triage_metadata = {"signals": [{"type": "security_alert"}]}
        else:
            async with sqlite_db() as db:
                item = await db.scalar(select(InboxItemRow).where(InboxItemRow.source_ref == "1"))
                if guard == "financial-link":
                    item.tx_id = 17
                else:
                    item.reaction = "expected" if guard == "mirror-expected" else "security_alert"
        result = await api.post(f"{PATH}/1/dismiss-reply", json={"revision": token})
        assert result.status_code in (404, 409)
    assert (await st.find(repo.RECEIPT, "1"))["dispatcher_reaction"] == "reply_needed"


async def test_dismiss_requires_authenticated_actor_origin_and_version(sqlite_db):
    await add(sqlite_db, *message(1, "reply_needed"))
    async with client(console_app()) as api:
        revision = await _version(api)
        assert (await api.post(f"{PATH}/1/dismiss-reply", json={})).status_code == 422
        assert (await api.post(f"{PATH}/1/dismiss-reply", json={"revision": revision},
                               headers={"origin": "https://outside.invalid"})).status_code == 403
        token = VIA_MCP.set(True)
        try:
            page = (await api.get(PATH, params={"decision": "undecided"})).json()
            assert page["items"][0]["reply_revision"] == revision
            assert (await api.post(f"{PATH}/1/dismiss-reply", json={"revision": revision})).status_code == 403
            caller = ACTOR.set("dot")
            try:
                result = await api.post(f"{PATH}/1/dismiss-reply", json={"revision": revision, "actor": "owner"})
                assert result.json() == {"dismissed": True}
            finally:
                ACTOR.reset(caller)
        finally:
            VIA_MCP.reset(token)
    async with client(console_app(), signed_in=False) as api:
        result = await api.post(f"{PATH}/1/dismiss-reply", json={"revision": revision})
        assert result.status_code in (401, 403)
    receipt = await st.find(repo.RECEIPT, "1")
    assert receipt["reply_dismissal"]["by"] == "dot" and not receipt.get("owner_resolved")


@pytest.mark.parametrize("fields", [
    {"security": {}}, {"reaction": "finance"}, {"tx_id": 1}, {"review": True}, {"task_id": "task"},
    {"urgent": True}, {"owner_resolved": True}, {"dispatcher_reaction": "needs_owner"}, {"decision": "pending"},
])
async def test_protected_receipt_never_offers_revision(fields):
    body = {"decision": "memory", "dispatcher_reaction": "reply_needed"}
    assert reply_resolution.revision(body) is not None
    assert reply_resolution.revision({**body, **fields}) is None


async def test_agent_dismissal_updates_waiting_list_and_count_together(sqlite_db):
    await add(sqlite_db, *message(1, "reply_needed"), *message(2, "needs_owner"))
    async with sqlite_db() as db:
        # SQLite fixtures omit migration 091. Model its receipt projection for this HTTP test.
        await db.execute(text("""
            CREATE TRIGGER mirror_reply AFTER UPDATE OF body ON console_studio_items
            WHEN NEW.kind = 'inbox_receipt'
            BEGIN
                UPDATE inbox_items SET kv_receipt = NEW.body
                WHERE source_kind = 'event' AND source_ref = NEW.id;
            END
        """))
    async with client(console_app()) as api:
        async def waiting():
            page = (await api.get(PATH, params={"waiting": True, "cards": False})).json()
            return {item["event_number"] for item in page["items"]}, page["counts"]["waiting_decision"]

        assert await waiting() == ({"1", "2"}, 2)
        revision = await _version(api)
        marker, caller = VIA_MCP.set(True), ACTOR.set("dot")
        try:
            result = await api.post(f"{PATH}/1/dismiss-reply", json={"revision": revision})
            assert result.json() == {"dismissed": True}
        finally:
            ACTOR.reset(caller)
            VIA_MCP.reset(marker)
        assert await waiting() == ({"2"}, 1)
