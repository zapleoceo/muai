"""Financial handoffs without a posting, scope and idempotency. The code decides or hands over to the engine role;

what the model answers is in `test_financier_engine.py`."""
from datetime import timedelta
from decimal import Decimal

import pytest
from dashboard.console.department import roles, store
from dashboard.console.financier import (
    deps,
    deps_io,
    engine_role,
    event_outcome,
    event_queue,
    event_review,
)
from dashboard.console.financier.gate import EVENT, Engine
from dashboard.console.financier.tools import Ctx
from dashboard.console.inbox import clarifications
from dashboard.console.studio_team import repo
from financier_support import LEDGER_DDL, NOW, REFS, TODAY, create_tables, ddl, sql
from vera_shared.db.models import EventRow
from vera_shared.db.models_inbox import InboxItemRow
from vera_shared.db.models_money import EventMoneyRow
from vera_shared.inbox.clarification import KIND as QUESTION

pytestmark = pytest.mark.asyncio
CTX = Ctx(REFS, TODAY)


@pytest.fixture
def role(monkeypatch):
    """The engine role is registered, the engine itself does not run: handed over events stay queued."""
    monkeypatch.setattr(roles, "ROLES", {})
    roles.register(engine_role.ROLE)


async def _review(limit=1):
    waiting = set()
    return await event_review.review_events(CTX, Engine(), limit, waiting), waiting


async def _handed():
    return [(row["kind"], row["state"], row["data"]["payload"]) for row in await store.rows()]


async def _seed(db, project="veranda", source="telegram", meta=None, tx_id=None, money=True):
    await ddl(db, LEDGER_DDL[:4])
    await create_tables()
    async with db() as s:
        s.add(EventRow(id=81, source=source, source_event_id="81", metadata_=meta, occurred_at=NOW,
                       project=project, content_text="secret message", triage_status="done"))
        await s.flush()
        if money:
            s.add(EventMoneyRow(event_id=81, amount=Decimal(50), currency="USD", origin="text",
                                occurred_at=NOW, excerpt="secret receipt"))
        s.add(InboxItemRow(source_kind="event", source_ref="81", source=source, tx_id=tx_id, status="decided",
                           reaction="to_finance", kv_receipt={"project": project}, summary="secret summary"))
        await repo.upsert(s, "inbox_agent_rules", "finance", {"text": "role instruction"})
        await repo.upsert(s, "inbox_project_rules", "veranda", {"text": "project instruction"})


async def _body(db, kind=event_queue.KIND):
    async with db() as s:
        return await repo.get_body(s, kind, "81", lock=False)


async def test_event_without_tx_goes_to_the_role_once(sqlite_db, monkeypatch, role):
    monkeypatch.setenv("FINANCIER", "on")
    await _seed(sqlite_db)
    assert await deps_io.inbox_count() == 1
    assert await _review() == ((0, 0), {81})
    assert await _handed() == [(EVENT, "queued", {"event_id": 81, "backlog": False})]
    assert await _review() == ((0, 0), {81})  # тот же вход: событие движка одно
    assert len(await _handed()) == 1 and not await _body(sqlite_db)
    assert await deps_io.inbox_count() == 1  # решения ещё нет
    now = await event_review.handover(81)
    messages = await event_review.question(now.row, now.policy, CTX)
    assert all(label in messages[0]["content"] for label in ("role instruction", "project instruction"))
    assert "secret message" not in str(messages) and "secret summary" not in str(messages)
    await sql(sqlite_db, "UPDATE event_money SET amount=70")  # вход изменился: его берёт новое событие
    assert await _review() == ((0, 0), {81})
    assert len(await _handed()) == 2


