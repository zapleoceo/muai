"""The staff report chat: where a message came from and who wrote it decide, not the receipt. Synthetic data only."""
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from dashboard.console.finance import scope
from dashboard.console.financier import (
    deps_io,
    event_outcome,
    event_queue,
    event_review,
    media_wait,
    owner_evidence,
    review_memory,
)
from dashboard.console.inbox import dispatch, finance_reports
from dashboard.console.studio_team import state as st
from financier_support import LEDGER_DDL, NOW, ddl, sql
from sqlalchemy import select
from test_business_outcome import (  # noqa: F401 — accounts is an autouse fixture
    CLARIFY,
    accounts,
    asked,
    old_question,
    posting,
    review,
    saved,
    seed,
    statements,
)
from test_business_reports import (
    CHAT,
    QUIET,
    REPORT,
    SENDER,
    VAGUE,
    hand_over,
    note,
    photo,
    review_events,
    triage,
)
from test_inbox_recovery import configure
from vera_shared.db.models import EventRow, ProjectMembershipRow
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.inbox import event_repo as repo
from vera_shared.inbox.clarification import KIND as QUESTION
from vera_shared.inbox.policy import SOURCE_KIND, source_identity
from vera_shared.projects.rules import OWNER_TG_ID
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
TASK = triage("task", action=True)
PRINTED = "Нужно позвонить получателю, срочно, проверьте заказ, проблема с адресом. Итого 50"
SHOP = "Чек магазина, итого 50"
REPORTS = {
    "text": note(REPORT, QUIET),
    "till_note_with_a_task_signal": note("30.000 бенз из кассы", TASK),
    "advance": note("Аванс официанту 50 из кассы"),
    "salary": note("Зарплата 50 выдана"),
    "paid_supplier": note("Оплатили поставщику 500 переводом"),
    "anomaly_signal": note("Касса 40", triage("anomaly", action=True)),
    "no_triage": note("Касса 40", {}),
    "shop_receipt": photo(SHOP),
    "words_on_the_label": photo(PRINTED, TASK, caption="Кас"),
    "owner_name_on_the_label": photo("Наклейка, получатель Дима, @shop_example, 50"),
    "unclear_part": photo("Чек, сумма сомнительно, часть неразборчива"),
    "transfer_with_both_sides": photo("Bank transfer 50, отправитель: Кафе Пример, получатель: Склад Пример"),
    "shift": photo("Отчёт о смене. Гостей 10, выручка 50", caption="Смена закрыта"),
    "bill_paid_by_transfer": photo("Гостевой счёт. Стол 5, итого 50, bank transfer"),
    "translated_receipt": photo("Чек. Перевод: лёд, итого 50"),
    "salary_caption": photo("Список, итого 50", caption="зарплата"),
    "file": ("[document] a.pdf\n--- document ---\nСрочно оплатите 50", VAGUE, {**SENDER, "media_kind": "document"}),
}
# The photo is read only for this: proof of the owner's own money, which the sender did not mention.
SHOWN = {
    "his_card": photo("Оплата картой **** 1234, итого 50"),
    "his_other_card": photo("Чек, card ending 9876, 50"),
    "his_card_in_full": photo("Чек, 4000 0000 0000 1234, итого 50"),
    "his_bank": photo("Экран приложения monobank, 50"),
    "bank_receipt": photo("Банковская квитанция, 50"),
    "no_payer": photo("Bank transfer 50, получатель: Склад Пример"),
    "unread_recipient": photo("Перевод 50. Отправитель: Кафе Пример, получатель: неразборчиво"),
    "statement": ("[document] a.pdf\n--- document ---\nВыписка, 50", VAGUE, {**SENDER, "media_kind": "document"}),
    "bought_by_him": photo("Чек, наличные 50, покупатель: Дмитрий"),
    "salary_to_him": photo("Ведомость. Зарплата 50, Дмитрий"),
    "deposit_to_him": photo("Депозит 50, Дмитрий"),
}
OWNER = {
    "tag": note("@owner_name касса 50"),
    "tag_caption": photo(SHOP, caption="@owner_name"),
    "name": note("Дима, аванс 50 выдал"),
    "role": note("50 из кассы забрал владелец"),
    "his_money": note("Закупка 50 за ваш счёт"),
    "pay_him_back": note("Верните Дмитрию 50"),
    "to_you": note("Перевели вам 50"),
}
WORK = {
    "request": note("Закажите лёд, 50"),
    "pay": note("Оплатите поставщику 500"),
    "question": note("50 из кассы можно?"),
    "problem": note("Сломалась касса, в ней 50"),
    "own_money": note("Купил лёд за свой счёт, 50"),
    "words_in_the_caption": photo(SHOP, caption=PRINTED),
    "voice": ("[voice]\n--- voice transcription ---\nНужно купить лёд", VAGUE, {**SENDER, "media_kind": "voice"}),
}


