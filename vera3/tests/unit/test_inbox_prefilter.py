"""Предфильтр до классификации: только свои уведомления и явные рассылки."""
import json

import pytest
from dashboard.console.inbox import dispatch, prefilter, repo, service, worker
from dashboard.console.studio_team import state as st
from ingestor_gmail.message_parse import bulk_markers
from vera_shared.db.models import EventRow
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio


def row(source="telegram", **meta):
    return {"source": source, "meta": meta}


def event(n, *, source="telegram", meta=None, text=None):
    return EventRow(id=n, source=source, source_event_id=str(n), content_text=text or f"msg {n}",
                    occurred_at=utc_naive_now(), metadata_=meta, triage_status="done", importance=50,
                    triage_metadata={"topics": ["дом"], "needs_action": True})


HEAD = "Author: @Dimondra_Ai_Bot [counterparty]\nFrom: My_Ai (@Dimondra_Ai_Bot)\nChat: My_Ai (user)\nDirection: received\n---\n"
CLOSURE = HEAD + ("[messagemediawebpage] ✅ Разработка · Telegram · №100\n\nСверен сигнал. Результат проверен.\n\n"
                  "Исполнитель — pm\nПодробности в карточке\nhttps://my.zapleo.com/#task:main:vera-inbox-100")
MONITOR = HEAD + "⚠️ Vera 3 monitor%0ADisk reaches 92% in ~0 days at current growth."
BOT = {"sender_username": "Dimondra_Ai_Bot", "sender_id": 85, "direction": "received", "chat_id": 85}


def full(n=1, source="telegram", content="", at=None, receipt=None, **meta):
    return {"id": n, "source": source, "account": "a", "meta": meta, "content": content, "at": at or utc_naive_now(),
            "receipt": receipt, "project": None, "triage": None}