async def test_unknown_project_single_question_then_requeue(sqlite_db, role):
    await _seed(sqlite_db, project="other")
    assert await _review(3) == ((1, 0), set())
    assert (await _body(sqlite_db))["decision"] == "clarify"
    assert (await _body(sqlite_db, QUESTION))["delivery"] == "manual"
    assert await _review(3) == ((0, 0), set())
    assert await _handed() == []  # модель не нужна
    async with sqlite_db() as s:
        item = await s.get(InboxItemRow, 1)
        item.kv_receipt = {"project": "personal"}
    assert await _review() == ((0, 0), {81})
    assert len(await _handed()) == 1 and (await _body(sqlite_db))["decision"] == "clarify"  # прежнее, пока нет ответа


@pytest.mark.parametrize(("case", "expected", "reason"), [
    ("open", "waiting_owner", None), ("answered", "left", "changed"),
    ("resolved", "left", "question_unavailable"),
    ("waiting_false", "left", "question_mismatch"),
    ("other_question", "left", "question_mismatch"), ("other_room", "left", "question_mismatch"),
    ("outgoing", "left", "question_unavailable"), ("other_source", "left", "question_unavailable"),
    ("changed_review", "left", "changed"), ("stale_open", "left", "changed"),
])
async def test_progress_uses_the_owners_actual_question(sqlite_db, case: str, expected: str, reason: str | None):
    source = "unlisted" if case == "other_source" else "telegram"
    meta = {"direction": "outgoing"} if case == "outgoing" else None
    await _seed(sqlite_db, project="other", source=source, meta=meta)
    assert await _review() == ((1, 0), set())
    assert await store.rows() == []
    if case in ("answered", "changed_review"):
        assert (await clarifications.answer(81, {"answer": "Ответ по этому событию"}))["accepted"]
    if case in ("changed_review", "stale_open"):
        await sql(sqlite_db, "UPDATE inbox_items SET tx_id=44 WHERE source_ref='81'")
    changes = {"stale_open": {"question": "Уточнение владельца"},
               "resolved": {"status": "resolved"}, "other_question": {"question": "Другой вопрос"},
               "other_room": {"room": "other-room"}, "waiting_false": {"waiting": False}}
    if case in changes:
        kind = event_queue.KIND if case == "waiting_false" else QUESTION
        saved = await _body(sqlite_db, kind)
        async with sqlite_db() as db:
            await repo.upsert(db, kind, "81", {**saved, **changes[case]})
    before = await _body(sqlite_db, QUESTION)
    before_review = await _body(sqlite_db)
    counts = await event_queue.progress()
    assert {k: counts[k] for k in ("total", "waiting_owner", "done", "left")} == {
        "total": 1, **{k: int(k == expected) for k in ("waiting_owner", "done", "left")},
    }
    assert counts.get("left_reasons", {}) == ({reason: 1} if reason else {})
    details = {"other_room": "different_room", "waiting_false": "waiting_flag_unset",
               "other_question": "different_prompt"}
    assert counts.get("question_mismatch_reasons", {}) == ({details[case]: 1} if case in details else {})
    assert await _body(sqlite_db, QUESTION) == before
    assert await _body(sqlite_db) == before_review


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("confirmed", [False, True])
async def test_answer_is_reviewed_once_and_not_equated_with_no_operation(sqlite_db, monkeypatch, role, legacy, confirmed):
    await _seed(sqlite_db, project="personal", money=False)
    assert await _review() == ((1, 0), set())
    assert (await event_queue.progress())["waiting_owner"] == 1
    answer = "Да, я оплатил тестовую услугу 25 USD" if confirmed else "Не знаю, надо найти квитанцию"
    assert (await clarifications.answer(81, {"answer": answer}))["accepted"]
    original = await _body(sqlite_db, QUESTION)
    assert original["status"] == "answered"
    now = await event_review.handover(81)
    assert not now.decided
    # Real model preparation and queue, but the reply is synthetic (no provider).
    asked = await event_review.question(now.row, now.policy, CTX)
    assert isinstance(asked, list) and answer in str(asked) and original["question"] in asked[1]["content"]
    assert event_review._ANSWER_GUIDE in asked[0]["content"]
    assert (await event_queue.progress())["left_reasons"] == {"changed": 1}
    assert await _review() == ((0, 0), {81}) and len(await _handed()) == 1

    if legacy:
        # Reproduce the old transition with the real ask(), not fabricated revision/flags.
        real_settle = event_outcome.settle

        async def old_settle(db, row, policy, reason):
            return {"decision": "clarify", "reason": reason, "waiting": await event_outcome.ask(db, row, reason)}

        monkeypatch.setattr(event_outcome, "settle", old_settle)
        assert await event_review.save(now.row, now.policy, now.previous, ("clarify", "Какая операция подтверждена?"))
        monkeypatch.setattr(event_outcome, "settle", real_settle)
        assert (await _body(sqlite_db))["waiting"] is False
        assert (await event_queue.progress())["left_reasons"] == {"closed_question_pending": 1}
        now = await event_review.handover(81)
        assert now.repair and not now.decided
        assert await _review() == ((0, 0), {81}) and len(await _handed()) == 2
        assert await _review() == ((0, 0), {81}) and len(await _handed()) == 2

    result = ("include", "Владелец подтвердил оплату") if confirmed else ("clarify", "Нет номера квитанции")
    assert await event_review.save(now.row, now.policy, now.previous, result)
    review = await _body(sqlite_db)
    assert review["decision"] == result[0] and review["reason"] == result[1]
    if confirmed:
        assert (await event_queue.progress())["done"] == 1
    else:
        assert review["closed_question_reviewed"] and review["waiting"] is False
        assert (await event_queue.progress())["left_reasons"] == {"question_unavailable": 1}
    expected = 2 if legacy else 1
    if not confirmed:
        # The new navigation is one separate, real queued step. A model that
        # cannot name a route leaves the original unresolved decision intact.
        assert (await event_review.handover(81)).evidence
        before_ids = {item["id"] for item in await store.rows()}
        assert await _review() == ((0, 0), {81})
        expected += 1
        assert await _review() == ((0, 0), {81}) and len(await _handed()) == expected
        step, = (item for item in await store.rows() if item["id"] not in before_ids)
        request = await engine_role._prepare_event(step, CTX)
        assert isinstance(request, roles.Request) and request.memo["evidence"] == "lookup"
        done = await engine_role._apply_event({**step, "memo": request.memo}, '{"tool":null}', CTX)
        assert isinstance(done, roles.Done) and done.effect
        await done.effect()
        review = await _body(sqlite_db)
        assert review["decision"] == "clarify" and review["reason"] == result[1]
        assert review["evidence_pass"]["status"] == "unavailable"
    assert (await event_review.handover(81)).decided
    assert await _review() == ((0, 0), set())
    assert await _body(sqlite_db, QUESTION) == original and await _body(sqlite_db) == review
    assert len(await _handed()) == expected
    assert await sql(sqlite_db, "SELECT count(*) FROM fin_tx_links") == [(0,)]

    # Subsequent evidence invalidates this result and is actually handed to the engine.
    async with sqlite_db() as db:
        db.add(EventMoneyRow(event_id=81, amount=Decimal(5), currency="USD", origin="text",
                             occurred_at=NOW, excerpt="fixture"))
    assert (await event_queue.progress())["left_reasons"] == {"changed": 1}
    assert await _review() == ((0, 0), {81})


