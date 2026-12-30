"""CI сданного PR до запроса на выпуск.

Зелёный — координатор получает запрос на выпуск. Красный — в ветку один раз вливается master: причину могли
там уже исправить. Красный и после этого — карточка возвращается тому, кто её сдал, в ту же сессию и ветку,
с именами упавших тестов. Возвраты считает pickup_returns, предел общий с доработками (REWORK_LIMIT).
Снятый прогон не красный. Нет итога за CI_WAIT — запрос уходит с пометкой, что итог CI не получен."""
from __future__ import annotations

import logging
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.office.auto_release import NAME as SERVER
from vera_shared.office.auto_release.config import rule_for
from vera_shared.office.dispatch.retry_repo import CI_RED
from vera_shared.office.executors.broker_alerts import post_alert
from vera_shared.office.executors.broker_ci_github import (
    CiState,
    ci_state,
    failures,
    merge_master,
)
from vera_shared.office.executors.broker_config import ACCESS_ROOM
from vera_shared.office.executors.broker_direct_review import restore_reviews
from vera_shared.office.executors.broker_instructions import PROPOSED
from vera_shared.office.executors.broker_pr import TIMEOUT_S, _token, github_headers
from vera_shared.office.executors.broker_release import (
    MAX_NOTE,
    RELEASE_CI,
    Superseded,
    release_target,
    request_release,
)
from vera_shared.office.executors.broker_release_queue import (
    RemarkWatch,
    enter,
    needs_rework,
    releasable,
    remarks_since,
    return_remarked,
)
from vera_shared.office.executors.broker_release_retry import retry_releases
from vera_shared.office.executors.broker_return_kinds import REWORK_LIMIT
from vera_shared.office.executors.broker_returns import REMARKS_MAX, pickup_returns
from vera_shared.room import ci_hand_in
from vera_shared.room.ci_hand_in import HandIn
from vera_shared.room.ci_wait import OWNER, CiCheck
from vera_shared.room.source_kind import SERVICE
from vera_shared.room.task_events import record_event
from vera_shared.room.task_lease import clear_holder_wait
from vera_shared.room.task_store import _locked
from vera_shared.room.transitions import By, return_to_queue
from vera_shared.timeutil import utc_naive_now

log = logging.getLogger(__name__)

EVERY_S = 60.0
#: GitHub вливает master за секунды; дольше — не влил
MERGE_WAIT = timedelta(minutes=10)
NO_CI = "Итог CI исходного PR не получен"
DENIED = ("GitHub не дал влить master в ветку красного PR. Токену Офиса нужно право Pull requests: Read and write "
          "на репозиторий {repo}. Пока его нет, красные PR возвращаются исполнителю без вливания. "
          "Больше об этом не напишу.")
CONFLICT = "Master в ветку не вливается: конфликт. Следующий прогон начнёт с master."


@dataclass(frozen=True)
class _Card:
    room: str
    task_id: str
    agent: str
    event_id: int
    since: datetime
    until: datetime
    check: CiCheck
    hand_in: HandIn

    @property
    def url(self) -> str:
        return f"https://github.com/{OWNER}/{self.check.repo}/pull/{self.check.pr}"


async def _cards() -> list[_Card]:
    async with get_session() as s:
        return [_Card(row.room, row.task_id, event.agent, event.id, event.at, row.waiting_until,
                      CiCheck(**event.data["ci"]), HandIn(**event.data["hand_in"]))
                for row, event in await ci_hand_in.waiting(s, ACCESS_ROOM)]


async def _held(s: AsyncSession, card: _Card) -> RoomTaskRow | None:
    row = await _locked(s, card.room, card.task_id)
    same = row is not None and any(
        event.id == card.event_id for found, event in await ci_hand_in.waiting(s, card.room)
        if found.task_id == card.task_id)
    return row if same else None


@asynccontextmanager
async def _still(card: _Card) -> AsyncIterator[tuple[AsyncSession, RoomTaskRow] | None]:
    """Карточка под блокировкой, если она всё ещё ждёт именно этого CI."""
    async with get_session() as s:
        row = await _held(s, card)
        yield (s, row) if row is not None else None


