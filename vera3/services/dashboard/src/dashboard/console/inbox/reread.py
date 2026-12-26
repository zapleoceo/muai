"""Owner-triggered reread. Persist only hashes and references, never a copied answer."""
from __future__ import annotations

import json
import re
from hashlib import sha256

from fastapi import HTTPException
from sqlalchemy import String, cast, select, text
from vera_shared.db.models import EventRow as Event
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.inbox import attempts, business, live_dispatcher, policy
from vera_shared.inbox.clarification import KIND, answer_author
from vera_shared.inbox.routing import OUTAGES
from vera_shared.office.answer_rule import is_agent
from vera_shared.office.intake_common import office_room
from vera_shared.redact_view import redact_view
from vera_shared.timeutil import utc_naive_now

from dashboard.console.inbox import (
    dispatch,
    jobs,
    recovery_query,
    repo,
    revisit_match,
    revisits,
    routing_gate,
)
from dashboard.console.inbox.policy import CHANNELS
from dashboard.console.studio_team import state as st


def _digest(value):
    return sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


async def _examples(db, row, body, project, chats):
    identity = policy.source_identity(row["source"], row["account"] or "", row["meta"])
    if not identity:
        return []
    query = select(Item.body, Event.metadata_).join(
        Event, Event.id == Item.body["event_id"].as_integer()).where(
        Item.kind == KIND, Item.body["room"].as_string() == office_room(),
        Item.body["status"].as_string() == "answered",
        Event.source == row["source"], Event.account == row["account"], Event.triage_status != "hidden",
    ).order_by(Item.body["answered_at"].as_string().desc(), Item.id.desc())
    if row["source"] in ("telegram", "whatsapp", "zalo"):
        query = query.where(cast(Event.metadata_["chat_id"].as_string(), String) == str(row["meta"]["chat_id"]))
    examples = []
    for old, meta in await db.execute(query):
        if (old.get("via_mcp") or is_agent(answer_author(old)) or not old.get("answer") or not old.get("question")
                or policy.source_identity(row["source"], row["account"] or "", meta or {}) != identity):
            continue
        left = await revisits._event(db, old["event_id"])
        if not left or not revisit_match.matches(left, old, row, body):
            continue
        left["receipt"] = {k: v for k, v in left["receipt"].items() if k != "review"}
        if await revisits._scope(db, left, old, chats) != project:
            continue
        example = {"question": redact_view(old["question"])[:300], "example": redact_view(old["answer"])[:1000]}
        if example not in examples:
            examples.append(example)
        if len(examples) == 3:
            break
    return examples


async def _snapshot(db, row, body, chats):
    if (not row or row["source"] not in CHANNELS or body.get("status") != "open"
            or body.get("room") != office_room() or body.get("answer") or not body.get("question")
            or row["receipt"].get("decision") in ("action", "pending")
            or row["receipt"].get("reaction") == "finance"
            or row["receipt"].get("dispatcher_reaction") == "to_finance"
            or any(row["receipt"].get(k) for k in ("tx_id", "owner_action_id", "manual"))
            or await db.get(Item, ("office_pm", f"vera-inbox-{row['id']}"))
            or await db.scalar(select(recovery_query.protected(str(row["id"]))))):
        return None
    project = await revisits._scope(db, row, body, chats, independent=True)
    if not project or project == "unknown":
        return None
    choice = await policy.resolve_project(row, session=db)
    if (choice.question or choice.project != project
            or (choice.reason != "verified" and "event" not in choice.evidence)):
        return None
    rules = await policy.load_policy(project, "dispatcher", session=db)
    if not rules.allowed:
        return None
    match = {**body, "question": body.get("initial_question") or body["question"]}
    examples = await _examples(db, row, match, project, chats)
    facts = {k: v for k, v in row.items() if k != "receipt"}
    key = _digest([facts, project, choice.evidence, rules.receipt, examples])
    marker = {"batch": True, "project": project, "key": key, "question_hash": _digest(body["question"])}
    return marker, {"current_question": redact_view(body["question"])[:300], "examples": examples}


async def revisit_open() -> dict:
    counts = {"queued": 0, "pending": 0, "skipped": 0}
    async with st.atomic(), st._use() as db:
        cfg = await st.find("inbox", "config") or {}
        if (not cfg.get("enabled") or not cfg.get("fast_dispatch") or cfg.get("fast_paused")
                or (await live_dispatcher.read_state(db))["owner_paused"]):
            raise HTTPException(409, "Быстрый разбор приостановлен")
        chats = await revisits._chats(db)
        rows = list(await db.scalars(select(Item.body).where(
            Item.kind == KIND, Item.body["room"].as_string() == office_room(),
            Item.body["status"].as_string() == "open").order_by(Item.id)))
        stamp = jobs.stamp(utc_naive_now())
        for body in rows:
            previous = body.get("revisit") or {}
            if previous.get("state") == "queued":
                counts["pending"] += 1
                continue
            locked = await revisits._lock_target(db, body)
            if locked:
                job, row, item = locked
                snapshot = await _snapshot(db, row, body, chats)
                if snapshot and (previous.get("key") != snapshot[0]["key"] or previous.get("state") == "skipped"):
                    revisits._queue(db, item, job, snapshot[0], stamp)
                    counts["queued"] += 1
                    continue
            counts["skipped"] += 1
        if counts["queued"] and db.get_bind().dialect.name == "postgresql":
            await db.execute(text("SELECT pg_notify('inbox_dispatch', '')"))
    return counts


