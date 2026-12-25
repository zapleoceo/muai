"""One triage path: five outcomes, one alarm message, the fallback and the switch."""
import json
import time
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from bot_telegram import office_alarms
from bot_telegram.owner_mail_worker import deliver_due
from dashboard.console.inbox import (
    alarm_context,
    context,
    handover,
    jobs,
    message,
    mirror,
    pult_agent,
    rapid,
    repo,
    store,
)
from dashboard.console.inbox.triage_mode import unified
from dashboard.console.studio_team import state as st
from server_dispatcher import service
from server_dispatcher.decide import decide
from server_dispatcher.queue_client import QueueResult
from server_dispatcher.verdict import RESPONSE_FORMAT
from sqlalchemy import select
from test_inbox_dispatch import add, event
from test_inbox_recovery import configure, lease
from test_server_dispatcher_core import T0, Clock, FakeQueue, item, ok_result, ports
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.inbox import alarm
from vera_shared.inbox.clarification import KIND as QUESTION
from vera_shared.inbox.wake import MEDIA, TRIAGE, wake
from vera_shared.llm.client import LLMJobPending
from vera_shared.office.intake_common import office_room
from vera_shared.owner_mail import box
from vera_shared.timeutil import utc_naive_now


@pytest.fixture
def one(monkeypatch):
    monkeypatch.setenv("INBOX_TRIAGE", "one")
    # SQLite has no trigger of migration 091, so the screen keeps reading KV here.
    monkeypatch.setenv("INBOX_STORE", "kv")


def said(reaction="needs_owner", by="queue:agent.office@1/1", **over):
    return {"route": "memory", "review": reaction == "needs_owner", "project": "personal",
            "_dispatcher": {"item_id": 1, "by": by, "confidence": 0.9, "reaction": reaction,
                            "attempts": [], "served_model": None}, **over}


async def run(result, **ticket):
    await rapid.process_event(await lease(1, **ticket), agent=AsyncMock(return_value=result))
    return await st.find(repo.RECEIPT, "1")


async def incoming(db, **over):
    await configure()
    await add(db, event(1, received_at=utc_naive_now(), **over))


async def card():
    async with get_session() as db:
        return await db.get(RoomTaskRow, (office_room(), "vera-inbox-1"))


def test_switch_and_the_source_of_truth(monkeypatch):
    monkeypatch.delenv("INBOX_STORE", raising=False)
    for value, expected in (("", True), ("one", True), (" LEGACY ", False)):
        monkeypatch.setenv("INBOX_TRIAGE", value)
        assert unified() is expected
        assert store.mode() == ("tables" if expected else "kv")
    monkeypatch.setenv("INBOX_TRIAGE", "both")
    with pytest.raises(ValueError, match="INBOX_TRIAGE"):
        unified()


def verdict(confidence, reaction="no_action"):
    return ok_result(json.dumps({"reaction": reaction, "confidence": confidence}))


async def _look(second):
    base = ports(FakeQueue(verdict(0.2)), Clock(T0))
    return await decide(item(), replace(base, second=second), idem_prefix="t", live=True, project="personal")


@pytest.mark.asyncio
async def test_answer_of_the_owner_keeps_the_clock_of_the_first_decision(sqlite_db, one):
    await incoming(sqlite_db)
    async with sqlite_db() as s:
        (await s.get(EventRow, 1)).received_at = utc_naive_now() - timedelta(hours=2)
    await st.put(repo.RECEIPT, "1", {"decision": "pending", "clarification": True, "reason": "", "task_id": None,
                                     "decision_ms": 900, "late": False})
    await rapid.process_event(await lease(1, clarification=True), agent=AsyncMock(return_value=said("no_action")))
    receipt = await st.find(repo.RECEIPT, "1")
    assert receipt["decision"] != "pending" and (receipt["decision_ms"], receipt["late"]) == (900, False)


@pytest.mark.asyncio
async def test_unsure_input_gets_a_second_look(sqlite_db):
    second = FakeQueue(verdict(0.95, "spam"))
    second.queue = "agent.stronger"
    second.result.usage["job_id"] = 5
    decision = await _look(second)
    assert decision.reaction == "spam" and decision.verdict.confidence == 0.95
    assert second.calls[0][2] == "t-7-second"
    assert {a["queue"] for a in decision.attempts} == {"agent.office", "agent.stronger"}
    assert [u["job_id"] for u in decision.usage] == [5]


