"""Входящие от приёма до подтверждения захвата."""
import json
from datetime import timedelta

import pytest
from dashboard.console.inbox import dispatch, feed, repo, worker
from dashboard.console.studio_team import state as st
from fastapi import HTTPException
from sqlalchemy import select
from vera_shared.db.models import EventRow, ProjectMembershipRow
from vera_shared.db.models_room import RoomMessageRow, RoomTaskRow
from vera_shared.inbox.project_rules import PROJECT_RULES_KIND
from vera_shared.llm import agent_registry as registry
from vera_shared.llm.client import LLMJobPending
from vera_shared.room.task_open import open_task
from vera_shared.timeutil import utc_naive_now

# Путь отката: пакетный разбор worker.tick (INBOX_TRIAGE=legacy).
pytestmark = [pytest.mark.asyncio, pytest.mark.inbox_legacy]


def event(n, *, action=True, source="telegram", meta=None, **kw):
    return EventRow(id=n, source=source, source_event_id=str(n), content_text=f"private {n}",
                    project=kw.pop("project", "personal"),
                    occurred_at=kw.pop("at", utc_naive_now()), metadata_=meta,
                    triage_status=kw.pop("status", "done"), importance=kw.pop("importance", 50),
                    triage_metadata={"topics": ["дом"], "needs_action": action}, **kw)


async def add(db, *rows):
    async with db() as s:
        s.add_all(rows)


async def test_work_and_visibility(sqlite_db):
    await add(sqlite_db, event(1, project="itstep"), event(2, status="hidden"),
              event(3, meta={"direction": "sent"}), event(4, source="gmail", account="other@itstep.org"),
              event(5, meta={"chat_id": "-1000000000022"}), event(6, source="slack"),
              event(7, status="pending"), event(8, project="news", action=False),
              ProjectMembershipRow(project="itstep", kind="chat", key="22", source="test"))
    inbox = await feed.inbox("", "", "", "")
    assert {m["id"]: m["decision"] for m in inbox["items"]} == {
        "1": "work", "4": "work", "5": "work", "6": "work", "7": "pending", "8": "noise"}
    for i in range(1, 8):
        with pytest.raises(HTTPException):
            await dispatch.enqueue(i)
    await worker.configure(True)
    await worker.tick()
    assert not await st.rows(repo.RECEIPT)


async def test_real_cards_idempotency_and_pending(sqlite_db, monkeypatch):
    await add(sqlite_db, event(1, source="whatsapp"), event(2, source="gmail"), event(3, at=utc_naive_now()-timedelta(days=8)),
              event(4, status="processing"), event(5, action=False, at=utc_naive_now() - timedelta(minutes=1)),
              event(6, source="manual"))
    calls = []

    async def ask(**kw):
        calls.append(kw["resume_job_id"])
        if len(calls) == 1:
            raise LLMJobPending(51, "wait")
        asked = json.loads(kw["messages"][1]["content"])["inputs"]
        return json.dumps({"items": [{"confidence": 0.97, "id": r["id"], "action": {2: "noise", 6: "memory"}.get(r["id"], "new_task"), "route": "ops"}
                                      for r in asked]}), {}

    monkeypatch.setattr(dispatch, "chat_async", ask)
    await worker.tick()
    assert not calls
    await worker.configure(True)
    await worker.tick()
    assert (await st.find("inbox", "config"))["job"] == 51
    await worker.tick()
    assert calls == [None, 51]
    assert len(await st.rows(repo.RECEIPT)) == 3, await st.find("inbox", "config")
    await worker.tick()
    assert len(calls) == 2
    task = await dispatch.enqueue(1)
    assert (await dispatch.enqueue(1)) == task
    async with sqlite_db() as s:
        row = (await s.scalars(select(RoomTaskRow))).one()
        assert row.responsible == "Server_Dispatcher" and row.status == "open"
        assert "private" not in row.title + row.next_action
        assert {"kind": "event", "ref": "1", "excerpt": ""} in row.refs
        (await s.get(EventRow, 4)).triage_status = "done"
    await worker.tick()
    assert len(calls) == 3
    data = await feed.inbox("", "", "", "")
    assert data["counts"]["unclaimed"] == 2
    assert data["counts"]["memory"] == 2
    assert data["counts"]["noise"] == 1
    assert len(data["items"]) == 5
    assert [r["id"] for r in (await feed.inbox("", "", "", data["next"]))["items"]] == ["3"]
    assert (await feed.inbox("whatsapp", "", "", ""))["items"][0]["task"]["task_id"] == task["task_id"]
    assert len((await feed.inbox("", "unclaimed", "", ""))["items"]) == 2
    await worker.configure(False)


