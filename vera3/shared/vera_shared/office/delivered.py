"""A released card that stopped on its remainder goes back for that remainder, not for a second development."""
from __future__ import annotations

import re
from typing import Any, NamedTuple

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.office import auto_release
from vera_shared.office.full_brief import NEXT_ACTION_MAX, whole_step
from vera_shared.redact_view import redact_view
from vera_shared.room import qa, qa_release, release_wait
from vera_shared.room.source_kind import SERVICE

MARK = "Код этой карточки уже выпущен: "
_BRIEF = "\n\nПрежнее задание, только для сверки критериев:\n"
_REST = 900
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
    return await db.scalar(again) is not None or await qa_release._back_for_rework(db, row, event)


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


async def only_rest(db: AsyncSession, row: Task, rest: str | None = None) -> dict[str, bool]:
    """Under the card lock. The mark goes to the event of the return: it does not cancel the confirmed release."""
    if not (receipt := await _release(db, row)):
        return {}
    step = await whole_step(db, row.room, row.task_id, row.next_action) or ""
    if not (rest is None and step.startswith(MARK)):  # a done dependency: the remainder is already written
        brief = step.partition(_BRIEF)[2] if step.startswith(MARK) else step
        where = f"прод {receipt.merge}" if receipt.deployed else f"слито {receipt.merge}, выкладка не требовалась"
        head = (f"{MARK}{receipt.pr}, {where}. "
                "Заново не разрабатывай и не выпускай. Сверь выпущенную версию и закончи остаток: "
                f"{redact_view(rest or row.note or 'сверка с критериями')[:_REST]}")
        row.next_action = (head + (_BRIEF + brief if brief else ""))[:NEXT_ACTION_MAX]
    return {"verify": True}