async def test_own_closure_notice_is_noise_but_other_bot_messages_pass(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_USERNAME", "Dimondra_Ai_Bot")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "85:secret")
    assert prefilter.reason(full(1, content=CLOSURE, **BOT))
    assert prefilter.reason(full(2, content=CLOSURE, sender_id=85))
    # Негативные случаи: монитор, вопрос Офиса и ответ того же бота не отсекаются.
    assert prefilter.reason(full(3, content=MONITOR, **BOT)) is None
    assert prefilter.reason(full(4, content=HEAD + "Вопрос Офиса №7: уточните срок", **BOT)) is None
    assert prefilter.reason(full(5, content=HEAD + "✅ Принято", **BOT)) is None
    monkeypatch.setenv("OWN_BOT_USERNAMES", "My_Ai_Bot")
    assert prefilter.reason(full(6, content=CLOSURE, sender_username="my_ai_bot"))
    assert prefilter.reason(full(7, content=CLOSURE, sender_username="alice", sender_id=1)) is None


def test_bulk_headers_and_categories():
    assert bulk_markers({"list-unsubscribe": "<mailto:x>"}, []) == ["list-unsubscribe"]
    assert bulk_markers({"precedence": "Bulk"}, None) == ["precedence"]
    assert bulk_markers({}, ["INBOX", "CATEGORY_PROMOTIONS"]) == ["category_promotions"]
    assert bulk_markers({"from": "no-reply@bank.example"}, ["INBOX", "CATEGORY_UPDATES"]) == []
    assert prefilter.reason(row("gmail", bulk=["list-id"], subject="Скидки недели", ))
    assert prefilter.reason(full(8, "gmail", content="---\nСкидка 20% только сегодня", bulk=["list-id"]))


async def test_bank_and_delivery_notices_pass():
    bank = row("gmail", **{"from": "no-reply@bank.example", "subject": "Платёж 500 руб. выполнен"})
    delivery = row("telegram", sender_username="cdek_bot", chat_type="user")
    assert prefilter.reason(bank) is None
    assert prefilter.reason(delivery) is None
    assert prefilter.reason(row("gmail", bulk=[])) is None


async def test_worker_marks_noise_without_llm(sqlite_db, monkeypatch):
    async with sqlite_db() as s:
        s.add_all([event(1, meta={"sender_username": "Dimondra_Ai_Bot"}, text=CLOSURE),
                   event(2, source="gmail", meta={"bulk": ["list-id"]}),
                   event(3, source="gmail", meta={"from": "no-reply@bank.example"}),
                   event(4, meta={"sender_username": "cdek_bot"})])
    asked = []

    async def ask(**kw):
        ids = [r["id"] for r in json.loads(kw["messages"][1]["content"])["inputs"]]
        asked.extend(ids)
        return json.dumps({"items": [{"id": i, "route": "memory"} for i in ids]}), {}

    monkeypatch.setattr(dispatch, "chat_async", ask)
    await worker.configure(True)
    await worker.tick()
    for ident in ("1", "2"):
        assert (await st.find(repo.RECEIPT, ident))["decision"] == "noise"
    assert sorted(asked) == [3, 4]


def test_confidence_is_validated():
    assert dispatch.uncertain({"confidence": 30})
    assert not dispatch.uncertain({"confidence": 80})
    assert not dispatch.uncertain({"confidence": 60.0})
    for bad in ({}, {"confidence": None}, {"confidence": True}, {"confidence": "90"}, {"confidence": 101},
                {"confidence": -1}, {"confidence": 80.5}, {"confidence": float("nan")}):
        assert dispatch.uncertain(bad), bad


async def test_ambiguous_action_goes_to_manual_review(sqlite_db, monkeypatch):
    saved, opened = [], []

    async def decide(rows, job=None):
        return {r["id"]: {"id": r["id"], "route": "tech", "confidence": 25} for r in rows}

    async def save(ident, decision, reason, task_id=None, **facts):
        saved.append((ident, decision, reason))

    async def enqueue(*a, **k):
        opened.append(a)
        return {"task_id": "x"}

    monkeypatch.setattr(dispatch, "decide", decide)
    monkeypatch.setattr(dispatch, "save_decision", save)
    monkeypatch.setattr(dispatch, "enqueue", enqueue)
    await dispatch.process([{"id": 7, "source": "telegram", "account": "a", "meta": {"chat_id": 1}}])
    assert not opened and saved == [(7, "memory", "На ручной разбор · низкая уверенность диспетчера")]


async def test_missing_confidence_is_manual_but_verified_continuation_is_not(monkeypatch):
    saved, opened = [], []

    async def decide(rows, job=None):
        return {1: {"id": 1, "route": "tech"}, 2: {"id": 2, "route": "tech", "confidence": "high"},
                3: {"id": 3, "route": "tech", "linked": "vera-inbox-5", "verified": True}}

    async def save(ident, decision, reason, task_id=None, **facts):
        saved.append((ident, decision))

    async def enqueue(ident, *a, **k):
        opened.append(ident)
        return {"task_id": "x"}

    monkeypatch.setattr(dispatch, "decide", decide)
    monkeypatch.setattr(dispatch, "save_decision", save)
    monkeypatch.setattr(dispatch, "enqueue", enqueue)
    rows = [{"id": n, "source": "telegram", "account": "a", "meta": {"chat_id": 1}} for n in (1, 2, 3)]
    await dispatch.process(rows)
    assert saved == [(1, "memory"), (2, "memory")] and opened == [3]


def test_follow_up_joins_open_card():
    payload = {"inputs": [{"id": 10, "channel": "telegram", "reply_to": 5, "dialog": 0},
                          {"id": 11, "channel": "gmail", "reply_to": None, "dialog": 1},
                          {"id": 12, "channel": "telegram", "reply_to": None, "dialog": 0}],
               "previous": [{"id": 5, "dialog": 0, "summary": ""}, {"id": 6, "dialog": 1, "summary": ""}],
               "office": {"vera-inbox-5": "t"}}
    links = {5: "vera-inbox-5", 6: "vera-inbox-5"}
    assert dispatch._open_thread_card(payload, links, 10) == "vera-inbox-5"
    assert dispatch._open_thread_card(payload, links, 11) == "vera-inbox-5"
    assert dispatch._open_thread_card(payload, links, 12) is None
    assert dispatch._open_thread_card(payload, {5: "closed-card"}, 10) is None


def test_gmail_thread_cases_are_not_merged_blindly():
    payload = {"inputs": [{"id": 20, "channel": "gmail", "reply_to": None, "dialog": 0, "refs": ["222"]},
                          {"id": 21, "channel": "gmail", "reply_to": None, "dialog": 0, "refs": ["111"]},
                          {"id": 22, "channel": "gmail", "reply_to": None, "dialog": 0, "refs": []}],
               "previous": [{"id": 6, "dialog": 0, "summary": "", "refs": ["111"]}],
               "office": {"vera-inbox-6": "t"}}
    links = {6: "vera-inbox-6"}
    assert dispatch._open_thread_card(payload, links, 20) is None  # другой заказ в том же треде
    assert dispatch._open_thread_card(payload, links, 21) == "vera-inbox-6"
    assert dispatch._open_thread_card(payload, links, 22) == "vera-inbox-6"


RECEIPT = ("From: shop@pay.example\nSubject: Чек по заказу 4711\n---\n"
           "Оплата заказа №4711 на сумму 1 500 руб. прошла успешно. Отписаться: <https://x.example/u>")


def mail(n, text, subject, **meta):
    return full(n, "gmail", content="---\n" + text, subject=subject, thread_id="T1", **meta)


async def test_receipt_with_bulk_headers_is_linked_not_dropped(monkeypatch):
    receipt = mail(30, "Оплата заказа №4711 на сумму 1 500 руб. прошла успешно", "Чек по заказу 4711",
                   bulk=["list-unsubscribe"])
    assert prefilter.reason(receipt) is None and prefilter.service_held(receipt)
    prior = full(5, "gmail", content="---\nСчёт на заказ №4711, 1 500 руб.", subject="Заказ 4711",
                 thread_id="T1", at=utc_naive_now().replace(year=2020), receipt={"task_id": "vera-inbox-5"})
    posted = []

    async def neighbours(rows, days=7):
        return [prior]

    async def refs(ids):
        return {}

    async def outstanding(keys=None):
        return {"vera-inbox-5": "t"}

    async def post(**kw):
        posted.append(kw["task_id"])

    monkeypatch.setattr(repo, "neighbours", neighbours)
    monkeypatch.setattr(repo, "obligation_refs", refs)
    monkeypatch.setattr(repo, "outstanding", outstanding)
    monkeypatch.setattr(service, "post_message", post)
    monkeypatch.setattr(service, "office_room", lambda: "main")
    result = await service.reconcile(receipt, set())
    assert result["decision"] == "action" and result["task_id"] == "vera-inbox-5" and posted == ["vera-inbox-5"]
    assert "номер заказа" in result["reason"]


async def test_two_cases_in_one_thread_and_no_card_become_facts(monkeypatch):
    other = mail(31, "Оплата заказа №9000 на сумму 700 руб. прошла", "Re: заказ", bulk=["list-id"])
    prior = full(5, "gmail", content="---\nСчёт на заказ №4711, 1 500 руб.", subject="Заказ 4711",
                 thread_id="T1", at=utc_naive_now().replace(year=2020), receipt={"task_id": "vera-inbox-5"})

    async def neighbours(rows, days=7):
        return [prior]

    async def refs(ids):
        return {}

    async def outstanding(keys=None):
        return {"vera-inbox-5": "t"}

    monkeypatch.setattr(repo, "neighbours", neighbours)
    monkeypatch.setattr(repo, "obligation_refs", refs)
    monkeypatch.setattr(repo, "outstanding", outstanding)
    result = await service.reconcile(other, set())
    assert result["decision"] == "memory" and "task_id" not in result
    assert prefilter.reason(other) is None


async def test_user_reply_to_closure_notice_goes_to_card(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_USERNAME", "Dimondra_Ai_Bot")
    reply = full(40, content="---\nА почему так долго?", sender_username="dima_user", sender_id=7,
                 reply_to_msg_id=900, chat_id=85)
    assert prefilter.reason(reply) is None
    payload = {"inputs": [{"id": 40, "channel": "telegram", "reply_to": 39, "dialog": 0}],
               "previous": [{"id": 39, "dialog": 0, "summary": "", "refs": []}], "office": {"vera-inbox-9": "t"}}
    assert dispatch._open_thread_card(payload, {39: "vera-inbox-9"}, 40) == "vera-inbox-9"
