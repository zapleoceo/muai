"""Handing code in for review: the developer submits a PR and the exact SHA while holding the lease."""
from __future__ import annotations

from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.office.auto_release import HAND_IN
from vera_shared.office.auto_release.config import GITHUB_OWNER, rule_for
from vera_shared.office.auto_release.pulls import pulls_of, submitted_pull
from vera_shared.room.after_release import released_row
from vera_shared.room.personal import is_personal
from vera_shared.room.qa import REPOS, SHA, _guard, _write, latest, system_repo
from vera_shared.room.qa_independence import LEASE, reserve_over, reserved_until
from vera_shared.room.qa_release import _back_for_rework, _own_verdict
from vera_shared.room.qa_switch import engine_owns
from vera_shared.room.task_errors import StaleLease, TaskBusy
from vera_shared.room.task_events import record_event
from vera_shared.room.task_lease import held_row
from vera_shared.room.task_refs import MAX_REFS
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


async def _submitter_row(db, room: str, task_id: str, agent: str, fencing_token: int,
                         instance: str | None) -> tuple[RoomTaskRow, bool]:
    """Карточка сдающего. True: её уже ведёт автовыпуск, и это следующий PR прежнего держателя."""
    try:
        return await held_row(db, room, task_id, agent, fencing_token, instance), False
    except StaleLease:
        if row := await released_row(db, room, task_id, agent, fencing_token, instance):
            return row, True
        raise


def _link(row: RoomTaskRow, repo: str, pr: int, sha: str) -> None:
    """Доска и письма CI узнают PR карточки по ссылке: другой записи с его номером у неё нет."""
    refs = list(row.refs or ())
    if len(refs) < MAX_REFS and (repo, pr) not in pulls_of(refs):
        row.refs = [*refs, {"kind": "url", "ref": f"https://github.com/{GITHUB_OWNER}/{repo}/pull/{pr}", "excerpt": sha}]


async def may_read_pr(*, room: str, task_id: str, agent: str, fencing_token: int, repo: str,
                      instance: str | None = None) -> bool:
    """Authorize GitHub diagnostics for this submission without keeping a lease renewal or lock."""
    async with get_session() as db:
        row, _ = await _submitter_row(db, room, task_id, agent, fencing_token, instance)
        expected = _expected_repo(row, repo)
        allowed = row.room == "main" and expected == repo and not is_personal(row)
        if allowed:
            await _guard(db, row)
        # A late holder may qualify for ordinary submission, but this lookup alone must not extend the lease.
        await db.rollback()
        return allowed


async def hand_in(*, room, task_id, agent, fencing_token, repo, pr, sha, instance=None):
    """Сдать PR в выпуск. Проверки кода нет: ни заявки, ни заключения сдача не создаёт."""
    if repo not in REPOS or not SHA.fullmatch(sha) or type(pr) is not int or pr < 1:
        raise ValueError("Нужны репозиторий, номер PR и полный SHA")
    async with get_session() as db:
        row, releasing = await _submitter_row(db, room, task_id, agent, fencing_token, instance)
        _expected_repo(row, repo)
        handed = {"action": HAND_IN, "repo": repo, "pr": pr, "refs": list(row.refs or ())}
        own = bool(room == "main" and not releasing and not is_personal(row) and submitted_pull(row, handed))
        # Выпуск читает каждую сдачу: повтор того же SHA другой записи не оставляет.
        await record_event(db, room=room, task_id=task_id, kind="metadata_updated", agent=agent,
                           fencing_token=row.fencing_token, data={**handed, "sha": sha} if own else handed)
        if releasing:
            return {"status": "qa_not_required",
                    "release": "Сервер ведёт и этот PR. Карточка закроется, когда готовы все её PR."}
        if not own:
            return {"status": "qa_not_required"}
        await _guard(db, row)
        _link(row, repo, pr, sha)
        if not rule_for(repo, pr):
            return {"status": "qa_not_required"}
        return {"status": "qa_not_required",
                "release": "PR сдан в автовыпуск: сервер сольёт его по зелёному CI, выложит и закроет карточку."}


async def submit(*, room, task_id, agent, fencing_token, repo, pr, sha, instance=None):
    if repo not in REPOS or not SHA.fullmatch(sha) or type(pr) is not int or pr < 1:
        raise ValueError("Нужны репозиторий, номер PR и полный SHA")
    async with get_session() as db:
        row, releasing = await _submitter_row(db, room, task_id, agent, fencing_token, instance)
        expected = _expected_repo(row, repo)
        handed = {"action": HAND_IN, "repo": repo, "pr": pr, "refs": list(row.refs or ())}
        # Такой PR сервер выпускает по зелёному CI, заключение ОТК ничего не решает: проверку не просим.
        only_release = bool(room == "main" and not releasing and not is_personal(row)
                            and rule_for(repo, pr) and submitted_pull(row, handed))
        # The release needs every call: a repeated SHA or a project without QA leaves no other record.
        await record_event(db, room=room, task_id=task_id, kind="metadata_updated", agent=agent, fencing_token=row.fencing_token,
                           data={**handed, "sha": sha} if only_release else handed)
        if releasing:
            return {"status": "qa_not_required",
                    "release": "Сервер ведёт и этот PR. Карточка закроется, когда готовы все её PR."}
        previous = await latest(db, row)
        if (not previous or (previous.data or {}).get("qa_required") is False) and room == "main" and expected and not is_personal(row):
            # An explicit code submission by the lease holder also covers cards created outside PM.
            await _guard(db, row)
            previous = await _write(db, row, "qa_required", {"role": "developer", "qa_required": True},
                                    "Задание на разработку: сдан PR")
        if only_release:
            await _guard(db, row)
            _link(row, repo, pr, sha)
            return {"status": "qa_not_required",
                    "release": "PR сдан в автовыпуск: сервер сольёт его по зелёному CI, выложит и закроет карточку."}
        if not previous or (previous.data or {}).get("qa_required") is False:
            return {"status": "qa_not_required"}
        await _guard(db, row)
        data = {"repo": repo, "pr": pr, "sha": sha, "developer": agent, "project": row.project,
                "developer_instance": row.holder_instance}
        # Terminal engine verdicts need fresh GitHub evidence. The queue reuses an identical tested diff.
        verify = previous.kind in ("qa_passed", "qa_deployed", "qa_rejected") and engine_owns(task_id, sha)
        if not verify and _same_version(previous, data) and not await _own_verdict(db, previous, row):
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
