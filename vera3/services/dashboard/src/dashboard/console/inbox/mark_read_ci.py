"""Rule for GitHub "run failed" letters: read only after the failure was checked. Any doubt means no."""
from __future__ import annotations

import re

from sqlalchemy import select
from vera_shared.db.engine import get_session
from vera_shared.db.models_office_mail import OfficeMailItemRow as Signal
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.office.dispatcher_names import SERVER_DISPATCHER
from vera_shared.office.mail_intake import trust
from vera_shared.office.mail_intake.ci_green import is_green
from vera_shared.office.mail_intake.ci_mail import failure_repo, run_links
from vera_shared.office.mail_intake.ci_rules import (
    LIVE_STATUSES,
    SUCCEEDED,
    SUPERSEDED,
    live_holder,
)
from vera_shared.office.mail_intake.repository import ROOM
from vera_shared.room.owner_block import owner_block
from vera_shared.room.personal import is_personal
from vera_shared.timeutil import utc_naive_now

from dashboard.console.inbox.ci import ci_notice
from dashboard.console.inbox.mark_read_gate import OPEN, may_mark_read
from dashboard.console.inbox.policy import Row, visible, work
from dashboard.console.waits import OWNER_NAMES

# Why a checked run needs nobody: it is green now. Cancelled, startup failure and the rest are not here.
_NOTHING_TO_DO = (SUCCEEDED, SUPERSEDED)
# "Run failed: workflow - branch (sha)". A title written by a person ends with "(Issue #N)" and the like.
_RUN_SUBJECT = re.compile(r"\[[^\]]+\] (?:PR )?[Rr]un failed: .+ - .+ \([0-9a-f]{7}\)")
_HOLDERS = ("responsible", "lease_holder", "owner", "waiting_decision_owner", "pending_handoff_to")
LINKED = ("notified", "card_opened")


def checked_key(row: Row, receipt: Row) -> str | None:
    """Journal key of the attempt this very letter was checked against."""
    meta, content, key = row.get("meta") or {}, row.get("content") or "", receipt.get("ci_key")
    repository = failure_repo(meta.get("from"), meta.get("subject"))
    if (row.get("source") != "gmail" or repository not in trust.office_repos()
            or not trust.trusted_mailbox(row.get("account")) or meta.get("direction") != "received"
            or not _RUN_SUBJECT.fullmatch(str(meta.get("subject")).strip())
            or meta.get("attachment_names") or row.get("status") != "done"
            or not visible(row) or work(row, set())):
        return None
    if (receipt.get("reaction") not in (None, "ci") or receipt.get("dispatcher_reaction")
            or any(receipt.get(name) for name in OPEN if name != "task_id")):
        return None
    links = run_links(content)
    if len({(repo, run) for repo, run, _ in links}) != 1 or not isinstance(key, str):
        return None
    repo, run, _ = next(iter(links))
    attempt = re.fullmatch(rf"ci:{re.escape(repository)}:{run}:(\d+)", key)
    named = {number for *_, number in links if number is not None}
    return key if repo == repository and attempt and named <= {int(attempt[1])} else None


def _owners(card: Task) -> bool:
    """The owner's own card: personal, or his name stands in any of its roles."""
    names = {(getattr(card, role) or "").strip().casefold() for role in _HOLDERS}
    return is_personal(card) or bool(names & OWNER_NAMES)


def _taken(card: Task) -> bool:
    """Done, or somebody has it. The server dispatcher in `responsible` means it still looks for one."""
    return (card.status == "done" or (card.responsible or "").strip() not in ("", SERVER_DISPATCHER)
            or live_holder(card.lease_holder, card.lease_until, utc_naive_now()) is not None)


async def _with_developer(keys: list[str], green: bool) -> bool:
    """Every linked card is somebody's (or the run is green now) and does not wait for the owner."""
    async with get_session() as s:
        cards = list(await s.scalars(select(Task).where(Task.room == ROOM, Task.task_id.in_(keys))))
        if len(cards) != len(set(keys)):
            return False
        for card in cards:
            if (card.status not in (*LIVE_STATUSES, "done") or card.recovery_hold
                    or not (green or _taken(card)) or _owners(card) or (await owner_block(s, card)).active):
                return False
    return True


async def _settled(row: Row, receipt: Row) -> bool:
    key = checked_key(row, receipt)
    if key is None:
        return False
    async with get_session() as s:
        item = await s.get(Signal, key)
    if item is None or item.kind != "ci":
        return False
    decision, tasks = receipt.get("decision"), receipt.get("task_ids")
    if item.decision == "ignored":
        return (item.reason in _NOTHING_TO_DO and decision == "memory"
                and not tasks and not receipt.get("task_id"))
    return (item.decision in LINKED and decision == "action" and bool(tasks)
            and tasks == item.task_ids and receipt.get("task_id") == tasks[0]
            and await _with_developer(tasks, is_green(item)))


async def admitted(row: Row, receipt: Row | None) -> bool:
    """CI letters have only their own rule; the general one stays as strict as it was."""
    if ci_notice(row):
        return bool(receipt) and await _settled(row, receipt)
    return may_mark_read(row, receipt)
