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
from vera_shared.db.models_inbox import InboxItemRow
from vera_shared.db.models_room import RoomMessageRow, RoomTaskEventRow, RoomTaskRow
from vera_shared.inbox.clarification import KIND as CLARIFICATION
from vera_shared.inbox.clarification import answer_clarification, request_clarification
from vera_shared.inbox.policy import (
    EVENT_KIND,
    SOURCE_KIND,
    record_answer,
    source_identity,
)
from vera_shared.office import common_pool
from vera_shared.office.dispatcher_names import SERVER_DISPATCHER
from vera_shared.pult_bridge import VIA_MCP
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
    return Item(kind=EVENT_KIND, id=ident, body={"project": project, "event_id": int(ident), "via_mcp": False})


async def _message(sqlite_db, project="vera", *, answer=True, receipt=None, triage="other", column=None, **kw):
    """triage is the model's answer. column is events.project after the override by chat or account."""
    row = event(7, project=column or triage, **kw)
    row.triage_metadata = {**row.triage_metadata, **({"project": triage} if triage else {})}
    await add(sqlite_db, row, _receipt(**{"project": project, **(receipt or {})}),
              *([_answer(project)] if answer else []))


async def _open(sqlite_db, project="Vera", key=KEY, refs=(), texts=()):
    async with sqlite_db() as db:
        return await common_pool.evidence(db, project, key, refs, texts)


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
@pytest.mark.parametrize("triage", ["personal", "other", None, "news"])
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
    {"triage": "veranda"}, {"column": "sim"}, {"meta": {"project": "veranda"}},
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


@pytest.mark.parametrize(("source", "triage", "column", "status", "is_open"), [
    ("folder:Vera", "other", "vera", "done", True), ("name:vera", "other", "vera", "done", False),
    ("folder:Vera", "personal", "vera", "done", False), ("folder:Vera", "family", "vera", "done", False),
    ("folder:Vera", "itstep", "vera", "done", False), ("folder:Vera", "news", "vera", "done", False),
    ("folder:Vera", None, "vera", "done", False), ("folder:Vera", "other", "other", "done", False),
    ("folder:Vera", "other", "vera", "error", False)])
async def test_assigned_chat_counts_only_without_a_contrary_triage(sqlite_db, source, triage, column, status, is_open):
    """The override has already set events.project to the chat's project, so only the raw answer shows a conflict."""
    await _message(sqlite_db, answer=False, triage=triage, column=column, status=status,
                   meta={"chat_id": "-1000000000022"})
    await add(sqlite_db, ProjectMembershipRow(project="vera", kind="chat", key="22", source=source))
    assert bool(await _open(sqlite_db)) is is_open


@pytest.mark.parametrize("triage", ["other", "personal"])
async def test_source_rule_alone_never_opens_a_message(sqlite_db, triage):
    """Triage cannot name Vera, so nothing about this very message confirms the owner's rule for its sender."""
    meta = {"from": "Partner <partner@example.com>"}
    await _message(sqlite_db, answer=False, triage=triage, source="gmail", account="owner@example.com", meta=meta)
    identity = source_identity("gmail", "owner@example.com", meta)
    assert identity
    await add(sqlite_db, Item(kind=SOURCE_KIND, id=identity, body={"project": "vera", "via_mcp": False}))
    assert await _open(sqlite_db) is None


async def test_source_rule_does_not_confirm_a_guessed_chat(sqlite_db):
    meta = {"chat_id": "-1000000000022"}
    await _message(sqlite_db, answer=False, column="vera", meta=meta)
    await add(sqlite_db, ProjectMembershipRow(project="vera", kind="chat", key="22", source="name:vera"),
              Item(kind=SOURCE_KIND, id=source_identity("telegram", "", meta),
                   body={"project": "vera", "via_mcp": False}))
    assert await _open(sqlite_db) is None


@pytest.mark.parametrize("agent", [True, False])
async def test_answer_recorded_by_an_agent_is_not_the_owners(sqlite_db, agent):
    await _message(sqlite_db, answer=False)
    marker = VIA_MCP.set(agent)
    try:
        async with sqlite_db() as db:
            assert await request_clarification(db, 7, "К какому проекту отнести сообщение?")
            assert await answer_clarification(db, 7, "Проект Vera")
    finally:
        VIA_MCP.reset(marker)

    async def check():
        async with sqlite_db() as db:
            receipt = await db.get(Item, (repo.RECEIPT, "7"))
            receipt.body = _receipt().body
        assert bool(await _open(sqlite_db)) is not agent

    await check()
    # The worker saves the same answer again, outside the call. The origin must survive.
    async with sqlite_db() as db:
        assert await record_answer(db, 7, None, "Проект Vera", "") == "vera"
    await check()
    # An answer saved before the mark existed is judged by its question.
    async with sqlite_db() as db:
        (await db.get(Item, (EVENT_KIND, "7"))).body = {"project": "vera", "event_id": 7}
    await check()


async def test_answer_of_unknown_origin_does_not_count(sqlite_db):
    await _message(sqlite_db, answer=False)
    await add(sqlite_db, Item(kind=EVENT_KIND, id="7", body={"project": "vera", "event_id": 7}))
    assert await _open(sqlite_db) is None


async def test_conflicting_proof_stays_closed(sqlite_db):
    await _message(sqlite_db, meta={"chat_id": "22"})
    await add(sqlite_db, ProjectMembershipRow(project="personal", kind="chat", key="22", source="folder:Home"))
    assert await _open(sqlite_db) is None


