"""Reads the Inbox: owner answers to clarifications and which events may give feedback at all."""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import String, and_, cast, select
from sqlalchemy.orm import aliased
from vera_shared.db.models import EventRow as Event
from vera_shared.db.models_console import ConsoleStudioItemRow as Doc
from vera_shared.inbox.clarification import KIND as CLARIFICATION
from vera_shared.inbox.clarification import answer_author
from vera_shared.knowledge.event_context import load_contexts
from vera_shared.office.answer_rule import is_agent
from vera_shared.office.intake_common import office_room
from vera_shared.room.personal import private_project
from vera_shared.room.privacy import personal_card_events

from dashboard.console.prompt_feedback_rows import _row, _topics, _utc


async def _eligible(db, ids):
    from dashboard.console.inbox import history_scope
    from dashboard.console.inbox.policy import CHANNELS, SYSTEM, visible

    eligible = {}
    finance = aliased(Doc)
    for index in range(0, len(ids), 200):
        page = ids[index:index + 200]
        allowed = set(page) - await history_scope.excluded(db, page)
        for ident, project, source, meta, decision in await db.execute(select(
                Event.id, Event.project, Event.source, Event.metadata_, finance.body["decision"].as_string())
                .outerjoin(finance, and_(finance.kind == "finance_event_result", finance.id == cast(Event.id, String)))
                .where(Event.id.in_(allowed), Event.triage_status != "hidden", Event.source.in_(CHANNELS + SYSTEM))):
            if visible({"source": source, "meta": meta}):
                eligible[ident] = project, "finance" if decision == "clarify" else "dispatcher"
    return eligible


async def _personal_events(db, ids):
    """Events that are personal themselves, undecided ones included, or have a personal card."""
    if not ids:
        return set()
    contexts = await load_contexts(db, ids, unmarked_is_personal=True)
    return {ident for ident, context in contexts.items() if context.private} | await personal_card_events(db, set(ids))


async def _inbox(db, start, end, pending):
    from dashboard.console.inbox import history_scope

    answers = {}
    for key, body in await db.execute(select(Doc.id, Doc.body).where(
            Doc.kind == CLARIFICATION, Doc.body["room"].as_string() == office_room(),
            Doc.body["status"].as_string() == "answered",
            Doc.body["answered_at"].as_string() >= start.isoformat(),
            Doc.body["answered_at"].as_string() < end.isoformat())):
        event_id = body.get("event_id")
        if (type(event_id) is int and 0 < event_id < 2**63 and str(event_id) == key and not body.get("via_mcp")
                and not is_agent(answer_author(body))
                and isinstance(body.get("answer"), str) and not history_scope.protected_facts(body)
                and not private_project(body.get("project"))):
            answers[event_id] = body
    ids = sorted(set(answers) | {p[0] for p in pending if type(p[0]) is int})
    personal = await _personal_events(db, ids)
    eligible = await _eligible(db, [ident for ident in ids if ident not in personal])
    rows = []
    for ident, (project, agent) in eligible.items():
        if body := answers.get(ident):
            at = _utc(datetime.fromisoformat(body["answered_at"]))
            context = "Уточнение входящего · " + _topics(body.get("question") or "")
            rows.append(_row(f"inbox-{ident}", at, "clarification", body.get("project") or project,
                             agent, context, body["answer"], f"#event:{ident}"))
    for ident, key, at, kind, label in pending:
        if ident in eligible:
            rows.append(_row(key, at, kind, eligible[ident][0], "dispatcher", "Входящие", label, f"#event:{ident}"))
    return rows