async def test_dispatch_loads_only_the_current_projects_rules(sqlite_db, monkeypatch):
    await add(sqlite_db, event(1, project="Vera"), event(2, project="veranda"),
              event(3, project="muai"), event(4, project="other"))
    await dispatch.set_owner_rules("common-inbox-policy")
    for project in ("vera", "veranda", "sim"):
        await st.put(PROJECT_RULES_KIND, project, {"text": f"profile-{project}"})
    calls = []

    async def ask(**kwargs):
        system, body = kwargs["messages"]
        ids = [row["id"] for row in json.loads(body["content"])["inputs"]]
        calls.append((ids, system["content"]))
        return json.dumps({"items": [{"confidence": 0.97, "id": ident, "action": "memory"} for ident in ids]}), {}

    monkeypatch.setattr(dispatch, "chat_async", ask)
    out = await dispatch.decide(sorted(await repo.events(), key=lambda row: row["id"]))
    assert set(out) == {1, 2, 3, 4}
    assert [ids for ids, _ in calls] == [[1, 3], [2]]
    assert out[4]["review"] and out[4]["question"]
    for (_, prompt), visible_profiles in zip(calls, [{"vera"}, {"veranda"}], strict=True):
        assert "common-inbox-policy" in prompt
        assert {key for key in ("vera", "veranda", "sim") if f"profile-{key}\n" in prompt + "\n"} == visible_profiles


async def test_worker_resumes_only_a_single_project_batch(sqlite_db, monkeypatch):
    await worker.configure(True)
    now = utc_naive_now() + timedelta(seconds=1)
    await add(sqlite_db, event(1, project="veranda", at=now),
              event(2, project="SIM", at=now + timedelta(seconds=1)),
              event(3, project="Veranda", at=now + timedelta(seconds=2)))
    cfg = await st.find("inbox", "config")
    await st.put("inbox", "config", {**cfg, "ids": [1, 2, 3], "job": 99})
    calls = []

    async def ask(**kwargs):
        ids = [row["id"] for row in json.loads(kwargs["messages"][1]["content"])["inputs"]]
        calls.append((ids, kwargs["resume_job_id"]))
        if len(calls) == 1:
            raise LLMJobPending(51, "wait")
        return json.dumps({"items": [{"confidence": 0.97, "id": ident, "action": "memory"} for ident in ids]}), {}

    monkeypatch.setattr(dispatch, "chat_async", ask)
    await worker.tick()
    cfg = await st.find("inbox", "config")
    assert cfg["ids"] == [1, 3] and cfg["job"] == 51 and cfg["job_project"] == "veranda"
    assert cfg["pending"] == 3
    await worker.tick()
    assert (await st.find("inbox", "config"))["pending"] == 1
    await worker.tick()
    assert calls == [([1, 3], None), ([1, 3], 51), ([2], None)]
    assert {row["id"] for row in await st.rows(repo.RECEIPT)} == {"1", "2", "3"}


async def test_worker_does_not_resume_an_answer_for_the_old_project(sqlite_db, monkeypatch):
    await worker.configure(True)
    await add(sqlite_db, event(1, project="Vera"))
    await st.put(PROJECT_RULES_KIND, "vera", {"text": "rules-before-reclassification"})
    await st.put(PROJECT_RULES_KIND, "veranda", {"text": "rules-after-reclassification"})
    calls = []

    async def ask(**kwargs):
        prompt = kwargs["messages"][0]["content"]
        calls.append((kwargs["resume_job_id"], prompt))
        if len(calls) == 1:
            raise LLMJobPending(51, "wait")
        return json.dumps({"items": [{"confidence": 0.97, "id": 1, "action": "memory"}]}), {}

    monkeypatch.setattr(dispatch, "chat_async", ask)
    await worker.tick()
    assert (await st.find("inbox", "config"))["job_project"] == "vera"
    async with sqlite_db() as session:
        (await session.get(EventRow, 1)).project = "veranda"
    await worker.tick()
    assert [job for job, _ in calls] == [None, None]
    assert "rules-before-reclassification" in calls[0][1]
    assert "rules-before-reclassification" not in calls[1][1]
    assert "rules-after-reclassification" in calls[1][1]


