"""Ordinary reports of a business project never become personal finance work. Synthetic data only."""
import json
from unittest.mock import AsyncMock

import pytest
from dashboard.console.financier import deps_io, event_queue, event_review
from dashboard.console.inbox import dispatch, finance_reports, rapid, repo
from dashboard.console.studio_team import state as st
from financier_support import sql
from server_dispatcher.rules import by_rule
from test_financier_events import CTX, _seed
from test_inbox_dispatch import add, event
from test_inbox_recovery import configure, lease
from test_server_dispatcher_core import T0, item
from vera_shared.db.models import EventRow, ProjectMembershipRow
from vera_shared.db.models_inbox import InboxItemRow
from vera_shared.inbox import business
from vera_shared.inbox.clarification import KIND as QUESTION
from vera_shared.inbox.policy import SOURCE_KIND, ProjectChoice
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
CHAT = {"chat_id": -903, "chat_type": "chat"}
REPORT = "Смена закрыта. Гостей 10, выручка 100, касса 40"


def triage(*signals, action=False):
    return {"needs_action": action, "signals": [{"type": kind} for kind in signals]}


QUIET = triage("news")
ORDINARY = (REPORT, QUIET, {})
# Text, triage and metadata of messages that keep the route chosen by the dispatcher.
PROBLEMS = {
    "tag": ("@owner_name касса 40", QUIET, {}),
    "task": (REPORT, triage("task"), {}),
    "needs_action": (REPORT, triage("news", action=True), {}),
    "request": ("Касса 40, нужно решение", QUIET, {}),
    "question": ("Касса 40?", QUIET, {}),
    "problem": ("Сломалась касса, в ней 40", QUIET, {}),
    "anomaly": (REPORT, triage("anomaly"), {}),
}
PAYMENTS = {
    "compensation": ("Компенсация за месяц 100", QUIET, {}),
    "salary": ("Зарплата 100", QUIET, {}),
    "transfer": ("Перевод 100 отправлен", QUIET, {}),
    "statement_file": (REPORT, QUIET, {"media_kind": "document"}),
}
SENDER = {"media_kind": "photo", "media_recognition": "ok_broker", "chat_kind": "group", "sender_id": 700001,
          "sender_username": "staff_example", "author_role": "counterparty", "direction": "received"}
VAGUE = triage("news", action=True)  # an action without a concrete signal behind it
BILL = "Гостевой счёт. Текст: Стол 5, итого 100, оплачено наличными"


def photo(seen=BILL, found=VAGUE, caption="", **meta):
    return (f"[photo] {caption}\n--- recognized photo ---\n{seen}", found, {**SENDER, **meta})


ORDINARY_PHOTOS = {
    "guest_bill": photo(),
    "shift": photo("Отчёт о смене. Текст: гостей 10, выручка 100", caption="Смена закрыта"),
    "no_signals": photo(found=triage(action=True)),
}
LABEL = "Наклейка доставки. Получатель: Кафе Пример, отправитель: Склад. Телефон 0900000000. Сумма 70.000 VND"
STAFF = {key: value for key, value in SENDER.items() if not key.startswith("media_")}


def note(body, found=VAGUE, **meta):
    return body, found, {**STAFF, **meta}


