"""A released card that stopped on its remainder goes back for that remainder, not for a second development."""
from __future__ import annotations

import re
from datetime import datetime, timedelta
from hashlib import sha256
from typing import Any, NamedTuple

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.office import auto_release
from vera_shared.office.full_brief import HEAD, save_step, whole_step
from vera_shared.office.janitor.prs import PrRef
from vera_shared.office.revision_snapshot import Snapshot, read_snapshots
from vera_shared.redact_view import redact_view
from vera_shared.room import qa, release_wait
from vera_shared.room.owner_block import owner_continue_event
from vera_shared.room.review_guard import verification_event
from vera_shared.room.source_kind import SERVICE
from vera_shared.room.task_events import record_event
from vera_shared.timeutil import utc_naive_now

MARK = "Код этой карточки уже выпущен: "
CHECK = "Перед повторной разработкой проверь PR и выкладку: "
RECHECK = "release_recheck"
_STEP_ACTION = "release_handoff_step"
_BRIEF = "\n\nПрежнее задание, только для сверки критериев:\n"
_REST = 900
_SNAPSHOT_TTL = timedelta(minutes=15)
#: The stage that the GitHub reader writes for a pull request whose deployment is confirmed.
DEPLOYED = "выкладка подтверждена, ждёт приёмки"


_PULL = re.compile(r"https://github\.com/zapleoceo/([\w.-]+)/pull/([1-9]\d*)/?", re.I)


class Receipt(NamedTuple):
    pr: str
    merge: str
    deployed: bool = True


def _pull(url: object) -> tuple[str, int] | None:
    found = _PULL.fullmatch(str(url or "").strip())
    return (found[1].casefold(), int(found[2])) if found else None


def _is_current(row: Task, pr: str) -> bool:
    """The card may have moved to another project or to another pull request since. The last link is the one in work."""
    found = _pull(pr)
    project = (row.project or "").strip()
    repo = qa.system_repo(project) or (release_wait._repo(row) or "").rpartition("/")[2] or project
    if not found or found[0] != repo.casefold():
        return False
    if (binding := release_wait.exact_release_report(row)) and _pull(binding[0].url) != found:
        return False
    links = [link for ref in row.refs or () if isinstance(ref, dict) and (link := _pull(ref.get("ref") or ref.get("url")))]
    return not links or links[-1] == found


async def _read_by_service(db: AsyncSession, row: Task) -> tuple[Event, Receipt] | None:
    """What GitHub said to `pm_release_wait` or to `auto_release`. The stage may have changed, so only the last one counts."""
    event = await db.scalar(select(Event).where(
        Event.room == row.room, Event.task_id == row.task_id, Event.source_kind == SERVICE, or_(
            and_(Event.kind == "watchdog_action", Event.agent == "watchdog",
                 Event.data["action"].as_string() == "pr_release_wait"),
            and_(Event.kind == "metadata_updated", Event.agent == auto_release.NAME, Event.data["action"].as_string() == auto_release.ACTION)),
    ).order_by(Event.id.desc()).limit(1))
    data = event.data if event else {}
    if data.get("stage") == DEPLOYED and data.get("merge_sha") and data.get("deploy_run"):
        if (head := data.get("snapshot_head")) and (repo := data.get("snapshot_repo")) and (pr := _pull(data["pr"])):
            pair = (repo, pr[1])
            snapshot = (await read_snapshots(db, [pair])).get(pair)
            facts = (snapshot.facts or {}) if snapshot else {}
            if snapshot and snapshot.checked and snapshot.checked >= event.at and (
                    facts.get("revert_sha") or facts.get("release") == "unverified"
                    or facts.get("sha") and facts["sha"] != head):
                return None
        return event, Receipt(data["pr"], data["merge_sha"])
    if data.get("step") == auto_release.DEPLOYED and data.get("merge"):
        return event, Receipt(_url(data), data["merge"], data.get("deploy") is not None)
    return None


