"""Recover direct broker hand-ins which had no release recipient and no CI wait."""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass

import httpx
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomMessageRow, RoomTaskEventRow, RoomTaskRow
from vera_shared.office.auto_release.config import RULES, known, pull_of
from vera_shared.office.auto_release.github import GitHub
from vera_shared.office.executors.broker_ci_github import _json
from vera_shared.office.executors.broker_config import ACCESS_ROOM
from vera_shared.office.executors.broker_marks import BROKER_PREFIX
from vera_shared.office.executors.broker_pr import github_repos
from vera_shared.office.executors.broker_release import release_owner
from vera_shared.office.executors.broker_release_queue import ASKING, QUEUED, enter, needs_rework
from vera_shared.office.executors.broker_return_kinds import WATCHDOG
from vera_shared.office.routing.project_key import access_key_or_none
from vera_shared.room import release_queue
from vera_shared.room.ci_hand_in import HandIn
from vera_shared.room.ci_wait import CiCheck
from vera_shared.room.github_review import verdict
from vera_shared.room.personal import is_personal
from vera_shared.room.source_kind import SERVICE
from vera_shared.room.task_store import _locked
from vera_shared.voice_help.attest_state import attestation_for

log = logging.getLogger(__name__)
_MISSING = "Выпуск никому не передан:"


@dataclass(frozen=True)
class Direct:
    queue_id: int
    review_id: int
    release_id: int
    sender: str
    url: str
    check: CiCheck
    hand_in: HandIn


async def direct_review(s: AsyncSession, row: RoomTaskRow, *, queued: bool) -> Direct | None:
    """Require the original journal, release and review. A later decision supersedes them."""
    if (row.status != "blocked" or row.lease_holder or row.waiting_decision_owner or is_personal(row)
            or _MISSING not in (row.note or "") or (not queued and (row.waiting_until or row.waiting_reason))):
        return None
    ev = RoomTaskEventRow
    events = list(await s.scalars(select(ev).where(
        ev.room == row.room, ev.task_id == row.task_id, ev.kind != "watchdog_action"
    ).order_by(ev.id.desc()).limit(4 if queued else 3)))
    queue_id = 0
    if queued and events:
        marker = events.pop(0)
        if (marker.kind != "metadata_updated" or marker.source_kind != SERVICE
                or (marker.data or {}).get("action") != QUEUED or marker.text != row.waiting_reason):
            return None
        queue_id = marker.id
    if [e.kind for e in events] != ["review", "released", "progress"]:
        return None
    review, release, journal = events
    sender = release.agent or ""
    if (not sender.startswith(BROKER_PREFIX) or release.text != row.note
            or any(e.agent != sender or e.fencing_token != row.fencing_token for e in events)):
        return None
    run = (journal.data or {}).get("broker_run") or {}
    handed = run.get("handed") or {}
    url, sha, run_id = handed.get("pr"), handed.get("sha"), run.get("run_id")
    project = access_key_or_none(row.project)
    pair = known(url)
    repo = github_repos().get(project or "")
    if (not project or not pair or pull_of(url) or not isinstance(run_id, int) or run_id <= 0
            or run.get("state") != "settled" or run.get("principal") != sender
            or repo != f"zapleoceo/{pair[0]}"
            or run.get("repo") not in (None, repo)
            or not re.fullmatch("[a-f0-9]{40}", sha or "") or not handed.get("branch")
            or not (release.text or "").startswith(f"PR {url}, ветка {handed['branch']}, SHA {sha}. {_MISSING}")
            or review.text != f"Сдано на проверку: {url}"
            or (queued and row.waiting_reason != release_queue.reason(None, url))):
        return None
    msg = RoomMessageRow
    if await s.scalar(select(msg.id).where(
        msg.room == row.room, msg.task_id == row.task_id, msg.created_at >= release.at,
        msg.from_agent != WATCHDOG, or_(msg.from_agent.in_(("dot", "owner", release_owner())),
                                        msg.status.in_(ASKING))).limit(1)):
        return None
    return Direct(queue_id, review.id, release.id, sender, url, CiCheck(*pair, "test", sha), HandIn(run_id, project))


async def queue_direct(s: AsyncSession, row: RoomTaskRow) -> None:
    """Caller holds the task lock. Register the wait in the hand-in transaction."""
    candidate = await direct_review(s, row, queued=False)
    if (candidate and not await attestation_for(s, row.room, row.task_id)
            and not await needs_rework(s, row)):
        await enter(s, row, None, candidate.url)


async def restore_reviews() -> None:
    """Register the missing wait even while the configured recipient is offline."""
    task = RoomTaskRow
    async with get_session() as s:
        keys = list(await s.scalars(select(task.task_id).where(
            task.room == ACCESS_ROOM, task.status == "blocked", task.lease_holder.is_(None),
            task.waiting_reason.is_(None), task.waiting_until.is_(None), task.note.contains(_MISSING))))
    for key in keys:
        try:
            async with get_session() as s:
                row = await _locked(s, ACCESS_ROOM, key)
                if row is not None:
                    await queue_direct(s, row)
        except Exception as exc:
            log.warning("restore of direct release %s: %s", key, type(exc).__name__)


async def ready(client: httpx.AsyncClient, check: CiCheck) -> bool:
    """Read-only. The recipient still checks the full release before merging."""
    rule, gh = RULES[check.repo], GitHub(client)
    pull = await gh.pull(rule, check.pr)
    if pull["state"] != "open" or pull.get("draft") or pull["head"]["sha"] != check.head_sha:
        return False
    if rule.ci:
        result = await gh.pull_ci(rule, check.head_sha)
        links = (result.run or {}).get("pull_requests") or []
        if result.state != "green" or not any(
            p.get("number") == check.pr and (p.get("head") or {}).get("sha") == check.head_sha
            and (p.get("base") or {}).get("sha") == pull["base"]["sha"] for p in links
        ):
            return False
    reviews = await _json(client, f"{check.repo}/pulls/{check.pr}/reviews", per_page=100)
    return len(reviews) < 100 and verdict(reviews, check.head_sha) != "block"
