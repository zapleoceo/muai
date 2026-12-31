"""GitHub "run failed" letters: read only after the failure was checked. Any doubt means no."""
from __future__ import annotations

import re

from sqlalchemy import BigInteger, Select, cast, select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.db.models_office_mail import OfficeMailItemRow as Signal
from vera_shared.db.models_room import RoomTaskEventRow as TaskEvent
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
from vera_shared.office.mail_intake.ci_rules import (
    SUCCEEDED,
    SUPERSEDED,
    live_holder,
    parse_key,
    refers_to,
    verified_targets,
)
from vera_shared.office.mail_intake.repository import (
    AGENT,
    ROOM,
    current_qa,
    development_project_matches,
    qa_pull_matches,
)
from vera_shared.office.pm_ci_provenance import matching_source_hold, source_holds
from vera_shared.room.owner_block import BY_HOLDER, owner_block, pause_state, snooze_until
from vera_shared.room.personal import is_personal
from vera_shared.room.source_kind import SERVICE
from vera_shared.room.task_status import LIVE_STATUSES
from vera_shared.room.wait_link import awaited_cards
from vera_shared.timeutil import utc_naive_now

# A checked run needs nobody if it was green at the check; cancelled or stale are not here.
NOTHING_TO_DO = (SUCCEEDED, SUPERSEDED)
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


def taken(card: Task) -> bool:
    """Done or a live lease. A name in `responsible` proves nothing."""
    return (card.status == "done"
            or live_holder(card.lease_holder, card.lease_until, utc_naive_now()) is not None)


def incident_dependency(card: Task) -> str | None:
    """A generated incident that waits on one explicit source card, not an arbitrary open task."""
    deps = card.depends_on or []
    if (card.created_by != AGENT or card.status != "open" or card.lease_holder
            or not isinstance(deps, list) or len(deps) != 1
            or not isinstance(deps[0], str) or not deps[0] or deps[0] == card.task_id
            or card.waiting_decision_owner
            or (card.waiting_reason or card.waiting_until) and awaited_cards(card) != set(deps)):
        return None
    return deps[0]


async def _safe_card(s: AsyncSession, card: Task) -> bool:
    return (card.status in (*LIVE_STATUSES, "done")
            and not _owners(card) and not (await owner_block(s, card)).active)


def _incident(task_id: str, key: str) -> Select[tuple[TaskEvent]]:
    """The recorded failure of this very attempt. A run number of GitHub does not fit an INTEGER."""
    parts = parse_key(key)
    assert parts is not None
    repo, run, attempt, sha = parts
    query = select(TaskEvent).where(
        TaskEvent.room == ROOM, TaskEvent.task_id == task_id,
        TaskEvent.kind == "ci_failed", TaskEvent.agent == AGENT, TaskEvent.source_kind == SERVICE,
        TaskEvent.data["repo"].as_string() == repo,
        cast(TaskEvent.data["run_id"].as_string(), BigInteger) == run,
        TaskEvent.data["run_attempt"].as_integer() == attempt,
    )
    if sha is not None:
        query = query.where(TaskEvent.data["head_sha"].as_string() == sha)
    return query.order_by(TaskEvent.id.desc()).limit(1)


async def _handled_incident(s: AsyncSession, card: Task, key: str, pm_hold: tuple[str, int] | None) -> bool:
    """A verified attempt handed to its actual source PR is being handled despite the wait."""
    dependency = pm_hold[0] if pm_hold else incident_dependency(card)
    if dependency is None or (await pause_state(s, ROOM, card.task_id))[BY_HOLDER]:
        return False
    parts = parse_key(key)
    assert parts is not None
    repo, run, attempt, _ = parts
    event = await s.scalar(_incident(card.task_id, key))
    if event is None or not isinstance(event.data, dict):
        return False
    prs, sha = event.data.get("prs"), event.data.get("head_sha")
    if (not isinstance(prs, list) or any(type(pr) is not int or pr <= 0 for pr in prs)
            or not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40}", sha)):
        return False
    targets = verified_targets(repo, run, attempt, sha, prs)
    source = await s.get(Task, (ROOM, dependency))
    if (source is None or source.created_by == AGENT
            or source.status not in ("open", "in_progress", "done")
            or not taken(source) or not refers_to(card.refs, targets)
            or not await _safe_card(s, source) or (await pause_state(s, ROOM, source.task_id))[BY_HOLDER]):
        return False
    if not pm_hold:
        return refers_to(source.refs, targets)
    if (pm_hold[1] != event.id or not await matching_source_hold(s, card, dependency, event)
            or source.pending_handoff_to or not development_project_matches(source, repo)):
        return False
    now = utc_naive_now()
    for watched in (card, source):
        if (until := await snooze_until(s, ROOM, watched.task_id)) and until > now:
            return False
    if refers_to(source.refs, targets):
        return True
    # The failed SHA is bound by the exact hold. The same PR may already have a newer native QA revision.
    revisions = await current_qa(s, [source.task_id])
    return qa_pull_matches(source, repo, prs, revisions.get(source.task_id))


async def _with_developer(keys: list[str], key: str) -> bool:
    """Every linked card is done, taken or a proven incident routed to a taken source card."""
    async with get_session() as s:
        cards = list(await s.scalars(select(Task).where(Task.room == ROOM, Task.task_id.in_(keys))))
        if len(cards) != len(set(keys)):
            return False
        holds = await source_holds(s, cards)
        for card in cards:
            if (not await _safe_card(s, card)
                    or not taken(card) and not await _handled_incident(s, card, key, holds.get(card.task_id))):
                return False
    return True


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
        parts = parse_key(key)
        assert parts is not None
        bound = item.task_ids or []
        return (item.reason in NOTHING_TO_DO and decision == "memory"
                and (tasks or []) == bound and receipt.get("task_id") == (bound[0] if bound else None)
                and (not exact and parts[3] is None or ci_mark_proof.valid(item.data, key, item.reason)))
    if exact:
        return False  # a card taken by a developer is not a harmless processed failure
    return (item.decision in LINKED and decision == "action" and bool(tasks)
            and tasks == item.task_ids and receipt.get("task_id") == tasks[0]
            and await _with_developer(tasks, key))


async def admitted(row: Row, receipt: Row | None, *, exact: bool = False) -> bool:
    """The pilot is strictly CI with stored harmless proof, not the general mailing rule."""
    if exact and sensitive(row):
        return False
    if ci_notice(row) and receipt and receipt.get("ci_key"):
        return await _settled(row, receipt, exact=exact)
    return not exact and may_mark_read(row, receipt)
