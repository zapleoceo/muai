"""Открытый PR живого агента: такую работу серверный исполнитель сам не начинает заново.

Агент пишет номер PR в ход работы, и аренда может истечь раньше сдачи в выпуск. Открыт ли PR, отвечает
GitHub. Он молчит — карточка с названным PR ждёт следующего такта: лишний прогон платный."""
from __future__ import annotations

import logging
import re
import time
from collections.abc import Iterable
from typing import Any

import httpx
from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.office.executors.broker_marks import BROKER_PREFIX, mark_state, unresolved
from vera_shared.office.executors.broker_pr import (
    API,
    TIMEOUT_S,
    _token,
    github_headers,
    github_repos,
)
from vera_shared.office.executors.broker_return_kinds import handed_of
from vera_shared.office.executors.broker_returns import pickup_returns
from vera_shared.office.routing.project_key import access_key_or_none

log = logging.getLogger(__name__)

FRESH_S = 60.0
PAGE, PAGES = 100, 5
UNKNOWN = "GitHub не ответил, открыт ли PR из карточки"
_NUMBER = re.compile(r"(?:github\.com/([\w.-]+/[\w.-]+)/pull/|#)(\d{1,7})\b")
#: записи держателя о своей работе
_REPORTS = ("progress", "waiting", "review", "released")
#: репозиторий → (когда прочитан, номера открытых PR или None)
_open: dict[str, tuple[float, frozenset[int] | None]] = {}


def numbers(texts: Iterable[str | None], repo: str | None) -> frozenset[int]:
    """Номера, которые могут быть PR этого репозитория. Чужие ссылки не в счёт."""
    return frozenset(int(number) for text in texts for link, number in _NUMBER.findall(text or "")
                     if not link or link.casefold() == (repo or link).casefold())


async def _other_submissions(s: AsyncSession, room: str, task_id: str, repo: str,
                             named: frozenset[int]) -> set[int]:
    """Only proven broker publications on a different card make a reference safe to ignore."""
    ev = RoomTaskEventRow
    urls = {f"https://github.com/{repo.casefold()}/pull/{number}": number for number in named}
    pr = func.lower(ev.data["broker_run", "handed", "pr"].as_string())
    legacy_notes = or_(*(ev.text.icontains(url, autoescape=True) for url in urls))
    rows = await s.execute(select(ev.task_id, ev.data, ev.text).where(
        ev.room == room, ev.agent.startswith(BROKER_PREFIX), or_(
            and_(ev.kind == "progress", mark_state(ev) == "settled", pr.in_(urls)),
            and_(ev.kind == "released", legacy_notes),
        )))
    own: set[int] = set()
    other: set[int] = set()
    for card, data, note in rows:
        handed = handed_of(data, note)
        if handed and handed.branch and handed.sha and (number := urls.get((handed.pr or "").casefold())) is not None:
            (own if card == task_id else other).add(number)
    return other - own


async def _named(room: str, task_id: str) -> tuple[str, frozenset[int]]:
    """(проект, номера PR, названные живыми агентами после последнего возврата карточки, кроме PR самой
    возвращённой сдачи)."""
    ev = RoomTaskEventRow
    async with get_session() as s:
        task = await s.get(RoomTaskRow, (room, task_id))
        # прежний прогон доводится; сданную работу и так никто не берёт
        if task is None or await unresolved(s, room, task_id):
            return "", frozenset()
        past = await pickup_returns(s, room, task_id)
        texts: list[Any] = [] if past.submitted else list(await s.scalars(select(ev.text).where(
            ev.room == room, ev.task_id == task_id, ev.id > past.returned_id, ev.kind.in_(_REPORTS),
            ev.agent.is_not(None), ~ev.agent.startswith(BROKER_PREFIX),
            or_(ev.text.contains("#"), ev.text.contains("/pull/")))))
        if not past.returned_id and not past.submitted:  # после возврата ссылка карточки уже не препятствие
            texts += [ref.get("ref") for ref in task.refs or [] if "/pull/" in str(ref.get("ref"))]
        project = access_key_or_none(task.project) or ""
        repo = github_repos().get(project)
        # возвращённая сдача — сама доработка: сколько бы о её PR ни писали, он не чужая работа
        returned = numbers([past.handed.pr], repo) if past.rework and past.handed else frozenset()
        named = numbers(texts, repo) - returned
        if repo and named:
            named -= await _other_submissions(s, room, task_id, repo, named)
    return project, named


async def open_numbers(repo: str, *, transport: httpx.AsyncBaseTransport | None = None,
                       ) -> frozenset[int] | None:
    """Номера открытых PR; None — узнать не удалось."""
    now = time.monotonic()
    if (hit := _open.get(repo)) is not None and now - hit[0] < FRESH_S:
        return hit[1]
    found: set[int] | None = set()
    token = _token()
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT_S, transport=transport, follow_redirects=False,
                                     headers=github_headers(token) if token else None) as client:
            for page in range(1, PAGES + 1):
                r = await client.get(f"{API}/repos/{repo}/pulls",
                                     params={"state": "open", "per_page": PAGE, "page": page})
                items = r.raise_for_status().json()
                found.update(int(item["number"]) for item in items)
                if len(items) < PAGE:
                    break
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
        log.warning("open PRs of %s: %s", repo, type(exc).__name__)
        found = None
    result = None if found is None else frozenset(found)
    _open[repo] = (now, result)
    return result


async def agents_pull(room: str, task_id: str) -> str | None:
    """Почему карточку с начатой работой живого агента не брать; None — открытого PR нет."""
    project, named = await _named(room, task_id)
    if not named:
        return None
    repo = github_repos().get(project)
    opened = await open_numbers(repo) if repo else None
    if opened is None:
        return UNKNOWN
    if not (mine := sorted(named & opened)):
        return None
    return f"у карточки открыт PR #{mine[0]}: его доводит автор, для доработки нужен явный возврат"
