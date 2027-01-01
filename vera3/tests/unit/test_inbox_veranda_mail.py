"""Входящее Veranda остаётся в памяти, пока владелец сам не дал поручение."""
from unittest.mock import AsyncMock, Mock

import pytest
from dashboard.console.inbox import feed, worker
from dashboard.console.studio_team import state as st
from server_dispatcher import live
from test_inbox_dispatch import add, event
from vera_shared.db.models import EventRow, ProjectMembershipRow
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.inbox import event_repo as repo
from vera_shared.inbox import jobs
from vera_shared.inbox.alarm import KIND
from vera_shared.inbox.clarification import KIND as QUESTION
from vera_shared.inbox.dispatch_core import decide_row
from vera_shared.inbox.policy import EVENT_KIND, SOURCE_KIND, source_identity
from vera_shared.inbox.runtime_rapid import rapid
from vera_shared.inbox.runtime_rapid.project_sources import known_inbox_project

ADDRESS = "payments+1@example.invalid"


@pytest.fixture(autouse=True)
def mailbox(monkeypatch):
    monkeypatch.setenv("VERANDA_PAYMENT_MAILBOX", ADDRESS)


async def start_ticket(ident: int) -> dict:
    cfg = await worker.configure(True)
    await st.put("inbox", "config", {**cfg, "fast_dispatch": True})
    return await st.put(jobs.INPUT, str(ident), {"fence": "test"})


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["rapid", "live"])
@pytest.mark.parametrize("kind", ["mail", "mail_conflicting_guess", "mapped_mail", "telegram",
                                 "signed_security", "unsigned_security"])
async def test_veranda_before_model_and_security_kept(sqlite_db, monkeypatch, mode, kind):
    async def unexpected(*args, **kw):
        pytest.fail("No model call for verified Veranda input")

    monkeypatch.setenv("GMAIL_MARK_READ", "on")
    monkeypatch.delenv("GMAIL_MARK_READ_EXACT", raising=False)
    admission = AsyncMock(wraps=rapid.mark_read.admitted)
    client = Mock()
    monkeypatch.setattr(rapid.mark_read, "admitted", admission)
    monkeypatch.setattr(rapid.mark_read, "_client", client)

    monkeypatch.setattr(decide_row, "decide", unexpected)
    security = kind in {"signed_security", "unsigned_security"}
    meta = {"to": f"Project <{ADDRESS}>", "from": "noreply@bybit.com",
            "subject": "New login" if security else "Payment received", "direction": "received"}
    if kind == "signed_security":
        meta["sender_verified"] = "bybit.com"
    source = "telegram" if kind == "telegram" else "gmail"
    account = "common@example.invalid"
    if kind == "mapped_mail":
        meta.update(to=account, notification=True)
        identity = source_identity(source, account, meta)
        await add(sqlite_db, Item(kind=SOURCE_KIND, id=identity, body={"project": "veranda"}))
    if source == "telegram":
        await add(sqlite_db, ProjectMembershipRow(project="veranda", kind="chat", key="22", source="test"))
        meta = {"chat_id": "-1000000000022", "author_role": "counterparty", "direction": "received"}
    initial_project = "itstep" if kind == "mail_conflicting_guess" else "personal"
    row = event(17, source=source, account=account, meta=meta, project=initial_project)
    row.content_text = "Create a task for the Financier"
    await add(sqlite_db, row)
    ticket = await start_ticket(17)
    if mode == "live":
        await live._process(ticket, unexpected, process_event=rapid.process_event)
    else:
        await rapid.process_event(ticket, agent=unexpected)
    for task in tuple(rapid.mark_read._running):
        await task
    if kind in {"mapped_mail", "telegram"}:
        admission.assert_not_awaited()
    else:
        admission.assert_awaited_once()
    client.assert_not_called()
    result = await st.find(repo.RECEIPT, "17")
    assert result["decision"] == "memory" and result["project"] == "veranda"
    expected_rule = "veranda_record_only" if kind in {"telegram", "mapped_mail"} else "veranda_mail"
    assert result["project_rule"] == expected_rule
    assert result["task_id"] is None and not result.get("handover")
    async with sqlite_db() as db:
        raised = await db.get(Item, (KIND, "17"))
        assert await db.get(RoomTaskRow, ("main", "vera-inbox-17")) is None
        assert await db.get(Item, (QUESTION, "17")) is None
    assert (raised is not None) == (kind == "signed_security")
    if raised:
        assert raised.body["task_id"] is None and raised.body["urgent"] is False
    assert ("security" in result) is security
    if security:
        assert result["security"]["action"] == "login_new_device"
    async with sqlite_db() as db:
        assert (await db.get(EventRow, 17)).project == "veranda"
    entry, = (await feed.inbox(source, "", "", "", project="veranda"))["items"]
    assert entry["project"] == "veranda" and entry["decision"] == "memory"
    assert "_project_mail" not in entry