async def test_worker_saves_routine_veranda_payment_without_asking_the_model(sqlite_db, monkeypatch):
    await worker.configure(True)
    bot = {"sender_id": 5683180860, "sender_username": "autopay_telebot", "direction": "received"}
    link = "https://my.sepay.vn/transactions/details/123456"
    paid, failed = event(1, meta=bot), event(2, meta=bot)
    paid.content_text = "Payment received\n" + link
    failed.content_text = "Payment failed\n" + link
    seen = []

    async def ask(**kwargs):
        ids = [row["id"] for row in json.loads(kwargs["messages"][1]["content"])["inputs"]]
        seen.extend(ids)
        return json.dumps({"items": [{"confidence": 0.97, "id": ident, "action": "memory"} for ident in ids]}), {}

    monkeypatch.setattr(dispatch, "chat_async", ask)
    await add(sqlite_db, paid, failed)
    await worker.tick()
    await worker.tick()
    assert seen == [2]
    receipt = await st.find(repo.RECEIPT, "1")
    assert (receipt["decision"], receipt["project"], receipt["reaction"]) == ("memory", "veranda", "notice")
    assert not receipt["task_id"]


async def test_legacy_dispatch_keeps_the_veranda_project_for_a_verified_sepay_alert(sqlite_db, monkeypatch):
    bot = {"sender_id": 5683180860, "sender_username": "autopay_telebot", "direction": "received"}
    verified = event(1, meta=bot, project="other")
    unverified = event(2, meta={**bot, "sender_id": 99}, project="other")
    verified.content_text = unverified.content_text = "New login"
    await add(sqlite_db, verified, unverified)
    await st.put(PROJECT_RULES_KIND, "veranda", {"text": "veranda-login-check"})

    async def ask(**kwargs):
        system, body = kwargs["messages"]
        rows = json.loads(body["content"])["inputs"]
        assert ("veranda-login-check" in system["content"]) == (rows[0]["id"] == 1)
        return json.dumps({"items": [{"confidence": 0.97, "id": rows[0]["id"], "action": "new_task", "route": "ops",
                                      "brief": "Проверить вход"}]}), {}

    monkeypatch.setattr(dispatch, "chat_async", ask)
    await dispatch.process(sorted(await repo.events(), key=lambda row: row["id"]))
    async with sqlite_db() as s:
        tasks = {task.task_id: task.project for task in await s.scalars(select(RoomTaskRow))}
    assert tasks == {"vera-inbox-1": "Veranda"}
    assert (await st.find(repo.RECEIPT, "2"))["clarification"]


async def test_keyset_and_search(sqlite_db):
    at = utc_naive_now()
    await add(sqlite_db, *(event(i, at=at) for i in range(1, 36)))
    await open_task(room="main", task_id="owner", agent="office_dashboard", title="Owner", paths=None)
    data = await feed.inbox("", "", "", "")
    next_page = await feed.inbox("", "", "", data["next"])
    assert len({m["id"] for m in data["items"] + next_page["items"]}) == 36
    assert [m["id"] for m in (await feed.inbox("", "", "private 35", ""))["items"]] == ["35"]
    with pytest.raises(HTTPException):
        await feed.inbox("", "", "", "broken")


