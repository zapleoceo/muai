"""GitHub "run failed" letters: read once the owner has nothing to do. Any doubt means no."""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.db.models_office_mail import OfficeMailItemRow as Signal
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.inbox.read_policy import Row, visible, work
from vera_shared.inbox.runtime_rapid.ci import ci_notice
from vera_shared.inbox.runtime_rapid.mark_read_gate import (
    OPEN,
    RUN_SUBJECT,
    may_mark_read,
    sensitive,
)
from vera_shared.inbox.runtime_rapid.owner_names import OWNER_NAMES
from vera_shared.office.mail_intake import ci_decision, ci_mark_proof, trust
from vera_shared.office.mail_intake.ci_mail import failure_repo, run_links
from vera_shared.office.mail_intake.ci_rules import SUCCEEDED, SUPERSEDED, parse_key
from vera_shared.office.mail_intake.repository import ROOM
from vera_shared.room.owner_block import owner_block
from vera_shared.room.personal import is_personal
from vera_shared.room.task_status import LIVE_STATUSES

# A checked run needs nobody if it was green at the check.
NOTHING_TO_DO = (SUCCEEDED, SUPERSEDED)
# Checked attempts that are only information for the owner, see `ci_decision.NO_OWNER_ACTION`.
INFORMATION = ci_decision.NO_OWNER_ACTION
# Conclusions of `not_failure` that ask nothing of anybody. `action_required` waits for the
# owner of the repository and keeps the letter unread.
_HARMLESS = ("cancelled", "stale", "neutral", "skipped")
_HOLDERS = ("responsible", "lease_holder", "owner", "waiting_decision_owner", "pending_handoff_to")
LINKED = ("notified", "card_opened")


def checked_key(row: Row, receipt: Row) -> str | None:
    """Journal key of the attempt this very letter was checked against."""
    meta, content, key = row.get("meta") or {}, row.get("content") or "", receipt.get("ci_key")
    repository = failure_repo(meta.get("from"), meta.get("subject"))
    if (row.get("source") != "gmail" or repository not in trust.office_repos()
            or not trust.trusted_mailbox(row.get("account")) or meta.get("direction") != "received"
            or not RUN_SUBJECT.fullmatch(str(meta.get("subject")).strip())
            or meta.get("attachment_names") or row.get("status") != "done"
            or not visible(row) or work(row, set())):
        return None
    if (receipt.get("reaction") not in (None, "ci") or receipt.get("dispatcher_reaction")
            or receipt.get("ci_reason") == ci_decision.UNCONFIRMED_COPY
            or any(receipt.get(name) for name in OPEN if name != "task_id")):
        return None
    links = run_links(content)
    if len({(repo, run) for repo, run, _ in links}) != 1 or not isinstance(key, str):
        return None
    repo, run, _ = next(iter(links))
    exact = parse_key(key)
    named = {number for *_, number in links if number is not None}
    return key if repo == repository and exact and exact[:2] == (repo, run) and named <= {exact[2]} else None


def _owners(card: Task) -> bool:
    """The owner's own card: personal, or his name stands in any of its roles."""
    names = {(getattr(card, role) or "").strip().casefold() for role in _HOLDERS}
    return is_personal(card) or bool(names & OWNER_NAMES)


async def _safe_card(s: AsyncSession, card: Task) -> bool:
    return (card.status in (*LIVE_STATUSES, "done")
            and not _owners(card) and not (await owner_block(s, card)).active)


async def _in_office(keys: list[str]) -> bool:
    """The failure is the Office's work: every linked card exists and none waits for the owner.

    Nobody has to hold the card yet, and the card does not have to be done: the letter is read
    as soon as the failure is recorded there.
    """
    async with get_session() as s:
        cards = list(await s.scalars(select(Task).where(Task.room == ROOM, Task.task_id.in_(keys))))
        if len(cards) != len(set(keys)):
            return False
        for card in cards:
            if not await _safe_card(s, card):
                return False
    return True


def _information(item: Signal) -> bool:
    """A checked attempt without a failure to hand over: the letter only informs."""
    if item.reason != "not_failure":
        return item.reason in INFORMATION
    facts = item.data.get(ci_decision.FACTS) if isinstance(item.data, dict) else None
    return isinstance(facts, dict) and facts.get("conclusion") in _HARMLESS


async def _settled(row: Row, receipt: Row, *, exact: bool = False) -> bool:
    key = checked_key(row, receipt)
    if key is None:
        return False
    async with get_session() as s:
        item = await s.get(Signal, key)
    if item is None or item.kind != "ci":
        return False
    decision, tasks = receipt.get("decision"), receipt.get("task_ids")
    if item.decision == "ignored":
        bound = item.task_ids or []
        if (decision != "memory" or (tasks or []) != bound
                or receipt.get("task_id") != (bound[0] if bound else None)):
            return False
        if item.reason in NOTHING_TO_DO:
            parts = parse_key(key)
            assert parts is not None
            return not exact and parts[3] is None or ci_mark_proof.valid(item.data, key, item.reason)
        return not exact and _information(item)  # the exact pilot takes a proven green run only
    if exact:
        return False  # a failure in the Office's work is not a harmless processed failure
    return (item.decision in LINKED and decision == "action" and bool(tasks)
            and tasks == item.task_ids and receipt.get("task_id") == tasks[0]
            and await _in_office(tasks))


async def admitted(row: Row, receipt: Row | None, *, exact: bool = False) -> bool:
    """The pilot is strictly CI with stored harmless proof, not the general mailing rule."""
    if exact and sensitive(row):
        return False
    if ci_notice(row) and receipt and receipt.get("ci_key"):
        return await _settled(row, receipt, exact=exact)
    return not exact and may_mark_read(row, receipt)
