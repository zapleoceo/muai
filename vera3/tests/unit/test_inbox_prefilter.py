"""Предфильтр до классификации: только свои уведомления и явные рассылки."""
import json

import pytest
from dashboard.console.inbox import dispatch, prefilter, repo, worker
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


async def test_own_bot_notice_is_noise(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_USERNAME", "Dimondra_Ai_Bot")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "8583101764:secret")
    assert prefilter.reason(row(sender_username="@dimondra_ai_bot"))
    assert prefilter.reason(row(sender_id=8583101764))
    monkeypatch.setenv("OWN_BOT_USERNAMES", "My_Ai_Bot")
    assert prefilter.reason(row(sender_username="my_ai_bot"))
    assert prefilter.reason(row(sender_username="alice", sender_id=1)) is None


def test_bulk_headers_and_categories():
    assert bulk_markers({"list-unsubscribe": "<mailto:x>"}, []) == ["list-unsubscribe"]
    assert bulk_markers({"precedence": "Bulk"}, None) == ["precedence"]
    assert bulk_markers({}, ["INBOX", "CATEGORY_PROMOTIONS"]) == ["category_promotions"]
    assert bulk_markers({"from": "no-reply@bank.example"}, ["INBOX", "CATEGORY_UPDATES"]) == []
    assert prefilter.reason(row("gmail", bulk=["list-id"]))


async def test_bank_and_delivery_notices_pass():
    bank = row("gmail", **{"from": "no-reply@bank.example", "subject": "Платёж 500 руб. выполнен"})
    delivery = row("telegram", sender_username="cdek_bot", chat_type="user")
    assert prefilter.reason(bank) is None
    assert prefilter.reason(delivery) is None
    assert prefilter.reason(row("gmail", bulk=[])) is None


async def test_worker_marks_noise_without_llm(sqlite_db, monkeypatch):
    async with sqlite_db() as s:
        s.add_all([event(1, meta={"sender_username": "Dimondra_Ai_Bot"}),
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


def test_low_confidence_is_uncertain():
    assert dispatch.uncertain({"confidence": 30})
    assert not dispatch.uncertain({"confidence": 80})
    assert not dispatch.uncertain({})
    assert not dispatch.uncertain({"confidence": True})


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
