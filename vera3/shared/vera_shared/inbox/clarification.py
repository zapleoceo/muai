"""One question per inbox event. The answer and the single requeue commit together."""
from __future__ import annotations

import re
import unicodedata
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.inbox.wake import COUNTERS
from vera_shared.office.intake_common import office_room
from vera_shared.pult_bridge import VIA_MCP
from vera_shared.redact_view import redact_view
from vera_shared.timeutil import utc_naive_now

KIND = "inbox_clarification"
# The question did not reach the owner, so the coordinators must learn about it.
UNASKED = "unasked"
# Where an input belongs and what to do with it is the work of the assistants.
_ROUTE = (r"что сделать|как поступить|к чему отнести|куда отнести|кому передать|что изображено"
          r"|что именно .*потребовал|что делать|уточни(?:те)? по входящему|что с этим|входящему №"
          r"|как(?:ому|ой) проект")
_INBOX_CARD = re.compile(r"vera-inbox-([1-9][0-9]{0,18})")


def is_answered(question: dict[str, object], event_id: int) -> bool:
    """The question row alone tells whether the owner answered. Flags on receipts and jobs can be lost."""
    answer = question.get("answer")
    return (question.get("room") == office_room() and question.get("event_id") == event_id
            and question.get("status") == "answered" and isinstance(answer, str) and bool(answer.strip()))


def _recent(event: EventRow, since: str | None, now: datetime) -> bool:
    if not since or not now - timedelta(days=1) <= event.occurred_at <= now:
        return False
    try:
        start = datetime.fromisoformat(since)
    except (ValueError, TypeError):
        return False
    if start.tzinfo:
        start = start.astimezone(UTC).replace(tzinfo=None)
    return event.received_at >= start and event.occurred_at >= start


def decision_context(value: object, question: str) -> str:
    if not isinstance(value, str):
        return ""
    summary = unicodedata.normalize("NFKC", value).strip()
    if (not 14 <= len(summary) <= 140 or summary == question.rstrip("?")
            or redact_view(summary) != summary
            or any(unicodedata.category(c).startswith("C") for c in summary)
            or re.search(r"@|://|[^\W_][.。｡][^\W\d_]|[<>?№]|\d{6,}|(?:\d[\s()-]*){9}"
                         r"|входящ(?:ее|ему|его) сообщени|(?:пароль|код входа|токен|секрет)", summary, re.I)):
        return ""
    return summary


async def telegram_allowed(db: AsyncSession, event: EventRow, question: str, project: str | None,
                           now: datetime, *, required: bool = False) -> bool:
    """Check both at enqueue and immediately before claiming a delivery, including retries.

    `required`: the dispatcher itself said that only the owner can decide. The marks of the first triage
    do not overrule it."""
    meta = event.metadata_ or {}
    flags = ("bulk", "notification", "summary", "from_me", "is_bot", "sender_is_bot")
    # Telegram auto-links domains and usernames even in escaped plain text.
    normalized = unicodedata.normalize("NFKC", question)
    if (re.search(r"@|://|[^\W_][.。｡][^\W\d_]|[<>\r\n]", normalized)
            or any(unicodedata.category(c) == "Cf" for c in normalized)):
        return False
    if (not project or project in {"other", "unknown", "news"}
            or event.source not in {"telegram", "whatsapp", "zalo", "gmail"}
            or not required and (
                event.triage_status != "done" or (event.importance or 0) < 70
                or (event.triage_metadata or {}).get("needs_action") is not True
                or event.nature in ("noise", "derived_fact"))
            or any(meta.get(k) for k in flags)
            or meta.get("kind") in ("notification", "digest", "summary", "service")
            or meta.get("direction") in ("sent", "outgoing") or meta.get("author_role") == "self"
            or not 10 <= len(question) <= (300 if required else 220)
            or not required and (not question.endswith("?") or question.count("?") != 1
                                 or re.search(r"проект|карточк|исполнител|project", question, re.I))
            or re.search(_ROUTE, question, re.I)):
        return False
    cutoff = await db.get(Item, ("inbox", "recovery"))
    if not _recent(event, cutoff.body.get("since") if cutoff else None, now):
        return False
    key = str(event.id)
    job = await db.get(Item, ("inbox_job", key))
    receipt = await db.get(Item, ("inbox_receipt", key))
    return not ((job and any(job.body.get(k) for k in ("tail", "manual_retry", "clarification")))
                or (receipt and (receipt.body.get("task_id")
                                  or receipt.body.get("decision") == "action")))


