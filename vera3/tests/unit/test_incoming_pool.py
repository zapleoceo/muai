"""Owner's decision of 2026-12-22: proven work messages are open to the common pool. Nothing else is."""
from datetime import timedelta

import pytest
from dashboard.console import office_pm
from dashboard.console.inbox import delivery, jobs, repo, routing_gate
from sqlalchemy import select
from test_inbox_delivery_recovery import task
from test_inbox_dispatch import add, event
from test_open_pool import _grant, _join, _offer
from vera_shared.db.models import EventRow, ProjectMembershipRow
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_room import RoomMessageRow, RoomTaskEventRow, RoomTaskRow
from vera_shared.inbox.clarification import KIND as CLARIFICATION
from vera_shared.inbox.policy import EVENT_KIND, SOURCE_KIND, source_identity
from vera_shared.office import common_pool
from vera_shared.office.dispatcher_names import SERVER_DISPATCHER
from vera_shared.room import handoff, task_queue, tasks
from vera_shared.room.task_errors import TaskBusy
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
KEY = "vera-inbox-7"
CLOSED = (SERVER_DISPATCHER, "waiting_executor")


def _receipt(project="vera", ident="7", **kw):
    return Item(kind=repo.RECEIPT, id=ident, body={"decision": "action", "reaction": "ops", "task_id": KEY,
                                                  "project": project, **kw})


def _answer(project="vera", ident="7"):
    return Item(kind=EVENT_KIND, id=ident, body={"project": project, "event_id": int(ident)})


async def _message(sqlite_db, project="vera", *, answer=True, receipt=None, triage="other", **kw):
    rows = [event(7, project=triage, **kw), _receipt(**{"project": project, **(receipt or {})})]
    await add(sqlite_db, *rows, *([_answer(project)] if answer else []))


async def _open(sqlite_db, project="Vera", key=KEY, refs=()):
    async with sqlite_db() as db:
        return await common_pool.evidence(db, project, key, refs)


async def _step(sqlite_db, now, server=True):
    async with sqlite_db() as db:
        row = await db.get(RoomTaskRow, ("main", KEY))
        item = await db.get(Item, (jobs.DELIVERY, KEY))
        await delivery._advance(db, item, row, now, server_dispatcher=server)
        return row.responsible, item.body["state"]


async def _claim(joined, agent="claude", session="Fresh"):
    return await tasks.claim(room="main", task_id=KEY, agent=agent, session=session,
                             instance=joined["instance"], lease_seconds=120)


@pytest.mark.parametrize(("card", "project"), [
    ("Office", "office"), ("Vera", "vera"), ("muai", "vera"), ("academy", "academy")])
async def test_proven_work_is_offered_and_taken(sqlite_db, card, project):
    joined = await _join(sqlite_db, "claude", "Fresh")
    await _message(sqlite_db, project)
    assert await _offer(sqlite_db, KEY, card) == ("Fresh", "sent")
    async with sqlite_db() as db:
        sent = (await db.scalars(select(RoomMessageRow))).one()
        ticket = (await db.get(Item, (jobs.DELIVERY, KEY))).body
        journal = (await db.scalars(select(RoomTaskEventRow.data).order_by(RoomTaskEventRow.id.desc()))).first()
    # The request names the card only. The reason for the offer is stored with it and in the journal.
    assert sent.body == "Fresh, карточка назначена вам." and sent.to_agent == "claude"
    assert ticket["pool"] == journal["pool"] == {"project": project, "events": {"7": [EVENT_KIND]}}
    assert (await _claim(joined))["lease_holder"] == "claude"


@pytest.mark.parametrize(("text", "subject"), [
    ("Ваша подписка Microsoft Office продлена", "Office"), ("Вера ждёт вас на ужин", "Vera"), ("vera sim muai", None)])
@pytest.mark.parametrize("triage", ["personal", "other", None, "vera"])
async def test_words_in_personal_mail_prove_nothing(sqlite_db, text, subject, triage):
    joined = await _join(sqlite_db, "claude", "Fresh")
    row = event(7, project=triage, source="gmail", account="owner@example.com", meta={"subject": subject})
    row.content_text = text
    await add(sqlite_db, row, _receipt())
    assert await _open(sqlite_db) is None
    assert await _offer(sqlite_db, KEY) == CLOSED
    with pytest.raises(TaskBusy, match="common_pool_closed"):
        await _claim(joined)


@pytest.mark.parametrize("project", [None, "", "other", "personal", "family", "veranda", "sim", "news", "itstep"])
async def test_missing_unknown_and_foreign_projects_stay_closed(sqlite_db, project):
    await _message(sqlite_db, receipt={"project": project})
    assert await _open(sqlite_db) is None
    assert await _open(sqlite_db, project) is None