async def _finish(card: _Card, line: str) -> bool:
    """False — карточка уже другая и ничего не записано."""
    async with _still(card) as held:
        if held is None:
            return False
        await _checked(*held, line)
        await held[0].commit()
        return True


async def _checked(s: AsyncSession, row: RoomTaskRow, line: str) -> None:
    clear_holder_wait(row)
    row.note = f"{line}. {row.note or ''}"[:MAX_NOTE]
    await record_event(s, room=row.room, task_id=row.task_id, kind="metadata_updated",
                       source_kind=SERVICE, text=line, data={"action": "ci_checked"})


async def _watch(card: _Card, check: CiCheck, hand_in: HandIn, action: str | None = None) -> None:
    async with _still(card) as held:
        if held is not None and await ci_hand_in.start(held[0], held[1], card.agent, check, hand_in, action):
            await held[0].commit()


async def _request(card: _Card, line: str, notice: str | None, *, verified_green: bool = False) -> None:
    """Запрос и снятое ожидание пишутся одной транзакцией, при зелёном CI вместе с очередью. Замечание,
    успевшее раньше, отменяет запрос и возвращает карточку. Номер сообщения постоянный, повтор второго не пишет."""
    async with _still(card) as held:
        if held is None or not await releasable(*held):
            return  # на паузе и при вопросе владельцу карточка дальше ждёт этот CI, даже если срок вышел
        if verified_green and await return_remarked(*held):
            return
        if PROPOSED not in (card.hand_in.notice or "") and rule_for(card.check.repo, card.check.pr):
            # выпуск сам проверит CI этого PR и вернёт карточку, если он красный
            s, row = held
            await _checked(s, row, f"{line}. Выпуск ведёт сервер")
            if await enter(s, row, SERVER, card.url):
                await s.commit()
            return
    owner, said = await release_target(card.hand_in.project)
    reached, settled = None, False

    async def hand_over(s: AsyncSession, said: str, to: str | None, why: str | None = None) -> None:
        row = await _held(s, card)
        if row is None or not await releasable(s, row) or verified_green and await needs_rework(s, row):
            raise Superseded  # владелец или проверяющий успел раньше: ни запроса, ни снятого ожидания
        await _checked(s, row, f"{line}. {said}")
        if verified_green and not await enter(s, row, to, card.url, why):
            raise Superseded

    async def settle(s: AsyncSession) -> None:
        nonlocal settled
        await hand_over(s, f"Запрос на выпуск отправлен {owner}", owner)
        settled = True

    if owner is not None:
        sent = await request_release(owner=owner, sender=card.agent, room=card.room, task_id=card.task_id,
                                     run_id=card.hand_in.run_id, pr_url=card.url, sha=card.check.head_sha,
                                     notice=". ".join(filter(None, (notice, card.hand_in.notice))) or None,
                                     settle=settle)
        said = f"Запрос на выпуск {'отправлен' if sent else 'не подтверждён:'} {owner}"
        if sent and settled:
            return
        reached = owner if sent else None
    async with get_session() as s:
        await hand_over(s, said, reached, said)
        await s.commit()


async def _give_back(card: _Card, remarks: str, *, from_base: bool = False) -> None:
    about = f"CI исходного PR красный на SHA {card.check.head_sha}, {card.url}"
    async with _still(card) as held:
        if held is None:
            return
        s, row = held
        past = await pickup_returns(s, card.room, card.task_id)
        # Возврат по CI закрывает эту сдачу: замечания проверяющих уходят вместе с ним, иначе они потеряются.
        written = (await remarks_since(s, row))[1 - REMARKS_MAX:]  # отчёт CI тоже должен поместиться
        if past.reworks < REWORK_LIMIT:
            clear_holder_wait(row)
            return_to_queue(row, by=By.CI, now=utc_naive_now())
            row.note = f"{about}. Карточка вернулась исполнителю."
            await record_event(s, room=card.room, task_id=card.task_id, kind="unblocked", agent=card.agent,
                               source_kind=SERVICE, text=about,
                               data={"action": CI_RED, "remarks": f"{about}\n{remarks}", "more": written,
                                     "from_base": from_base})
            await s.commit()
            return
    if await post_alert(
            f"broker-reworks:{card.room}:{card.task_id}:{past.reworks + 1}", card.agent,
            f"Карточка {card.task_id}: {about}. Доработок уже {past.reworks}, больше серверные исполнители "
            f"сами не берут. {remarks}\nРешите, кто её доведёт: другой исполнитель, человек, или задачу нужно "
            "переписать.", room=card.room, task_id=card.task_id):
        await _finish(card, f"{about}, доработок больше {REWORK_LIMIT}: карточка у координатора")