async def cards(db):
    async with db() as s:
        return [card.task_id for card in await s.scalars(select(RoomTaskRow))]


@pytest.mark.parametrize("extracted", [True, False])
@pytest.mark.parametrize("name", REPORTS)
async def test_a_staff_report_asks_nobody(sqlite_db, name, extracted):
    await seed(sqlite_db, REPORTS[name])
    await statements(recent=0)  # an unread statement does not matter: it reopens the message when it comes
    if not extracted:
        await sql(sqlite_db, "DELETE FROM event_money")
    ask = AsyncMock()
    assert await review_events(ask, 1) == (1, 0)
    ask.assert_not_awaited()
    assert (await saved())["decision"] == event_queue.NO_OPERATION and await asked() is None
    assert await cards(sqlite_db) == [] and await review() == (0, 0)


@pytest.mark.parametrize("name", OWNER)
async def test_the_owner_and_his_money_stay_a_question(sqlite_db, name):
    await seed(sqlite_db, OWNER[name])
    assert await review() == (1, 0) and await asked() == "open"


async def cards_of_the_owner(db):
    await sql(db, "INSERT INTO fin_accounts VALUES (1,'mono · Мои · 1234 / 9876 · abcdef','USD','mono:k1')")
    await sql(db, "INSERT INTO fin_accounts VALUES (2,'mono · Мама · 5555 · abcdef','USD','mono:k2')")


@pytest.mark.parametrize("extracted", [True, False])
@pytest.mark.parametrize("name", SHOWN)
async def test_the_owner_on_the_photo_stays_a_question(sqlite_db, name, extracted):
    await seed(sqlite_db, SHOWN[name])
    await cards_of_the_owner(sqlite_db)
    if not extracted:
        await sql(sqlite_db, "DELETE FROM event_money")
    assert await review() == (1, 0) and await asked() == "open"
    await finance_reports.close_reports()
    assert await asked() == "open"


@pytest.mark.parametrize("seen", ["Оплата картой **** 5555, итого 50", "Чек 1234, итого 50", "Чек, тел 0900001234, итого 50"])
async def test_other_numbers_on_the_photo_are_not_his(sqlite_db, seen):
    await seed(sqlite_db, photo(seen))
    await cards_of_the_owner(sqlite_db)
    assert await review() == (1, 0) and await asked() is None


@pytest.mark.parametrize("refs,open_", [({"mono:k1", "bybit:key"}, True), ({"mono:k1"}, False)])
async def test_compensation_to_a_confirmed_wallet_stays_a_question(sqlite_db, monkeypatch, refs, open_):
    monkeypatch.setattr(scope, "confirmed_refs", AsyncMock(return_value=refs))
    await seed(sqlite_db, photo("Bybit, компенсация 50 USDT"))
    assert await review() == (1, 0)
    assert await asked() == ("open" if open_ else None)


@pytest.mark.parametrize("parent", ["7", 7])
@pytest.mark.parametrize("text,open_", [("@owner_name можно оплатить?", True), ("Касса закрыта", False)])
async def test_a_thread_that_waits_for_the_owner_stays_a_question(sqlite_db, parent, text, open_):
    content, found, meta = photo(SHOP)
    await seed(sqlite_db, (content, found, {**meta, "msg_id": 8, "reply_to_msg_id": parent}))
    async with sqlite_db() as db:
        db.add(EventRow(id=82, source="telegram", source_event_id="82", occurred_at=NOW, content_text=text,
                        triage_status="done", metadata_={**CHAT, "sender_id": 700002, "msg_id": 7}))
    assert await review() == (1, 0)
    assert await asked() == ("open" if open_ else None)


@pytest.mark.parametrize("seen", ["Чек, источник сомнительно, 50 USD", "Чек, Synthetic Store, 900.000 VND"])
async def test_new_evidence_reviews_a_message_without_a_stored_sum(sqlite_db, seen):
    """The sum of the text or the name of the shop matches a posting that came later."""
    await seed(sqlite_db, photo(seen))
    await statements(recent=0)
    await sql(sqlite_db, "DELETE FROM event_money")
    assert await review() == (1, 0) and await asked() is None
    assert await review() == (0, 0)
    await posting(sqlite_db)
    await sql(sqlite_db, "UPDATE fin_transactions SET counterparty_raw = 'SYNTHETIC STORE'")
    ask = AsyncMock(return_value=CLARIFY)
    assert await review_events(ask, 1) == (1, 0)
    assert "possible_transaction" in ask.await_args.args[0][1]["content"] and await asked() == "open"