async def current(db, ticket):
    cfg = await db.get(Item, ("inbox", "config"))
    if not cfg or cfg.body.get("fast_paused") or (await live_dispatcher.read_state(db))["owner_paused"]:
        return None
    marker = ticket["revisit"]
    item = await db.get(Item, (KIND, ticket["id"]), populate_existing=True)
    if not item or item.body.get("revisit") != {**marker, "state": "queued"}:
        return None
    row = await revisits._event(db, int(ticket["id"]))
    snapshot = await _snapshot(db, row, item.body, await revisits._chats(db))
    return snapshot[1] if snapshot and snapshot[0] == marker else None


def _question(result):
    value = result.get("question")
    if not isinstance(value, str):
        return None
    question = " ".join(value.split())
    if (not 8 <= len(question) <= 180 or dispatch.context.brief(question) != question or not question.endswith("?") or question.count("?") != 1
            or redact_view(question) != question or re.search(r"@|://|[<>]|\d{6,}", question)
            or question in ("Как поступить с этим входящим?", "Что сделать с этим входящим?", "Как поступить с этим сообщением?")):
        return None
    return question


async def complete(ticket, row, result, commit):
    # Use the same Studio transaction for the question, the original input job and any PM intake.
    async with st.atomic(), st._use() as db:
        job = await jobs.held(db, jobs.INPUT, ticket)
        marker = ticket["revisit"]
        if not job or job.body.get("revisit") != marker:
            return None
        key = ticket["id"]
        await db.get(Event, int(key), with_for_update=True)
        item = await db.get(Item, (KIND, key), with_for_update=True)
        receipt = await db.get(Item, (repo.RECEIPT, key), with_for_update=True)
        job.body = {k: v for k, v in job.body.items() if k != "revisit"}
        if not item or item.body.get("revisit") != {**marker, "state": "queued"}:
            jobs.finish(job, "decided")
            return None
        valid = bool(result and not revisits._protected(job.body) and await current(db, ticket)
                     and result.get("project") == marker["project"]
                     and await routing_gate.current(db, row, result))
        route = result.get("route")
        audit = result.get("_dispatcher") or {}
        score = audit.get("confidence", result.get("confidence"))
        confident = (type(score) in (int, float) and policy.confidence_threshold() <= score <= 1)
        verified_news = (route == "memory" and result.get("project") == "news"
                         and policy.SOURCE_KIND in (result.get("evidence") or [])
                         and result.get("reaction") == "no_action")
        safe = (valid and (confident or verified_news) and not result.get("review")
                and not result.get("question") and not result.get("linked") and not result.get("same"))
        handoff = safe and route in (*dispatch.ROLES, "to_finance")
        quiet = safe and route in ("memory", "noise")
        failed = audit.get("by") in OUTAGES
        state = "resolved" if quiet or handoff else "needs_owner" if valid and not failed else "skipped"
        item.body = {**item.body, "revisit": {**marker, "state": state, "at": jobs.stamp(utc_naive_now())}}
        if handoff:
            item.body = {**item.body, "status": "resolved", "project": marker["project"]}
            if receipt:
                receipt.body = {**receipt.body, "decision": "pending", "review": False, "clarification": True}
            await db.flush()
            outcome = await commit({**ticket, "clarification": True}, row, result)
            saved = await st.find(repo.RECEIPT, key)
            if not saved or not (saved.get("task_id") or saved.get("dispatcher_reaction") == "to_finance"
                                 or saved.get("project_rule") == business.RULE):
                raise ValueError("handoff not committed")
            return outcome
        if quiet:
            item.body = {**item.body, "status": "resolved", "project": marker["project"]}
            if receipt:
                receipt.body = {**receipt.body, "decision": route, "review": False, "clarification": False,
                                "project": marker["project"], "question": None,
                                **revisits.closing(result)}
        elif (valid and (route == "ask" or result.get("review")) and (question := _question(result))):
            item.body = {**item.body, "question": question, "project": marker["project"],
                         "initial_question": item.body.get("initial_question") or item.body["question"]}
            if receipt:
                receipt.body = {**receipt.body, "question": question, "review": True,
                                "project": marker["project"], "reason": "Вопрос владельцу · " + question}
        jobs.finish(job, "decided")
        if audit:
            from dashboard.console.inbox.rapid import DispatcherReceipt
            await attempts.record_batch(db, audit["item_id"], audit["attempts"])
            return DispatcherReceipt(audit["item_id"], None)
        return None
