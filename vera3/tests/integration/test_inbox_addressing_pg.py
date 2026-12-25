"""PostgreSQL: whom a group message is addressed to, through the live path. All names are invented."""
from __future__ import annotations

import json

import pytest
from dashboard.console.inbox import addressing, jobs, store
from dashboard.console.studio_team import state as st
from server_dispatcher import live
from server_dispatcher.decide import Ports
from server_dispatcher.queue_client import QueueResult
from test_inbox_live_path_pg import Context, Queue, conn, rules  # noqa: F401
from vera_shared.db.engine import get_session
from vera_shared.db.models_graph import EntityAliasRow, EntityRow
from vera_shared.inbox.clarification import KIND
from vera_shared.inbox.wake import TRIAGE, wake
from vera_shared.ingest import insert_events
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
META = {"chat_id": 5, "chat_type": "chat", "chat_kind": "group", "direction": "received",
        "author_role": "counterparty", "sender_username": "omega_writer"}
ACTS = {"status": "done", "importance": 80, "needs_action": True}
CALM = {"status": "done", "importance": 20, "needs_action": False}


class Says(Queue):
    def __init__(self, reaction: str) -> None:
        super().__init__()
        self.reaction = reaction

    async def ask(self, messages, deadline_s, idem_key):
        self.calls.append(idem_key)
        return QueueResult("ok", 1, text=json.dumps({
            "reaction": self.reaction, "confidence": 0.95, "reason": "ждут ответа владельца", "question": "Ваше мнение?",
            "summary": "Просят мнение"}), route={"queue": self.queue, "version": 1})


async def _arrive(text: str) -> str:
    async with get_session() as db:
        db.add(EntityRow(id=3, type="person", name="Максим Пробный", attributes={"username": "Zeta_Owner"}))
        await db.flush()
        db.add(EntityAliasRow(entity_id=3, source="telegram", identifier="user:77"))
    now = utc_naive_now()
    [found] = await insert_events([{
        "source": "telegram", "source_event_id": "addressed", "account": "fixture", "project": "personal", "metadata": META,
        "content_text": f"Author: @omega_writer [counterparty]\nChat: Тест (chat)\nDirection: received\n---\n{text}",
        "occurred_at": now, "received_at": now, "triage_status": "pending"}])
    return str(found["event_id"])


async def _triaged(link, key: str, *, status: str, importance: int, needs_action: bool) -> None:
    await link.execute("UPDATE events SET triage_status=$2, importance=$3, triage_metadata=$4::jsonb WHERE id=$1",
                       int(key), status, importance, json.dumps({"needs_action": needs_action}))


async def _decided(key: str, reaction: str):
    queue = Says(reaction)
    await live._handle(Ports(Context(), queue, rules), await jobs.reserve(jobs.INPUT))
    return await st.find(store.RECEIPT, key)


@pytest.mark.parametrize("triage", [ACTS, CALM])
@pytest.mark.parametrize("reaction", ["needs_owner", "reply_needed"])
@pytest.mark.parametrize("text", [
    "Макс, посмотри макет от @kappa_guest и скажи своё мнение",
    "Максим, ответь пожалуйста: кто пришлёт план на ivan@example.com?",
    "@kappa_guest и Макс, приезжайте завтра"])
async def test_a_request_to_the_owner_is_kept(conn, monkeypatch, text, reaction, triage):  # noqa: F811
    monkeypatch.setenv("OWNER_TELEGRAM_ID", "77")
    key = await _arrive(text)
    await _triaged(conn, key, **triage)
    receipt = await _decided(key, reaction)
    assert addressing.TO_OTHER not in (receipt.get("reason") or "")
    if reaction == "needs_owner":
        assert (receipt["decision"], receipt["handover"]) == ("action", "owner")
    else:
        assert receipt["dispatcher_reaction"] == "reply_needed"


@pytest.mark.parametrize("triage", [ACTS, CALM])
async def test_a_question_to_another_waits_for_the_triage_and_names_its_reason(conn, monkeypatch, triage):  # noqa: F811
    monkeypatch.setenv("OWNER_TELEGRAM_ID", "77")
    key = await _arrive("@kappa_guest, будешь завтра?")
    receipt = await _decided(key, "needs_owner")
    assert (receipt["decision"], receipt["reaction"]) == ("pending", TRIAGE)
    await _triaged(conn, key, **triage)
    assert await wake(int(key), TRIAGE)
    receipt = await _decided(key, "needs_owner")
    if triage is ACTS:
        assert (receipt["decision"], receipt["handover"]) == ("action", "owner")
    else:
        assert receipt["decision"] == "memory" and receipt["reason"] == f"Агент: {addressing.TO_OTHER}"
        assert not await conn.fetch("SELECT 1 FROM room_tasks") and not await st.find(KIND, key)
