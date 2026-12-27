"""Who may check a submission and for how long. Any registered agent may, except its author."""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select

from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.office.full_brief import whole_step, without_names
from vera_shared.office.request_terms import without_terms
from vera_shared.office.send_topics import owner_topic
from vera_shared.room.lease_check import resolve_instance
from vera_shared.room.qa_authors import Worker, workers_of
from vera_shared.room.task_errors import TaskBusy

RESERVE = timedelta(minutes=20)
LEASE = timedelta(minutes=90)


def same_worker(one: Worker, other: Worker) -> bool:
    """Many sessions share one account, so the instance decides. An unknown one does not prove independence."""
    return one[0] == other[0] and (not one[1] or not other[1] or one[1] == other[1])


def is_author(who: Worker, authors: list[Worker]) -> bool:
    return any(same_worker(who, author) for author in authors)


def verdict_by(data: dict[str, Any]) -> list[Worker]:
    """Everyone whose opinion the verdict carries."""
    return [(name, data.get("reviewer_instance")) for name in (data.get("reviewer"), data.get("reviewed_by")) if name]


async def authors_of(db, rows: list[Task]) -> dict[str, list[Worker]]:
    """The holder of each card, everyone who held it and everyone who submitted its code. The cards are of one room."""
    return await workers_of(db, rows)


async def guarded(db, row: Task) -> bool:
    """Money, secrets or access. The first wording counts too: the author may rewrite the card."""
    texts = [row.title, await whole_step(db, row.room, row.task_id, row.next_action)]
    events = await db.execute(select(Event.kind, Event.text, Event.data).where(
        Event.room == row.room, Event.task_id == row.task_id,
        Event.kind.in_(("created", "metadata_updated", "progress"))))
    for kind, text, data in events:
        texts.append(text if kind == "created" else ((data or {}).get("before") or {}).get("next_action"))
    return any(owner_topic(without_names(without_terms(text))) for text in texts if isinstance(text, str))


async def may_review(db, row: Task, who: Worker, authors: list[Worker], *, no_code: bool = False) -> str | None:
    """Why this reviewer may not check the card. Without code there is no CI to lean on, so a second session
    of the author's account is not enough, and neither is it for money, secrets and access."""
    if is_author(who, authors):
        hint = "" if who[1] else " Другая сессия того же имени должна передать свой instance."
        return f"Свою работу проверить нельзя: её держит, держал или сдавал этот же исполнитель. Нужен другой агент.{hint}"
    if who[0] in {name for name, _ in authors} and (no_code or await guarded(db, row)):
        return ("Свою работу проверить нельзя: без изменения кода и по карточкам про деньги, секреты или доступы "
                "проверяет агент с другим именем, другой сессии того же имени мало.")
    return None


async def reviewer_of(db, agent: str, handle: str | None) -> Worker:
    """A given handle is verified, so nobody can sign as another session of the account."""
    identity = await resolve_instance(db, agent, handle)
    return agent, identity.instance_id if identity else None


async def require_independent(db, row: Task, who: Worker, *, no_code: bool = False) -> None:
    if reason := await may_review(db, row, who, (await authors_of(db, [row]))[row.task_id], no_code=no_code):
        raise TaskBusy(reason)


def reserved_until(event: Event) -> datetime:
    return event.at + (LEASE if event.kind == "qa_running" else RESERVE)


def reserve_over(event: Event, now: datetime) -> bool:
    """Nobody has to wait for this reviewer any longer. His verdict still counts until another one takes the card."""
    return event.kind in ("qa_fallback", "qa_running") and reserved_until(event) <= now


def checkout_fallback(event: Event) -> bool:
    """Technical checkout evidence only; never an independent reservation or model failure."""
    data = event.data or {}
    return (event.kind == "qa_fallback" and event.agent == "office-qa" and not data.get("manual")
            and (data.get("checkout_fallback") is True
                 or (event.text or "").endswith("Привязка сборки не подтверждена.")
                 or "Технический отказ: Сборка изменилась или отсутствует квитанция checkout." in (event.text or "")
                 or "Технический отказ: PR слит во время проверки, сверьте checkout в логах CI." in (event.text or "")))


def back_to_server(event: Event, now: datetime) -> bool:
    """Only a silent person gives the card back. A technical failure would repeat, so it waits for a person."""
    return event.kind == "qa_fallback" and bool(event.data.get("manual")) and reserve_over(event, now)


def reserved_by(event: Event, who: Worker) -> bool:
    return event.data.get("recipient") == who[0] and same_worker(who, (who[0], event.data.get("recipient_instance")))


def free_for_person(event: Event, now: datetime) -> bool:
    """A new submission, an offer after a technical failure, or a review whose reserve ran out."""
    return (event.kind == "qa_submitted" or event.kind == "qa_fallback" and not event.data.get("manual")
            or reserve_over(event, now))
