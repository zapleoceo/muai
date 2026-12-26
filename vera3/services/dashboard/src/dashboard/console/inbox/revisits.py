"""Independent, fenced re-evaluation of related open questions in the original input jobs."""
from __future__ import annotations

from hashlib import sha256

from sqlalchemy import func, select
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow as Event
from vera_shared.db.models import ProjectMembershipRow as Member
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.inbox import attempts, policy
from vera_shared.inbox.clarification import KIND, answer_author
from vera_shared.inbox.project_rules import inbox_project_key
from vera_shared.office.answer_rule import is_agent
from vera_shared.office.intake_common import office_room
from vera_shared.redact_view import redact_view
from vera_shared.timeutil import utc_naive_now

from dashboard.console.inbox import history_scope, jobs, recovery, repo, revisit_match
from dashboard.console.inbox.policy import describe_preview

GUIDE = ("Перечитай открытый вопрос current_question с учётом явных правил владельца и проекта. "
         "Пример или examples из той же переписки служат только контекстом. Если примеров нет, "
         "решай по текущему входящему. При противоречиях уточни один конкретный вопрос без "
         "контактов и секретов, не повторяя уже известное. Это отдельная проверка. "
         "Ответ к примеру относится только к нему. Не переноси решение, поручение или разрешение. "
         "Оцени текущий контекст самостоятельно. При сомнении оставь вопрос владельцу.")


def _same_thread_only(row):
    meta = row.get("meta") or {}
    return bool(meta.get("message_thread_id") or meta.get("thread_id"))


def preview(row, question, chats):
    project = question.get("project") or row.get("project")
    safe = revisit_match.eligible(row, question, chats) and not _protected(question, row.get("receipt") or {})
    key = inbox_project_key(project)
    can_review = _same_thread_only(row) if key in (None, "unknown", "other") else key not in (
        "sim", "veranda", "itstep", "sinos")
    return {"source": row["source"], "project": project,
            "title": redact_view(describe_preview(row)[0])[:145] if safe else "",
            "can_revisit": safe and can_review,
            "revisiting": (question.get("revisit") or {}).get("state") == "queued"}


def _protected(*bodies):
    return any(history_scope.protected_facts(body) or body.get("state") in ("paused", "snoozed", "deferred")
               or any(body.get(k) for k in ("snoozed_until", "snooze_until", "deferred_until", "owner_paused",
                                             "paused", "deferred", "task_id", "pm_preparing", "manual_review",
                                             "manual_decision", "owner_resolved", "manual_override", "manual_retry"))
               for body in bodies)


async def _event(db, ident, *, lock=False):
    e = await db.get(Event, ident, with_for_update={"skip_locked": True} if lock else None,
                     populate_existing=True)
    if not e or e.triage_status == "hidden":
        return None
    receipt = await db.get(Item, (repo.RECEIPT, str(ident)), populate_existing=True)
    return {"id": ident, "source": e.source, "account": e.account, "project": e.project,
            "meta": e.metadata_ or {}, "triage": e.triage_metadata or {}, "content": (e.content_text or "")[:4000],
            "receipt": receipt.body if receipt else {}}


async def _scope(db, event, question, chats, *, independent=False):
    if not event or _protected(question, event["receipt"], event["meta"], event["triage"]):
        return None
    if not revisit_match.eligible(event, {**question, "answer": None}, chats, independent=independent):
        return None
    if event["receipt"].get("decision") == "action" or event["receipt"].get("review") is False:
        return None
    ident = event["id"]
    if await history_scope.excluded(db, [ident]) or await recovery._linked(db, ident):
        return None
    if await db.scalar(select(repo.Voice.task_id).where(repo.Voice.event_id == ident)) or await db.scalar(
            select(repo.Mail.task_ids).where(repo.Mail.event_id == ident)):
        return None
    choice = await policy.resolve_project(event, session=db)
    if choice.question and choice.reason != "unknown_project":
        return None
    projects = {inbox_project_key(v) for v in (choice.project, question.get("project"), event["project"],
                                                event["receipt"].get("project"))
                if v and v not in ("other", "unknown")}
    if not projects and _same_thread_only(event):
        return "unknown"
    if len(projects) != 1 or projects & {None, "sim", "veranda", "itstep", "sinos"}:
        return None
    return projects.pop()


