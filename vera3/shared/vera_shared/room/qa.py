"""Versioned development review. Every transition holds the same card lock as release.

The common part of the review modules: the kinds and the author of review events, the latest event of a card,
the pause check, the journal write and the current submission under the card lock.
"""
from __future__ import annotations

import re
from contextlib import nullcontext
from datetime import timedelta
from typing import Literal, get_args

from sqlalchemy import select

from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.room.messages import add_message
from vera_shared.room.qa_independence import back_to_server, checkout_fallback
from vera_shared.room.task_attention import attention_map
from vera_shared.room.task_errors import TaskBusy
from vera_shared.room.task_events import record_event
from vera_shared.room.task_status import HELD_STATUSES
from vera_shared.room.task_store import _locked
from vera_shared.timeutil import utc_naive_now


def _session(db):
    """The caller's open transaction, or an own one that commits on exit."""
    return get_session() if db is None else nullcontext(db)


def next_hour(at):
    return at.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)


def _paused(row, label):
    """The author's own wait is not a pause: usually it waits for this very review."""
    return (row.recovery_hold or row.pending_handoff_to or label.owner_paused or label.question_with
            or label.state in ("needs_owner", "paused", "answered")
            or row.waiting_decision_owner in ("owner", "dima") and (row.waiting_reason or row.waiting_until))


async def _guard(db, row):
    labels = await attention_map(db, [row], utc_naive_now())
    if _paused(row, labels[row.room, row.task_id]):
        raise TaskBusy("ОТК приостановлен")


KINDS = ("qa_required", "qa_submitted", "qa_running", "qa_fallback", "qa_passed", "qa_rejected", "qa_deployed")
WORKER = "office-qa"

# Only projects with an active development route. Veranda has its own record-only rule.
SYSTEM_REPOS = {"muai": "muai", "vera": "muai", "вера": "muai", "aibroker": "AIbroker", "sniffer": "sniffer"}


def system_repo(project: str | None) -> str | None:
    return SYSTEM_REPOS.get((project or "").strip().casefold())


Repository = Literal["muai", "AIbroker", "sniffer", "veranda_my"]
REPOS = get_args(Repository)
SHA = re.compile("[0-9a-f]{40}")


async def latest(db, row):
    return await db.scalar(select(Event).where(Event.room == row.room, Event.task_id == row.task_id,
                           Event.kind.in_(KINDS)).order_by(Event.id.desc()).limit(1))


def no_code(event) -> bool:
    """A reviewer's confirmation reuses the qa_required kind: no migration, never a code verdict."""
    return bool(event and event.kind == "qa_required" and (event.data or {}).get("no_code") is True)


async def _write(db, row, kind, data, text, agent=WORKER, to=None):
    row.updated_at = utc_naive_now()
    event = await record_event(db, room=row.room, task_id=row.task_id, kind=kind, agent=agent,
                               fencing_token=row.fencing_token, data=data, text=text,
                               session=row.holder_session if kind == "qa_submitted" else None,
                               source_kind="service" if agent == WORKER else "agent")
    if to:
        await add_message(db, room=row.room, task_id=row.task_id, message_id=f"qa-{event.id}",
                          from_agent=WORKER, to_agent=to, body=text,
                          status="request" if kind == "qa_fallback" else "info")
    return event


async def _current(db, room, task_id, revision, kinds):
    row = await _locked(db, room, task_id)
    event = await latest(db, row) if row else None
    if not event:
        raise TaskBusy("По этой карточке нет сдачи в ОТК")
    from vera_shared.room.review_guard import verification_after

    if await db.scalar(select(verification_after(event.id, room, task_id))):
        raise TaskBusy("ОТК: этот выпуск уже сохранён; идёт отдельная фактическая проверка")
    if event.id != revision or event.kind not in kinds:
        raise TaskBusy(f"Состояние ОТК изменилось: сейчас {event.kind}, revision {event.id}")
    if (row.status not in HELD_STATUSES or not row.lease_holder or not row.lease_until
            or row.lease_until <= utc_naive_now()):
        raise TaskBusy("У карточки нет действующей аренды. Сдача сохранена: проверка продолжится, "
                       "когда исполнитель продлит карточку или её возьмёт другой")
    if row.project != event.data["project"]:
        raise TaskBusy("У карточки сменился проект, работу нужно сдать заново")
    if "package" in event.data:
        from vera_shared.room.qa_batch import active

        active(row, event.data.get("package_fence"))
    await _guard(db, row)
    return row, event


async def _server(db, room, task_id, revision, *, recovered=None):
    row, old = await _current(db, room, task_id, revision, ("qa_submitted", "qa_running", "qa_fallback"))
    if old.kind == "qa_fallback" and not back_to_server(old, utc_naive_now()):
        previous = tuple(old.data.get(k) for k in ("ci", "ci_attempt", "base", "tree"))
        if not recovered or recovered == previous or not checkout_fallback(old):
            raise TaskBusy("Идёт ручная проверка")
    return row, old
