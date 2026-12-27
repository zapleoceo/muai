"""A finance question about a business message needs an operation, the owner or his own money. Synthetic data only."""
import json
from datetime import UTC, timedelta
from unittest.mock import AsyncMock

import pytest
from dashboard.console.finance import scope
from dashboard.console.financier import deps, event_outcome, event_queue, event_review
from dashboard.console.inbox import dispatch, finance_reports
from dashboard.console.studio_team import state as st
from financier_support import NOW, REFS, TODAY, sql
from sqlalchemy import select
from test_business_reports import (
    CHAT,
    QUIET,
    SENDER,
    VAGUE,
    bind,
    hand_over,
    triage,
)
from test_business_reports import photo as staff_photo
from test_financier_events import CTX
from test_inbox_recovery import configure
from vera_shared.db.models import EventRow
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.inbox import event_repo as repo
from vera_shared.inbox import jobs
from vera_shared.inbox.clarification import KIND as QUESTION

pytestmark = pytest.mark.asyncio
ASKED = "Какую сумму учесть?"
STRANGER = {**SENDER, "sender_id": 700002}  # not listed for the project, so the careful path decides
CLARIFY = (f'{{"decision":"clarify","reason":"{ASKED}"}}', {})


def photo(*args, **meta):
    return staff_photo(*args, **{"sender_id": 700002, **meta})


PLAIN = photo("Чек магазина, итого 50")  # not a report by its wording, and nothing to ask about
# The project's own bill. A request word on it keeps it out of the first layer.
BUSINESS = photo("Гостевой счёт, стол 5, итого 50, проверьте заказ")
SILENT = {
    "photo": PLAIN,
    "request_on_the_photo": photo("Нужно заказать лёд, итого 50"),
    "payment_on_the_photo": photo("Оплачено картой, банк, получатель, итого 50"),
    "transfer_on_the_bill": photo("Bank transfer 50"),
    "handle_on_the_bill": photo("Итого 50, @bar_example"),
}
ASK = {
    "tag": ("@owner_name касса 50?", QUIET, {}),
    "name": ("Дима, касса 50?", QUIET, {}),
    "owner_wrote": ("Касса 50?", QUIET, {"author_role": "self"}),
    "pay_supplier": ("Надо оплатить поставщику 500", triage("news", action=True), {}),
    "pay_supplier_quiet": ("Нужно оплатить поставщику 500", QUIET, {}),
    "pay_supplier_task": ("Нужно оплатить поставщику 500", triage("task", action=True), {}),
    "transfer_request": ("Надо перевести поставщику 500", VAGUE, {}),
    "bank": ("Поставщик дал новый номер счёта, 500", QUIET, {}),
    "pay_caption": photo("Итого 50", caption="к оплате"),
    "salary": photo("Зарплата 50"),
    "transfer": ("Перевод 50 отправлен", QUIET, {}),
    "problem": ("Сломалась касса, в ней 50", QUIET, {}),
    "anomaly": photo("Чек, итого 50", triage("anomaly")),
    "question_signal": photo("Чек, итого 50", triage("question")),
    "compensation": photo("Чек, итого 50", caption="компенсация"),
    "refund": photo(found={"needs_action": True, "signals": [{"type": "news", "summary": "Возврат 50"}]}),
    "unclear_photo": photo("Чек, часть неразборчива, итого 50"),
    # The shape of a real case: request and problem words on the photo, unclear parts, a task, no operation.
    "unclear_task": photo("Нужно проверить, проблема с кассой, часть неразборчива, итого 50", triage("task", action=True)),
    "empty_photo": photo(""),
    "failed_photo": photo("Чек, итого 50", media_recognition="failed"),
    "unknown_photo": photo("Чек, итого 50", media_recognition=None),
    "unread_photo": ("[photo]", VAGUE, STRANGER),
    "unread_file": ("[document] счёт", VAGUE, {**STRANGER, "media_kind": "document"}),
    "mail": ("Касса 50?", QUIET, {}),
}
WORK = {
    "task": ("Касса 50, заказать лёд", triage("task", action=True), {}),
    "request": ("Нужно 50 на продукты", QUIET, {}),
    "request_without_known_words": ("Закажите лёд, 50", triage("news", action=True), {}),
    "request_caption": photo("Итого 50", caption="прошу проверить"),
    "problem_on_the_photo": photo("Список проблем, итого 50"),
    "mixed_photo": photo("Нужно проверить, проблема с кассой, итого 50", triage("task", action=True)),
}


@pytest.fixture(autouse=True)
def accounts(monkeypatch):
    monkeypatch.setattr(scope, "confirmed_refs", AsyncMock(return_value=REFS))
    monkeypatch.setattr(event_outcome, "utc_naive_now", lambda: NOW + timedelta(hours=1))


