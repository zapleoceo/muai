"""Агент-диспетчер решает по контексту: проверяем, что он видит, и как исполняется его решение."""
from unittest.mock import AsyncMock

import pytest
from console_kit import client, console_app
from dashboard.console.inbox import dispatch, feed, worker
from dashboard.console.studio_team import state as st
from ingestor_gmail.message_parse import bulk_markers
from sqlalchemy import select
from vera_shared.db.models import EventRow
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.inbox import event_repo as repo
from vera_shared.inbox import jobs
from vera_shared.inbox.runtime_rapid import markers, rapid
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio

HEAD = "Author: @Dimondra_Ai_Bot [counterparty]\nFrom: My_Ai (@Dimondra_Ai_Bot)\nChat: My_Ai (user)\nDirection: received\n---\n"
CLOSURE = HEAD + ("✅ Разработка · Telegram · №100\n\nРезультат проверен.\n\n"
                  "Подробности в карточке\nhttps://my.zapleo.com/#task:main:vera-inbox-100")
def event(n, text, *, source="telegram", at=None, **meta):
    return EventRow(id=n, source=source, source_event_id=str(n), content_text=text, account="a",
                    project="personal",
                    occurred_at=at or utc_naive_now(), metadata_=meta, triage_status="done", importance=50,
                    triage_metadata={"needs_action": False})


async def add(db, *rows):
    async with db() as s:
        s.add_all(rows)


async def test_quote_and_bulk_markers():
    assert markers.split_quote("Заказ №9 оплачен 10 €\n> старое") == ("Заказ №9 оплачен 10 €", True)
    assert markers.split_quote("Без цитаты") == ("Без цитаты", False)
    assert bulk_markers({"list-unsubscribe": "<mailto:x>"}, []) == ["list-unsubscribe"]
    assert bulk_markers({}, ["INBOX", "CATEGORY_PROMOTIONS"]) == ["category_promotions"]
    assert bulk_markers({"from": "no-reply@bank.example"}, ["CATEGORY_UPDATES"]) == []


def _report():
    return "✅ План проверен\n\nКарточка задачи https://my.zapleo.com/#task:main:demo"


def _draft(title="Срочное личное сообщение"):
    return f"{title}\nОт кого — Тест\n\nВариант ответа\nСпасибо.\nСобеседнику ничего не отправлено."


async def test_no_echo_but_same_chat_request_reaches_office(sqlite_db, monkeypatch):
    monkeypatch.setenv("OWN_BOT_IDS", "85")
    cfg = await worker.configure(True)
    meta = {"chat_id": 85, "chat_kind": "private", "direction": "received", "author_role": "counterparty"}
    await add(sqlite_db,
              event(1, HEAD + "[messagemediawebpage] " + _report(), **meta, sender_id=85),
              event(2, HEAD + _draft(), **meta, sender_id=85),
              event(3, "Проверь план на завтра", **meta, sender_id=86))
    agent = AsyncMock(return_value={"route": "ops"})
    await st.put("inbox", "config", {**cfg, "fast_dispatch": True})
    for ident in ("1", "2", "3"):
        await rapid.process_event(await st.put(jobs.INPUT, ident, {"fence": "test"}), agent=agent)
    assert [call.args[0]["id"] for call in agent.await_args_list] == [3]
    receipts = {r["id"]: r for r in await st.rows(repo.RECEIPT)}
    for ident in ("1", "2"):
        assert receipts[ident]["decision"] == "memory"
        assert not receipts[ident]["task_id"]
    assert receipts["3"]["task_id"] == "vera-inbox-3"
    async with sqlite_db() as db:
        assert list(await db.scalars(select(RoomTaskRow.task_id))) == ["vera-inbox-3"]
    assert {item["id"] for item in (await feed.inbox("", "", "", ""))["items"]} == {"1", "2", "3"}


async def test_own_service_notice_requires_sender_and_complete_template(monkeypatch):
    monkeypatch.setenv("OWN_BOT_USERNAMES", "demo_notice_bot")
    meta = {"sender_username": "@Demo_Notice_Bot", "chat_id": 85}
    plain = ("✅ Тест · Карточка https://my.zapleo.com/#task:main:demo\n\nВсё готово.\n\n"
             "Исполнитель — Тест\nВремя начала не записано\nНет данных об учтённых затратах по задаче.")
    linked = ("✅ Тест · №10\n\nВсё готово.\n\nИсполнитель — Тест\nНачало работы — 10:00\n"
              "До закрытия прошло 00:01:00\nЗатраты по отчёту исполнителя — 1 USD")
    for body in ("✅ План проверен\n\n№64677", "✅ План проверен\n\n№64677 · Исходное сообщение",
                 "Вопрос Офиса №3 · Календарь\n\nВыбрать дату?\n\n№123",
                 _report(), "✅ План проверен\n\nКарточка задачи · Исходное сообщение", plain, linked, _draft(), _draft("Ответ на твой вопрос")):
        row = {"source": "telegram", "content": body, "meta": meta}
        assert markers.own_service_notice(row)
        assert not markers.own_service_notice({**row, "source": "gmail"})
        assert not markers.own_service_notice({**row, "meta": {"chat_id": 85, "sender_id": 86}})
        assert not markers.own_service_notice({**row, "meta": {**meta, "direction": "sent"}})
        assert not markers.own_service_notice({**row, "content": body + "\nПроверь это заново"})
    for text in ("Срочное личное сообщение", "Проверь план", CLOSURE):
        assert not markers.own_service_notice({"source": "telegram", "content": text, "meta": meta})