def _url(data: dict[str, Any]) -> str:
    return f"https://github.com/zapleoceo/{data.get('repo')}/pull/{data.get('pr')}"


async def _outdated(db: AsyncSession, row: Task, event: Event) -> bool:
    """The work was returned or handed in again after the release."""
    again = select(Event.id).where(Event.room == row.room, Event.task_id == row.task_id, Event.id > event.id,
                                   Event.kind == "review").limit(1)
    return await db.scalar(again) is not None or await _back_for_rework(db, row, event)


async def _back_for_rework(db: AsyncSession, row: Task, event: Event) -> bool:
    """The card went back to work after the release. A lease that only ran out is not a return."""
    returned = or_(and_(Event.kind == "released", Event.data["status"].as_string() == "open"),
                   and_(Event.kind == "watchdog_action", Event.data["action"].as_string() == "pm_requeue",
                        Event.data["verify"].as_boolean().is_not(True),
                        Event.data["release_recheck"].as_boolean().is_not(True)),
                   Event.kind == "recovered", owner_continue_event(), verification_event())
    return await db.scalar(select(Event.id).where(
        Event.room == row.room, Event.task_id == row.task_id, Event.id > event.id, returned).limit(1)) is not None


async def _reported(db: AsyncSession, row: Task) -> tuple[PrRef, str] | None:
    if not (binding := release_wait.exact_release_report(row)):
        return None
    ref, _ = binding
    if not (release_wait._submitted(row, *binding) and _is_current(row, ref.url)):
        return None
    report = await db.scalar(select(Event).where(
        Event.room == row.room, Event.task_id == row.task_id, Event.kind == "progress",
        Event.fencing_token == row.fencing_token, Event.text == row.last_progress_text,
    ).order_by(Event.id.desc()).limit(1))
    if not report or await _outdated(db, row, report):
        return None
    last = await qa.latest(db, row)
    return binding if not last or last.id <= report.id else None


async def _fresh_snapshot(db: AsyncSession, pair: tuple[str, int], now: datetime) -> Snapshot | None:
    snapshot = (await read_snapshots(db, [pair])).get(pair)
    if (not snapshot or not snapshot.checked or snapshot.attempted != snapshot.checked
            or not timedelta(0) <= now - snapshot.checked <= _SNAPSHOT_TTL):
        return None
    return snapshot


async def _from_snapshot(db: AsyncSession, ref: PrRef, head: str, now: datetime) -> tuple[Receipt, int] | None:
    pair = (ref.repo.rpartition("/")[2], ref.number)
    snapshot = await _fresh_snapshot(db, pair, now)
    if snapshot is None:
        return None
    facts = snapshot.facts or {}
    merge, run = facts.get("merge_sha"), facts.get("deploy_run")
    if (facts.get("sha") != head or facts.get("state") != "merged" or facts.get("release") != "deployed"
            or facts.get("revert_sha") or not isinstance(merge, str) or not qa.SHA.fullmatch(merge)
            or type(run) is not int or run <= 0):
        return None
    return Receipt(ref.url, merge), run


async def _release(db: AsyncSession, row: Task) -> Receipt | None:
    """A review is optional, so a release is known from QA or from GitHub. A link or a note alone proves nothing."""
    last, read = await qa.latest(db, row), await _read_by_service(db, row)
    if last and last.kind == "qa_deployed" and (last.data or {}).get("project") == row.project:
        receipt = Receipt(_url(last.data), str(last.data.get("merge")))
        if _is_current(row, receipt.pr) and not await _outdated(db, row, last):
            return receipt
    if read and not (last and last.id > read[0].id) and _is_current(row, read[1].pr) and not await _outdated(db, row, read[0]):
        return read[1]
    return None


async def delivery(db: AsyncSession, row: Task) -> Receipt | None:
    """The confirmed deployment of this card. A merge that needed none is not one."""
    receipt = await _release(db, row)
    return receipt if receipt and receipt.deployed else None