@pytest.mark.asyncio
@pytest.mark.parametrize("answer,by", [
    (None, "rule:low_confidence"), (verdict(0.3), "rule:low_confidence"),
    (ok_result("not json"), "rule:second_unavailable"),
    (QueueResult("queue_absent", 1, error_kind="queue_absent"), "rule:second_unavailable"),
])
async def test_still_unsure_is_never_a_guess(sqlite_db, answer, by):
    decision = await _look(FakeQueue(answer) if answer else None)
    assert (decision.reaction, decision.decided_by) == ("needs_owner", by)


def test_second_queue_is_a_setting(monkeypatch):
    for name in service.REQUIRED:
        monkeypatch.setenv(name, "http://x" if name.endswith("URL") else "k")
    monkeypatch.setenv("DISPATCHER_MODE", "live")
    monkeypatch.delenv("DISPATCHER_SECOND_QUEUE", raising=False)
    assert service.build_ports(None, None).second.queue == service.SECOND_QUEUE
    monkeypatch.setenv("DISPATCHER_SECOND_QUEUE", "off")
    assert service.build_ports(None, None).second is None


@pytest.mark.asyncio
@pytest.mark.parametrize("by,kind,note", [
    ("queue:agent.office@1/1", handover.OWNER, None),
    ("rule:low_confidence", handover.OWNER, None),
    ("rule:unknown_project", handover.NO_DEPARTMENT, "отдел не нашёлся"),
])
async def test_dot_and_duet_get_what_no_department_takes(sqlite_db, one, by, kind, note):
    await incoming(sqlite_db)
    receipt = await run(said(by=by, question="Согласовать дату визита?"))
    assert receipt["decision"] == "action" and receipt["task_id"] == "vera-inbox-1"
    assert receipt["handover"] == kind and receipt.get("department") == note
    assert receipt["dispatcher_reaction"] == "assign" and not receipt.get("review")
    task = await card()
    assert (task.project, task.responsible) == ("personal", "Server_Dispatcher")
    assert not await st.find(QUESTION, "1")
    async with get_session() as db:
        data = list(await db.scalars(select(RoomTaskEventRow.data).where(
            RoomTaskEventRow.task_id == "vera-inbox-1", RoomTaskEventRow.kind == "metadata_updated")))
    assert handover.facts(kind) in data
    assert not await st.find(alarm.KIND, "1")


@pytest.mark.asyncio
async def test_it_step_never_becomes_an_office_card(sqlite_db, one):
    await incoming(sqlite_db)
    receipt = await run(said(project="itstep", question="Что ответить?"))
    assert not receipt["task_id"] and await card() is None
    assert (await st.find(QUESTION, "1"))["status"] == "open"


@pytest.mark.asyncio
@pytest.mark.parametrize("by", ["rule:model_unavailable", "rule:context_unavailable"])
async def test_outage_waits_for_a_recheck_without_a_question(sqlite_db, one, by):
    await incoming(sqlite_db)
    receipt = await run(said(by=by))
    job = await st.find(jobs.INPUT, "1")
    assert receipt["decision"] == "pending" and not receipt["dispatcher_reaction"]
    assert job["state"] == "fallback" and job["due"]
    assert await card() is None and not await st.find(QUESTION, "1")


def _broadcast_news():
    return {"source": "telegram", "nature": "world_event", "project": "news",
            "meta": {"is_channel": True, "is_group": False, "owner_participates": False,
                     "author_role": "counterparty", "direction": "received"},
            "triage": {"needs_action": False, "signals": [{"type": "news"}]}}


@pytest.mark.asyncio
async def test_public_third_party_warning_does_not_alert_or_create_card(sqlite_db, one):
    news = _broadcast_news()
    await incoming(sqlite_db, source=news["source"], project=news["project"], nature=news["nature"],
                   meta=news["meta"], action=False)
    async with sqlite_db() as db:
        event_row = await db.get(EventRow, 1)
        assert event_row is not None
        event_row.triage_metadata = news["triage"]
    receipt = await run(said("security_alert", route="ops"))
    assert receipt["decision"] == "memory" and receipt["dispatcher_reaction"] == "no_action"
    assert receipt["public_advisory"] is True and not receipt["task_id"]
    assert await card() is None and not await st.find(alarm.KIND, "1")


