"""Ask again about checked CI letters: a card may get a holder or be done, the run may turn green."""
from __future__ import annotations

import httpx
from sqlalchemy import String, cast, select
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow as E
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_mcp import McpAuditRow as Audit
from vera_shared.db.models_office_mail import OfficeMailItemRow as Signal
from vera_shared.ingest import gmail_mark_read
from vera_shared.office.mail_intake import ci_service
from vera_shared.office.mail_intake.ci_green import look_again
from vera_shared.timeutil import utc_naive_now

from dashboard.console.inbox import repo
from dashboard.console.inbox.mark_read import ask_again, enabled
from dashboard.console.inbox.mark_read_ci import LINKED
from dashboard.console.inbox.mark_read_permit import WINDOW

LIMIT = 50


async def _unanswered() -> dict[int, str]:
    """Fresh letters with a checked attempt that Gmail was never asked about: event and journal key.

    Every request leaves an audit row, so an answer is final. Only `not_admitted` is not: the card
    changed between the check here and the permit, and the check here comes first the next time.
    """
    since, key = utc_naive_now() - WINDOW, Item.body["ci_key"].as_string()
    async with get_session() as s:
        rows = (await s.execute(
            select(E.id, key).join(Item, (Item.kind == repo.RECEIPT) & (Item.id == cast(E.id, String)))
            .where(E.source == "gmail", E.occurred_at >= since, E.received_at >= since,
                   E.triage_status == "done", key.startswith("ci:"))
            .order_by(E.id.desc()).limit(LIMIT))).all()
        if not rows:
            return {}
        audit = await s.scalars(select(Audit.args).where(
            Audit.target_kind == gmail_mark_read.AUDIT_KIND, Audit.created_at >= since))
        answered = {args.get("event_id") for args in audit
                    if args.get("result") != gmail_mark_read.NOT_ADMITTED}
    return {ident: found for ident, found in rows if ident not in answered}


async def ask_later(transport: httpx.AsyncBaseTransport | None = None) -> None:
    """One bounded look per watchdog pass. A letter older than WINDOW stays unread."""
    if not enabled():
        return
    if not (letters := await _unanswered()):
        return
    if ci_service.mode() == "on":
        async with get_session() as s:
            items = list(await s.scalars(select(Signal).where(
                Signal.key.in_(set(letters.values())), Signal.decision.in_(LINKED))))
        await look_again(items, transport)
    ask_again(list(letters))