async def only_rest(db: AsyncSession, row: Task, rest: str | None = None, *,
                    now: datetime | None = None, check_before_pickup: bool = False) -> dict[str, bool]:
    """Under the card lock. The mark goes to the event of the return: it does not cancel the confirmed release."""
    receipt = await _release(db, row)
    if receipt is None:
        if not (reported := await _reported(db, row)):
            return await _restore_or_recheck(db, row)
        if not (snapshot := await _from_snapshot(db, *reported, now or utc_naive_now())):
            if check_before_pickup:
                ref, head = reported
                await _write_step(db, row, f"{CHECK}{ref.url} SHA {head}. "
                                  "Сначала уточни статус этой версии, затем выполни актуальный остаток.")
                return {RECHECK: True}
            return {}
        receipt, run = snapshot
        ref, head = reported
        await record_event(db, room=row.room, task_id=row.task_id, kind="watchdog_action",
                           agent="watchdog", source_kind=SERVICE, fencing_token=row.fencing_token,
                           text=f"Выпуск подтверждён сверкой GitHub: {receipt.pr}",
                           data={"action": "pr_release_wait", "pr": receipt.pr, "stage": DEPLOYED,
                                 "merge_sha": receipt.merge, "deploy_run": run,
                                 "snapshot_head": head, "snapshot_repo": ref.repo.rpartition("/")[2]})
    where = f"прод {receipt.merge}" if receipt.deployed else f"слито {receipt.merge}, выкладка не требовалась"
    prefix = f"{MARK}{receipt.pr}, {where}. "
    await _write_step(db, row, prefix + "Заново не разрабатывай и не выпускай. "
                      "Сверь выпущенную версию и закончи остаток: "
                      f"{redact_view(rest or row.note or 'сверка с критериями')[:_REST]}",
                      keep=prefix if rest is None else "")
    return {"verify": True}


async def _write_step(db: AsyncSession, row: Task, step: str, *, keep: str = "") -> None:
    before = await whole_step(db, row.room, row.task_id, row.next_action) or ""
    if keep and before.startswith(keep):
        return
    brief = before.partition(_BRIEF)[2] if before.startswith((MARK, CHECK)) else before
    wrapped = step + (_BRIEF + brief if brief else "")
    if wrapped != before:
        await save_step(db, row, wrapped)
        await record_event(db, room=row.room, task_id=row.task_id, kind="metadata_updated",
                           agent="watchdog", source_kind=SERVICE, fencing_token=row.fencing_token,
                           data={"action": _STEP_ACTION, "step_sha": _step_hash(wrapped)})


def _step_hash(step: str) -> str:
    return sha256(step.encode()).hexdigest()


async def _restore_or_recheck(db: AsyncSession, row: Task) -> dict[str, bool]:
    step = await whole_step(db, row.room, row.task_id, row.next_action) or ""
    if not step.startswith((MARK, CHECK)):
        return {}
    prior = await db.scalar(select(Event).where(
        Event.room == row.room, Event.task_id == row.task_id, Event.kind == "metadata_updated",
        Event.agent == "watchdog", Event.source_kind == SERVICE,
        Event.data["action"].as_string() == _STEP_ACTION,
    ).order_by(Event.id.desc()).limit(1))
    if not prior or prior.data.get("step_sha") != _step_hash(step):
        return {}
    if await _outdated(db, row, prior):
        await save_step(db, row, step.partition(_BRIEF)[2])
        return {}
    if step.startswith(MARK):
        link, _, _ = step.removeprefix(MARK).partition(", ")
        await _write_step(db, row, f"{CHECK}{link}. Сначала уточни статус прежней выкладки.")
    return {RECHECK: True}


async def before_pickup(db: AsyncSession, row: Task, now: datetime) -> dict[str, bool]:
    step = (row.next_action or "").removeprefix(HEAD)
    if not row.fencing_token or not (step.startswith((MARK, CHECK)) or release_wait.exact_release_report(row)):
        return {}
    return await only_rest(db, row, now=now, check_before_pickup=True)