@pytest.mark.parametrize("change", [
    {"meta": {"is_channel": False}},
    {"meta": {"owner_participates": True}},
    {"triage": {"needs_action": True, "signals": [{"type": "security_alert"}]}},
    {"project": "personal"},
    {"owner_answer": "Please investigate"},
])
def test_broadcast_filter_does_not_hide_owner_specific_alerts(change):
    row = _broadcast_news()
    for key, val in change.items():
        if key == "meta":
            row[key].update(val)
        else:
            row[key] = val
    assert not handover.public_news_alarm(row, said("security_alert", route="ops"))
    assert not handover.public_news_alarm(_broadcast_news(),
                                          said("security_alert", route="ops", security={"system": "bybit"}))


@pytest.mark.asyncio
async def test_alarm_goes_to_the_owner_exactly_once(sqlite_db, one):
    await incoming(sqlite_db)
    receipt = await run(said("security_alert", route="ops"))
    assert receipt["handover"] == handover.ALARM and receipt["dispatcher_reaction"] == "security_alert"
    assert (await card()).priority == 1
    async with get_session() as db:
        assert not await alarm.raise_alarm(db, 1, channel="Telegram")
    send = AsyncMock(return_value=77)
    assert await office_alarms.post_alarm() and not await office_alarms.post_alarm()
    for _ in range(2):
        await deliver_due(send, utc_naive_now())
    send.assert_awaited_once()
    html, plain = send.await_args.args
    assert "#event:1" in html and "#event:1" in plain and "private 1" not in html + plain
    assert (await st.find(box.KIND, "alarm:1"))["state"] == "sent"


@pytest.mark.asyncio
async def test_urgent_input_reaches_the_owner_and_is_not_called_a_threat(sqlite_db, one):
    await incoming(sqlite_db)
    result = said("reply_needed", outcome="Перезвоню сейчас")
    result["_dispatcher"] |= {"urgent": True, "agent_instruction": True}
    receipt, notices = await run(result), []
    assert receipt["reason"] == "Агент: Перезвоню сейчас" and receipt["agent_instruction"]
    assert await alarm.mail_alarm(utc_naive_now(), lambda found: notices.append(office_alarms._message(found)) or notices[0])
    for text in notices[0]:
        assert "Срочное сообщение" in text and "Тревога" not in text


async def announce_urgent(ident, text, reaction="reply_needed", chat=5):
    result = said(reaction, route="reply")
    result["_dispatcher"]["urgent"] = True
    async with get_session() as db:
        return await handover.announce(db, {"id": ident, "source": "telegram", "account": None, "content": text,
                                            "received_at": utc_naive_now(),
                                            "meta": {"chat_id": chat, "chat_type": "user"}}, result, None)


@pytest.mark.asyncio
@pytest.mark.parametrize("refused", [None, RuntimeError()])
async def test_owner_sees_both_urgent_inputs_of_a_conversation_and_no_repeat(sqlite_db, refused):
    send, edit = AsyncMock(side_effect=[71, 72, 73]), AsyncMock(side_effect=refused)

    async def deliver():
        while await office_alarms.post_alarm(edit):
            await deliver_due(send, utc_naive_now())

    assert await announce_urgent(1, "Перезвони срочно")
    await deliver()
    assert await announce_urgent(2, "Воду прорвало, приезжай")
    assert not await announce_urgent(3, "Перезвони  срочно")
    await deliver()
    edit.assert_awaited_once()
    message_id, html = edit.await_args.args
    assert message_id == 71 and "#event:1" in html and "#event:2" in html
    seen = [each.args[0] for each in send.await_args_list]
    assert ["#event:2" in each for each in seen] == ([False] if refused is None else [False, True])
    # Another chat and a threat always get their own message.
    assert await announce_urgent(4, "Перезвони срочно", chat=6) and await announce_urgent(5, "Взлом", "security_alert")
    before = send.await_count
    send.side_effect = [74, 75]
    await deliver()
    assert send.await_count == before + 2 and edit.await_count == 1


@pytest.mark.asyncio
async def test_urgent_input_does_not_wait_for_an_undelivered_one(sqlite_db):
    edit, send = AsyncMock(), AsyncMock(side_effect=[71, 72])
    assert await announce_urgent(1, "[photo]") and await announce_urgent(2, "[photo]")
    assert await office_alarms.post_alarm(edit) and await office_alarms.post_alarm(edit)
    assert await deliver_due(send, utc_naive_now()) == 2
    edit.assert_not_awaited()