async def _chats(db):
    return set(await db.scalars(select(Member.key).where(Member.project == "itstep", Member.kind == "chat")))


async def schedule(db, ident):
    source = await db.get(Item, (KIND, str(ident)))
    if not source or source.body.get("status") != "answered" or source.body.get("revisit_requested"):
        return 0
    if is_agent(answer_author(source.body)):
        return 0  # only the owner's answer is an example for other questions
    chats = await _chats(db)
    left = await _event(db, ident)
    # The origin receipt has just become pending because the owner answered it.
    if left:
        left["receipt"] = {k: v for k, v in left["receipt"].items() if k != "review"}
    project = await _scope(db, left, source.body, chats)
    count = 0
    if project:
        count = await _enqueue(db, left, source.body, project, chats)
    source.body = {**source.body, "revisit_requested": True, "revisiting": count}
    return count


async def resume_answer(ticket):
    """A non-panel reply (Telegram) reaches the same queue once its own job starts."""
    async with get_session() as db:
        if not await jobs.held(db, jobs.INPUT, ticket):
            return
        source = await db.get(Item, (KIND, ticket["id"]), with_for_update=True)
        if (source and source.body.get("room") == office_room() and not source.body.get("revisit_requested")
                and revisit_match.intent(source.body.get("answer") or "")):
            await schedule(db, int(ticket["id"]))


async def _enqueue(db, left, body, project, chats):
    query = select(Item.body, Event.metadata_, Event.triage_metadata, func.substr(Event.content_text, 1, 2000)).join(
        Event, Event.id == Item.body["event_id"].as_integer()).where(
        Event.source == left["source"], Event.account == left["account"], Event.triage_status != "hidden",
        Item.kind == KIND, Item.body["room"].as_string() == office_room(),
        Item.body["status"].as_string() == "open", Item.id != str(left["id"]),
    ).order_by(Item.body["at"].as_string().desc(), Item.id)
    stamp = jobs.stamp(utc_naive_now())
    signature = sha256(" ".join(body["answer"].casefold().split()).encode()).hexdigest()
    count = 0
    for candidate, meta, triage, content in await db.execute(query):
        previous = candidate.get("revisit") or {}
        if (candidate.get("answer") or previous.get("state") == "queued" or previous.get("key") == signature
                or _protected(candidate)):
            continue
        row = {"source": left["source"], "account": left["account"],
               "meta": meta, "triage": triage, "content": content}
        if not revisit_match.matches(left, body, row, candidate):
            continue
        locked = await _lock_target(db, candidate)
        if not locked:
            continue
        job, row, item = locked
        if (not revisit_match.matches(left, body, row, candidate)
                or await _scope(db, row, candidate, chats) != project):
            continue
        marker = {"source": left["id"], "project": project, "key": signature}
        _queue(db, item, job, marker, stamp)
        count += 1
    return count


async def _lock_target(db, candidate):
    # Same order as an owner reply. Skip concurrent replies and leased input jobs.
    ident = candidate["event_id"]
    key = str(ident)
    job = await db.get(Item, (jobs.INPUT, key))
    if job:
        job = await db.get(Item, (jobs.INPUT, key), with_for_update={"skip_locked": True}, populate_existing=True)
        if not job or job.body.get("fence") or job.body.get("due") or _protected(job.body):
            return None
    row = await _event(db, ident, lock=True)
    if not row:
        return None
    item = await db.get(Item, (KIND, key), with_for_update={"skip_locked": True}, populate_existing=True)
    if not item or item.body != candidate:
        return None
    return job, row, item