async def test_a_reply_to_the_owner_stays_a_question(sqlite_db):
    await seed(sqlite_db, note(REPORT, QUIET, msg_id=7, reply_to_msg_id=5))
    async with sqlite_db() as db:
        db.add(EventRow(id=82, source="telegram", source_event_id="82", occurred_at=NOW, content_text="ok",
                        triage_status="done", metadata_={**CHAT, "direction": "sent", "msg_id": 5}))
    assert await review() == (1, 0) and await asked() == "open"


@pytest.mark.parametrize("name", WORK)
async def test_a_written_request_becomes_one_card(sqlite_db, name):
    await seed(sqlite_db, WORK[name])
    assert await review() == (1, 0) and await asked() is None
    assert (await saved())["card"] == "vera-inbox-81" and await cards(sqlite_db) == ["vera-inbox-81"]
    assert (await st.find(repo.RECEIPT, "81"))["task_id"] == "vera-inbox-81"
    assert await review() == (0, 0)


async def test_a_failed_card_leaves_the_question(sqlite_db, monkeypatch):
    monkeypatch.setattr(dispatch, "submit", AsyncMock(side_effect=RuntimeError("synthetic")))
    await seed(sqlite_db, WORK["request"])
    assert await review() == (1, 0) and await asked() == "open"


async def listed(db, chat="veranda", person="veranda"):
    async with db() as s:
        for project, kind, key in ((chat, "chat", "903"), (person, "person", "700001")):
            if project:
                s.add(ProjectMembershipRow(project=project, kind=kind, key=key, source="test"))


@pytest.mark.parametrize("bound,meta,open_", [
    ({}, {}, False),
    ({}, {"sender_id": 700002}, True),
    ({}, {"sender_id": None}, True),
    ({}, {"sender_username": "example_bot"}, True),
    ({}, {"chat_kind": "private"}, True),
    ({}, {"chat_kind": None}, False),  # an older event has only the type of the chat
    ({"chat": None}, {}, True),
    ({"chat": "personal"}, {}, True),
    ({"person": None}, {}, True),
    ({"person": "personal"}, {}, True),
])
async def test_only_a_listed_person_in_a_listed_group(sqlite_db, bound, meta, open_):
    await hand_over(sqlite_db, photo(SHOP, **meta))
    await sql(sqlite_db, "DELETE FROM event_money")
    await listed(sqlite_db, **bound)
    assert await review() == (1, 0)
    assert await asked() == ("open" if open_ else None)


async def test_a_chat_named_by_an_answer_is_not_the_staff_chat(sqlite_db):
    case = photo(SHOP)
    await hand_over(sqlite_db, case)
    await sql(sqlite_db, "DELETE FROM event_money")
    await listed(sqlite_db, chat=None)
    await st.put(SOURCE_KIND, source_identity("telegram", "", {**CHAT, **case[2]}), {"project": "veranda"})
    assert await review() == (1, 0) and await asked() == "open"


@pytest.mark.parametrize("sender,open_", [(700001, False), (OWNER_TG_ID, True)])
async def test_a_guessed_intent_does_not_make_the_sender_the_owner(sqlite_db, sender, open_):
    await seed(sqlite_db, note("30.000 бенз из кассы", TASK, sender_id=sender))
    async with sqlite_db() as db:
        (await db.get(EventRow, 81)).nature = "my_intent"
        db.add(ProjectMembershipRow(project="veranda", kind="person", key=str(OWNER_TG_ID), source="test"))
    assert await review() == (1, 0)
    assert await asked() == ("open" if open_ else None)


@pytest.mark.parametrize("before", [True, False])
async def test_a_matching_operation_goes_to_the_financier(sqlite_db, before):
    await seed(sqlite_db, photo(SHOP))
    if not before:
        assert await review() == (1, 0) and await asked() is None
    await posting(sqlite_db)
    ask = AsyncMock(return_value=CLARIFY)
    assert await review_events(ask, 1) == (1, 0)
    assert "possible_transaction" in ask.await_args.args[0][1]["content"] and await asked() == "open"
    assert await review() == (0, 0)


async def test_a_linked_operation_goes_to_the_financier(sqlite_db):
    await seed(sqlite_db, photo(SHOP))
    await posting(sqlite_db, link="receipt")
    ask = AsyncMock(return_value=('{"decision":"include","reason":"Чек операции"}', {}))
    assert await review_events(ask, 1) == (1, 0)
    ask.assert_awaited_once()
    assert (await saved())["decision"] == "include"