@pytest.mark.asyncio
async def test_third_urgent_input_keeps_the_second_one_in_the_notice(sqlite_db):
    edit, send = AsyncMock(), AsyncMock(return_value=71)
    for ident in (1, 2, 3):
        assert await announce_urgent(ident, f"Срочно, дело {ident}")
        assert await office_alarms.post_alarm(edit)
        await deliver_due(send, utc_naive_now())
    send.assert_awaited_once()
    assert all(f"#event:{ident}" in edit.await_args.args[1] for ident in (1, 2, 3))


@pytest.mark.asyncio
@pytest.mark.parametrize("error,fails", [("Bad Request: message is not modified", False), ("message to edit not found", True)])
async def test_an_already_extended_notice_is_not_an_error(monkeypatch, error, fails):
    from aiogram.exceptions import TelegramBadRequest
    from bot_telegram import bot

    monkeypatch.setattr(bot, "bot", SimpleNamespace(
        edit_message_text=AsyncMock(side_effect=TelegramBadRequest(method=None, message=error))))
    if fails:
        with pytest.raises(TelegramBadRequest):
            await bot.edit_to_owner(71, "text")
    else:
        await bot.edit_to_owner(71, "text")


def test_the_owner_may_command_the_agent():
    result = said("assign")
    result["_dispatcher"]["agent_instruction"] = True
    own = {"source": "voice_command", "meta": {"author_role": "self"}}
    assert not context.remarks(own, result) and "указание агенту" in context.remarks({"source": "gmail", "meta": {}}, result)