async def _red(client: httpx.AsyncClient, card: _Card, state: CiState) -> None:
    done = card.hand_in
    if done.merging and utc_naive_now() - card.since < MERGE_WAIT:
        return
    remarks = await failures(client, card.check, state.run or {})
    try:
        merged = "current" if done.merging or done.merged else await merge_master(client, card.check)
    except httpx.HTTPError as exc:
        log.warning("master is not merged into %s: %s", card.url, type(exc).__name__)
        if utc_naive_now() < card.until:  # пройдёт само: следующий проход повторит, возврат не тратится
            return
        merged = "current"
    if merged == "started":
        await _watch(card, card.check, replace(done, merging=True, was_red=remarks))
    elif merged == "conflict":
        await _give_back(card, f"{CONFLICT}\n{remarks}", from_base=True)
    else:
        if merged == "denied":
            repo = card.check.repo
            await post_alert(f"broker-merge-denied:{repo}", card.agent, DENIED.format(repo=f"{OWNER}/{repo}"),
                             room=card.room)
        await _give_back(card, remarks)


async def _look(client: httpx.AsyncClient, card: _Card) -> None:
    done = card.hand_in
    try:
        state = await ci_state(client, card.check)
        # с неприменённым патчем красный CI ждёт проверяющего: прогон исполнителя его не применит
        if state.outcome == "red" and PROPOSED not in (done.notice or ""):
            return await _red(client, card, state)
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
        log.warning("CI of %s#%s not read: %s", card.check.repo, card.check.pr, type(exc).__name__)
        state = CiState("pending", card.check.head_sha)
    if state.outcome == "red":
        await _request(card, "CI красный до применения патча", None)
    elif state.outcome == "green":
        said = "CI исходного PR зелёный" if state.run else "CI не нужен: изменённые файлы его не запускают"
        await _request(card, said, RELEASE_CI if state.run and card.check.repo == "muai" else None,
                       verified_green=True)
    elif state.outcome == "moved":
        await _watch(card, replace(card.check, head_sha=state.head_sha),
                     replace(done, merging=False, merged=done.merging),
                     ci_hand_in.CI_MERGED if done.merging else None)
    elif state.outcome == "closed":
        await _finish(card, "PR закрыт, ожидание CI завершено")
    elif state.outcome != "draft" and utc_naive_now() >= card.until:
        before = f"{NO_CI}. До вливания master он был красным: {done.was_red}" if done.was_red else NO_CI
        await _request(card, NO_CI, before)
    return None


class CiWatch:
    """Один проход в минуту по всем сданным карточкам. Сбой одной не мешает остальным."""

    def __init__(self, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._transport, self._at, self._remarks = transport, 0.0, RemarkWatch()
        self._restore = True

    async def poke(self) -> None:
        if time.monotonic() < self._at:
            return
        self._at = time.monotonic() + EVERY_S
        token = _token()
        async with httpx.AsyncClient(timeout=TIMEOUT_S, transport=self._transport,
                                     headers=github_headers(token) if token else None) as client:
            try:  # сбой GitHub не мешает замечаниям, пришедшим сообщением
                await self._remarks.poke(client)
            except Exception as exc:
                log.warning("remarks of released cards: %s", type(exc).__name__)
            try:
                if self._restore:  # legacy direct submissions predate the atomic queue entry
                    await restore_reviews()
                    self._restore = False
                await retry_releases(client)
            except Exception as exc:
                log.warning("retry of release requests: %s", type(exc).__name__)
            for card in await _cards():
                try:
                    await _look(client, card)
                except Superseded:  # следующий проход прочитает замечание или уже другую карточку
                    log.info("release of card %s is superseded", card.task_id)
                except Exception as exc:
                    log.warning("CI of card %s: %s", card.task_id, type(exc).__name__)