def _queue(db, item, job, marker, stamp):
    if not job:
        job = Item(kind=jobs.INPUT, id=item.id, body={"id": item.id, "at": stamp})
        db.add(job)
    job.body = {**job.body, "state": "queued", "due": stamp, "revisit": marker}
    item.body = {**item.body, "revisit": {**marker, "state": "queued"}, "delivery": "manual"}


async def _context(db, ticket):
    marker = ticket["revisit"]
    source = await db.get(Item, (KIND, str(marker["source"])))
    target = await db.get(Item, (KIND, ticket["id"]), populate_existing=True)
    if (not source or not target or source.body.get("room") != office_room()
            or target.body.get("room") != office_room() or target.body.get("status") != "open"
            or target.body.get("answer") or target.body.get("revisit") != {**marker, "state": "queued"}
            or source.body.get("status") != "answered" or not source.body.get("revisit_requested")):
        return None
    left = await _event(db, marker["source"])
    right = await _event(db, int(ticket["id"]))
    if not left or not right or not revisit_match.matches(left, source.body, right, target.body):
        return None
    left["receipt"] = {k: v for k, v in left["receipt"].items() if k != "review"}
    chats = await _chats(db)
    if (await _scope(db, left, source.body, chats) != marker["project"]
            or await _scope(db, right, target.body, chats) != marker["project"]):
        return None
    return {"question": redact_view(source.body["question"])[:300],
            "example": redact_view(source.body["answer"])[:1000],
            "current_question": redact_view(target.body["question"])[:300]}


async def prepare(ticket, row):
    async with get_session() as db:
        if not await jobs.held(db, jobs.INPUT, ticket):
            return False
        if ticket["revisit"].get("batch"):
            from dashboard.console.inbox.reread import current
            example = await current(db, ticket)
        else:
            example = await _context(db, ticket)
        if not example:
            return False
        row["_renew_budget"] = True
        row["_related_example"] = example
        return True


def closing(result) -> dict:
    """Итог перечитанного вопроса. Нужный ответ владельца остаётся в ожидании вместе с черновиком."""
    waits = "reply_needed" in ((result.get("_dispatcher") or {}).get("reaction"), result.get("dispatcher_reaction"))
    outcome = result.get("outcome") if waits or result.get("own") else None
    return {"dispatcher_reaction": "reply_needed" if waits else "no_action",
            "reason": f"Агент: {outcome}" if outcome else "Повторный разбор · действия не требуются"}


async def finish(ticket, result):
    # Never create/route tasks, issue external actions or synthesize an owner answer here.
    async with get_session() as db:
        job = await jobs.held(db, jobs.INPUT, ticket)
        if not job or job.body.get("revisit") != ticket["revisit"]:
            return
        await db.get(Event, int(ticket["id"]), with_for_update=True)
        item = await db.get(Item, (KIND, ticket["id"]), with_for_update=True)
        marker = ticket["revisit"]
        if item and item.body.get("revisit") == {**marker, "state": "queued"}:
            valid = bool(result and await _context(db, ticket))
            audit = result.get("_dispatcher") or {}
            score = audit.get("confidence", result.get("confidence"))
            quiet = (valid and result.get("route") in ("memory", "noise") and not result.get("review")
                     and not result.get("question") and result.get("project") == marker["project"]
                     and type(score) in (int, float) and policy.confidence_threshold() <= score <= 1)
            state = "resolved" if quiet else "needs_owner" if valid else "skipped"
            item.body = {**item.body, "revisit": {**marker, "state": state, "at": jobs.stamp(utc_naive_now())}}
            if quiet:
                item.body = {**item.body, "status": "resolved"}
                receipt = await db.get(Item, (repo.RECEIPT, ticket["id"]), with_for_update=True)
                if receipt:
                    receipt.body = {**receipt.body, "decision": result["route"], "review": False,
                                    "clarification": False, **closing(result)}
            if audit:
                await attempts.record_batch(db, audit["item_id"], audit["attempts"])
        job.body = {k: v for k, v in job.body.items() if k != "revisit"}
        jobs.finish(job, "decided")