@pytest.mark.parametrize("name", REPORTS)
async def test_the_sweep_closes_an_old_question_without_a_card(sqlite_db, name):
    await old_question(sqlite_db, REPORTS[name])
    await statements(recent=0)
    await finance_reports.close_reports()
    question = await st.find(QUESTION, "81")
    assert (question["status"], question["closed_by"]) == ("resolved", event_queue.NO_OPERATION)
    assert "answer" not in question and await cards(sqlite_db) == []


@pytest.mark.parametrize("name", OWNER)
async def test_the_sweep_keeps_a_question_about_the_owner(sqlite_db, name):
    await old_question(sqlite_db, OWNER[name])
    await finance_reports.close_reports()
    assert await asked() == "open"


async def test_the_sweep_keeps_a_question_with_a_known_operation(sqlite_db):
    await old_question(sqlite_db, photo(SHOP))
    await posting(sqlite_db)
    await finance_reports.close_reports()
    assert await asked() == "open"


@pytest.mark.parametrize("days,made", [(1, True), (8, False)])
async def test_the_sweep_makes_a_card_only_for_a_recent_request(sqlite_db, monkeypatch, days, made):
    await configure()
    await old_question(sqlite_db, WORK["request"])
    await st.put(repo.RECEIPT, "81", {"decision": "memory", "reaction": "finance", "project": "veranda",
                                      "dispatcher_reaction": "to_finance"})
    monkeypatch.setattr(event_outcome, "utc_naive_now", lambda: NOW + timedelta(days=days))
    await finance_reports.close_reports()
    await finance_reports.close_reports()
    assert await asked() == ("resolved" if made else "open")
    assert await cards(sqlite_db) == (["vera-inbox-81"] if made else [])


async def test_a_failed_card_leaves_an_old_question(sqlite_db, monkeypatch):
    monkeypatch.setattr(dispatch, "submit", AsyncMock(side_effect=RuntimeError("synthetic")))
    await configure()
    await old_question(sqlite_db, WORK["request"])
    before = await saved()
    await finance_reports.close_reports()
    assert await asked() == "open" and await saved() == before and await cards(sqlite_db) == []


@pytest.mark.parametrize("old", [False, True])
@pytest.mark.parametrize("broken", ["no_accounts", "no_table", "unavailable"])
async def test_without_a_ledger_nothing_is_closed_and_nobody_is_asked(sqlite_db, monkeypatch, old, broken):
    await (old_question if old else seed)(sqlite_db, photo(SHOP))
    before = await saved()
    with monkeypatch.context() as patch:
        if broken == "no_accounts":
            patch.setattr(scope, "confirmed_refs", AsyncMock(return_value=set()))
        elif broken == "no_table":
            await sql(sqlite_db, "DROP TABLE fin_transactions")
        else:
            patch.setattr(owner_evidence, "matched", AsyncMock(side_effect=OSError("database")))
        if old:
            await finance_reports.close_reports()
            assert await asked() == "open" and await saved() == before
        else:
            ask = AsyncMock()
            assert await review_events(ask, 1) == (0, 1)
            ask.assert_not_awaited()
            assert "decision" not in await saved() and await asked() is None
            assert (await event_queue.progress())["left"] == 1
    await ddl(sqlite_db, LEDGER_DDL[1:2])  # the statements are back, the same message is reviewed again
    if old:
        await finance_reports.close_reports()
    else:
        assert await review() == (0, 0)  # after a failure the message waits for the pause, then it is taken again
        later = utc_naive_now() + review_memory.pause(1)
        monkeypatch.setattr(event_review, "utc_naive_now", lambda: later)
        assert await review() == (1, 0)
    assert await asked() == ("resolved" if old else None)
    assert (await saved())["decision"] == event_queue.NO_OPERATION


@pytest.fixture
def clock(monkeypatch):
    def move(**ahead):
        for module in (event_outcome, event_queue):
            monkeypatch.setattr(module, "utc_naive_now", lambda: NOW + timedelta(**ahead))
    move(hours=1)
    return move


PENDING = ("[photo]", VAGUE, {**SENDER, "media_recognition": None})
FAILED = ("[photo]", VAGUE, {**SENDER, "media_recognition": "failed"})
GONE = ("[photo]", VAGUE, {**SENDER, "media_recognition": "failed", "media_permanent": True})


async def recognize(db, case):
    async with db() as s:
        event = await s.get(EventRow, 81)
        event.content_text, event.metadata_ = case[0], {**CHAT, **case[2]}


