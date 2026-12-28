"""Автозакрытие инцидентов CI, которые завёл приём, с доказательством из GitHub (`ci_resolve`).

Закрывается только своя карточка приёма и только когда её никто не остановил: пауза, блок владельца,
незавершённый ОТК, серверный прогон, передача оставляют её живой. ОТК обычных карточек разработки
здесь не проходит и не меняется. Действует при `OFFICE_MAIL_INTAKE=on`; в `dry` — только журнал.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.office.executors.broker_marks import unresolved
from vera_shared.office.mail_intake import ci_github, ci_resolve, ci_service
from vera_shared.office.mail_intake import repository as repo
from vera_shared.office.mail_intake.ci_github import GithubRateLimited, GithubUnavailable
from vera_shared.office.pm_estimates import pm_rows
from vera_shared.room.owner_block import owner_block, pause_state, snooze_until
from vera_shared.room.personal import is_personal
from vera_shared.room.qa import _guard, latest
from vera_shared.room.qa_release import require_review
from vera_shared.room.source_kind import SERVICE
from vera_shared.room.task_errors import TaskBusy
from vera_shared.room.task_lease import clear_holder_wait
from vera_shared.room.task_status import DONE
from vera_shared.room.transitions import HANDOFF, LEASE, By, drop_lease, move
from vera_shared.timeutil import utc_naive_now
from vera_shared.voice_help.attest_state import attestation_for

log = logging.getLogger(__name__)
PER_PASS = 4  # без токена у GitHub 60 запросов в час на всех
_offset = 0  # очередь по кругу: открытые PR не должны заслонять остальные карточки


@dataclass(frozen=True)
class Incident:
    task_id: str
    repo: str
    prs: tuple[int, ...]  # из событий приёма и, сверх них, из ссылок карточки
    failed_prs: tuple[int, ...]  # только из событий: связь с упавшим коммитом проверял приём
    runs: tuple[ci_resolve.Failed, ...]
    workflows: tuple[int, ...]  # пусто, если хоть одно старое событие их не назвало
    last_event: int


def _well_formed(data: Any) -> bool:
    """Повреждённое событие оставляет свою карточку живой и не останавливает остальные."""
    if not isinstance(data, dict) or not isinstance(data.get("repo"), str):
        return False
    prs, workflow = data.get("prs", []), data.get("workflow")
    return (all(type(data.get(k)) is int for k in ("run_id", "run_attempt"))
            and isinstance(prs, list) and all(type(n) is int for n in prs)
            and (workflow is None or type(workflow) is int))


def _own(row: RoomTaskRow) -> bool:
    return row.created_by == repo.AGENT and not is_personal(row)


def _incident(row: RoomTaskRow, events: list[Any]) -> Incident | None:
    data = [e.data for e in events if _well_formed(e.data)]
    repos = {d["repo"] for d in data}
    if len(repos) != 1 or len(data) != len(events):
        return None
    name = repos.pop()
    pull = re.compile(rf"https://github[.]com/{re.escape(name)}/pull/([1-9][0-9]*)", re.I)
    linked = {int(m[1]) for ref in row.refs or () if isinstance(ref, dict)
              and (m := pull.match(str(ref.get("ref") or "")))}
    failed = set().union(*(d.get("prs", []) for d in data))
    if not failed:  # редактируемая ссылка может только добавить условие, но не стать доказательством
        return None
    workflows = {d.get("workflow") for d in data}
    return Incident(row.task_id, name, tuple(sorted(linked | failed)),
                    tuple(sorted(failed)),
                    tuple(sorted({(d["run_id"], d["run_attempt"]) for d in data})),
                    () if None in workflows else tuple(sorted(workflows)), events[-1].id)


async def _candidates() -> list[Incident]:
    async with get_session() as s:
        found = []
        for row in await repo.live_cards(s):
            if _own(row):
                try:
                    events = await repo.failures(s, row.task_id)
                    incident = _incident(row, events) if events else None
                except Exception:  # одна испорченная запись не останавливает остальные карточки
                    log.exception("ci incidents: %s unreadable", row.task_id)
                    continue
                if incident:
                    found.append(incident)
        return found


async def _paused(s: AsyncSession, row: RoomTaskRow) -> bool:
    try:
        await _guard(s, row)
    except TaskBusy:
        return True
    until = await snooze_until(s, row.room, row.task_id)
    return (bool(until and until > utc_naive_now()) or (await owner_block(s, row)).active
            or any((await pause_state(s, row.room, row.task_id)).values()))


async def held_back(s: AsyncSession, row: RoomTaskRow, incident: Incident,
                    found: ci_resolve.Resolution) -> str | None:
    """Почему карточку нельзя закрыть без человека; None — можно."""
    if await _paused(s, row):
        return "paused"
    if await unresolved(s, row.room, row.task_id) or await attestation_for(s, row.room, row.task_id):
        return "running"
    # Сданный на ОТК код — это разработка: закрывает только принятое заключение.
    event = await latest(s, row)
    # The PM's pre-claim requirement is not a developer's submission. A proven external
    # resolution can still close this untouched incident, never an actual code review.
    if (event and event.kind == "qa_required" and event.agent == "office_dashboard"
            and event.source_kind == SERVICE and row.fencing_token == 0
            and not row.lease_holder and type((event.data or {}).get("ci_event_id")) is int
            and (await pm_rows(s, [row])).get((row.room, row.task_id), {}).get("ci_event_id")
            == event.data["ci_event_id"]):
        event = None
    if event and not (event.kind == "qa_required" and (event.data or {}).get("qa_required") is False):
        data = event.data or {}
        submitted = data.get("pr")
        if submitted and (str(data.get("repo", "")).casefold() != incident.repo.split("/")[1].casefold()
                          or submitted not in incident.failed_prs
                          or dict(found.heads).get(submitted, "") != data.get("sha")):
            return "qa"  # на ОТК сдан другой PR или другая версия: заключение не про выложенное
        try:
            await require_review(s, row)
        except TaskBusy:
            return "qa"
    return None


async def _close(incident: Incident, found: ci_resolve.Resolution) -> str:
    async with get_session() as s:
        row = await repo.lock_card(s, incident.task_id)
        if row is None or not _own(row):
            return "gone"
        events = await repo.failures(s, row.task_id)
        if not events or events[-1].id != incident.last_event or _incident(row, events) != incident:
            return "changed"
        if reason := await held_back(s, row, incident, found):
            return reason
        holder, fencing = row.lease_holder, row.fencing_token
        move(row, DONE, by=By.INCIDENT)
        drop_lease(row, (*LEASE, *HANDOFF))
        clear_holder_wait(row)
        now = utc_naive_now()
        row.note, row.updated_at = found.proof(), now
        await repo.close_card(s, row, fencing=fencing, data=found.data(), to_agent=holder)
    return "closed"


async def run_once(transport: httpx.AsyncBaseTransport | None = None) -> dict[str, Any]:
    global _offset
    current = ci_service.mode()
    if current == "off":
        return {"mode": "off"}
    cards = await _candidates()
    start = _offset % len(cards) if cards else 0
    batch = (cards[start:] + cards[:start])[:PER_PASS]
    _offset = start
    done: dict[str, int] = {}
    async with ci_github.client(transport) as http:
        for incident in batch:
            try:
                found = await ci_resolve.resolve(http, incident.repo, incident.prs,
                                                 incident.runs, incident.workflows)
            except GithubRateLimited as e:
                log.warning("ci incidents: GitHub rate limit, retry next pass: %s", e)
                break  # очередь не сдвигается: с этой карточки начнёт следующий проход
            except GithubUnavailable as e:
                log.warning("ci incidents: %s not checked: %s", incident.task_id, e)
                _offset += 1
                continue
            except Exception:
                log.exception("ci incidents: %s failed", incident.task_id)
                _offset += 1
                continue
            _offset += 1
            if found is None:
                outcome = "unresolved"
            elif current == "dry":
                log.info("ci incidents (dry): would close %s", incident.task_id)
                outcome = "would_close"
            else:
                outcome = await _close(incident, found)
            done[outcome] = done.get(outcome, 0) + 1
    return {"mode": current, **done}