async def test_resolved_no_evidence_settles_on_cadence_without_reopening_question(sqlite_db, role):
    await _seed(sqlite_db, project="personal", money=False)
    assert await _review() == ((1, 0), set())
    # An independent closure retains the question row and its metadata.
    async with sqlite_db() as db:
        body = await repo.get_body(db, QUESTION, "81", lock=True)
        await repo.upsert(db, QUESTION, "81", {**body, "status": "resolved", "closed_by": "owner"})
    original = await _body(sqlite_db, QUESTION)
    assert (await event_queue.progress())["left_reasons"] == {"closed_question_pending": 1}
    assert await _review() == ((1, 0), set())
    result = await _body(sqlite_db)
    assert result["decision"] == event_queue.NO_OPERATION and result["waiting"] is False
    assert await _review() == ((0, 0), set()) and await _handed() == []
    assert await _body(sqlite_db, QUESTION) == original and await _body(sqlite_db) == result


@pytest.mark.parametrize(("source", "meta"), [
    ("gmail", {"to": "payments+1@example.invalid"}),
    ("telegram", {"sender_id": 5683180860, "direction": "received", "sender_username": "@AutoPay_Telebot"}),
])
async def test_project_connectors_do_not_reach_review(sqlite_db, monkeypatch, source, meta):
    monkeypatch.setenv("VERANDA_PAYMENT_MAILBOX", "payments+1@example.invalid")
    await _seed(sqlite_db, project="personal", source=source, meta=meta)
    assert await _review(2) == ((0, 0), set())
    assert await store.rows() == []
    assert not await _body(sqlite_db)
    assert not await _body(sqlite_db, QUESTION)
    assert not await deps.money_near(Decimal(50), "USD", NOW)
    await sql(sqlite_db, "INSERT INTO fin_tx_links VALUES (1,81,'receipt',1,'owner')")
    assert not await deps.linked_receipts(1)


