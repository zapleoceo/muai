"""Ask again about checked CI letters: a temporary refusal or an owner's wait may have passed."""
from __future__ import annotations

from collections import Counter

from sqlalchemy import String, and_, cast, func, or_, select
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow as E
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_mcp import McpAuditRow as Audit
from vera_shared.db.models_office_mail import OfficeMailItemRow as Signal
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.inbox import event_repo as repo
from vera_shared.inbox.runtime_rapid.mark_read import ask_again, enabled, in_flight
from vera_shared.inbox.runtime_rapid.mark_read_ci import (
    INFORMATION,
    LINKED,
    NOTHING_TO_DO,
)
from vera_shared.inbox.runtime_rapid.mark_read_timing import WINDOW
from vera_shared.ingest import gmail_mark_read
from vera_shared.ingest.gmail_ids import event_key
from vera_shared.office.mail_intake.repository import ROOM
from vera_shared.room.owner_block import owner_wait
from vera_shared.timeutil import utc_naive_now

LETTERS, ASKED, TRIES = 500, 50, 3


async def _unanswered() -> dict[int, Signal]:
    """Fresh letters with a checked attempt and no final answer; a temporary one is asked TRIES times."""
    since = utc_naive_now() - WINDOW
    scope = gmail_mark_read.exact_scope()
    if scope is not None and not scope:
        return {}
    exact = (or_(*(and_(func.lower(E.account) == account, E.source_event_id.in_((mid, event_key(account, mid))))
                   for account, mid in scope)) if scope is not None else True)
    async with get_session() as s:
        letters = dict((await s.execute(
            select(E.id, Signal)
            .join(Item, (Item.kind == repo.RECEIPT) & (Item.id == cast(E.id, String)))
            .join(Signal, Signal.key == Item.body["ci_key"].as_string())
            .where(exact, E.source == "gmail", E.occurred_at >= since, E.received_at >= since,
                   E.triage_status == "done",
                   or_(Signal.decision.in_(LINKED), Signal.reason.in_((*NOTHING_TO_DO, *INFORMATION))))
            .order_by(E.id.desc()).limit(LETTERS))).all())
        answers = await s.execute(select(Audit.target_id, Audit.args).where(
            Audit.target_kind == gmail_mark_read.AUDIT_KIND, Audit.target_id.in_(letters)))
    tries: Counter[int] = Counter()
    for ident, args in answers:
        temporary = args["result"].startswith(gmail_mark_read.TEMPORARY)
        tries[ident] += args.get("tries", 1) if temporary else TRIES
    return {ident: item for ident, item in letters.items() if tries[ident] < TRIES}


async def _ready(letters: dict[int, Signal]) -> list[int]:
    """One query for all cards. The whole rule is applied to each of these letters afterwards.

    A letter whose card is missing, cancelled or waits for the owner is left out here, so that
    such letters do not take the places of the pass from the ones that can be marked.
    """
    keys = {key for item in letters.values() if item.decision in LINKED for key in item.task_ids}
    async with get_session() as s:
        cards = await s.scalars(select(Task).where(Task.room == ROOM, Task.task_id.in_(keys)))
        free = {card.task_id for card in cards if card.status != "cancelled" and not owner_wait(card)}
    return [ident for ident, item in letters.items()
            if item.decision not in LINKED or free.issuperset(item.task_ids)]


async def ask_later() -> None:
    """One bounded look per watchdog pass. A letter older than WINDOW stays unread."""
    if not enabled():
        return
    busy = in_flight()  # before the read: a request that ends meanwhile has no answer in it
    if not (letters := await _unanswered()):
        return
    ready = await _ready(letters)
    ask_again([ident for ident in ready if ident not in busy][:ASKED])