async def request_clarification(db: AsyncSession, event_id: int, question: str,
                                project: str | None = None, *, signal_group: str | None = None,
                                owner_decision: bool = False, owner_context: str | None = None,
                                manual_only: bool = False, required: bool = False) -> bool:
    """Keep the backlog visible without sending historical questions.

    A `required` question that Telegram may not carry is marked for the coordinators."""
    event = await db.get(EventRow, event_id, with_for_update=True)
    if not event or event.triage_status == "hidden" or not question.strip():
        return False
    key = str(event_id)
    existing = await db.get(Item, (KIND, key))
    if existing:
        return existing.body["status"] == "open"
    now = utc_naive_now()
    prompt = redact_view(question.strip())[:3000]
    summary = decision_context(owner_context, prompt)
    eligible = (owner_decision is True and summary and signal_group and not manual_only
                and await telegram_allowed(db, event, prompt, project, now, required=required))
    related = None
    if eligible:
        # Dispatcher callers hold the cross-process Studio lock. Only coalesce
        # delivery, never the question row or its event-specific answer.
        related = await db.scalar(select(Item.id).where(
            Item.kind == KIND, Item.body["room"].as_string() == office_room(),
            Item.body["signal_group"].as_string() == signal_group,
            Item.body["at"].as_string() >= (now - timedelta(days=1)).isoformat(),
            Item.body["delivery"].as_string() != "manual",
        ).order_by(Item.body["at"].as_string()).limit(1))
    db.add(Item(kind=KIND, id=key, body={
        "event_id": event_id, "room": office_room(), "status": "open",
        "at": now.isoformat(), "project": project, "question": prompt,
        **({"owner_decision": True, "owner_context": summary} if eligible and not related else {}),
        "delivery": "pending" if eligible and not related else "manual",
        **({"signal_group": signal_group} if signal_group else {}),
        **({"grouped_with": related} if related else {}),
        **({"required": True} if required else {}),
        **({UNASKED: True} if required and not eligible else {}),
    }))
    await db.flush()
    return True


async def owner_answer(event_id: int) -> str | None:
    """Read only this event's answer for its next dispatch attempt."""
    async with get_session() as db:
        item = await db.get(Item, (KIND, str(event_id)))
        return item.body.get("answer") if item and item.body["room"] == office_room() else None


async def answer_clarification(db: AsyncSession, event_id: int, text: str) -> bool:
    """First answer wins across Telegram, the panel and different retries."""
    from vera_shared.inbox.policy import record_answer

    text = text.strip()
    if not 1 <= len(text) <= 8000:
        raise ValueError("Нужен ответ длиной от 1 до 8000 символов")
    key = str(event_id)
    # Same lock order as rapid._commit. No external call while holding these locks.
    job = await db.get(Item, ("inbox_job", key), with_for_update=True)
    event = await db.get(EventRow, event_id, with_for_update=True)
    item = await db.get(Item, (KIND, key), with_for_update=True, populate_existing=True)
    if (not item or item.body["room"] != office_room()
            or not event or event.triage_status == "hidden"):
        raise ValueError("Вопрос недоступен")
    if item.body["status"] != "open":
        return False
    now = utc_naive_now().isoformat(timespec="microseconds")
    body = item.body
    project = await record_answer(db, event_id, body.get("project"), text, body["question"])
    if body.get("revisit"):
        body = {**body, "revisit": {**body["revisit"], "state": "answered"}}
    item.body = {**body, "status": "answered", "answer": text, "answered_at": now, "via_mcp": VIA_MCP.get(),
                 "project": project or body.get("project")}
    if not job:
        job = Item(kind="inbox_job", id=key, body={"id": key, "at": now})
        db.add(job)
    # The owner's answer is an owner action, not automatic history replay: it must not
    # inherit the tail flag, or protected projects park the answered message forever.
    # An answer is a new fact: the attempts spent before it do not count.
    job.body = {k: v for k, v in job.body.items() if k not in {"fence", "revisit", "tail"} | COUNTERS}
    job.body = {**job.body, "state": "queued", "due": now, "clarification": True}
    receipt = await db.get(Item, ("inbox_receipt", key), with_for_update=True)
    if receipt:
        if receipt.body.get("dispatcher_reaction") == "needs_owner":
            receipt.body = {k: v for k, v in receipt.body.items() if k not in {"dispatcher_reaction", "question"}}
        receipt.body = {**receipt.body, "decision": "pending", "review": False,
                        "clarification": True, "reason": "Ответ получен, продолжаю разбор"}
    await db.flush()
    return True


async def learn_from_card(db: AsyncSession, room: str, task_id: str, text: str) -> str | None:
    """The owner's answer in a "no department" card binds the project like an answer to an inbox question.

    Since the single triage such inputs open a card instead of a question, so the source was never learned."""
    from vera_shared.inbox.policy import record_answer

    match = _INBOX_CARD.fullmatch(task_id)
    if room != office_room() or not match:
        return None
    receipt = await db.get(Item, ("inbox_receipt", match[1]))
    if not receipt or receipt.body.get("handover") != "no_department":
        return None
    return await record_answer(db, int(match[1]), None, text, "")
