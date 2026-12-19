"""D2: письмо биржи только помечается; обычная почта и маршрут не меняются."""
import importlib

import pytest
from dashboard.console.inbox import dispatch, feed, rapid, repo, security
from dashboard.console.studio_team import state as st
from sqlalchemy.exc import OperationalError
from vera_shared.db.models_console import ConsoleStudioItemRow as Kv
from vera_shared.inbox import owner_actions as oa
from vera_shared.timeutil import utc_naive_now

importlib.import_module("vera_shared.db.models_office_registry")  # FK office_offers → office_executors

pytestmark = pytest.mark.asyncio


def mail(sender="Bybit <noreply@bybit.com>", subject="API settings changed", account="Main@Mail.com",
         source="gmail", content="Login from 203.0.113.7"):
    now = utc_naive_now()
    return {"id": 7, "source": source, "account": account, "content": content, "project": None,
            "at": now, "received_at": now, "nature": None, "importance": 0, "triage": {}, "receipt": None,
            "meta": {"from": sender, "subject": subject}}


@pytest.mark.parametrize("row", [
    mail(sender="GitHub <noreply@github.com>", subject="API token update"),   # обычная почта
    mail(sender="Google <no-reply@accounts.google.com>", subject="API settings changed"),
    mail(sender="Bybit <noreply@bybit.com.evil.io>"), mail(sender="x@notbybit.com"),
    mail(subject="Weekly newsletter"), mail(source="telegram"), mail(account=None),
])
def test_ordinary_mail_is_not_marked(row):
    assert security.notice(row) is None


def test_exchange_mail_is_parsed():
    found = security.notice(mail())
    assert (found.system, found.account, found.action, found.params) == (
        "bybit", "main@mail.com", "api_settings_changed", {"ip": "203.0.113.7"})
    assert security.notice(mail(sender="a@mail.okx.com", subject="New device sign-in")).action == "login_new_device"


async def test_annotate_marks_and_never_changes_the_route(sqlite_db):
    result = {"route": "ops", "importance": 80, "reaction": "x"}
    ordinary = dict(result)
    await security.annotate(mail(sender="GitHub <noreply@github.com>", subject="API token update"), ordinary)
    assert ordinary == result                                           # обычное письмо — без изменений
    await security.annotate(mail(), result)
    mark = result.pop("security")
    assert result == {"route": "ops", "importance": 80, "reaction": "x"}  # маршрут и решение прежние
    assert mark == {"system": "bybit", "account": "main@mail.com", "action": "api_settings_changed",
                    "params": {"ip": "203.0.113.7"}, "hint": None}


async def test_annotate_carries_hint_only_for_a_record_before_the_mail(sqlite_db):
    made = await oa.record(system="bybit", account="main@mail.com", action="api_settings_changed",
                           params={"ip": "203.0.113.7"}, source="duet",
                           at=utc_naive_now().replace(microsecond=0) - oa.timedelta(minutes=2))
    result = {"route": "memory"}
    await security.annotate(mail(), result)
    assert result["security"]["hint"] == made.id
    again = {"route": "memory"}
    await security.annotate({**mail(), "id": 8}, again)                  # другое письмо: запись уже занята
    assert again["security"]["hint"] is None


@pytest.mark.parametrize("failure", [
    OperationalError("select", {}, Exception("no such table: owner_actions")), RuntimeError("boom"),
    TimeoutError()])
async def test_annotate_survives_any_journal_failure(sqlite_db, monkeypatch, failure):
    async def gone(**kw):
        raise failure
    monkeypatch.setattr(oa, "hint_for", gone)
    result = {"route": "ops"}
    await security.annotate(mail(), result)
    assert result["security"]["hint"] is None and result["route"] == "ops"


async def test_annotate_is_bounded_by_its_own_budget(sqlite_db, monkeypatch):
    import asyncio
    async def slow(**kw):
        await asyncio.sleep(5)
    monkeypatch.setattr(oa, "hint_for", slow)
    monkeypatch.setattr(security, "HINT_SECONDS", 0.05)
    result = {"route": "ops"}
    await security.annotate(mail(), result)
    assert result["security"]["hint"] is None


