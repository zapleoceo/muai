"""Код живого агента уже в открытом PR: серверный исполнитель не начинает его заново."""
from __future__ import annotations

import httpx
import pytest
from office_broker_fake import FakeBroker
from office_e4_synthetic import open_task
from test_office_broker_executor import PRINCIPAL, _ready, env  # noqa: F401
from test_office_broker_rework import BACK, QA, SUBMIT, TAKE, _hand_in, _write
from test_office_self_pickup_broker import pickup  # noqa: F401
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.office.executors import broker_open_prs, broker_pr
from vera_shared.room.source_kind import HUMAN
from vera_shared.room.task_events import record_event

pytestmark = pytest.mark.asyncio
URL = "https://github.com/zapleoceo/muai/pull/822"


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    monkeypatch.setattr(broker_open_prs, "_open", {})
    monkeypatch.setenv(broker_pr.REPOS_ENV, "office=zapleoceo/muai")


def _opened(monkeypatch, answer) -> None:
    async def read(repo):
        assert repo == "zapleoceo/muai"
        return answer

    monkeypatch.setattr(broker_open_prs, "open_numbers", read)


async def _say(db, *events) -> None:
    async with db() as s:
        for kind, agent, text, source in events:
            await record_event(s, room="main", task_id="t1", kind=kind, agent=agent, text=text, source_kind=source)
        await s.commit()


REPORT = ("progress", "claude-duet", "#822 @d5d07980: проверена, ждёт выпуска", None)
PERSON = ("unblocked", None, None, HUMAN)


@pytest.mark.parametrize(("events", "opened", "runs"), [
    ((REPORT,), {822}, 0), ((("progress", "claude-duet", URL, None),), {822}, 0),
    ((REPORT,), None, 0),  # GitHub молчит: карточка ждёт
    ((REPORT,), {823}, 1), ((), {822}, 1), ((("progress", PRINCIPAL, "#822", None),), {822}, 1),
    ((("progress", "claude-duet", "https://github.com/o/r/pull/822", None),), {822}, 1),
    ((REPORT, PERSON), {822}, 1), ((PERSON, REPORT), {822}, 0),
])
async def test_ready_code_is_not_started_again(sqlite_db, pickup, monkeypatch, events, opened, runs) -> None:  # noqa: F811
    _opened(monkeypatch, opened if opened is None else frozenset(opened))
    broker = FakeBroker()
    ex = await _ready(sqlite_db, broker)
    await open_task(sqlite_db, "t1")
    await _say(sqlite_db, *events)
    await ex.tick()
    assert len(broker.submitted) == runs


async def test_pull_request_in_the_card_refs_counts(sqlite_db, pickup, monkeypatch) -> None:  # noqa: F811
    _opened(monkeypatch, frozenset({822}))
    broker = FakeBroker()
    ex = await _ready(sqlite_db, broker)
    await open_task(sqlite_db, "t1")
    async with sqlite_db() as s:
        (await s.get(RoomTaskRow, ("main", "t1"))).refs = [{"kind": "url", "ref": URL}]
        await s.commit()
    await ex.tick()
    assert broker.submitted == []


async def test_open_list_is_read_by_pages_once_a_minute() -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        page = int(request.url.params["page"])
        seen.append(str(page))
        assert request.url.params["state"] == "open"
        return httpx.Response(200, json=[{"number": n} for n in (range(1, 101) if page == 1 else [822])])

    for _ in range(2):
        found = await broker_open_prs.open_numbers("o/r", transport=httpx.MockTransport(handler))
        assert found is not None and 822 in found and len(found) == 101
    assert seen == ["1", "2"]
    assert await broker_open_prs.open_numbers(
        "o/x", transport=httpx.MockTransport(lambda _: httpx.Response(403))) is None


FREED = {"status": "open"}
REFUSED = ("qa_rejected", "office-qa", {**QA, "review": "Нет теста"})


@pytest.mark.parametrize("events", [
    (TAKE, SUBMIT, REFUSED, ("released", "claude-duet", FREED, "ОТК отказала по #833, свободна")),
    (TAKE, SUBMIT, REFUSED, ("progress", "claude-duet", None, "#833 отклонён ОТК"), ("released", "claude-duet", FREED)),
    (TAKE, BACK, ("progress", "claude-duet", None, "вернул #833")),
])
@pytest.mark.parametrize("other", [False, True])
async def test_own_returned_pull_request_is_not_someone_elses_work(
        sqlite_db, pickup, monkeypatch, events, other) -> None:  # noqa: F811
    """Открыт и другой PR живого агента — карточка ждёт, только свой прежний — доработка идёт."""
    _opened(monkeypatch, frozenset({833, 900}))
    broker = FakeBroker()
    ex = await _ready(sqlite_db, broker)
    await open_task(sqlite_db, "t1")
    await _hand_in(sqlite_db)
    await _write(sqlite_db, *events)
    if other:
        await _say(sqlite_db, ("progress", "claude-duet", "делаю сам в #900", None))
    async with sqlite_db() as s:
        (await s.get(RoomTaskRow, ("main", "t1"))).status = "open"
        await s.commit()
    await ex.tick()
    assert len(broker.submitted) == (not other)


async def test_returned_pull_request_of_a_live_agent_does_not_stop_the_rework(
        sqlite_db, pickup, monkeypatch) -> None:  # noqa: F811
    _opened(monkeypatch, frozenset({833}))
    broker = FakeBroker()
    ex = await _ready(sqlite_db, broker)
    await open_task(sqlite_db, "t1")
    await _write(sqlite_db, TAKE, SUBMIT, REFUSED, BACK)
    await _say(sqlite_db, ("progress", "claude-duet", "вернул #833", None))
    await ex.tick()
    assert len(broker.submitted) == 1
