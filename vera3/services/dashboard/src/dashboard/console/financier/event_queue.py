"""Read dispatcher handoffs, never raw messages. Keep one current decision per event in Studio (084)."""
from __future__ import annotations

from collections import Counter
from typing import Any

from sqlalchemy import (
    ColumnElement,
    String,
    and_,
    bindparam,
    cast,
    func,
    or_,
    select,
    text,
)
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow as Event
from vera_shared.db.models_console import ConsoleStudioItemRow as Doc
from vera_shared.db.models_inbox import InboxItemRow as Item
from vera_shared.db.models_money import EventMoneyRow as Money
from vera_shared.inbox import business, event_repo
from vera_shared.inbox.clarification import KIND as QUESTION
from vera_shared.inbox.clarification import answer_fields, is_answered
from vera_shared.inbox.policy import (
    Policy,
    configured_project_keys,
    load_policy,
    verified_choices,
)
from vera_shared.inbox.project_rules import inbox_project_key
from vera_shared.inbox.routing import JIRA_ONLY
from vera_shared.office.intake_common import office_room
from vera_shared.projects.rules import BEER_AI
from vera_shared.projects.source_identity import is_sepay_sender, is_veranda_mail
from vera_shared.redact_view import redact_view
from vera_shared.timeutil import utc_naive_now

from dashboard.console.financier import flag, legacy_evidence, media_wait
from dashboard.console.financier.suggestions import fingerprint
from dashboard.console.inbox import clarifications

KIND = "finance_event_result"
LABELS = {"include": "Учесть", "exclude": "Исключить", "clarify": "Уточнить"}
NO_OPERATION = "no_operation"  # set by event_outcome, never by the model


def terminal_question(question: dict, event_id: int) -> str | None:
    """Only the current event's own completed question is evidence of closure."""
    if question.get("room") != office_room() or question.get("event_id") != event_id:
        return None
    if is_answered(question, event_id):
        return "answered"
    if question.get("status") == "resolved":
        answer = question.get("answer")
        return "answered" if isinstance(answer, str) and answer.strip() else "resolved"
    return None


def without_financial_evidence(row: dict) -> bool:
    return not (row.get("tx_id") or row.get("money") or row.get("operation"))


def answer_route_input(event: dict, question: dict, revision: str, candidates: list[str]) -> str:
    """Fingerprint the exact, scoped evidence without persisting any answer or account text."""
    return fingerprint(revision, event.get("source"), event.get("account"), question.get("room"),
                       question.get("event_id"), question.get("status"), question.get("answered_at"),
                       question.get("answered_by"), question.get("via_mcp"), question.get("answer"), candidates)


def apply_answer_route(row: dict, event: dict, question: dict, before: dict, choice: Any,
                       candidates: list[str], revision: str, denied_policies: dict[str, Policy] | None = None) -> str:
    """Canonical binding first; an inferred route belongs only to this finance review input."""
    if row["project"] is not None or terminal_question(question, row["event_id"]) != "answered":
        return revision
    route_input = answer_route_input(event, question, revision, candidates)
    if choice is not None:
        # A conflicting/protected verified source must not be overridden by an AI suggestion.
        if choice.reason == "verified" and choice.project in candidates:
            row["project"] = choice.project
            return fingerprint(revision, route_input, choice.project, choice.evidence)
        return revision
    if not candidates:
        return revision
    if before.get("decision") not in (None, "clarify") and before.get("revision") == revision:
        return revision  # do not open an already completed finance review of this input
    previous_route = before.get("project_route") or {}
    row["route_input"] = route_input
    if previous_route.get("input") == route_input:
        selected = previous_route.get("project")
        if selected in candidates:
            row["project"] = selected
            row["project_route"] = previous_route
            return fingerprint(revision, route_input, selected)
        # A stored null route is a genuine unresolved selection, not a money verdict.
        if selected is None:
            denied = previous_route.get("denied_project")
            policy = (denied_policies or {}).get(denied)
            if (denied in candidates and policy and policy.allowed and policy.project == denied
                    and policy.agent == "finance" and policy.receipt != previous_route.get("denied_policy")):
                # Existing answer-based selection is still current. A newly valid
                # policy needs only the ordinary finance review, not a second AI route.
                row["project"] = denied
                row["project_route"] = {k: v for k, v in previous_route.items() if k not in ("denied_project", "denied_policy")}
                row["project_route"]["project"] = denied
                return fingerprint(revision, route_input, denied)
            row["project_route"] = previous_route
            return revision
    row["route_pending"] = True
    row["route_candidates"] = candidates
    row["route_answer_kind"] = ("agent" if event.get("answer_agent") or question.get("via_mcp")
                                else "owner" if question.get("answered_by") == "owner" else "unknown")
    return revision