TILL = {
    "till_note": note("30.000 бенз из кассы"),
    "till_note_quiet": note("30.000 бенз из кассы", QUIET),
    "till_label": photo(LABEL, caption="Кас"),
    "till_label_full_word": photo(LABEL, caption="Касса"),
}
KEPT_TILL = {
    "request": note("30.000 бенз из кассы, нужно решение"),
    "question": note("30.000 бенз из кассы?"),
    "problem": note("30.000 из кассы, недостача"),
    "task": note("30.000 бенз из кассы", triage("task", action=True)),
    "owner": note("30.000 бенз из кассы для Димы"),
    "owner_quiet": note("30.000 бенз из кассы для Димы", QUIET),
    "salary": note("30.000 зарплата из кассы"),
    "taken": note("30.000 взял себе из кассы"),
    "own_money": note("30.000 бенз за свой счёт, не из кассы"),
    "no_purpose": note("из кассы 30000"),
    "unknown_person": note("30.000 бенз из кассы", sender_id=700002),
    "private_chat": note("30.000 бенз из кассы", chat_kind="private"),
    "label_no_caption": photo(LABEL),
    "label_other_caption": photo(LABEL, caption="Кас, нужно решение"),
    "label_owner": photo(LABEL + ", для: Дима", caption="Кас"),
    "label_bank": photo(LABEL + ", bank transfer", caption="Кас"),
    "label_unclear": photo(LABEL + ", часть неразборчива", caption="Кас"),
    "label_unknown_person": photo(LABEL, caption="Кас", sender_id=700002),
    "caption_only": photo("Флакон духов, 70.000 VND", caption="Кас"),
}
KEPT_PHOTOS = {
    "p2p": photo("Скриншот перевода. Текст: Transfer 100, получатель Имя", triage("task", action=True)),
    "p2p_without_a_signal": photo("Скриншот приложения. Текст: P2P 100 USDT"),
    "compensation": photo("Отчёт о смене. Текст: компенсация 100"),
    "bill_paid_by_transfer": photo("Стол 5, итого 100, bank transfer"),
    "caption_payment": photo(caption="Оплатил сам"),
    "task": photo(found=triage("task", action=True)),
    "shop_receipt": photo("Кассовый чек магазина, итого 100"),
    "tag": photo(caption="@owner_name"),
    "request": photo(caption="нужно решение"),
    "problem": photo("Отчёт о смене. Недостача 40"),
    "signal_text": photo(found={"needs_action": True, "signals": [{"type": "news", "summary": "Возврат 100"}]}),
    "unreadable": photo("Стол 5, сумма неразборчива"),
    "not_recognized": ("[photo]", VAGUE, SENDER),
    "no_recognition_mark": photo(media_recognition=None),
    "no_sender": photo(sender_id=None),
    "unknown_person": photo(sender_id=700002),
    "bot": photo(sender_username="example_bot"),
    "private_chat": photo(chat_kind="private"),
    "no_verdict": photo(found={"signals": []}),
    "document": photo(media_kind="document"),
}
QUIETED = {"text": ORDINARY, **ORDINARY_PHOTOS, **TILL}
KEPT = {**PROBLEMS, **PAYMENTS, **{f"photo_{name}": case for name, case in KEPT_PHOTOS.items()},
        **{f"till_{name}": case for name, case in KEPT_TILL.items()}}


@pytest.fixture
def one(monkeypatch):
    monkeypatch.setenv("INBOX_TRIAGE", "one")
    monkeypatch.setenv("INBOX_STORE", "kv")


async def bind(db, project="veranda"):
    async with db() as s:
        s.add(ProjectMembershipRow(project=project, kind="chat", key="903", source="test"))
        s.add(ProjectMembershipRow(project=project, kind="person", key="700001", source="test"))


def message(case, **over):
    content, found, meta = case
    row = event(1, meta={**CHAT, **meta}, received_at=utc_naive_now(), **{"project": "other", **over})
    row.content_text, row.triage_metadata = content, found
    return row


async def decide_fast(db, case=ORDINARY, **over):
    await configure()
    await add(db, message(case, **over))
    verdict = {"route": "finance", "review": False, "save": True, "_dispatcher": {
        "item_id": 1, "by": "queue:agent.office@1/1", "confidence": 0.9, "reaction": "to_finance",
        "attempts": [], "served_model": None}}
    await rapid.process_event(await lease(1), agent=AsyncMock(return_value=verdict))
    return await st.find(repo.RECEIPT, "1")


async def decide_batch(db, monkeypatch, case=ORDINARY):
    await add(db, message(case))
    reply = json.dumps({"items": [{"id": 1, "action": "to_finance", "confidence": 0.97}]})
    monkeypatch.setattr(dispatch, "chat_async", AsyncMock(return_value=(reply, {})))
    await dispatch.process(await repo.events())
    return await st.find(repo.RECEIPT, "1")


async def hand_over(db, case=ORDINARY, **over):
    """An event already in the Financier's queue, as the mirror of the inbox shows it."""
    content, found, meta = case
    await _seed(db, meta={**CHAT, **meta}, **over)
    async with db() as s:
        row = await s.get(EventRow, 81)
        row.content_text, row.triage_metadata = content, found


async def queued(db):
    async with db() as s:
        return [row["event_id"] for row in await event_queue.handoffs(s, ids=[81])]


@pytest.mark.parametrize("name", QUIETED)
async def test_ordinary_report_asks_nothing_fast(sqlite_db, one, name):
    await bind(sqlite_db)
    receipt = await decide_fast(sqlite_db, QUIETED[name])
    assert (receipt["decision"], receipt["project"], receipt["project_rule"]) == ("memory", "veranda", business.RULE)
    assert receipt["dispatcher_reaction"] == "no_action" and receipt["reason"] == business.REASON
    assert receipt["reaction"] == "memory" and not receipt["task_id"] and not await st.find(QUESTION, "1")
    async with sqlite_db() as db:
        assert (await db.get(EventRow, 1)).project == "veranda"