async def test_invalid_and_grouping(sqlite_db, monkeypatch):
    await add(sqlite_db, *(event(i, meta={"chat_id": 1 if i < 3 else 2, "chat_type": "user"}) for i in range(1, 4)))
    await worker.configure(True)

    async def ask(**kw):
        return '{"items":[]}', {}

    monkeypatch.setattr(dispatch, "chat_async", ask)
    assert await worker.tick() == 60
    assert {r["decision"] for r in await st.rows(repo.RECEIPT)} == {"pending"}

    async def same_case(**kw):
        ids = [r["id"] for r in json.loads(kw["messages"][1]["content"])["inputs"]]
        return json.dumps({"items": [{"confidence": 0.97, "id": n, "action": "fact_to_card", "card": 1, "reason": "то же дело"} if n == 2
                                     else {"confidence": 0.97, "id": n, "action": "new_task", "route": "reply"} for n in ids]}), {}

    monkeypatch.setattr(dispatch, "chat_async", same_case)
    await dispatch.process(sorted(await repo.events(), key=lambda r: r["id"]))
    assert (await dispatch.enqueue(1)) == (await dispatch.enqueue(2))
    assert (await dispatch.enqueue(1)) != (await dispatch.enqueue(3))


async def test_recipient_and_fallback(sqlite_db):
    await add(sqlite_db, event(1, project="vera"), event(2, project="vera"),
              RoomMessageRow(room="main", message_id="here",
              from_agent="codex", from_session="DOT", body="here", created_at=utc_naive_now()))
    for _ in range(2):
        await dispatch.enqueue(1, automatic=True, executor="dot")
        await dispatch.enqueue(2, automatic=True, executor="pm_astra_cloud")
    async with sqlite_db() as s:
        requests = list(await s.scalars(select(RoomMessageRow).where(RoomMessageRow.status == "request")))
        assert len(requests) == 1 and requests[0].to_agent == "codex"
        assert (await s.get(RoomTaskRow, ("main", "vera-inbox-1"))).responsible == "DOT"
        assert (await s.get(RoomTaskRow, ("main", "vera-inbox-2"))).responsible == "PM_Astra_Acer"


async def test_cross_batch_context_and_work(sqlite_db, monkeypatch):
    await add(sqlite_db, event(1, meta={"chat_id": 4, "chat_type": "user"}),
              event(2, meta={"chat_id": 4, "chat_type": "user"}),
              event(3, meta={"chat_id": 4, "chat_type": "user", "direction": "sent"}),
              event(4, meta={"chat_title": "IT STEP"}), event(5, meta={"chat_id": 9, "chat_type": "user"}))
    original = await dispatch.enqueue(1)

    async def ask(**kw):
        payload = json.loads(kw["messages"][1]["content"])
        hints = {row["id"]: row.get("candidates") for row in payload["inputs"]}
        assert hints[2][0]["card"] == original["task_id"] and hints[2][0]["why"] == "тот же диалог"
        assert not hints[5]
        assert any(m["owner"] for row in payload["inputs"] for m in row["context"])
        return json.dumps({"items": [{"confidence": 0.97, "id": 2, "action": "fact_to_card", "card": 1, "reason": "уточнение срока"},
                                     {"confidence": 0.97, "id": 5, "action": "new_task", "route": "reply", "brief": "Уточнить срок сдачи"}]}), {}

    monkeypatch.setattr(dispatch, "chat_async", ask)
    await worker.configure(True)
    await worker.tick()
    assert len(await st.rows(repo.RECEIPT)) == 3
    assert await dispatch.enqueue(2) == original
    assert await dispatch.enqueue(5) != original
    async with sqlite_db() as s:
        assert "Уточнить срок сдачи" in (await s.get(RoomTaskRow, ("main", "vera-inbox-5"))).title
    with pytest.raises(HTTPException):
        await dispatch.enqueue(4)


async def test_switch_off_while_waiting(sqlite_db, monkeypatch):
    await add(sqlite_db, event(1))

    async def choose(rows, job):
        await worker.configure(False)
        return {1: {"route": "tech"}}

    monkeypatch.setattr(dispatch, "decide", choose)
    await worker.configure(True)
    await worker.tick()
    assert not await st.rows(repo.RECEIPT)
    assert not (await st.find("inbox", "config"))["enabled"]


async def test_sparse_status_across_weeks(sqlite_db):
    await add(sqlite_db, event(1, status="pending", at=utc_naive_now()-timedelta(days=9)),
              event(2, status="archived"))
    data = await feed.inbox("", "pending", "", "")
    assert not data["items"] and data["next"]
    older = await feed.inbox("", "pending", "", data["next"])
    assert [row["id"] for row in older["items"]] == ["1"]
    assert not older["next"]