@pytest.mark.parametrize("receipt", [
    {"reaction": "assign"}, {"reaction": "reply"}, {"role": "reply"}, {"role": "finance"}, {"role": "personal"},
    {"reaction": "internal_review"}, {"decision": "pending"}, {"decision": "memory"}, {"review": True},
    {"security": {"level": "high"}}, {"fallback": "TimeoutError"}, {"dispatcher_by": "rule:model_unavailable"},
    {"dispatcher_reaction": "to_finance"}, {"dispatcher_reaction": "security_alert"},
    {"policy": {"project": "family"}}, {"policy": {"project": None}},
])
async def test_closed_roles_and_failed_decisions(sqlite_db, receipt):
    await _message(sqlite_db, receipt=receipt)
    assert await _open(sqlite_db) is None


@pytest.mark.parametrize("kw", [
    {"meta": {"notification": True}}, {"meta": {"kind": "digest"}}, {"meta": {"summary": True}},
    {"meta": {"direction": "sent"}}, {"source": "whatsapp", "meta": {"history": True}}, {"status": "hidden"},
    {"triage": "sim"}, {"meta": {"project": "veranda"}},
])
async def test_notices_history_and_restricted_projects_stay_closed(sqlite_db, kw):
    await _message(sqlite_db, **kw)
    assert await _open(sqlite_db) is None


@pytest.mark.parametrize(("kind", "body"), [
    (CLARIFICATION, {"status": "open", "event_id": 7, "room": "main"}), (jobs.INPUT, {"tail": True})])
async def test_open_question_and_replayed_history_stay_closed(sqlite_db, kind, body):
    await _message(sqlite_db)
    await add(sqlite_db, Item(kind=kind, id="7", body=body))
    assert await _open(sqlite_db) is None


@pytest.mark.parametrize(("source", "triage", "status", "is_open"), [
    ("folder:Vera", "vera", "done", True), ("name:vera", "vera", "done", False),
    ("folder:Vera", "personal", "done", False), ("folder:Vera", "other", "done", False),
    ("folder:Vera", None, "done", False), ("folder:Vera", "vera", "error", False)])
async def test_chat_counts_only_if_assigned_and_triage_agrees(sqlite_db, source, triage, status, is_open):
    await _message(sqlite_db, answer=False, triage=triage, status=status, meta={"chat_id": "-1000000000022"})
    await add(sqlite_db, ProjectMembershipRow(project="vera", kind="chat", key="22", source=source))
    assert bool(await _open(sqlite_db)) is is_open


@pytest.mark.parametrize(("triage", "is_open"), [("vera", True), ("personal", False)])
async def test_source_rule_does_not_open_a_private_message(sqlite_db, triage, is_open):
    meta = {"from": "Partner <partner@example.com>"}
    await _message(sqlite_db, answer=False, triage=triage, source="gmail", account="owner@example.com", meta=meta)
    identity = source_identity("gmail", "owner@example.com", meta)
    assert identity
    await add(sqlite_db, Item(kind=SOURCE_KIND, id=identity, body={"project": "vera"}))
    assert bool(await _open(sqlite_db)) is is_open


async def test_conflicting_proof_stays_closed(sqlite_db):
    await _message(sqlite_db, meta={"chat_id": "22"})
    await add(sqlite_db, ProjectMembershipRow(project="personal", kind="chat", key="22", source="folder:Home"))
    assert await _open(sqlite_db) is None


@pytest.mark.parametrize("link", ["brief", "receipt", "fact", "ref"])
@pytest.mark.parametrize("second", ["private", "unproven", "proven"])
async def test_every_linked_message_must_be_proven(sqlite_db, link, second):
    await _message(sqlite_db)
    row = task(KEY)
    await add(sqlite_db, row, event(8, project="personal" if second == "private" else "other"),
              _receipt(ident="8", reaction="linked", task_id=KEY if link == "receipt" else None))
    if second == "proven":
        await add(sqlite_db, _answer(ident="8"))
    if link == "brief":
        await add(sqlite_db, Item(kind=office_pm.KIND, id=KEY, body={"sources": ["7", "8"]}))
    if link == "fact":
        async with sqlite_db() as db:
            assert await routing_gate.notify(db, await db.get(RoomTaskRow, ("main", KEY)), 8)
    refs = [{"kind": "event", "ref": "8"}] if link == "ref" else []
    assert bool(await _open(sqlite_db, refs=refs)) is (second == "proven")


async def test_personal_message_linked_to_ordinary_work_closes_it(sqlite_db):
    await add(sqlite_db, event(8, project="personal"))
    assert await _open(sqlite_db, key="work")
    assert await _open(sqlite_db, key="work", refs=[{"kind": "event", "ref": "8"}]) is None


async def test_missing_message_receipt_or_number_stays_closed(sqlite_db):
    assert await _open(sqlite_db) is None
    await add(sqlite_db, event(7, project="vera"), _answer())
    assert await _open(sqlite_db) is None
    assert await _open(sqlite_db, key="vera-inbox-x") is None