async def test_failed_review_waits_its_pause_and_changed_route_leaves_the_queue(sqlite_db, monkeypatch, role):
    await _seed(sqlite_db)
    real = event_review.question

    async def broken(*_args):
        raise RuntimeError("fixture")

    monkeypatch.setattr(event_review, "question", broken)
    assert await _review(2) == ((0, 1), set())
    body = await _body(sqlite_db)
    assert body["attempts"] == 1 and "decision" not in body
    assert await _review(2) == ((0, 0), set())  # пауза после сбоя ещё идёт
    for attempts in range(2, 9):  # предела попыток нет: после паузы событие берётся снова
        body = await _body(sqlite_db)
        async with sqlite_db() as s:
            await repo.upsert(s, event_queue.KIND, "81", {**body, "at": (NOW - timedelta(days=30)).isoformat()})
        assert await _review(2) == ((0, 1), set())
        assert (await _body(sqlite_db))["attempts"] == attempts
    async with sqlite_db() as s:
        await repo.upsert(s, event_queue.KIND, "81", {**await _body(sqlite_db), "at": (NOW - timedelta(days=30)).isoformat()})
    monkeypatch.setattr(event_review, "question", real)
    await sql(sqlite_db, "UPDATE inbox_items SET reaction='no_action'")
    assert await _review(2) == ((0, 0), set())
    assert "decision" not in await _body(sqlite_db) and await store.rows() == []


async def test_card_counts_only_exact_visible_event_ids(sqlite_db, monkeypatch):
    monkeypatch.setenv("FINANCIER", "on")
    await _seed(sqlite_db)
    async with sqlite_db() as db:
        for ref in ("081", "81x", "text", "9223372036854775808", "1" * 40):
            db.add(InboxItemRow(source_kind="event", source_ref=ref, status="decided", reaction="to_finance"))
    assert await deps_io.inbox_count() == 1
    await sql(sqlite_db, "UPDATE events SET triage_status='hidden' WHERE id=81")
    assert await deps_io.inbox_count() == 0



async def test_verified_owner_project_binding_is_used_without_route_model(sqlite_db, role):
    from vera_shared.inbox.policy import EVENT_KIND

    await _seed(sqlite_db, project="other", money=False)
    assert await _review() == ((1, 0), set())
    assert (await clarifications.answer(81, {"answer": "Личное"}))["accepted"]
    assert (await _body(sqlite_db, EVENT_KIND))["project"] == "personal"
    now = await event_review.handover(81)
    assert now.row["project"] == "personal" and now.policy.allowed and not now.routing
    assert await _review() == ((0, 0), {81})
    assert len(await _handed()) == 1
    assert await sql(sqlite_db, "SELECT project FROM events WHERE id=81") == [("other",)]


