"""Inbox retries with capped pauses and no attempt or outage deadline."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from vera_shared.backoff import exp_backoff
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.inbox.contracts import Row
from vera_shared.inbox.wake import FAILED

INPUT = "inbox_job"
DELIVERY = "inbox_delivery"


@dataclass(frozen=True)
class Limit:
    base_s: float
    cap_s: float

    def pause(self, tries: int) -> timedelta:
        return timedelta(seconds=exp_backoff(tries, self.base_s, cap=self.cap_s))


RECHECKS = Limit(60, 900)
DELIVERIES = Limit(2, 900)
MEDIA_SPAN = timedelta(hours=24)

_CAUSES = {
    "specialist": "обработчик не дал решения",
    "fallback": "модель не дала решения",
    "media": "распознавание не дало текста",
}


def why(cause: str) -> str:
    """The reason of the last state: a known cause or the class name of an exception, never a message text."""
    return _CAUSES.get(cause) or f"сбой {cause}"


def stamp(at: datetime) -> str:
    return at.isoformat(timespec="microseconds")


def finish(item: Item, state: str, *, due: datetime | None = None, **facts: object) -> None:
    body = {**item.body, **facts, "state": state}
    body.pop("fence", None)
    body.pop("due", None)
    if item.kind == DELIVERY and "failures" not in facts:
        # A pass without an error starts a new count: the limit is for errors in a row.
        for key in ("failures", "error", "retry_since", "failed_for"):
            body.pop(key, None)
    if due:
        body["due"] = stamp(due)
    item.body = body


def fail(item: Item, now: datetime, cause: str, **facts: object) -> None:
    """The last state. `failed.find_failed` hands it to DOT and Duet once, the owner is not asked."""
    if item.kind == INPUT:
        facts["manual_review"] = True
    finish(item, FAILED, **{"failures": item.body.get("failures", 0), **facts,
                            "failed_at": stamp(now), "failed_why": why(cause)})


def _since(body: Row, key: str, now: datetime) -> datetime:
    started = body.get(key)
    return datetime.fromisoformat(started) if started else now


def crash(item: Item, error: str | None) -> Row:
    """An exception of our own code counts as an error. A timeout is the model's and passes with time."""
    if error in (None, "TimeoutError"):
        return {}
    return {"failures": item.body.get("failures", 0) + 1, "error": error}


def recheck(item: Item, state: str, now: datetime, **facts: object) -> None:
    """The next attempt of an undecided input, with a pause capped at fifteen minutes."""
    body = {**item.body, **facts}
    tries = body.get("rechecks", 0) + 1
    since = _since(body, "retry_since", now)
    # From the third repeat the input is slow: it gives way to the others and is seen in the rest of the triage.
    slow = {"manual_review": True} if tries > 2 else {}
    finish(item, state, due=now + RECHECKS.pause(tries),
           **{**facts, **slow, "rechecks": tries, "retry_since": stamp(since)})


def wait_media(item: Item, now: datetime, wait: timedelta, **facts: object) -> None:
    """The text wakes the job. The check in between only covers a lost wake-up, so its pause does not grow."""
    since = _since(item.body, "media_since", now)
    if wait and now - since > MEDIA_SPAN:
        fail(item, now, "media", **facts)
        return
    finish(item, "specialist", due=now + wait, rechecks=1, media_since=stamp(since), **facts)


def fault(item: Item, now: datetime, error: str, **facts: object) -> None:
    """A failed delivery stays scheduled with a capped exponential pause."""
    failures = item.body.get("failures", 0) + 1
    since = _since(item.body, "retry_since", now)
    counted = {**facts, "failures": failures, "error": error, "retry_since": stamp(since)}
    finish(item, item.body["state"], due=now + DELIVERIES.pause(failures), **counted)