def seconds(**ago):
    return int((NOW - timedelta(**ago)).replace(tzinfo=UTC).timestamp())


async def statements(**over):
    """The statement of the only account, read from thirty days ago until an hour ago."""
    account = {"active": True, "cursor": seconds(days=30) - 1, "recent": seconds(hours=1)}
    doc = {"since": seconds(days=30), "accounts": {"k1": account}}
    account.update({key: value for key, value in over.items() if key != "since"})
    await st.put("finance_mono", "self", {**doc, **({"since": over["since"]} if "since" in over else {})})


async def review(reply=CLARIFY):
    return await event_review.review_events(CTX, AsyncMock(return_value=reply), 1)


async def seed(db, case=PLAIN, **over):
    await configure()
    await statements()
    await hand_over(db, case, **over)
    await bind(db)
    await st.put(repo.RECEIPT, "81", {"decision": "memory", "reaction": "finance", "project": "veranda",
                                      "dispatcher_reaction": "to_finance"})


async def posting(db, amount=-50, at=NOW, link=None):
    await sql(db, "INSERT INTO fin_accounts VALUES (1,'Mine','USD','mono:k1')")
    await sql(db, "INSERT INTO fin_transactions VALUES (1,1,'statement',:at,:day,:amount,'USD','shop',NULL)",
              {"at": at, "day": TODAY, "amount": amount})
    if link:
        await sql(db, f"INSERT INTO fin_tx_links VALUES (1,81,'{link}',1,'owner')")


async def saved():
    return await st.find(event_queue.KIND, "81")


async def asked():
    question = await st.find(QUESTION, "81")
    return question["status"] if question else None


@pytest.mark.parametrize("name", SILENT)
async def test_no_operation_no_question(sqlite_db, monkeypatch, name):
    monkeypatch.setenv("FINANCIER", "on")
    await seed(sqlite_db, SILENT[name])
    assert await review() == (1, 0)
    body = await saved()
    assert (body["decision"], body["reason"], body["unasked"]) == (event_queue.NO_OPERATION, event_outcome.REASON, ASKED)
    assert await asked() is None and event_outcome.REASON in (await event_queue.event_results([81]))[81]
    count = await event_queue.progress()
    assert (count["no_operation"], count["waiting_owner"], count["done"]) == (1, 0, 1)
    assert await review() == (0, 0)


async def test_no_sum_at_all_asks_nothing(sqlite_db):
    await seed(sqlite_db, BUSINESS)
    await sql(sqlite_db, "DELETE FROM event_money")
    ask = AsyncMock()
    assert await event_review.review_events(CTX, ask, 1) == (1, 0)
    ask.assert_not_awaited()
    assert (await saved())["decision"] == event_queue.NO_OPERATION and await asked() is None


@pytest.mark.parametrize("name", ASK)
async def test_question_about_the_owner_is_kept(sqlite_db, name):
    await seed(sqlite_db, ASK[name], source="gmail" if name == "mail" else "telegram")
    assert await review() == (1, 0)
    assert (await saved())["decision"] == "clarify" and await asked() == "open"


@pytest.mark.parametrize("reply_to,own", [
    ("message", {"reply_to_msg_id": 7}), ("owner", {"msg_id": 5}),
    ("message", {"reply_to_msg_id": "7"}), ("owner", {"msg_id": "5"}),
])
async def test_question_in_a_thread_with_the_owner_is_kept(sqlite_db, reply_to, own):
    content, found, meta = PLAIN
    await seed(sqlite_db, (content, found, {**meta, "msg_id": 7, "reply_to_msg_id": 5}))
    async with sqlite_db() as db:
        db.add(EventRow(id=82, source="telegram", source_event_id="82", occurred_at=NOW + timedelta(hours=1),
                        content_text="ok", triage_status="done", metadata_={**CHAT, "direction": "sent", **own}))
    assert await review() == (1, 0) and await asked() == "open"


@pytest.mark.parametrize("posted,open_", [
    ({}, True), ({"at": NOW - timedelta(days=2)}, True), ({"link": "receipt_candidate", "amount": -7}, True),
    ({"amount": -51}, False), ({"at": NOW + timedelta(days=9)}, False),
    ({"link": "receipt_rejected", "amount": -7}, False),
])
async def test_candidate_operation_keeps_the_question(sqlite_db, posted, open_):
    await seed(sqlite_db)
    await posting(sqlite_db, **posted)
    assert await review() == (1, 0)
    assert await asked() == ("open" if open_ else None)


