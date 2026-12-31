"""Handing a PR in for release: the developer names the PR and its SHA while holding the lease. No code review."""
from __future__ import annotations

from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.office.auto_release import HAND_IN
from vera_shared.office.auto_release.config import GITHUB_OWNER
from vera_shared.office.auto_release.pulls import deployed_pulls, pulls_of, submitted_pull
from vera_shared.room.after_release import released_row
from vera_shared.room.personal import is_personal
from vera_shared.room.qa import REPOS, SHA, _guard, system_repo
from vera_shared.room.task_errors import StaleLease
from vera_shared.room.task_events import record_event
from vera_shared.room.task_lease import held_row
from vera_shared.room.task_refs import MAX_REFS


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
        pull = submitted_pull(row, handed)
        own = bool(room == "main" and not releasing and not is_personal(row) and pull)
        if pull and (own or releasing) and (task_id, *pull) in await deployed_pulls(db, room, {task_id}):
            if releasing:
                return {"status": "qa_not_required", "release": "Этот PR уже выложен по карточке."}
            raise ValueError("Этот PR уже выпущен по карточке. Продолжите приёмку или сдайте следующий PR.")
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
        return {"status": "qa_not_required",
                "release": "PR сдан в автовыпуск: сервер сольёт его по зелёному CI, выложит и закроет карточку."}
