"""SQL selection of inputs whose dispatch never finished. `recovery` applies the rules that need the text."""
from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import BigInteger, String, case, cast, func, or_, select
from sqlalchemy.orm import aliased
from vera_shared.db.models import EventRow as E
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_inbox import InboxItemRow as Mirror
from vera_shared.timeutil import utc_naive_now

from dashboard.console.inbox import jobs, repo
from dashboard.console.inbox.policy import CHANNELS

_STOPPED = ("specialist", "fallback", "manual")  # states of a job that nothing resumes without a due time


def protected(key):
    # Never overwrite a financial posting, owner's resolution, or an existing assignment.
    return select(Mirror.id).where(
        Mirror.source_kind == "event", Mirror.source_ref == key,
        or_(Mirror.tx_id.is_not(None), Mirror.task_id.is_not(None), Mirror.owner_action_id.is_not(None),
            Mirror.status == "closed", Mirror.reaction.in_(("to_finance", "expected")))).exists()


def item_event_id(item):
    """The key as events.id, NULL for any other text. Lets a query start from the few studio rows."""
    # The studio key is shared with other tools. Never cast arbitrary text to bigint.
    digits = func.ltrim(item.id, "-")
    valid = item.id.regexp_match(r"^-?[0-9]{1,19}$") & (
        (func.length(digits) < 19)
        | (digits <= case((item.id.startswith("-"), "9223372036854775808"), else_="9223372036854775807"))
    )
    return cast(case((valid, item.id)), BigInteger)


def _asks_owner(receipt):
    return or_(receipt.body["review"].as_boolean().is_(True),
               receipt.body["dispatcher_reaction"].as_string() == "needs_owner")


def _candidates(start: datetime, stop: datetime):
    """Cheap superset of the selection in `unfinished_page`: each part repeats what that WHERE demands of its rows.

    An event without a receipt or job is eligible only in the pause window."""
    receipts = select(item_event_id(Item).label("event_id")).where(
        Item.kind == repo.RECEIPT, Item.body["task_id"].as_string().is_(None),
        or_(Item.body["decision"].as_string() == "pending", _asks_owner(Item)))
    spent = select(item_event_id(Item)).where(
        Item.kind == jobs.INPUT, or_(Item.body["manual_review"].as_boolean().is_(True),
                                     Item.body["due"].as_string().is_(None) & Item.body["state"].as_string().in_(_STOPPED)))
    known = select(Item.id).where(Item.kind.in_((repo.RECEIPT, jobs.INPUT)), Item.id == cast(E.id, String)).exists()
    # UNION collapses overlaps between jobs, receipts and the pause before pagination.
    return receipts.union(spent, select(E.id).where(E.received_at >= start, E.received_at < stop, ~known)).subquery()


def unfinished_page(cutoff: str, start: str, *, before: int = 0, historical: bool = False, limit: int):
    r, j = aliased(Item), aliased(Item)
    key = cast(E.id, String)
    review = _asks_owner(r)
    # The attempts are spent and nothing is scheduled. Only the owner can finish such an input.
    unresolved = r.body["answer_unresolved"].as_boolean().is_(True)
    boundary = datetime.fromisoformat(cutoff or start)
    stop = utc_naive_now() - timedelta(minutes=2)
    candidates = _candidates(datetime.fromisoformat(start), boundary if historical or not cutoff else max(boundary, stop))
    query = (select(E.id, j.body, r.body)
             .join(candidates, candidates.c.event_id == E.id)
             .outerjoin(r, (r.kind == repo.RECEIPT) & (r.id == key))
             .outerjoin(j, (j.kind == jobs.INPUT) & (j.id == key))
             .where(E.source.in_(CHANNELS), E.triage_status != "hidden",
                    ~protected(key), r.body["task_id"].as_string().is_(None),
                    or_(unresolved,
                        ~select(Item.id).where(Item.kind == "inbox_clarification", Item.id == key).exists()),
                    or_(r.id.is_(None), r.body["decision"].as_string() == "pending", review),
                    or_(unresolved, j.body["manual_review"].as_boolean().is_(True),
                        (E.received_at >= boundary) & (E.received_at < stop)
                        & (E.occurred_at >= stop - timedelta(days=7))
                        & r.id.is_(None) & j.id.is_(None),
                        (r.body["decision"].as_string() == "pending") & j.id.is_(None),
                        (E.received_at < datetime.fromisoformat(cutoff or start))
                        & review
                        & r.body["clarification"].as_boolean().is_not(True),
                        (E.received_at < datetime.fromisoformat(cutoff or start))
                        & ((E.received_at >= datetime.fromisoformat(start)) | r.id.is_not(None) | j.id.is_not(None))
                        & j.body["due"].as_string().is_(None)
                        & (j.id.is_(None) | j.body["state"].as_string().in_(_STOPPED))))
             .order_by(E.id.desc()).limit(limit))
    if historical:
        query = query.where(E.received_at < datetime.fromisoformat(cutoff or start),
                            j.body["manual_review"].as_boolean().is_not(True),
                            j.body["tail"].as_boolean().is_not(True),
                            r.body["clarification"].as_boolean().is_not(True))
    return query.where(E.id < before) if before else query