@pytest.mark.parametrize("refs", [set(), RuntimeError("unavailable")])
async def test_unknown_accounts_keep_the_question(sqlite_db, monkeypatch, refs):
    fake = AsyncMock(side_effect=refs) if isinstance(refs, Exception) else AsyncMock(return_value=refs)
    monkeypatch.setattr(scope, "confirmed_refs", fake)
    await seed(sqlite_db)
    assert await review() == (1, 0) and await asked() == "open"


@pytest.mark.parametrize("over", [
    {"recent": seconds(days=2)}, {"recent": 0}, {"cursor": seconds(days=1)}, {"since": seconds(days=1)},
])
async def test_partial_statements_keep_the_question(sqlite_db, over):
    await seed(sqlite_db)
    await statements(**over)
    assert await review() == (1, 0) and await asked() == "open"
    await finance_reports.close_reports()
    assert await asked() == "open"
    await statements()  # read in full later, and still nothing there
    await finance_reports.close_reports()
    assert await asked() == "resolved"


async def without_sums(db, case=BUSINESS):
    await seed(db, case)
    await sql(db, "DELETE FROM event_money")


@pytest.mark.parametrize("extracted", [False, True])
async def test_unread_exchange_matters_only_for_a_message_with_a_sum(sqlite_db, monkeypatch, extracted):
    monkeypatch.setattr(scope, "confirmed_refs", AsyncMock(return_value=REFS | {"bybit:key"}))
    await (seed if extracted else without_sums)(sqlite_db, BUSINESS)
    assert await review() == (1, 0)
    assert await asked() == ("open" if extracted else None)


@pytest.mark.parametrize("case", [
    photo("Чек, итого 50 USD"), photo("Чек, итого 500.000₫"), photo("Итого 50", caption="$50"),
    photo("Итого 200k VND"), *((text, VAGUE, {}) for text in (
        "Продукты 50 долларов", "Продукты 500 рублей", "Продукты 300 тыс донгов", "Продукты 1,5 млн vnđ")),
])
async def test_a_sum_nobody_extracted_keeps_the_question(sqlite_db, case):
    await without_sums(sqlite_db, case)
    assert await review() == (1, 0) and await asked() == "open"


@pytest.mark.parametrize("case", [
    *((text, VAGUE, {}) for text in (
        "из кассы 20000", "купил продукты 320 тысяч", "я купил за свой счёт", "наличными 50", "расход 50",
        "чек итого 50", "20k наличными", "купили лёд 300 tr", "потратил на продукты двести", "расход пять тысяч",
        "Гостей 10. Долг 500", "bought ice 300", "cash 20k", "mua đá 300", "tiền mặt 50", "chi phí hai trăm")),
    PLAIN, photo("Receipt, coffee"), photo("Гостевой счёт, стол 5, проверьте заказ", caption="расход 50"),
    ("[document] a.pdf\n--- document ---\nНакладная, лёд", VAGUE, {**STRANGER, "media_kind": "document"}),
    photo("Гостевой счёт, стол 5, неразборчиво"), photo("", media_recognition="failed"),
])
async def test_a_sum_without_a_currency_keeps_the_question(sqlite_db, case):
    await without_sums(sqlite_db, case)
    assert await review() == (1, 0) and await asked() == "open"


@pytest.mark.parametrize("case", [
    *((text, VAGUE, {}) for text in (
        "Сегодня был концерт", "Заказ не оплачен", "Заказ 7 не оплачен",
        "Гостей 10, стол 5, начало 18:30, телефон 0901234567, 12.05.2026", "Купили лёд 5 кг, гостей 10",
        "Чек на стол 5 закрыт в 18:30")),
    photo("Зал, гостей 10"), BUSINESS,
])
async def test_other_numbers_ask_nothing(sqlite_db, case):
    await without_sums(sqlite_db, case)
    assert await review() == (1, 0) and await asked() is None
    assert (await saved())["decision"] == event_queue.NO_OPERATION


@pytest.mark.parametrize("case", [
    ("я купил за свой счёт", QUIET, {}), photo("Гостевой счёт, стол 5", QUIET, caption="за свой счёт")])
async def test_own_money_is_never_an_ordinary_report(sqlite_db, case):
    await without_sums(sqlite_db, case)
    assert await review() == (1, 0) and await asked() == "open"


async def test_no_sum_without_known_accounts_keeps_the_question(sqlite_db, monkeypatch):
    monkeypatch.setattr(scope, "confirmed_refs", AsyncMock(return_value=set()))
    await without_sums(sqlite_db)
    assert await review() == (1, 0) and await asked() == "open"


async def test_a_guessed_or_personal_project_keeps_the_question(sqlite_db):
    await hand_over(sqlite_db, PLAIN)
    assert await review() == (1, 0) and await asked() == "open"