def in_queue() -> ColumnElement[bool]:
    """Items of the Financier. One with a project card made by `event_outcome` stays, a statement may come later."""
    carded = select(Doc.id).where(Doc.kind == KIND, Doc.id == Item.source_ref,
                                  Doc.body["card"].as_string().is_not(None)).exists()
    return and_(Item.source_kind == "event", Item.status == "decided",
                or_(and_(Item.reaction == "to_finance", Item.task_id.is_(None)), carded))


async def handoffs(db: AsyncSession, *, ids: list[int], lock: bool = False) -> list[dict[str, Any]]:
    """What the Financier may review. The last guard: reports of a business project never get here."""
    return (await _split(db, ids, lock))[0]


async def reports(db: AsyncSession, *, ids: list[int], lock: bool = False) -> dict[int, str]:
    """Handed over earlier, but these are ordinary reports of a business project without an operation."""
    return (await _split(db, ids, lock))[1]


async def _split(db: AsyncSession, ids: list[int], lock: bool, *,
                 progress_view: bool = False) -> tuple[list[dict[str, Any]], dict[int, str]]:
    query = select(Item, Event.id, Event.project, Event.source, Event.account, Event.metadata_, Event.nature,
                   Event.triage_metadata, Event.triage_status, Event.content_text, Event.occurred_at, Event.source_event_id).join(
        Event, Item.source_ref == cast(Event.id, String)).where(
        in_queue(), Event.triage_status.is_distinct_from("hidden"))
    query = query.where(Event.id.in_(ids))
    if lock:
        await db.execute(select(Event.id).where(Event.id.in_(ids)).with_for_update())
        query = query.with_for_update(of=Item)
    rows = await db.execute(query.order_by(Item.id.desc()))
    batch, events, actual_projects, source_ids = [], [], {}, {}
    for item, ident, project, source, account, meta, nature, triage, status, content, at, source_id in rows:
        receipt = item.kv_receipt or {}
        if (is_sepay_sender(source, meta) or is_veranda_mail(source, account, meta)
                or is_veranda_mail(item.source, item.account, meta)
                or receipt.get("project_rule") in ("veranda_mail", "veranda_sepay")):
            continue
        batch.append({"event_id": ident, "item_id": item.id, "source": source,
                      "project": inbox_project_key(receipt.get("project") or project),
                      "tx_id": item.tx_id})
        actual_projects[ident] = project
        source_ids[ident] = source_id
        events.append({"id": ident, "source": source, "account": account, "meta": meta, "nature": nature,
                       "triage": triage, "status": status, "content": content, "at": at})
    if not batch:
        return [], {}
    keys = [row["event_id"] for row in batch]
    links = await db.execute(text(
        "SELECT event_id, min(tx_id) FROM fin_tx_links WHERE kind='receipt' AND event_id IN :ids"
        " GROUP BY event_id HAVING count(*)=1").bindparams(bindparam("ids", expanding=True)), {"ids": keys})
    linked = dict(links.all())
    questions = dict((await db.execute(select(Doc.id, Doc.body).where(
        Doc.kind == QUESTION, Doc.id.in_([str(k) for k in keys])))).all())
    answers = {key: body.get("answered_at") for key, body in questions.items()}
    trusted = await verified_choices(events, db)
    choices = {ident: choice for ident, choice in trusted.items() if choice.reason == "verified"}
    for event in events:
        event.update(answer_fields(questions.get(str(event["id"]), {})))
    kept = await business.confirmed(db, events, choices)
    needs_route = any(row["project"] is None
                      and terminal_question(questions.get(str(row["event_id"]), {}), row["event_id"]) == "answered"
                      for row in batch)
    candidates = (sorted((await configured_project_keys(db)) - JIRA_ONLY - {BEER_AI, "unknown", "none", "unclassified"})
                  if needs_route else [])
    facts: dict[int, list[dict]] = {}
    for money in (await db.execute(select(Money.event_id, Money.amount, Money.currency, Money.origin,
                                          Money.occurred_at).where(Money.event_id.in_(keys))
                                   .order_by(Money.id))).mappings():
        facts.setdefault(money["event_id"], []).append(dict(money))
    saved = await decisions(db, batch)
    # Policy denial is rare. Recheck each distinct denied candidate at most
    # once in this page, not the entire project catalogue for every event.
    denied = {route["denied_project"] for old in saved.values()
              if (route := old.get("project_route") or {}).get("denied_project") in candidates}
    denied_policies = {key: await load_policy(key, "finance", db) for key in sorted(denied)}
    media = {event["id"]: event for event in events}
    chats = None
    for row in batch:
        before = saved.get(row["event_id"], {})
        if before.get("operation"):  # a new input, so the message is reviewed again
            row["operation"] = before["operation"]
        if before.get("media"):
            row["media"] = before["media"]
        if before.get("decision") in media_wait.REASONS:  # recognized, failed for good or queued again
            state = media_wait.state(media[row["event_id"]], utc_naive_now())
            if state != before["decision"]:
                row["media"] = state
        row["tx_id"] = row["tx_id"] or linked.get(row["event_id"])
        row["money"] = facts.get(row["event_id"], [])
        key = str(row["event_id"])
        revision = fingerprint(row, answers.get(key))
        question = questions.get(key, {})
        revision = apply_answer_route(row, media[row["event_id"]], question, before,
                                      trusted.get(row["event_id"]), candidates, revision, denied_policies)
        # Read-side state only: never persist the question or its answer in the finance review.
        row["terminal_question"] = terminal_question(question, row["event_id"])
        if row["terminal_question"] == "answered":
            # Source version for a typed reviewer receipt. This is the exact handoff
            # already read above, not another source read or a model payload.
            event = media[row["event_id"]]
            row["review_source_stamp"] = fingerprint(event, source_ids[row["event_id"]], actual_projects[row["event_id"]], question)
        if row["terminal_question"] == "answered" and row["project"] == "personal":
            event = media[row["event_id"]]
            actual = actual_projects[row["event_id"]]
            if legacy_evidence.eligible(event, actual):
                said = answer_fields(question)
                answer_facts = legacy_evidence.answer_facts(row["event_id"], said.get("owner_answer"), said.get("answer_agent"))
                if answer_facts:
                    if chats is None:
                        chats = await event_repo.work_chats()
                    if (context := legacy_evidence.current_context(event, actual, chats)) and (matched := legacy_evidence.grounded(answer_facts, context)):
                        row["legacy_answer_facts"] = matched
                        row["legacy_context"] = context
        if row["terminal_question"] == "answered" and isinstance(question.get("question"), str):
            row["terminal_prompt"] = redact_view(question["question"])
        if progress_view:
            if not question:
                row["question_scope_reason"] = "missing_question"
            elif question.get("room") != office_room():
                row["question_scope_reason"] = "different_room"
            elif question.get("event_id") != row["event_id"]:
                row["question_scope_reason"] = "different_event"
            if question.get("room") == office_room() and question.get("event_id") == row["event_id"]:
                row["progress_question"] = question
        row["revision"] = revision
        if before.get("card"):
            row["card"] = before["card"]
        choice = choices.get(row["event_id"])
        row["business"] = bool(choice and choice.project in business.BUSINESS_PROJECTS)
    return [row for row in batch if row["event_id"] not in kept], kept