@pytest.mark.parametrize("name", QUIETED)
async def test_ordinary_report_asks_nothing_batch(sqlite_db, monkeypatch, name):
    await bind(sqlite_db)
    receipt = await decide_batch(sqlite_db, monkeypatch, QUIETED[name])
    assert (receipt["decision"], receipt["project_rule"]) == ("memory", business.RULE)
    assert receipt["dispatcher_reaction"] == "no_action" and not await st.find(QUESTION, "1")
    async with sqlite_db() as db:
        assert (await db.get(EventRow, 1)).project == "veranda"


@pytest.mark.parametrize("name", QUIETED)
async def test_ordinary_report_asks_nothing_at_the_financier(sqlite_db, monkeypatch, name):
    monkeypatch.setenv("FINANCIER", "on")
    await hand_over(sqlite_db, QUIETED[name])
    assert await deps_io.inbox_count() == 1  # the project is only a guess
    await bind(sqlite_db)
    ask = AsyncMock()
    assert await event_review.review_events(CTX, ask, 2) == (0, 0)
    ask.assert_not_awaited()
    assert await event_review.handover(81) is None and await deps_io.inbox_count() == 0
    assert not await st.find(event_queue.KIND, "81") and not await st.find(QUESTION, "81")


@pytest.mark.parametrize("name", KEPT)
async def test_problem_or_payment_keeps_its_route_fast(sqlite_db, one, name):
    await bind(sqlite_db)
    receipt = await decide_fast(sqlite_db, KEPT[name])
    assert receipt["dispatcher_reaction"] == "to_finance" and receipt["reaction"] == "finance"
    assert "project_rule" not in receipt


@pytest.mark.parametrize("name", KEPT)
async def test_problem_or_payment_keeps_its_route_batch(sqlite_db, monkeypatch, name):
    await bind(sqlite_db)
    receipt = await decide_batch(sqlite_db, monkeypatch, KEPT[name])
    assert receipt["dispatcher_reaction"] == "to_finance" and "project_rule" not in receipt


@pytest.mark.parametrize("name", KEPT)
async def test_problem_or_payment_reaches_the_financier(sqlite_db, name):
    await hand_over(sqlite_db, KEPT[name])
    await bind(sqlite_db)
    assert await queued(sqlite_db) == [81]
    ask = AsyncMock(return_value=('{"decision":"include","reason":"Учесть"}', {}))
    assert await event_review.review_events(CTX, ask, 1) == (1, 0)


async def test_a_problem_sent_to_people_is_not_touched(sqlite_db, one):
    await bind(sqlite_db)
    await configure()
    await add(sqlite_db, message(PROBLEMS["problem"]))
    verdict = {"route": "ops", "review": False, "save": True, "brief": "Проверить кассу"}
    await rapid.process_event(await lease(1), agent=AsyncMock(return_value=verdict))
    receipt = await st.find(repo.RECEIPT, "1")
    assert receipt["decision"] == "action" and receipt["task_id"] and "project_rule" not in receipt


@pytest.mark.parametrize("name", QUIETED)
@pytest.mark.parametrize("tie", ["tx_id", "one_link", "two_links"])
async def test_a_tied_operation_reaches_the_financier(sqlite_db, tie, name):
    await hand_over(sqlite_db, QUIETED[name], tx_id=5 if tie == "tx_id" else None)
    await bind(sqlite_db)
    assert await queued(sqlite_db) == ([81] if tie == "tx_id" else [])
    for tx in {"one_link": (5,), "two_links": (5, 6)}.get(tie, ()):
        await sql(sqlite_db, f"INSERT INTO fin_tx_links VALUES ({tx},81,'receipt',1,'owner')")
    assert await queued(sqlite_db) == [81]


async def test_a_tied_operation_is_checked_before_the_receipt(sqlite_db, one):
    await bind(sqlite_db)
    async with sqlite_db() as db:
        db.add(InboxItemRow(source_kind="event", source_ref="1", source="telegram", tx_id=5, status="new"))
    assert (await decide_fast(sqlite_db))["dispatcher_reaction"] == "to_finance"