@pytest.mark.asyncio
@pytest.mark.parametrize("urgent", [True, False])
async def test_first_triage_that_ends_during_the_pass_does_not_hide_an_urgent_input(sqlite_db, one, urgent):
    await incoming(sqlite_db)

    async def agent(row, _budget):
        async with get_session() as db:
            (await db.get(EventRow, 1)).project = "itstep"
        result = said("needs_owner", review=True, question="Что делать?")
        result["_dispatcher"]["urgent"] = urgent
        return result

    await rapid.process_event(await lease(1), agent=agent)
    assert bool(await st.find(alarm.KIND, "1")) is urgent
    assert await card() is None
    if urgent:
        # The link in the notice opens the message, although the project is a work one now.
        assert (await message._event(SimpleNamespace(headers={}), 1))["id"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("caption,triage,security,expected", [
    ("", {"needs_action": False, "signals": []}, None, handover.ALARM_REVIEW),
    ("", {}, None, handover.ALARM_REVIEW),
    ("Срочно: мой аккаунт взломан", {"needs_action": False}, None, handover.ALARM),
    ("", {"needs_action": True, "signals": [{"type": "security_alert"}]}, None, handover.ALARM),
    ("", {"needs_action": False}, {"system": "bybit", "action": "login", "hint": None}, handover.ALARM),
])
async def test_photo_alarm_requires_evidence_before_owner_notice(monkeypatch, caption, triage, security, expected):
    row = {"id": 42, "source": "telegram", "received_at": utc_naive_now(), "triage": triage,
           "content": f"Author: Contact\nDirection: received\n---\n[photo]{caption and ' ' + caption}"
                      "\n--- recognized photo ---\nНа фото несколько предметов."}
    result = said("security_alert", route="ops", security=security)
    db, send = AsyncMock(), AsyncMock(return_value=True)
    monkeypatch.setattr(handover, "raise_alarm", send)
    assert await handover.outcome(db, {}, row, result, "ops") == expected
    assert await handover.announce(db, row, result, "vera-inbox-42") is (expected == handover.ALARM)
    assert send.await_count == (1 if expected == handover.ALARM else 0)
    if expected == handover.ALARM_REVIEW:
        assert handover.marks(expected)["dispatcher_reaction"] == "assign"


@pytest.mark.asyncio
async def test_withdrawal_notice_has_context_without_secrets(sqlite_db):
    row = {"id": 42, "source": "gmail", "received_at": utc_naive_now(),
           "meta": {"from": "Test <notice@email-service.bybit.com>", "sender_verified": "email-service.bybit.com",
                    "subject": "[Bybit]Запрос на вывод"},
           "content": "Сумма вывода: 123 USDT Адрес зачисления: 87654321 Код подтверждения: 654321"}
    async with get_session() as db:
        assert await handover.announce(db, row, said("security_alert", route="ops"), "test-card")
    recorded = await st.find(alarm.KIND, "42")
    assert "123 USDT" in recorded["description"]
    send = AsyncMock(return_value=88)
    assert await office_alarms.post_alarm() and await deliver_due(send, utc_naive_now()) == 1
    for output in send.await_args.args:
        assert "bybit: запрошен вывод средств" in output and "123 USDT" in output
        assert "не подтверждение исполнения" in output and "#event:42" in output
        assert "87654321" not in output and "654321" not in output
    assert "87654321" not in str(recorded) and "654321" not in str(recorded)


def test_unverified_sender_never_exposes_amount_or_raw_message():
    row = {"source": "gmail", "meta": {"from": "Test <notice@bybit.com>", "subject": "Запрос на вывод"},
           "content": "Сумма вывода: 123 USDT Код подтверждения: 654321"}
    detail = alarm_context.describe_alarm(row, said("security_alert"))
    assert detail.system is None and "операции с деньгами" in detail.description
    assert "123" not in detail.description and "654321" not in detail.description


@pytest.mark.asyncio
async def test_only_a_sure_refusal_is_sent_again(sqlite_db, monkeypatch):
    refused = type("TelegramRetryAfter", (Exception,), {"retry_after": 40})
    now = utc_naive_now()
    monkeypatch.setattr(office_alarms, "utc_naive_now", lambda: now)
    async with get_session() as db:
        assert await alarm.raise_alarm(db, 3, channel="Gmail", system="bybit", action="api_key_created")
    send = AsyncMock(side_effect=[refused(), TimeoutError()])
    assert await office_alarms.post_alarm()
    for seconds, calls in ((0, 1), (0, 1), (41, 2), (30, 2)):
        now += timedelta(seconds=seconds)
        await deliver_due(send, now)
        assert send.await_count == calls
    assert (await st.find(box.KIND, "alarm:3"))["state"] == "unknown"
    assert "bybit: создан API-ключ" in send.await_args.args[1]


@pytest.mark.parametrize("result,expected", [
    ({"security": {"hint": None}}, True), ({"security": {"hint": 4}}, False), ({}, False),
    ({"_dispatcher": {"reaction": "security_alert"}}, True),
])
def test_known_owner_action_is_not_an_alarm(result, expected):
    assert handover.is_alarm(result) is expected


@pytest.mark.asyncio
async def test_ci_letter_is_finished_by_the_recheck(sqlite_db, one, monkeypatch):
    await incoming(sqlite_db)
    monkeypatch.setattr(rapid.ci, "ci_notice", lambda row: True)
    monkeypatch.setattr(rapid.ci, "ci_result", AsyncMock(side_effect=[
        {"decision": "pending", "reason": "CI"},
        {"decision": "action", "reason": "CI · проверено", "task_id": "ci-card", "ci_key": "ci:x:1"}]))
    assert (await run({}))["decision"] == "pending"
    receipt = await run({}, rechecks=1)
    assert (receipt["decision"], receipt["task_id"], receipt["ci_key"]) == ("action", "ci-card", "ci:x:1")
    assert (await st.find(jobs.INPUT, "1"))["state"] == "decided"


@pytest.mark.parametrize("row,route", [
    ({"status": "media_pending", "triage": {}}, "specialist"),
    ({"status": "done", "triage": {}}, "memory"),
    ({"status": "done", "triage": {"needs_action": True}}, None),
    ({"status": "error", "triage": {}}, None),
])
def test_input_without_text(row, route):
    assert (rapid._textless(row) or {}).get("route") == route


@pytest.mark.asyncio
async def test_payment_message_is_read_by_the_dispatcher(sqlite_db, one, monkeypatch):
    await incoming(sqlite_db)
    monkeypatch.setattr(rapid.payments, "payment_notice", lambda row: True)
    receipt = await run(said("to_finance"))
    assert receipt["dispatcher_reaction"] == "to_finance" and receipt["reaction"] == "finance"


@pytest.mark.asyncio
async def test_pult_without_the_service_uses_the_same_code(sqlite_db, one, monkeypatch):
    await incoming(sqlite_db)
    shared = AsyncMock(return_value=(said("no_action"), None))
    monkeypatch.setattr(pult_agent, "decide_row", shared)
    old = AsyncMock()
    monkeypatch.setattr(rapid.dispatch, "decide", old)
    await rapid.process_event(await lease(1))
    assert (await st.find(repo.RECEIPT, "1"))["decision"] == "memory"
    assert shared.await_args.args[0].queue.queue == pult_agent.CAPABILITY
    old.assert_not_awaited()


@pytest.mark.asyncio
async def test_free_route_answers_like_a_queue(monkeypatch):
    chat = AsyncMock(side_effect=[("{}", {"provider": "p", "model": "m"}), LLMJobPending(1, "x"), OSError()])
    monkeypatch.setattr(pult_agent, "chat_async", chat)
    route = pult_agent.FreeRoute(time.monotonic() + 5)
    assert await route.readiness_error() is None
    done = await route.ask([], 60, "k")
    assert done.outcome == "ok" and done.chosen["model"] == "m"
    assert chat.await_args.kwargs["response_format"] == RESPONSE_FORMAT
    assert chat.await_args.kwargs["free_only"] and chat.await_args.kwargs["poll_deadline_s"] <= 5
    assert (await route.ask([], 60, "k")).outcome == "timeout"
    assert (await route.ask([], 60, "k")).error_kind == "OSError"
    assert (await pult_agent.FreeRoute(time.monotonic() - 1).ask([], 60, "k")).outcome == "timeout"


@pytest.mark.asyncio
async def test_pulse_releases_events_of_an_interrupted_batch(sqlite_db):
    await configure()
    cfg = await st.find("inbox", "config")
    await st.put("inbox", "config", {**cfg, "ids": [1], "job": 5, "until": "2020-01-01"})
    await mirror.pulse()
    cfg = await st.find("inbox", "config")
    assert cfg["checked"] and cfg["fast_dispatch"] and not {"ids", "job", "until"} & cfg.keys()
    await st.put("inbox", "config", {**cfg, "until": "2999-01-01", "ids": [1]})
    await mirror.pulse()
    assert (await st.find("inbox", "config"))["ids"] == [1]
    assert await mirror.compare() is None


PHOTO = {"action": False, "status": "media_pending", "meta": {"media_kind": "photo", "chat_id": 5}}


async def _photo_pass(agent, **ticket):
    await rapid.process_event(await lease(1, **ticket), agent=agent)
    return await st.find(repo.RECEIPT, "1"), await st.find(jobs.INPUT, "1")


async def _recognized(db, text="[photo]\n--- recognized photo ---\nсчёт за воду"):
    async with db() as s:
        row = await s.get(EventRow, 1)
        row.content_text, row.triage_status = text, "pending"


@pytest.mark.asyncio
async def test_photo_waits_for_its_text_and_the_text_wakes_the_dispatcher(sqlite_db, one):
    await incoming(sqlite_db, **PHOTO)
    agent = AsyncMock(return_value=said("no_action"))
    receipt, job = await _photo_pass(agent)
    assert (receipt["decision"], receipt["reaction"], job["state"]) == ("pending", "media", "specialist")
    assert job["due"] > jobs.stamp(utc_naive_now() + timedelta(seconds=30)) and not agent.await_count

    await _recognized(sqlite_db)
    assert await wake(1, MEDIA) is True
    job = await st.find(jobs.INPUT, "1")
    assert job["due"] <= jobs.stamp(utc_naive_now())
    receipt, job = await _photo_pass(agent, rechecks=job["rechecks"])
    assert agent.await_args.args[0]["content"].endswith("счёт за воду")
    assert (receipt["dispatcher_reaction"], job["state"]) == ("no_action", "decided")
    assert await wake(1, MEDIA) is False


@pytest.mark.asyncio
async def test_late_text_is_still_read_after_many_checks(sqlite_db, one):
    """A slow recognition must not end as "no action" by the placeholder."""
    await incoming(sqlite_db, **PHOTO)
    agent = AsyncMock(return_value=said("no_action"))
    for _ in range(4):
        receipt, job = await _photo_pass(agent, rechecks=1)
        assert (receipt["decision"], job["state"]) == ("pending", "specialist")
        assert job["due"] and not job.get("manual_review")
    assert not agent.await_count
    await _recognized(sqlite_db)
    assert await wake(1, MEDIA) is True
    receipt, job = await _photo_pass(agent, rechecks=1)
    assert agent.await_args.args[0]["content"].endswith("счёт за воду") and job["state"] == "decided"
    assert agent.await_count == 1


@pytest.mark.asyncio
async def test_refused_recognition_is_decided_by_what_there_is(sqlite_db, one):
    await incoming(sqlite_db, **PHOTO)
    agent = AsyncMock(return_value=said("no_action"))
    await _photo_pass(agent)
    await _recognized(sqlite_db, "[photo]")
    assert await wake(1, MEDIA) is True
    receipt, _ = await _photo_pass(agent, rechecks=1)
    assert receipt["dispatcher_reaction"] == "no_action" and agent.await_count == 1


@pytest.mark.asyncio
async def test_text_that_arrives_during_the_pass_is_not_missed(sqlite_db, one, monkeypatch):
    await incoming(sqlite_db, **PHOTO)
    prepare = rapid._prepare

    async def late(row, result):
        await _recognized(sqlite_db)
        assert await wake(1, MEDIA) is False
        await prepare(row, result)

    monkeypatch.setattr(rapid, "_prepare", late)
    _, job = await _photo_pass(AsyncMock())
    assert job["state"] == "specialist" and job["due"] <= jobs.stamp(utc_naive_now())


EARLY = {"action": False, "status": "pending", "source": "voice", "project": None}


async def _triaged(db):
    async with db() as s:
        row = await s.get(EventRow, 1)
        row.triage_status, row.triage_metadata = "done", {"needs_action": True}


@pytest.mark.asyncio
async def test_triage_result_wakes_the_input_that_waits_for_it(sqlite_db, one):
    await incoming(sqlite_db, **EARLY)
    agent = AsyncMock(return_value=said("no_action"))
    receipt, job = await _photo_pass(agent)
    assert (receipt["decision"], receipt["reaction"], agent.await_count) == ("pending", TRIAGE, 0)
    assert job["due"] > jobs.stamp(utc_naive_now() + timedelta(seconds=30))

    await _triaged(sqlite_db)
    assert await wake(1, MEDIA) is False
    assert await wake(1, TRIAGE) is True
    assert (await st.find(jobs.INPUT, "1"))["due"] <= jobs.stamp(utc_naive_now())
    receipt, job = await _photo_pass(agent, rechecks=job["rechecks"])
    assert (receipt["dispatcher_reaction"], job["state"], agent.await_count) == ("no_action", "decided", 1)
    assert await wake(1, TRIAGE) is False


@pytest.mark.asyncio
async def test_triage_that_ends_during_the_pass_is_not_missed(sqlite_db, one, monkeypatch):
    await incoming(sqlite_db, **EARLY)
    prepare = rapid._prepare

    async def late(row, result):
        await _triaged(sqlite_db)
        assert await wake(1, TRIAGE) is False
        await prepare(row, result)

    monkeypatch.setattr(rapid, "_prepare", late)
    _, job = await _photo_pass(AsyncMock())
    assert job["due"] <= jobs.stamp(utc_naive_now()) and job["rechecks"] == 1


@pytest.mark.asyncio
async def test_outage_after_a_finished_triage_keeps_its_pause(sqlite_db, one):
    await incoming(sqlite_db, status="done")
    _, job = await _photo_pass(AsyncMock(return_value=said("no_action", by=rapid.MODEL_OUTAGE)))
    assert job["due"] > jobs.stamp(utc_naive_now() + timedelta(seconds=30))


@pytest.mark.asyncio
@pytest.mark.parametrize("job,receipt", [
    ({"state": "specialist", "due": "2999", "fence": "held"}, {"decision": "pending", "reaction": "media"}),
    ({"state": "specialist", "due": "2999"}, {"decision": "pending", "reaction": "ci"}),
    ({"state": "specialist", "due": "2999"}, {"decision": "memory", "reaction": "media"}),
    ({"state": "decided"}, {"decision": "pending", "reaction": "media"}),
    ({"state": "specialist", "due": "2999"}, None),
])
async def test_wake_touches_only_a_job_that_waits_for_media(sqlite_db, job, receipt):
    await st.put(jobs.INPUT, "1", job)
    if receipt:
        await st.put(repo.RECEIPT, "1", receipt)
    assert await wake(1, MEDIA) is False
    assert (await st.find(jobs.INPUT, "1")).get("due") == job.get("due")