async def decisions(db: AsyncSession, items: list[dict]) -> dict[int, dict]:
    keys = [str(item["event_id"]) for item in items]
    if not keys:
        return {}
    return {int(key): body for key, body in await db.execute(
        select(Doc.id, Doc.body).where(Doc.kind == KIND, Doc.id.in_(keys)))}


def _mismatch_reason(item: dict, review: dict) -> str | None:
    if review.get("waiting") is not True:
        return "waiting_flag_unset"
    if reason := item.get("question_scope_reason"):
        return reason
    prompt = redact_view(str(review.get("reason") or "").strip())
    if not prompt:
        return "empty_prompt"
    if prompt != item.get("progress_question", {}).get("question"):
        return "different_prompt"
    return None


def _progress_bucket(item: dict, review: dict, visible: dict[str, str]) -> str:
    current = review.get("revision") == item["revision"]
    decision = review.get("decision")
    if not decision:
        return "unreviewed"
    if decision != "clarify":
        if not current:
            return "changed"
        return "media_pending" if decision == media_wait.WAITING else "done"
    question = item.get("progress_question", {})
    if not current:
        return "changed"
    if item.get("route_pending"):
        return "project_route_pending"
    if item.get("terminal_question"):
        # A completed inbox question is NOT a completed finance decision. The
        # cadence settles old no-evidence reviews; genuine unresolved facts stay visible.
        return ("closed_question_pending" if without_financial_evidence(item)
                and review.get("closed_question_reviewed") is not True else "question_unavailable")
    prompt = redact_view(str(review.get("reason") or "").strip())
    status = question.get("status")
    if _mismatch_reason(item, review):
        return "question_mismatch"
    if status == "open" and current and visible.get(str(item["event_id"])) == prompt:
        return "waiting_owner"
    return "question_unavailable"