async def state_of(case, old, db):
    await (old_question if old else seed)(db, case)
    if old:
        await finance_reports.close_reports()
    else:
        assert await review() == (1, 0)
    assert await asked() == ("resolved" if old else None)
    return (await saved())["decision"]


@pytest.mark.parametrize("old", [False, True])
@pytest.mark.parametrize("case", [PENDING, FAILED])
@pytest.mark.parametrize("text,open_", [(SHOP, False), ("Чек, наличные 50, покупатель: Дмитрий", True), (None, True)])
async def test_a_photo_waits_for_its_text(sqlite_db, clock, case, old, text, open_):
    """`None`: the text names the shop of a posting that is already there."""
    assert await state_of(case, old, sqlite_db) == media_wait.WAITING
    count = await event_queue.progress()
    assert (count["waiting_recognition"], count["left"], count["waiting_owner"], count["no_operation"]) == (1, 1, 0, 0)
    assert await review() == (0, 0)
    if text is None:
        await posting(sqlite_db, amount=-7)
        await sql(sqlite_db, "UPDATE fin_transactions SET counterparty_raw = 'Synthetic Store'")
    clock(days=30)  # however long it took
    await recognize(sqlite_db, photo(text or "Чек, Synthetic Store, 900.000 VND"))
    assert await review() == (1, 0)
    assert await asked() == ("open" if open_ else "resolved" if old else None)
    assert (await saved())["decision"] == ("clarify" if open_ else event_queue.NO_OPERATION)
    assert await review() == (0, 0)


@pytest.mark.parametrize("old", [False, True])
@pytest.mark.parametrize("case", [GONE, ("[photo]", VAGUE, SENDER), ("[photo]", VAGUE, {**FAILED[2], "media_skip_reason": "x"})])
async def test_a_photo_that_cannot_be_read_is_counted(sqlite_db, clock, case, old):
    assert await state_of(case, old, sqlite_db) == media_wait.UNREAD
    count = await event_queue.progress()
    assert (count["unread_media"], count["done"], count["waiting_owner"]) == (1, 1, 0)
    assert await review() == (0, 0) and await cards(sqlite_db) == []
    await recognize(sqlite_db, photo(SHOP))  # read by a later repeat after all
    assert await review() == (1, 0) and (await saved())["decision"] == event_queue.NO_OPERATION


async def test_waiting_ends_after_a_week(sqlite_db, clock):
    assert await state_of(PENDING, False, sqlite_db) == media_wait.WAITING
    clock(days=8)
    assert await review() == (1, 0) and (await saved())["decision"] == media_wait.UNREAD
    assert await review() == (0, 0) and await asked() is None


@pytest.mark.parametrize("case", [PENDING, GONE])
async def test_an_unread_photo_with_a_posting_goes_to_the_financier(sqlite_db, clock, case):
    await seed(sqlite_db, case)
    await posting(sqlite_db)
    assert await review() == (1, 0) and await asked() == "open"


async def test_a_request_in_the_caption_does_not_wait(sqlite_db, clock):
    await seed(sqlite_db, ("[photo] нужно решение", VAGUE, PENDING[2]))
    assert await review() == (1, 0) and await cards(sqlite_db) == ["vera-inbox-81"]
    assert (await saved())["decision"] == media_wait.WAITING
    await recognize(sqlite_db, photo(SHOP, caption="нужно решение"))
    assert await review() == (1, 0) and await cards(sqlite_db) == ["vera-inbox-81"]
    assert (await saved())["decision"] == event_queue.NO_OPERATION and await asked() is None


@pytest.mark.parametrize("late", [{"hours": 2}, {"days": 30}])
async def test_a_photo_read_later_is_not_hidden_as_done(sqlite_db, monkeypatch, clock, late):
    monkeypatch.setenv("FINANCIER", "on")
    await seed(sqlite_db, PENDING)
    assert await review() == (1, 0)
    assert (await event_review.handover(81)).decided and await deps_io.inbox_count() == 1
    assert "Ждёт распознавания" in (await event_queue.event_results([81]))[81]
    clock(**late)
    await recognize(sqlite_db, photo(SHOP))
    assert not (await event_review.handover(81)).decided and await deps_io.inbox_count() == 1
    count = await event_queue.progress()
    assert (count["left"], count["done"]) == (1, 0) and await event_queue.event_results([81]) == {}
    assert await review() == (1, 0)
    count = await event_queue.progress()
    assert (count["left"], count["done"], count["waiting_recognition"]) == (0, 1, 0)
    assert await deps_io.inbox_count() == 0 and (await saved())["decision"] == event_queue.NO_OPERATION