@pytest.mark.parametrize("via", ["claim", "next"])
@pytest.mark.parametrize("corrected", ["answer", "receipt"])
async def test_correction_between_offer_and_claim(sqlite_db, via, corrected):
    joined = await _join(sqlite_db, "claude", "Fresh")
    await _message(sqlite_db)
    assert await _offer(sqlite_db, KEY) == ("Fresh", "sent")
    async with sqlite_db() as db:
        kind = EVENT_KIND if corrected == "answer" else repo.RECEIPT
        item = await db.get(Item, (kind, "7"))
        item.body = {**item.body, "project": "personal"}
    if via == "claim":
        with pytest.raises(TaskBusy, match="common_pool_closed"):
            await _claim(joined)
    else:
        assert not await task_queue.next_task(room="main", agent="claude", project=None, session="Fresh",
                                              account=None, instance=joined["instance"], lease_seconds=120)
    # Withdrawn before the deadline, and the session that still listens is not asked again.
    for seconds in (5, 40):
        assert await _step(sqlite_db, utc_naive_now() + timedelta(seconds=seconds)) == CLOSED
    async with sqlite_db() as db:
        request = (await db.scalars(select(RoomMessageRow).where(RoomMessageRow.to_agent == "claude"))).one()
        assert (await db.get(EventRow, 7)).content_text not in request.body


@pytest.mark.parametrize("proven", [True, False])
async def test_handoff_uses_the_same_rule(sqlite_db, proven):
    holder = await _join(sqlite_db, "dot", "Acer_Vera")
    joined = await _join(sqlite_db, "claude", "Fresh")
    await _message(sqlite_db)
    row = task(KEY)
    row.project = "Vera"
    await add(sqlite_db, row)
    held = await _claim(holder, "dot", "Acer_Vera")
    await handoff.offer(room="main", task_id=KEY, agent="dot", fencing_token=held["fencing_token"],
                        to_agent="claude", instance=holder["instance"])
    if not proven:
        async with sqlite_db() as db:
            (await db.get(Item, (EVENT_KIND, "7"))).body = {"project": "personal", "event_id": 7}
    accept = {"room": "main", "task_id": KEY, "agent": "claude", "session": "Fresh", "instance": joined["instance"]}
    if proven:
        assert (await handoff.accept(**accept))["lease_holder"] == "claude"
    else:
        with pytest.raises(handoff.HandoffError, match="common_pool_closed"):
            await handoff.accept(**accept)


@pytest.mark.parametrize("proven", [True, False])
async def test_published_incoming_brief_uses_the_same_rule(sqlite_db, proven):
    joined = await _join(sqlite_db, "claude", "Fresh")
    await _message(sqlite_db, answer=proven)
    row = {"id": KEY, "project": "Vera", "title": "Проверка входящего №7", "goal": "Поле", "event_id": 7,
           "priority": 2, "trusted": False, "state": "running", "attempts": 1, "until": "9999", "sources": ["7"],
           "brief": "Внутренняя оценка", "models": ["sonnet"], "qa_required": False}
    await add(sqlite_db, Item(kind=office_pm.KIND, id=KEY, body=row))
    if not proven:
        with pytest.raises(office_pm._Waiting):
            await office_pm._publish(row)
        return
    await office_pm._publish(row)
    assert (await _claim(joined))["lease_holder"] == "claude"


@pytest.mark.parametrize(("principal", "name"), [("dot", "Acer_Vera"), ("claude", "Chosen")])
async def test_project_session_and_owner_choice_keep_their_access(sqlite_db, principal, name):
    joined = await _join(sqlite_db, principal, name)
    row = task(KEY)
    row.project, row.responsible = "Vera", name
    await add(sqlite_db, row, RoomTaskEventRow(room="main", task_id=KEY, kind="created",
                                               data={"assigned_to": "Chosen"}))
    assert (await _claim(joined, principal, name))["lease_holder"] == principal


async def test_project_grant_still_decides(sqlite_db):
    joined = await _join(sqlite_db, "claude", "Fresh")
    await _message(sqlite_db)
    await add(sqlite_db, _grant("vera", "codex"))
    assert await _offer(sqlite_db, KEY) == CLOSED
    with pytest.raises(TaskBusy):
        await _claim(joined)


async def test_owned_card_is_not_offered(sqlite_db):
    await _join(sqlite_db, "claude", "Fresh")
    await _message(sqlite_db)
    row = task(KEY, owner="dot")
    row.project, row.responsible = "Vera", SERVER_DISPATCHER
    await add(sqlite_db, row, Item(kind=jobs.DELIVERY, id=KEY, body={
        "room": "main", "task": KEY, "state": "queued", "at": jobs.stamp(utc_naive_now())}))
    assert (await _step(sqlite_db, utc_naive_now()))[0] != "Fresh"
