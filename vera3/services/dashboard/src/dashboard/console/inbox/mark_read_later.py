"""Ask again about checked CI letters: a card may be taken or done, the run may turn green."""
from __future__ import annotations

from collections import Counter

import httpx
from sqlalchemy import String, cast, or_, select
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow as E
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_mcp import McpAuditRow as Audit
from vera_shared.db.models_office_mail import OfficeMailItemRow as Signal
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.ingest import gmail_mark_read
from vera_shared.office.mail_intake import ci_service
from vera_shared.office.mail_intake.ci_green import is_green, look_again
from vera_shared.office.mail_intake.repository import ROOM
from vera_shared.timeutil import utc_naive_now

from dashboard.console.inbox import repo
from dashboard.console.inbox.mark_read import ask_again, enabled, in_flight
from dashboard.console.inbox.mark_read_ci import LINKED, NOTHING_TO_DO, taken
from dashboard.console.inbox.mark_read_permit import WINDOW

LETTERS, ASKED, TRIES = 500, 50, 3


async def _unanswered() -> dict[int, Signal]:
    """Fresh letters with a checked attempt and no final answer; a temporary one is asked TRIES times."""
    since = utc_naive_now() - WINDOW
    async with get_session() as s:
        letters = dict((await s.execute(
            select(E.id, Signal)
            .join(Item, (Item.kind == repo.RECEIPT) & (Item.id == cast(E.id, String)))
            .join(Signal, Signal.key == Item.body["ci_key"].as_string())
            .where(E.source == "gmail", E.occurred_at >= since, E.received_at >= since,
                   E.triage_status == "done",
                   or_(Signal.decision.in_(LINKED), Signal.reason.in_(NOTHING_TO_DO)))
            .order_by(E.id.desc()).limit(LETTERS))).all())
        answers = await s.execute(select(Audit.target_id, Audit.args).where(
            Audit.target_kind == gmail_mark_read.AUDIT_KIND, Audit.target_id.in_(letters)))
    tries: Counter[int] = Counter()
    for ident, args in answers:
        temporary = args["result"].startswith(gmail_mark_read.TEMPORARY)
        tries[ident] += args.get("tries", 1) if temporary else TRIES
    return {ident: item for ident, item in letters.items() if tries[ident] < TRIES}


async def _ready(letters: dict[int, Signal]) -> list[int]:
    """One query for all cards. The whole rule is applied to each of these letters afterwards."""
    keys = {key for item in letters.values() for key in item.task_ids}
    async with get_session() as s:
        cards = await s.scalars(select(Task).where(Task.room == ROOM, Task.task_id.in_(keys)))
        held = {card.task_id for card in cards if taken(card)}
    return [ident for ident, item in letters.items() if is_green(item) or held.issuperset(item.task_ids)]


async def ask_later(transport: httpx.AsyncBaseTransport | None = None) -> None:
    """One bounded look per watchdog pass. A letter older than WINDOW stays unread."""
    if not enabled():
        return
    busy = in_flight()  # before the read: a request that ends meanwhile has no answer in it
    if not (letters := await _unanswered()):
        return
    ready = await _ready(letters)
    ask_again([ident for ident in ready if ident not in busy][:ASKED])
    if ci_service.mode() == "on":  # what is green now is asked about in the next pass
        await look_again([item for ident, item in letters.items() if ident not in ready], transport)
