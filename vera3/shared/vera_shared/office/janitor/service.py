"""Проход сторожа карточек: факты из комнаты и GitHub → вердикт → журнал «сделал бы» или правка.

Режим — ограничитель `task_janitor` E7 (по умолчанию observe): off — не смотрит,
observe — только пишет «сделал бы» в office_guard_hits, enforce — ещё и ставит
ожидание, возвращает в пул и пишет предложение закрыть. Закрывать не умеет ни в каком режиме.
"""
from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.office.janitor import repository as repo
from vera_shared.office.janitor.github import pr_statuses
from vera_shared.office.janitor.prs import MAX_PRS, PrRef, PrStatus, find_prs, known_repos
from vera_shared.office.janitor.rules import (
    PROPOSE_CLOSE,
    RETURN_TO_POOL,
    SET_WAITING,
    CardFacts,
    Verdict,
    decide,
    has_marks,
    is_candidate,
)
from vera_shared.office.policy.service import load_modes
from vera_shared.room.release_wait import release_ref
from vera_shared.room.review_guard import under_review
from vera_shared.room.task_attention import attention_map
from vera_shared.timeutil import utc_naive_now
from vera_shared.voice_help.attest_state import attestation_for

log = logging.getLogger(__name__)


def texts_of(row: RoomTaskRow) -> tuple[str, ...]:
    return tuple(t for t in (row.note, row.next_action, row.last_progress_text) if t)


def pr_refs_of(row: RoomTaskRow, repos: dict[str, str]) -> tuple[PrRef, ...]:
    urls = [str(r.get("ref", "")) for r in row.refs or [] if r.get("kind") == "url"]
    refs = find_prs([row.title or "", *texts_of(row), *urls], repos)
    if (own := release_ref(row)) and own.repo in repos.values():
        return tuple(sorted({*refs, own}))
    return refs


def facts_of(row: RoomTaskRow, state: str, attested: bool,
             prs: tuple[tuple[PrRef, PrStatus | None], ...]) -> CardFacts:
    return CardFacts(
        room=row.room, task_id=row.task_id, status=row.status, state=state,
        holder=row.lease_holder, fencing_token=row.fencing_token, lease_until=row.lease_until,
        updated_at=row.updated_at, last_progress_at=row.last_progress_at,
        waiting_until=row.waiting_until, attested=attested, texts=texts_of(row), prs=prs)


def proposal_body(row: RoomTaskRow, v: Verdict) -> str:
    lines = [f"Сторож карточек: похоже, карточку пора закрыть ({v.close_as}) — {v.reason}."]
    for item in v.evidence.get("prs", []):
        lines.append(f"{item['pr']}: {item['url']} · merge {str(item['merge_sha'])[:8]}"
                     f" · выкат {item['deploy_run']}")
    lines.append("Закрывает владелец или создатель карточки; сторож сам не закрывает.")
    return "\n".join(lines)


async def _plan(now: datetime) -> list[tuple[RoomTaskRow, CardFacts]]:
    repos = known_repos()
    async with get_session() as s:
        rows = await repo.live_rows(s)
        refs = {(r.room, r.task_id): pr_refs_of(r, repos) for r in rows}
        rows = [r for r in rows if is_candidate(
            r.status, r.lease_holder, r.lease_until, r.updated_at,
            bool(refs[(r.room, r.task_id)]) or has_marks(texts_of(r)), now)]
        att = await attention_map(s, rows, now)
        rows = [r for r in rows if not att[r.room, r.task_id].owner_paused
                and not r.waiting_decision_owner and not r.pending_handoff_to
                and not (r.waiting_until and r.waiting_until > now)]
        attested = {(r.room, r.task_id): await attestation_for(s, r.room, r.task_id) is not None
                    for r in rows}
    asked = sorted({ref for r in rows for ref in refs[(r.room, r.task_id)]
                    if len(refs[(r.room, r.task_id)]) <= MAX_PRS})
    statuses = await pr_statuses(asked) if asked else {}
    plan = []
    for r in rows:
        key = (r.room, r.task_id)
        prs = tuple((ref, statuses.get(ref)) for ref in refs[key])
        plan.append((r, facts_of(r, att[key].state, attested[key], prs)))
    return plan


async def _apply(row: RoomTaskRow, v: Verdict, now: datetime) -> bool:
    """Правка под блокировкой строки; карточка успела измениться — ничего не делаем."""
    async with get_session() as s:
        live = await repo.row_for_update(s, row.room, row.task_id)
        if live is None or (live.status, live.fencing_token, live.updated_at) != (
                row.status, row.fencing_token, row.updated_at):
            return False
        label = (await attention_map(s, [live], now))[live.room, live.task_id]
        if (label.owner_paused or label.state in {"needs_owner", "paused", "answered", "recovery_hold"}
                or live.waiting_decision_owner or live.pending_handoff_to
                or (live.waiting_until and live.waiting_until > now)
                or await under_review(s, live) or await attestation_for(s, live.room, live.task_id)):
            return False
        if v.kind == RETURN_TO_POOL:
            if release_ref(live):
                return False
            await repo.return_to_pool(s, live, v, now)
        elif v.kind == SET_WAITING:
            await repo.set_waiting(s, live, v, now)
        elif v.kind == PROPOSE_CLOSE:
            await repo.propose_close(s, live, v, proposal_body(live, v))
        await repo.insert_hit(s, live.room, live.task_id, v, mode="enforce", applied=True)
        return True


async def run_once(now: datetime | None = None) -> dict[str, Any]:
    now = now or utc_naive_now()
    mode = (await load_modes()).get(repo.JANITOR_KEY, "observe")
    if mode == "off":
        return {"mode": mode, "checked": 0, "verdicts": []}
    plan = await _plan(now)
    async with get_session() as s:
        seen = await repo.seen_keys(s, [r.task_id for r, _ in plan])
    out: list[dict[str, Any]] = []
    for row, facts in plan:
        verdict = decide(facts, now)
        if verdict is None or (row.room, row.task_id, verdict.key) in seen:
            continue
        if mode == "enforce":
            applied = await _apply(row, verdict, now)
        else:
            async with get_session() as s:
                await repo.insert_hit(s, row.room, row.task_id, verdict, mode=mode,
                                      applied=False)
            applied = False
        out.append({"task_id": row.task_id, "verdict": verdict.kind, "applied": applied})
    if out:
        log.info("janitor mode=%s verdicts=%s", mode, [(v["task_id"], v["verdict"]) for v in out])
    return {"mode": mode, "checked": len(plan), "verdicts": out}