@pytest.mark.parametrize("name", WORK)
async def test_hidden_work_gets_a_project_card(sqlite_db, name):
    await seed(sqlite_db, WORK[name])
    assert await review() == (1, 0)
    assert (await saved())["decision"] == event_queue.NO_OPERATION and await asked() is None
    receipt = await st.find(repo.RECEIPT, "81")
    assert (receipt["decision"], receipt["task_id"], receipt["dispatcher_reaction"]) == (
        "action", "vera-inbox-81", "assign")
    async with sqlite_db() as db:
        card, = await db.scalars(select(RoomTaskRow))
        assert (card.task_id, card.project) == ("vera-inbox-81", "Veranda")


@pytest.mark.parametrize("name", ["submit", "save_decision"])
async def test_failed_card_returns_the_question(sqlite_db, monkeypatch, name):
    monkeypatch.setattr(dispatch, name, AsyncMock(side_effect=RuntimeError("synthetic")))
    await seed(sqlite_db, WORK["request"])
    assert await review() == (1, 0) and await asked() == "open"
    assert (await saved())["decision"] == "clarify"
    assert not (await st.find(repo.RECEIPT, "81")).get("task_id")


async def test_an_old_request_keeps_the_question_and_makes_no_card(sqlite_db, monkeypatch):
    monkeypatch.setattr(event_outcome, "utc_naive_now", lambda: NOW + timedelta(days=8))
    await seed(sqlite_db, WORK["request"])
    await statements(recent=seconds(days=-8))
    assert await review() == (1, 0) and await asked() == "open"
    async with sqlite_db() as db:
        assert not list(await db.scalars(select(RoomTaskRow)))


@pytest.mark.parametrize("case", [PLAIN, WORK["mixed_photo"]])
@pytest.mark.parametrize("decision", ["clarify", "include"])
async def test_late_statement_reviews_the_message_again(sqlite_db, case, decision):
    await seed(sqlite_db, case)
    assert await review() == (1, 0) and await asked() is None
    assert await review() == (0, 0)
    await posting(sqlite_db)  # a statement line, nobody linked it to the message
    ask = AsyncMock(return_value=(json.dumps({"decision": decision, "reason": ASKED}), {}))
    assert await event_review.review_events(CTX, ask, 1) == (1, 0)
    assert "possible_transaction" in ask.await_args.args[0][1]["content"]
    assert ((await saved())["decision"], (await saved())["operation"]) == (decision, 1)
    assert await asked() == ("open" if decision == "clarify" else None)
    assert await review() == (0, 0)
    async with sqlite_db() as db:
        assert len(list(await db.scalars(select(RoomTaskRow)))) == (case is not PLAIN)


async def test_another_late_statement_changes_nothing(sqlite_db):
    await seed(sqlite_db)
    assert await review() == (1, 0)
    await posting(sqlite_db, at=NOW + timedelta(days=9))
    assert await review() == (0, 0) and "operation" not in await saved()


async def test_operation_after_the_message_is_matched(sqlite_db):
    await seed(sqlite_db)
    assert await review() == (1, 0) and await asked() is None
    assert [e["event_id"] for e in await deps.money_near(-50, "USD", NOW)] == [81]  # still a possible receipt
    await posting(sqlite_db, link="receipt")
    assert await review(('{"decision":"include","reason":"Чек операции"}', {})) == (1, 0)
    assert ((await saved())["decision"], (await saved())["tx_id"]) == ("include", 1)


async def old_question(db, case=PLAIN):
    """Asked before this rule: the project was not confirmed yet."""
    await statements()
    await hand_over(db, case)
    assert await review() == (1, 0) and await asked() == "open"
    await bind(db)


async def test_old_question_is_closed_and_a_late_operation_asks_again(sqlite_db):
    await old_question(sqlite_db)
    await finance_reports.close_reports()
    question = await st.find(QUESTION, "81")
    assert (question["status"], question["closed_by"]) == ("resolved", event_queue.NO_OPERATION)
    assert "answer" not in question and (await saved())["unasked"] == ASKED
    count = await event_queue.progress()
    assert (count["closed_no_operation"], count["closed_reports"]) == (1, 0)
    await finance_reports.close_reports()
    assert await st.find(QUESTION, "81") == question
    await posting(sqlite_db, link="receipt")
    assert await review() == (1, 0) and await asked() == "open"


@pytest.mark.parametrize("case", [*WORK.values(), *(ASK[k] for k in ("tag", "salary", "unread_photo"))])
async def test_old_question_about_work_or_the_owner_stays(sqlite_db, case):
    await old_question(sqlite_db, case)
    await finance_reports.close_reports()
    assert await asked() == "open" and not await st.find(jobs.INPUT, "81")
