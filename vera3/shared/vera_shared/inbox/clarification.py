"""One question per inbox event. The answer and the single requeue commit together."""
from __future__ import annotations

import re
import unicodedata
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.inbox.routing import JIRA_ONLY
from vera_shared.inbox.wake import COUNTERS
from vera_shared.office import answer_rule, decision_kind
from vera_shared.office.intake_common import office_room
from vera_shared.pult_bridge import SEAT, VIA_MCP
from vera_shared.redact_view import redact_view
from vera_shared.text_limits import MAX_TEXT_CHARS
from vera_shared.timeutil import utc_naive_now

KIND = "inbox_clarification"
# The question did not reach the owner, so the coordinators must learn about it.
UNASKED = "unasked"
FAST_OWNER_ROUTE = "fast_owner_route"
VERIFIED_OWNER_PROJECT = "verified_owner_project"
GIST_CHARS = 1000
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
                           now: datetime) -> bool:
    """Check both at enqueue and immediately before claiming a delivery, including retries."""
    meta = event.metadata_ or {}
    flags = ("bulk", "notification", "summary", "from_me", "is_bot", "sender_is_bot")
    # Telegram auto-links domains and usernames even in escaped plain text.
    normalized = unicodedata.normalize("NFKC", question)
    if (re.search(r"@|://|[^\W_][.。｡][^\W\d_]|[<>\r\n]", normalized)
            or any(unicodedata.category(c) == "Cf" for c in normalized)):
        return False
    if (not project or project in {"other", "unknown", "news"} | JIRA_ONLY or event.project in JIRA_ONLY
            or event.source not in {"telegram", "whatsapp", "zalo", "gmail"}
            or event.triage_status != "done" or (event.importance or 0) < 70
            or (event.triage_metadata or {}).get("needs_action") is not True
            or event.nature in ("noise", "derived_fact")
            or any(meta.get(k) for k in flags)
            or meta.get("kind") in ("notification", "digest", "summary", "service")
            or meta.get("direction") in ("sent", "outgoing") or meta.get("author_role") == "self"
            or not 10 <= len(question) <= 220
            or not question.endswith("?") or question.count("?") != 1
            or re.search(r"проект|карточк|исполнител|project|https?://|что сделать"
                         r"|как поступить|к чему отнести|куда отнести|кому передать|что изображено|что именно .*потребовал"
                         r"|что делать|уточни(?:те)? по входящему|что с этим|входящему №",
                         question, re.I)):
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
                                manual_only: bool = False, required: bool = False,
                                fast_owner_route: bool = False,
                                verified_owner_project: bool = False,
                                matter: str | None = None) -> bool:
    """Keep the backlog visible without sending historical questions.

    A `required` question that Telegram may not carry is marked for the coordinators.
    `owner_decision` says who answers and is always kept. Only `delivery` says whether the bot may send.
    `matter` is the kind of the decision (`decision_kind`), a kind of the owner sets `owner_decision`."""
    matter = decision_kind.known(matter)
    owner_decision = owner_decision is True or decision_kind.for_owner([matter])
    event = await db.get(EventRow, event_id, with_for_update=True)
    if not event or event.triage_status == "hidden" or not question.strip():
        return False
    key = str(event_id)
    existing = await db.get(Item, (KIND, key), with_for_update=True, populate_existing=True)
    if existing:
        if existing.body["status"] != "open":
            return False
        kept = {} if decision_kind.for_owner([existing.body.get("matter")]) else {"matter": matter}
        marks = {**(kept if matter else {}), **({"owner_decision": True} if owner_decision else {})}
        if (marked := {**existing.body, **marks}) != existing.body:
            existing.body = marked  # `delivery` stays, nothing is sent again
            await db.flush()
        return True
    now = utc_naive_now()
    prompt = redact_view(question.strip())[:MAX_TEXT_CHARS]
    summary = decision_context(owner_context, prompt)
    eligible = (owner_decision and summary and signal_group and not manual_only
                and await telegram_allowed(db, event, prompt, project, now))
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
        **({"owner_decision": True} if owner_decision else {}), **({"matter": matter} if matter else {}),
        **({"owner_context": summary} if owner_decision and summary else {}),
        **({FAST_OWNER_ROUTE: True} if eligible and fast_owner_route else {}),
        **({VERIFIED_OWNER_PROJECT: True} if eligible and fast_owner_route and verified_owner_project else {}),
        "delivery": "pending" if eligible and not related else "manual",
        **({"signal_group": signal_group} if signal_group else {}),
        **({"grouped_with": related} if related else {}),
        **({UNASKED: True} if required and not eligible else {}),
    }))
    await db.flush()
    return True