@pytest.mark.parametrize("bound,over", [
    ("veranda", {"nature": "my_intent"}),
    ("personal", {}),
    (None, {"project": "veranda"}),  # only a guess of the triage
    (None, {"project": "other"}),
])
async def test_other_messages_still_go_to_finance(sqlite_db, one, bound, over):
    if bound:
        await bind(sqlite_db, bound)
    receipt = await decide_fast(sqlite_db, **over)
    assert receipt["dispatcher_reaction"] == "to_finance" and receipt["reaction"] == "finance"
    assert "project_rule" not in receipt


async def test_bank_operations_keep_their_rule():
    assert by_rule(item(source_kind="transaction"), T0).reaction == "to_finance"


@pytest.mark.parametrize("change,expected", [
    ({}, True),
    ({"triage": triage()}, True),
    ({"content": "Заказ 7 не оплачен, касса 40"}, True),
    ({"triage": {}}, False),  # no verdict about an action
    ({"status": "pending"}, False),
    ({"triage": triage("decision")}, False),
    ({"content": ""}, False),
    ({"content": f"{REPORT}\n--- document ---\nСумма 100"}, False),
    ({"content": "Касса 40 " * 500}, False),
    ({"source": "gmail"}, False),
    ({"source": "voice_command"}, False),
    ({"meta": {"notification": True}}, False),
    ({"meta": {"direction": "received", "sender_id": 5683180860, "sender_username": "autopay_telebot"}}, False),
    ({"owner_answer": "Учесть как расход"}, False),
    ({"owner_answer": "Веранда"}, True),  # the answer only names the project
    ({"owner_answer": "100"}, False),
    ({"meta": {"author_role": "self"}}, False),
    ({"meta": {"direction": "sent"}}, False),
])
async def test_what_counts_as_a_report(change, expected):
    row = {"source": "telegram", "status": "done", "triage": QUIET, "content": REPORT, **change}
    assert business.is_report(row, ProjectChoice("veranda", "verified", None, [SOURCE_KIND])) is expected
    assert not business.is_report(row, ProjectChoice("veranda", "matched", None, []))


async def open_question(db, case=ORDINARY):
    await hand_over(db, case)
    ask = AsyncMock(return_value=('{"decision":"clarify","reason":"Какую сумму учесть?"}', {}))
    assert await event_review.review_events(CTX, ask, 1) == (1, 0)
    await st.put(repo.RECEIPT, "81", {"decision": "memory", "reaction": "finance", "project": "veranda",
                                      "dispatcher_reaction": "to_finance"})
    assert (await st.find(QUESTION, "81"))["status"] == "open"


@pytest.mark.parametrize("name", QUIETED)
async def test_open_question_closes_itself_once(sqlite_db, name):
    await open_question(sqlite_db, QUIETED[name])
    await finance_reports.close_reports()
    assert (await st.find(QUESTION, "81"))["status"] == "open"  # the project is not confirmed
    assert (await event_queue.progress())["closed_reports"] == 0
    decided = await st.find(event_queue.KIND, "81")
    await bind(sqlite_db)
    await finance_reports.close_reports()
    question, receipt = await st.find(QUESTION, "81"), await st.find(repo.RECEIPT, "81")
    assert (question["status"], question["closed_by"]) == ("resolved", business.RULE)
    assert "answer" not in question and "answered_at" not in question
    assert receipt["dispatcher_reaction"] == "no_action" and receipt["reason"] == business.REASON
    assert await st.find(event_queue.KIND, "81") == decided  # no new finance record
    await finance_reports.close_reports()
    assert await st.find(QUESTION, "81") == question and await st.find(repo.RECEIPT, "81") == receipt
    assert (await event_queue.progress())["closed_reports"] == 1


@pytest.mark.parametrize("name", KEPT)
async def test_question_about_a_problem_or_payment_stays_open(sqlite_db, name):
    await open_question(sqlite_db, KEPT[name])
    await bind(sqlite_db)
    await finance_reports.close_reports()
    assert (await st.find(QUESTION, "81"))["status"] == "open"


@pytest.mark.parametrize("change", [{"question": "Согласовать дату?"}, {"status": "answered", "answer": "Учесть"}])
async def test_other_questions_are_left_alone(sqlite_db, change):
    await open_question(sqlite_db)
    await bind(sqlite_db)
    body = await st.put(QUESTION, "81", {**await st.find(QUESTION, "81"), **change})
    await finance_reports.close_reports()
    assert await st.find(QUESTION, "81") == body