async def test_annotate_spends_only_the_remaining_sla_budget(sqlite_db, monkeypatch):
    import asyncio
    seen = []
    async def slow(**kw):
        await asyncio.sleep(3)
    monkeypatch.setattr(oa, "hint_for", slow)
    real = asyncio.timeout
    monkeypatch.setattr(asyncio, "timeout", lambda delay: (seen.append(delay), real(delay))[1])
    result = {"route": "ops"}
    await security.annotate(mail(), result, budget=0.1)           # от срока осталось 0,1 с
    assert seen and seen[0] <= 0.1 and result["security"]["hint"] is None


async def test_pending_item_keeps_its_mark_when_the_dispatcher_decides(sqlite_db):
    mark = {"system": "bybit", "account": "main@mail.com", "action": "api_settings_changed",
            "params": {}, "hint": None}
    await st.put(repo.RECEIPT, "7", {"decision": "pending", "reason": "Передано", "task_id": None,
                                     "reaction": "specialist", "security": mark})
    decided = await dispatch.save_decision(7, "memory", "Информация без открытого поручения")
    assert decided["security"] == mark
    assert (await st.find(repo.RECEIPT, "7"))["security"] == mark


async def test_late_replay_with_no_budget_keeps_closed_alert(sqlite_db, monkeypatch):
    import asyncio
    async def slow(**kw):
        await asyncio.sleep(3)
    monkeypatch.setattr(oa, "hint_for", slow)
    await st.put(repo.RECEIPT, "7", {"decision": "memory", "reason": "x",
                                     "security": {"system": "bybit", "expected": True}})
    result = {"route": "memory"}
    await security.annotate(mail(), result, budget=-30)            # повтор спустя минуты: бюджета нет
    assert result["security"]["expected"] is True and result["security"]["hint"] is None


async def test_unreadable_previous_receipt_is_soft(sqlite_db, monkeypatch):
    async def broken(*a, **kw):
        raise RuntimeError("kv down")
    monkeypatch.setattr(security.st, "find", broken)
    result = {"route": "memory"}
    await security.annotate(mail(), result)
    assert result["security"]["system"] == "bybit" and "expected" not in result["security"]


async def test_replay_does_not_bring_back_a_closed_alert(sqlite_db):
    await st.put(repo.RECEIPT, "7", {"decision": "memory", "reason": "x",
                                     "security": {"system": "bybit", "expected": True}})
    result = {"route": "memory"}
    await security.annotate(mail(), result)
    assert result["security"]["expected"] is True
    fresh = {"route": "memory"}
    await security.annotate({**mail(), "id": 8}, fresh)               # другое письмо — без признака
    assert "expected" not in fresh["security"]


async def test_feed_shows_alert_without_account_or_params(sqlite_db):
    from test_inbox_dispatch import add, event
    receipt = {"decision": "memory", "reason": "Информация без открытого поручения", "reaction": "memory",
               "security": {"system": "bybit", "account": "main@mail.com", "action": "api_settings_changed",
                            "params": {"ip": "203.0.113.7"}, "hint": 5}}
    await add(sqlite_db, event(1, source="gmail"), event(2, source="gmail"),
              Kv(kind="inbox_receipt", id="1", body=receipt),
              Kv(kind="inbox_receipt", id="2", body={"decision": "memory", "reason": "x", "reaction": "memory"}))
    rows = {r["id"]: r for r in (await feed.inbox("gmail", "", "", ""))["items"]}
    assert rows["1"]["security"] == {"system": "bybit", "action": "api_settings_changed",
                                     "hint": True, "expected": False}
    assert "main@mail.com" not in str(rows["1"]) and "203.0.113.7" not in str(rows["1"])
    assert "security" not in rows["2"]                                    # обычное письмо без пометки
    assert rows["1"]["decision"] == rows["2"]["decision"] == "memory"
    assert rapid.security is security
