"""Handing code in for review: the developer submits a PR and the exact SHA while holding the lease."""
from __future__ import annotations

from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.room import qa_batch, qa_probe
from vera_shared.room.personal import is_personal
from vera_shared.room.qa import REPOS, SHA, _guard, _write, latest, system_repo
from vera_shared.room.qa_independence import LEASE, reserve_over, reserved_until
from vera_shared.room.qa_membership import Source
from vera_shared.room.qa_release import _back_for_rework, _own_verdict
from vera_shared.room.qa_switch import engine_owns
from vera_shared.room.task_errors import TaskBusy
from vera_shared.room.task_lease import held_row
from vera_shared.timeutil import utc_naive_now


def _technical(event):
    """Nobody judged the code: the model did not finish, or its source could not be read."""
    return event.kind == "qa_rejected" and not (event.data or {}).get("review")


def _same_version(event, data):
    """The same code needs no second review, whoever submits it now. A technical refusal is not a review."""
    old = event.data or {}
    return (event.kind != "qa_required" and not _technical(event)
            and all(old.get(k) == data[k] for k in ("repo", "pr", "sha", "project")))


def _expected_repo(row: RoomTaskRow, repo: str) -> str | None:
    expected = system_repo(row.project)
    if row.room == "main" and expected and expected != repo:
        raise ValueError("Репозиторий PR не соответствует проекту карточки")
    return expected


async def may_read_pr(*, room: str, task_id: str, agent: str, fencing_token: int, repo: str,
                      instance: str | None = None) -> bool:
    """Authorize GitHub diagnostics for this submission without keeping a lease renewal or lock."""
    async with get_session() as db:
        row = await held_row(db, room, task_id, agent, fencing_token, instance)
        expected = _expected_repo(row, repo)
        allowed = row.room == "main" and expected == repo and not is_personal(row)
        if allowed:
            await _guard(db, row)
        # A late holder may qualify for ordinary submission, but this lookup alone must not extend the lease.
        await db.rollback()
        return allowed


@qa_probe.outside_lock
async def submit(*, room, task_id, agent, fencing_token, repo, pr, sha, instance=None,
                 source_pr=None, source_sha=None, batch=False):
    if repo not in REPOS or not SHA.fullmatch(sha) or type(pr) is not int or pr < 1:
        raise ValueError("Нужны репозиторий, номер PR и полный SHA")
    async with get_session() as db:
        row = await held_row(db, room, task_id, agent, fencing_token, instance,
                             before_late=qa_probe.before_renewal)
        expected = _expected_repo(row, repo)
        previous = await latest(db, row)
        first = not previous or (previous.data or {}).get("qa_required") is False
        if first and not (room == "main" and expected and not is_personal(row)):
            return {"status": "qa_not_required"}
        await _guard(db, row)
        data = {"repo": repo, "pr": pr, "sha": sha, "developer": agent, "project": row.project,
                "developer_instance": row.holder_instance}
        declared = Source(task_id, source_pr, source_sha) if source_pr is not None or source_sha is not None else None
        proof = await qa_batch.inspect(db, row, data, batch=batch, declared=declared)
        if first:
            # No provisional journal entry while the package read is in flight.
            previous = await _write(db, row, "qa_required", {"role": "developer", "qa_required": True},
                                    "ОТК разработки по сдаче PR")
        if proof:
            if proof.head != sha:
                raise TaskBusy("Версия пакета изменилась. Сдайте актуальный SHA.")
            if not proof.included:
                marker = await qa_batch.stale(db, row, previous, proof)
                return {"status": "stale", "revision": marker.id}
            data["package"] = proof.record()
            data["package_fence"] = row.fencing_token
        elif repo == "muai":
            data["single_pr"] = True
        # Terminal engine verdicts need fresh GitHub evidence. The queue reuses an identical tested diff.
        verify = previous.kind in ("qa_passed", "qa_deployed", "qa_rejected") and engine_owns(task_id, sha)
        if (not verify and _same_version(previous, data) and previous.data.get("package") == data.get("package")
                and previous.data.get("package_fence") == data.get("package_fence")
                and not await _own_verdict(db, previous, row)):
            if previous.kind in ("qa_passed", "qa_deployed") and await _back_for_rework(db, row, previous):
                previous = await _write(db, row, previous.kind, {**previous.data, "carried_from": previous.id},
                                        f"ОТК: SHA {sha} не менялся, прежнее заключение действует")
            return {"status": previous.kind, "revision": previous.id,
                    **({"reason": previous.data["review"]} if previous.kind == "qa_rejected" else {})}
        if previous.kind in ("qa_running", "qa_fallback") and not reserve_over(previous, utc_naive_now()):
            raise TaskBusy(f"ОТК уже проверяет версию {previous.data.get('sha')}, резерв до "
                           f"{reserved_until(previous):%H:%M} UTC. Новый SHA можно сдать после заключения или "
                           "этого срока.")
        row.lease_until = max(row.lease_until, utc_naive_now() + LEASE)
        event = await _write(db, row, "qa_submitted", data, f"ОТК {repo} #{pr} {sha}", agent)
        return {"status": event.kind, "revision": event.id, "urgent": row.priority == 0}