@pytest.mark.asyncio
@pytest.mark.parametrize("reaction", ["security_alert", "to_finance", "reply_needed"])
async def test_veranda_discovered_during_pass_is_record_only(sqlite_db, monkeypatch, reaction):
    async def agent(row, budget):
        await add(sqlite_db, Item(kind=EVENT_KIND, id=str(row["id"]), body={"project": "veranda"}))
        return {"route": "memory", "review": reaction != "to_finance", "question": "Send this?",
                "outcome": "Draft", "_dispatcher": {"item_id": row["id"], "by": "model",
                "reaction": reaction, "urgent": True, "attempts": []}}

    async def answer(_):
        return {"owner_answer": "Выполни поручение", "answer_agent": "agent"}

    async def forbidden(*args, **kw):
        pytest.fail("Veranda input must not reach a downstream handler")

    monkeypatch.setattr(rapid, "read_answer", answer)
    monkeypatch.setattr(rapid.business, "keep_in_project", forbidden)
    await add(sqlite_db, event(18, project="vera", meta={"direction": "received"}))
    ticket = await start_ticket(18)
    await rapid.process_event({**ticket, "clarification": True}, agent=agent)
    receipt = await st.find(repo.RECEIPT, "18")
    assert receipt["project"] == "veranda" and receipt["decision"] == "memory"
    assert receipt["dispatcher_reaction"] == "no_action" and receipt["task_id"] is None
    assert not any(receipt.get(key) for key in ("review", "question", "urgent", "outcome"))
    async with sqlite_db() as db:
        assert await db.get(Item, (KIND, "18")) is None
        assert await db.get(Item, (QUESTION, "18")) is None
        assert await db.get(RoomTaskRow, ("main", "vera-inbox-18")) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("forwarded", [False, True])
async def test_veranda_owner_request_requires_verified_authorship(sqlite_db, forwarded):
    async def decide(row, budget):
        assert not forwarded
        return {"route": "tech", "project": "veranda", "brief": "Проверь отчёт"}

    await add(sqlite_db, event(19, source="vera_chat", project="veranda",
                               meta={"role": "user", "sender_id": 169510539, "forwarded": forwarded}),
              Item(kind=EVENT_KIND, id="19", body={"project": "veranda"}))
    ticket = await start_ticket(19)
    await rapid.process_event(ticket, agent=decide)
    receipt = await st.find(repo.RECEIPT, "19")
    assert receipt["decision"] == ("memory" if forwarded else "action")
    assert bool(receipt["task_id"]) != forwarded


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["late_vercel", "signed_withdrawal", "unsigned_withdrawal", "wrong_signature"])
async def test_veranda_structured_alarm_survives_record_only(sqlite_db, monkeypatch, case):
    monkeypatch.setenv("GMAIL_MARK_READ", "off")
    account = "common@example.invalid"
    meta = {"direction": "received", "to": ADDRESS, "from": "notice@binance.com",
            "subject": "Withdrawal Request"}
    content = "Withdrawal amount: 123 USDT Confirmation code: 654321"
    if case == "signed_withdrawal":
        meta["sender_verified"] = "binance.com"
    elif case == "wrong_signature":
        meta["sender_verified"] = "example.invalid"
    elif case == "late_vercel":
        meta.update(to=account, sender_verified="vercel.com",
                    subject="New sign-in detected on your Vercel account")
        meta["from"] = "notice@vercel.com"
        content = (f"Your Vercel account {account} was recently signed-in from a new location. "
                   "Browser: Mobile Chrome 150.0.0.0 on Android 10 IP: 192.0.2.4")

    async def agent(row, budget):
        assert case == "late_vercel"
        await add(sqlite_db, Item(kind=EVENT_KIND, id=str(row["id"]), body={"project": "veranda"}))
        return {"route": "memory", "_dispatcher": {"item_id": row["id"], "by": "model",
                "reaction": "no_action", "attempts": []}}

    row = event(20, source="gmail", account=account, project="vera", meta=meta)
    row.content_text = content
    await add(sqlite_db, row)
    await rapid.process_event(await start_ticket(20), agent=agent)
    receipt = await st.find(repo.RECEIPT, "20")
    assert receipt["decision"] == "memory" and receipt["project"] == "veranda"
    assert receipt["task_id"] is None and not receipt.get("handover")
    alarm = await st.find(KIND, "20")
    if case == "late_vercel":
        assert receipt["security"]["system"] == "vercel"
        assert alarm["title"].startswith("vercel:") and not alarm["urgent"]
    elif case == "signed_withdrawal":
        assert alarm["title"].startswith("binance:") and not alarm["urgent"]
        assert "123 USDT" in alarm["description"] and "654321" not in alarm["description"]
    else:
        assert alarm is None
    if alarm:
        assert alarm["task_id"] is None
    async with sqlite_db() as db:
        assert await db.get(RoomTaskRow, ("main", "vera-inbox-20")) is None
        assert await db.get(Item, (QUESTION, "20")) is None


@pytest.mark.asyncio
async def test_revoked_veranda_binding_retries_without_a_decision(sqlite_db, monkeypatch):
    original = rapid._prepare

    async def revoked(row, result):
        await original(row, result)
        assert result.get("_record_only")
        async with sqlite_db() as db:
            await db.delete(await db.get(Item, (EVENT_KIND, str(row["id"]))))

    async def unexpected(*args, **kw):
        pytest.fail("The project was verified when classification started")

    monkeypatch.setattr(rapid, "_prepare", revoked)
    await add(sqlite_db, event(21, project="vera"), Item(kind=EVENT_KIND, id="21", body={"project": "veranda"}))
    await rapid.process_event(await start_ticket(21), agent=unexpected)
    assert await st.find(repo.RECEIPT, "21") is None
    assert (await st.find(jobs.INPUT, "21"))["state"] == "fallback"


def test_project_mail_is_known_by_its_mailbox():
    row = {"id": 1, "source": "gmail", "account": ADDRESS, "meta": {}}
    assert known_inbox_project(row) == "veranda"
    assert known_inbox_project({**row, "account": "other@example.invalid", "content": ADDRESS}) is None
    assert feed._mark({"tx_id": 1, "reaction": "to_finance"}, True) == {"tx_id": None, "reaction": "no_action"}
    assert feed._mark({"reaction": "security_alert"}, True)["reaction"] == "security_alert"