WAITING = ("[messagemediawebpage] Никто не берёт задачи Офиса: 2\n\n• Финансы: подключить кошелёк (ждёт 7 ч)\n\n"
           "Что можно сделать: откройте Claude или Codex и подключите к Офису.")


def test_the_owner_writing_to_our_bot_is_not_a_notice(monkeypatch):
    monkeypatch.setenv("OWN_BOT_IDS", "200")
    meta = {"sender_id": 200, "chat_id": 200, "chat_kind": "private", "direction": "received"}
    row = {"source": "telegram", "content": WAITING, "meta": meta}
    assert markers.own_service_notice(row)
    for missing in ("direction", "chat_kind", "chat_id"):  # неполная запись ничего не доказывает
        assert not markers.own_service_notice({**row, "meta": {k: v for k, v in meta.items() if k != missing}})
    for override in ({"sender_id": 7, "direction": "sent"}, {"author_role": "self"}, {"from_me": True},
                     {"sender_id": 201, "chat_id": 201}, {"chat_kind": "group"}, {"chat_id": -100200}):
        assert not markers.own_service_notice({**row, "meta": {**meta, **override}})


RAW = ("пишите ivan.petrov@example.com, +7 916 123-45-67, IBAN DE89370400440532013000, "
       "оплата по QR https://pay.example/qr?id=9", "Полный текст письма: «Переведите 50 000 руб на карту 4111 1111 1111 1111»")


async def test_owner_rules_are_editable_at_runtime(sqlite_db, monkeypatch):
    monkeypatch.setenv("INBOX_OWNER_RULES", "из окружения")
    assert await dispatch.owner_rules() == "из окружения"
    await dispatch.set_owner_rules("  Новое правило  ")
    assert await dispatch.owner_rules() == "Новое правило"


@pytest.mark.parametrize("body", [
    "[messagemediawebpage] Уточнение по входящему №629230 · voice · 20.12.2026 15:49 UTC\n"
    "https://my.zapleo.com/#inbox:629230\n\nЧто именно требуется?\n\n"
    "Ответьте текстом на это сообщение. Я продолжу разбор исходного обращения.",
    "Ответ записан. Продолжаю разбор исходного обращения.",
    "Вопрос Офиса №10 · Покупка\n\nОдобрить?\n\nhttps://my.zapleo.com/#task:main:demo",
    "Gmail\nПросьба перенести встречу.\nПереносим?\n\nПисьмо в Gmail — https://mail.google.com/\n"
    "Вопрос в Пульте — https://my.zapleo.com/#inbox:11\nОтветьте на это сообщение.",
])
async def test_own_question_and_confirmation_are_not_fresh_requests(body):
    meta = {"sender_username": markers.DEFAULT_BOT, "direction": "received", "chat_kind": "private"}
    row = {"source": "telegram", "content": body, "meta": meta}
    assert markers.own_service_notice(row)
    for override in ({"sender_username": "other"}, {"direction": "sent"}, {"chat_kind": "group"}, {"from_me": True}):
        assert not markers.own_service_notice({**row, "meta": {**meta, **override}})
    assert not markers.own_service_notice({**row, "content": body + "\nНовая просьба"})


async def test_rules_write_is_behind_console_auth_and_same_origin(sqlite_db):
    """PUT /rules закрыт тем же входом владельца и той же проверкой источника, что и прочие записи пульта."""
    url = "/console/api/inbox/rules"
    async with client(console_app(), signed_in=False) as anon:
        assert (await anon.put(url, json={"text": "чужое"})).status_code == 401
        assert (await anon.get(url)).status_code == 401
    async with client(console_app()) as owner:
        foreign = await owner.put(url, json={"text": "с чужого сайта"}, headers={"origin": "https://evil.example"})
        assert foreign.status_code == 403
        assert (await owner.put(url, json={"text": "x" * 2001})).status_code == 422
    assert await dispatch.owner_rules() == dispatch.DEFAULT_RULES
    async with client(console_app()) as owner:
        assert (await owner.put(url, json={"text": " Новое правило "})).json() == {"text": "Новое правило"}
        assert (await owner.get(url)).json() == {"text": "Новое правило"}
    assert await dispatch.owner_rules() == "Новое правило"