async def read_answer(event_id: int) -> dict[str, Any]:
    """Read only this event's answer for its next dispatch attempt, see `answer_fields`."""
    async with get_session() as db:
        item = await db.get(Item, (KIND, str(event_id)))
        return answer_fields(item.body if item and item.body["room"] == office_room() else {})


def answer_fields(body: dict[str, Any]) -> dict[str, Any]:
    """The answer and its author, always together: `answer_agent` is None when the owner answered himself."""
    by = _writer(body)
    return {"owner_answer": body.get("answer"), "answer_agent": by if answer_rule.is_agent(by) else None}


def owner_answer(row: dict[str, Any]) -> str | None:
    """The answer in a row with `answer_fields`, if the owner wrote it: only it may become a rule or an instruction."""
    return None if row.get("answer_agent") else row.get("owner_answer")


async def learn_answer(db: AsyncSession, event_id: int, row: dict[str, Any]) -> str | None:
    """The project named by the owner in a row with `answer_fields`. An agent's answer binds nothing."""
    from vera_shared.inbox.policy import record_answer

    said = owner_answer(row)
    return await record_answer(db, event_id, None, said, "") if said else None


def _gist(event: EventRow, body: dict[str, Any]) -> str:
    """What the message is about, like the title of a card: the given context, the subject, the triage and the start."""
    signals = (event.triage_metadata or {}).get("signals")
    parts = [body.get("owner_context"), (event.metadata_ or {}).get("subject"),
             *(s.get("summary") for s in (signals if isinstance(signals, list) else []) if isinstance(s, dict)),
             (event.content_text or "")[:GIST_CHARS]]
    return ". ".join(part for part in parts if isinstance(part, str) and part.strip())


def _writer(said: dict[str, Any]) -> str:
    """The author of one answer, the current one or one from the history. Without a name it is the owner's, unless it
    came through MCP: only agents write there."""
    by = said.get("answered_by")
    return by if isinstance(by, str) and by else answer_rule.UNNAMED if said.get("via_mcp") else answer_rule.OWNER


def answer_author(body: dict[str, Any]) -> str | None:
    """Who wrote the current answer. None: there is no answer."""
    return _writer(body) if body.get("status") == "answered" else None


def _same_words(one: str, other: str) -> bool:
    return " ".join(one.split()).strip(" .!").casefold() == " ".join(other.split()).strip(" .!").casefold()


async def current_answer(event_id: int) -> dict[str, Any] | None:
    """The answer in force for a reader of the message: its words, the author, the time and whose answer it replaced.

    The caller has already checked the right to read the message itself."""
    async with get_session() as db:
        item = await db.get(Item, (KIND, str(event_id)))
        body = item.body if item else {}
    if not is_answered(body, event_id):
        return None
    old = (body.get("history") or [None])[-1]
    return {"question": body.get("question"), "text": body["answer"], "by": answer_author(body),
            "at": body.get("answered_at"),
            "replaced": {"by": _writer(old), "at": old.get("answered_at")} if old else None}