async def progress() -> dict[str, int | dict[str, int]]:
    """Все финансовые события и обезличенные причины оставшейся обработки."""
    count = {"total": 0, "done": 0, "waiting_owner": 0, "left": 0}
    mismatch_reasons: Counter[str] = Counter()
    left_reasons: Counter[str] = Counter()
    reviewer_outcomes: Counter[str] = Counter()
    async with get_session() as db:
        for name, kind, field, value in (
                ("closed_reports", QUESTION, "closed_by", business.RULE),
                ("closed_no_operation", QUESTION, "closed_by", NO_OPERATION),
                ("no_operation", KIND, "decision", NO_OPERATION),
                ("waiting_recognition", KIND, "decision", media_wait.WAITING),
                ("unread_media", KIND, "decision", media_wait.UNREAD)):
            count[name] = int(await db.scalar(select(func.count()).select_from(Doc).where(
                Doc.kind == kind, Doc.body[field].as_string() == value)) or 0)
    before = None
    while True:
        async with get_session() as db:
            query = select(Item.id, Item.source_ref).where(in_queue())
            if before is not None:
                query = query.where(Item.id < before)
            page = (await db.execute(query.order_by(Item.id.desc()).limit(500))).all()
            if not page:
                result: dict[str, int | dict[str, int]] = {**count}
                if left_reasons:
                    result["left_reasons"] = dict(left_reasons)
                if mismatch_reasons:
                    result["question_mismatch_reasons"] = dict(mismatch_reasons)
                if reviewer_outcomes:
                    result["reviewer_outcomes"] = dict(reviewer_outcomes)
                return result
            before = page[-1].id
            ids = [int(ref) for _, ref in page if ref.isdecimal() and int(ref) < 2**63]
            items, _ = await _split(db, ids, False, progress_view=True) if ids else ([], {})
            docs = await decisions(db, items)
        open_ids = [item["event_id"] for item in items if item.get("progress_question", {}).get("status") == "open"]
        visible = {question["event_id"]: question["question"] for question in await clarifications.pending(ids=open_ids)}
        for item in items:
            count["total"] += 1
            review = docs.get(item["event_id"], {})
            receipt = review.get("reviewer_receipt") or {}
            if (receipt.get("source_stamp") == item.get("review_source_stamp") and receipt.get("source_stamp")
                    and receipt.get("revision") == item["revision"] and receipt.get("policy") == review.get("policy")):
                status = receipt.get("result") if receipt.get("status") == "consumed" else receipt.get("status")
                if status in {"pending", "verified_no_operation", "verified_already_recorded", "candidate", "unresolved", "denied", "stale"}:
                    reviewer_outcomes[status] += 1
            bucket = _progress_bucket(item, review, visible)
            if bucket in ("done", "waiting_owner"):
                count[bucket] += 1
            else:
                count["left"] += 1
                left_reasons[bucket] += 1
                if bucket == "question_mismatch":
                    mismatch_reasons[_mismatch_reason(item, docs[item["event_id"]])] += 1


async def event_results(ids: list[int]) -> dict[int, str]:
    if not ids or not flag.enabled():
        return {}
    async with get_session() as db:
        items = await handoffs(db, ids=ids)
        docs = await decisions(db, items)
    results = {}
    for item in items:
        body = docs.get(item["event_id"], {})
        label = {**LABELS, **dict.fromkeys((NO_OPERATION, *media_wait.REASONS), "Информация проекта")}.get(body.get("decision"))
        if label and body.get("revision") == item["revision"]:
            results[item["event_id"]] = f"Финансист · {label} · {body['reason']}"
    return results