async def test_inbox_owner_delivery_and_problem_filters(sqlite_db):
    now = utc_naive_now()
    await add(sqlite_db, RoomTaskRow(room="main", created_by="dot", task_id="delivery", title="Доставка",
                                    lease_holder="vera", lease_until=now + timedelta(minutes=5),
                                    status="in_progress", responsible="Acer_Office",
                                    waiting_until=now + timedelta(minutes=3), waiting_reason="квитанция доставки"),
              RoomTaskRow(room="main", created_by="dot", task_id="blocked", title="Блокировка",
                          status="blocked", responsible="Dot", next_action="Проверить доступ"))
    active = await feed.inbox("", "open", "", "")
    assert active["counts"]["open"] == sum(active["counts"][k] for k in feed.TASK_FILTERS[1:]) == 2
    assert active["owners"] == {"Acer_Office": 1, "Dot": 1}
    pending = (await feed.inbox("", "unclaimed", "", ""))["items"][0]["task"]
    assert pending["delivery"] and pending["holder"] is None
    assert pending["responsible"] == "Acer_Office" and pending["checkpoint"]
    assert not (await feed.inbox("", "stuck", "", "", "Acer_Office"))["items"]
    stuck = await feed.inbox("", "stuck", "", "", "Dot")
    assert [m["task"]["next"] for m in stuck["items"]] == ["Проверить доступ"]


async def test_policy_precedes_clock_and_data(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    packet = {"inputs": [{"id": 7, "dialog": 0, "text": "event-only"}]}
    monkeypatch.setattr(dispatch.context, "packet", AsyncMock(return_value=(packet, {})))
    broker = AsyncMock(return_value=(json.dumps({"items": [{"id": 7, "action": "noise"}]}), {}))
    monkeypatch.setattr(dispatch, "chat_async", broker)
    for policy, clock in (("policy-A", "time-1"), ("policy-A", "time-2"), ("policy-B", "time-3")):
        row = {"id": 7, "_policy": SimpleNamespace(prompt=policy)}
        await dispatch._decide_project([row], dispatch.PROMPT, None, 1, None, clock)
        system, user = broker.await_args.kwargs["messages"]
        assert system["content"].endswith(policy + "\n" + clock)
        assert "event-only" not in system["content"] and "event-only" in user["content"]
    first, second, third = (call.kwargs["messages"][0]["content"] for call in broker.await_args_list)
    assert first.rsplit("\n", 1)[0] == second.rsplit("\n", 1)[0]
    assert "policy-A" not in third


@pytest.mark.parametrize("stored", [False, True])
async def test_fallback_dispatcher_separates_the_two_academies(sqlite_db, monkeypatch, stored):
    """Придуманные тексты. Уточнение доходит до модели и при сохранённой в базе инструкции."""
    if stored:
        await registry.save_prompt("legacy-dispatcher", dispatch.PROMPT + "\n Правило владельца.", 0)
    finance, itstep = event(1), event(2)
    finance.content_text = "Поправить урок Академии финансовой грамотности для учеников."
    itstep.content_text = "Академия в Джакарте: сверить группы и должников."
    await add(sqlite_db, finance, itstep)
    prompts = []

    async def ask(**kw):
        sent = await registry.prepare_payload(kw["agent"], {"messages": kw["messages"]})
        prompts.append(sent["messages"][0]["content"])
        asked = json.loads(kw["messages"][1]["content"])["inputs"]
        return json.dumps({"items": [{"confidence": 0.97, "id": r["id"], "route": "tech",
                                      "action": {1: "new_task", 2: "work"}[r["id"]]} for r in asked]}), {}

    monkeypatch.setattr(dispatch, "chat_async", ask)
    result = await dispatch.decide(await repo.events(ids=[1, 2]))
    assert (result[1]["route"], result[2]["route"]) == ("tech", "work")
    assert len(prompts) == 1 and ("Правило владельца." in prompts[0]) is stored
    meaning = prompts[0][prompts[0].index("школа, академия"):]
    work, personal = meaning.split("«Академия финансовой грамотности»")
    assert "только академию IT STEP" in work and "не прозвучало" in work
    assert "личный проект Дмитрия" in personal and "не work" in personal