async def answer_clarification(db: AsyncSession, event_id: int, text: str, by: str | None = None) -> bool:
    """The rule of `office.answer_rule`, the same as for questions of Office cards.

    by: None takes the agent of the Pult request (`answer_rule.caller`), else the owner. The first answer counts at once,
    the owner's answer replaces an agent's one, the same words over work already begun only change the author. An agent never replaces an answer and never closes a question that
    waits for the owner only (`owner_decision` or `answer_rule.inbox_matter`): ValueError with `answer_rule.REFUSED`.
    False: nothing written, the current answer stays.

    The caller runs it in `db.tx_retry.run_transaction`: Postgres may cancel the transaction in a deadlock with the
    delivery of the card, and then all of it runs again. So it writes rows of the database only: no message, request or
    notice to anybody outside, and nothing about the text in a log.
    """
    from vera_shared.inbox import new_answer
    from vera_shared.inbox.policy import record_answer

    text = text.strip()
    if not 1 <= len(text) <= MAX_TEXT_CHARS:
        raise ValueError(f"Нужен ответ длиной от 1 до {MAX_TEXT_CHARS} символов")
    by = by or answer_rule.caller() or answer_rule.OWNER
    key = str(event_id)
    # Same lock order as rapid._commit. No external call while holding these locks.
    job = await db.get(Item, ("inbox_job", key), with_for_update=True)
    event = await db.get(EventRow, event_id, with_for_update=True)
    item = await db.get(Item, (KIND, key), with_for_update=True, populate_existing=True)
    if (not item or item.body["room"] != office_room()
            or not event or event.triage_status == "hidden"):
        raise ValueError("Вопрос недоступен")
    body = item.body
    agent = answer_rule.is_agent(by)
    if agent and body["status"] in ("open", "review") and (body.get("owner_decision") or answer_rule.inbox_matter(
            by, (SEAT.get() or {}).get("session"), body["question"], _gist(event, body))):
        raise ValueError(answer_rule.REFUSED)
    step = answer_rule.verdict(answer_author(body), by)
    if body["status"] not in ("open", "review", "answered") or step not in (answer_rule.FIRST, answer_rule.REPLACES):
        return False
    now = utc_naive_now().isoformat(timespec="microseconds")
    # Only the owner's words bind a project or a source (`policy.record_answer`).
    project = None if agent else await record_answer(db, event_id, body.get("project"), text, body["question"])
    if body.get("revisit"):
        body = {**body, "revisit": {**body["revisit"], "state": "answered"}}
    replaced = answer_author(body) if step == answer_rule.REPLACES else None
    if replaced:  # the agent's answer stays in the history
        old = {**{k: body.get(k) for k in ("answer", "answered_at", "via_mcp")}, "answered_by": replaced}
        body = {**body, "history": [*body.get("history", []), old]}
    item.body = {**body, "status": "answered", "answer": text, "answered_at": now, "via_mcp": VIA_MCP.get(),
                 "answered_by": by, "project": project or body.get("project")}
    receipt, brief = await new_answer.lock(db, event_id)
    if replaced and receipt and receipt.body.get("task_id"):
        # The agent's answer already became work. A second dispatch would make a second card or find the old one.
        told = (new_answer.CONFIRMED if _same_words(text, old["answer"]) else
                await new_answer.deliver(db, event_id, receipt, brief, replaced, text))
        item.body = {**item.body, new_answer.TOLD: told}
        await db.flush()
        return True
    if not job:
        job = Item(kind="inbox_job", id=key, body={"id": key, "at": now})
        db.add(job)
    # The owner's answer is an owner action, not automatic history replay: it must not
    # inherit the tail flag, or protected projects park the answered message forever.
    # An answer is a new fact: the attempts spent before it do not count.
    job.body = {k: v for k, v in job.body.items() if k not in {"fence", "revisit", "tail"} | COUNTERS}
    job.body = {**job.body, "state": "queued", "due": now, "clarification": True}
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