@pytest.mark.parametrize("question,choice", [
    ({"room": "other", "event_id": 81, "status": "answered", "answer": "personal"}, None),
    ({"room": "main", "event_id": 82, "status": "answered", "answer": "personal"}, None),
    ({"room": "main", "event_id": 81, "status": "open", "answer": "personal"}, None),
])
async def test_project_route_does_not_use_unscoped_or_incomplete_answer(question, choice):
    row = {"event_id": 81, "project": None}
    rev = event_queue.apply_answer_route(row, {}, question, {}, choice, ["personal"], "before")
    assert rev == "before" and row == {"event_id": 81, "project": None}


async def test_project_route_conflict_and_provenance_are_part_of_the_boundary():
    from vera_shared.inbox.policy import ProjectChoice
    from vera_shared.office.intake_common import office_room

    question = {"room": office_room(), "event_id": 81, "status": "answered",
                "answer": "Fixture answer", "answered_at": "2027-01-01", "answered_by": "dot", "via_mcp": True}
    event = {"source": "telegram", "account": "fixture", "answer_agent": "dot"}
    row = {"event_id": 81, "project": None}
    candidates = ["personal", "veranda"]
    conflict = ProjectChoice(None, "project_conflict", "?", ["chat:veranda", "inbox_project_answer"])
    assert event_queue.apply_answer_route(row, event, question, {}, conflict, candidates, "rev") == "rev"
    assert row == {"event_id": 81, "project": None}
    assert event_queue.apply_answer_route(row, event, question, {"decision": "include", "revision": "rev"},
                                          None, candidates, "rev") == "rev"
    assert row == {"event_id": 81, "project": None}
    key = event_queue.answer_route_input(event, question, "rev", candidates)
    for changed in ({"answered_by": "owner"}, {"answer": "New answer"}, {"via_mcp": False}):
        assert event_queue.answer_route_input(event, {**question, **changed}, "rev", candidates) != key
    assert event_queue.answer_route_input({**event, "account": "different"}, question, "rev", candidates) != key
    assert event_queue.answer_route_input(event, question, "rev", ["personal"]) != key


async def test_legacy_answer_facts_leave_page_money_map_intact_for_following_event(sqlite_db, monkeypatch):
    from vera_shared.office.intake_common import office_room

    monkeypatch.setenv("VERA_FINANCE_SOURCES", '[["telegram","fixture-chat"]]')
    await _seed(sqlite_db, project="personal")
    # A newer answered legacy candidate is processed FIRST on the same page as
    # an older ordinary event. Its per-answer list must not replace the page map.
    async with sqlite_db() as db:
        db.add(EventRow(id=82, source="telegram", account="fixture-chat", source_event_id="82", occurred_at=NOW,
                        project="other", content_text="Successful transfer 250 000 VND; sender TEST RECIPIENT",
                        triage_status="done", metadata_={"direction": "received"}))
        await db.flush()
        db.add(InboxItemRow(source_kind="event", source_ref="82", source="telegram", status="decided",
                            reaction="to_finance", kv_receipt={"project": "personal"}, summary="fixture"))
        await repo.upsert(db, QUESTION, "82", {"room": office_room(), "event_id": 82, "status": "answered",
                            "answer": "Возвращено 250 000 VND", "question": "Что учесть?", "answered_at": NOW.isoformat()})
    async with sqlite_db() as db:
        rows = await event_queue.handoffs(db, ids=[81, 82])
    assert [row["event_id"] for row in rows] == [82, 81]
    assert rows[0]["money"] == [] and len(rows[0]["legacy_answer_facts"]) == 1
    assert rows[0]["legacy_answer_facts"][0]["currency"] == "VND"
    assert rows[1]["money"][0]["amount"] == Decimal(50) and rows[1]["money"][0]["currency"] == "USD"
    assert not rows[1].get("legacy_answer_facts")