PANEL = "https://my.zapleo.com/#event:8"
REFS = {
    "event": {"kind": "event", "ref": "8"}, "voice": {"kind": "voice_event", "ref": "8"},
    "url": {"kind": "url", "ref": PANEL}, "encoded": {"kind": "url", "ref": "https://example.com/?to=%23event%3A8"},
    "inbox": {"kind": "url", "ref": "https://my.zapleo.com/#inbox:8"}, "chunk": {"kind": "chunk", "ref": PANEL},
    "source": {"kind": "source", "ref": "#event:8"},
    "excerpt": {"kind": "jira", "ref": "ABC-1", "excerpt": "См. #event:8"}}


@pytest.mark.parametrize("link", ["brief", "receipt", "fact", "title", "next_action", *REFS])
@pytest.mark.parametrize("second", ["private", "unproven", "proven"])
async def test_every_linked_message_must_be_proven(sqlite_db, link, second):
    await _message(sqlite_db)
    await add(sqlite_db, task(KEY), event(8, project="personal" if second == "private" else "other"),
              _receipt(ident="8", reaction="linked", task_id=None))
    if second == "proven":
        await add(sqlite_db, _answer(ident="8"))
    if link == "brief":
        await add(sqlite_db, Item(kind=office_pm.KIND, id=KEY, body={"sources": ["7", "8"]}))
    if link == "receipt":
        await add(sqlite_db, InboxItemRow(source_kind="event", source_ref="8", task_id=KEY))
    if link == "fact":
        async with sqlite_db() as db:
            assert await routing_gate.notify(db, await db.get(RoomTaskRow, ("main", KEY)), 8)
    async with sqlite_db() as db:
        row = await db.get(RoomTaskRow, ("main", KEY))
        row.project, row.refs = "Vera", [REFS[link]] if link in REFS else []
        if link in ("title", "next_action"):
            setattr(row, link, f"Проверить {PANEL}")
        assert bool(await common_pool.card_evidence(db, row)) is (second == "proven")


@pytest.mark.parametrize("ref", REFS.values())
async def test_personal_message_linked_to_ordinary_work_closes_it(sqlite_db, ref):
    await add(sqlite_db, event(8, project="personal"))
    assert await _open(sqlite_db, key="work")
    assert await _open(sqlite_db, key="work", refs=[ref]) is None


@pytest.mark.parametrize("ref", [
    {"kind": "url", "ref": "https://t.me/c/22/15"}, {"kind": "url", "ref": "https://mail.google.com/mail/#all/1a"},
    {"kind": "url", "ref": "https://team.slack.com/archives/C1/p1"}, {"kind": "url", "ref": "tg://openmessage?id=1"},
    {"kind": "url", "ref": "https://my.zapleo.com/#event:"}, {"kind": "url", "ref": "https://my.zapleo.com/#inbox:x"},
    {"kind": "chunk", "ref": "8"}, {"kind": "source", "ref": "dm-synthetic"}, {"kind": "event", "ref": "x"},
    {"kind": "voice_command", "ref": "vc-1"}, "8"])
async def test_link_that_cannot_be_resolved_closes_the_card(sqlite_db, ref):
    assert await _open(sqlite_db, key="work", refs=[ref]) is None


async def test_ordinary_references_do_not_close_a_card(sqlite_db):
    refs = [{"kind": "url", "ref": "https://github.com/example/repo/pull/1"}, {"kind": "jira", "ref": "ABC-1"},
            {"kind": "source", "ref": "office_pm:work"}, {"kind": "source", "ref": "office:dot:one"}]
    assert await _open(sqlite_db, key="work", refs=refs, texts=("Проверка", None))


@pytest.mark.parametrize(("kind", "ref", "is_open"), [
    ("system", "studio-1", True), ("system", "ci:1", False), ("transaction", "8", False)])
async def test_only_the_owners_studio_request_needs_no_proof(sqlite_db, kind, ref, is_open):
    await add(sqlite_db, InboxItemRow(source_kind=kind, source_ref=ref, task_id="work"))
    assert bool(await _open(sqlite_db, key="work")) is is_open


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
        # The card shows this reason, see problem_details.active_reasons.
        assert common_pool.UNPROVEN in (await db.get(Item, (jobs.DELIVERY, KEY))).body["reason"]


async def test_lost_lease_on_an_unproven_card(sqlite_db):
    """The holder keeps a live lease. Later only a session of the fixed list, a grant or the owner can take it."""
    joined = await _join(sqlite_db, "claude", "Fresh")
    fixed = await _join(sqlite_db, "dot", "Acer_Vera")
    await _message(sqlite_db)
    row = task(KEY)
    row.project = "Vera"
    await add(sqlite_db, row)
    await _claim(joined)
    async with sqlite_db() as db:
        (await db.get(Item, (EVENT_KIND, "7"))).body = {"project": "vera", "event_id": 7, "via_mcp": True}
    assert (await _claim(joined))["lease_holder"] == "claude"
    async with sqlite_db() as db:
        (await db.get(RoomTaskRow, ("main", KEY))).lease_until = utc_naive_now() - timedelta(seconds=1)
    with pytest.raises(TaskBusy, match="после потери аренды"):
        await _claim(joined)
    assert (await _claim(fixed, "dot", "Acer_Vera"))["lease_holder"] == "dot"


@pytest.mark.parametrize("project", ["aibroker", "SIM", "other", None])
async def test_incoming_card_outside_the_pool_projects_keeps_its_claim_rules(sqlite_db, project):
    joined = await _join(sqlite_db, "claude", "Fresh")
    row = task(KEY)
    row.project = project
    await add(sqlite_db, row)
    assert await _open(sqlite_db, project) is None
    assert (await _claim(joined))["lease_holder"] == "claude"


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
            (await db.get(Item, (EVENT_KIND, "7"))).body = {"project": "personal", "event_id": 7, "via_mcp": False}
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
