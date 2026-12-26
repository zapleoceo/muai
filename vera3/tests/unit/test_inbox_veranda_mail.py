"""Почта проекта не уходит в модель или Финансисту. D2 работает независимо."""
import pytest
from dashboard.console.inbox import feed, handover, jobs, rapid, repo, worker
from dashboard.console.inbox.project_sources import known_inbox_project
from dashboard.console.studio_team import state as st
from server_dispatcher import live
from test_inbox_dispatch import add, event
from vera_shared.db.models import EventRow
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.inbox.alarm import KIND

ADDRESS = "payments+1@example.invalid"


@pytest.fixture(autouse=True)
def mailbox(monkeypatch):
    monkeypatch.setenv("VERANDA_PAYMENT_MAILBOX", ADDRESS)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["rapid", "live"])
@pytest.mark.parametrize("security", [False, True])
async def test_veranda_before_model_and_security_kept(sqlite_db, monkeypatch, mode, security):
    async def unexpected(*args, **kw):
        pytest.fail("No call to model for project mail")

    monkeypatch.setattr(live, "decide", unexpected)
    cfg = await worker.configure(True)
    meta = {"to": f"Project <{ADDRESS}>", "from": "noreply@bybit.com",
            "subject": "New login" if security else "Payment received"}
    row = event(17, source="gmail", account="common@example.invalid", meta=meta, project="personal")
    row.content_text = "Payment received"
    await add(sqlite_db, row)
    await st.put("inbox", "config", {**cfg, "fast_dispatch": True})
    ticket = await st.put(jobs.INPUT, "17", {"fence": "test"})
    if mode == "live":
        await live._process(ticket, unexpected)
    else:
        await rapid.process_event(ticket, agent=unexpected)
    result = await st.find(repo.RECEIPT, "17")
    # An exchange notice that no recorded owner action explains is an alarm on the live path, for project
    # mail too (docs/server-dispatcher.md, «Тревога»). The model and the Financier still get nothing.
    decision = "action" if security else "memory"
    assert result["decision"] == decision and result["project"] == "veranda"
    assert result["project_rule"] == "veranda_mail"
    assert result["task_id"] == ("vera-inbox-17" if security else None)
    assert result.get("handover") == (handover.ALARM if security else None)
    async with sqlite_db() as db:
        raised = await db.get(Item, (KIND, "17"))
    assert (raised is not None) is security
    if security:
        assert result["reason"] == handover.reason(handover.ALARM)
    assert ("security" in result) is security
    if security:
        assert result["security"]["action"] == "login_new_device"
    async with sqlite_db() as db:
        assert (await db.get(EventRow, 17)).project == "veranda"
    entry, = (await feed.inbox("gmail", "", "", "", project="veranda"))["items"]
    assert entry["project"] == "veranda" and entry["decision"] == decision
    assert "_project_mail" not in entry


def test_project_mail_is_known_by_its_mailbox():
    row = {"id": 1, "source": "gmail", "account": ADDRESS, "meta": {}}
    assert known_inbox_project(row) == "veranda"
    assert known_inbox_project({**row, "account": "other@example.invalid", "content": ADDRESS}) is None
    assert feed._mark({"tx_id": 1, "reaction": "to_finance"}, True) == {"tx_id": None, "reaction": "no_action"}
    assert feed._mark({"reaction": "security_alert"}, True)["reaction"] == "security_alert"
