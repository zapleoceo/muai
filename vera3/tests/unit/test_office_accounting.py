"""Plan and fact of cards end to end: the journal, the Inbox and the receipts. All data is synthetic."""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from console_kit import client, console_app
from dashboard.console import office_telemetry
from dashboard.console.department.card_link import card_of
from dashboard.console.office_accounting import percentile
from dashboard.console.office_qa_role import _ci_span
from sqlalchemy import select
from vera_shared.db.engine import get_session
from vera_shared.db.models import UsageLogRow as Usage
from vera_shared.db.models_department import DepartmentCallRow, DepartmentRunRow
from vera_shared.db.models_inbox import InboxItemRow
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskQuestionRow, RoomTaskRow
from vera_shared.llm.usage_receipts import save_receipt

PATH = "/console/api/office/accounting"
NOW = datetime(2026, 12, 23, 12)
DAY = 24 * 60


def ago(minutes: float) -> datetime:
    return NOW - timedelta(minutes=minutes)


def card(task_id: str, created: float = 100, room: str = "main", **fields) -> RoomTaskRow:
    return RoomTaskRow(**{"room": room, "task_id": task_id, "title": "raw-title", "created_by": "vera",
                          "status": "done", "project": "Vera", "created_at": ago(created)} | fields)


def event(task_id: str, minutes: float, kind: str, agent: str = "broker-claude", **data) -> Event:
    return Event(room="main", task_id=task_id, at=ago(minutes), kind=kind, agent=agent, session="session-1",
                 fencing_token=1, text="raw-text", data=data)


def run(task_id: str, number: int, started: float, settled: float, *work: tuple[float, float],
        agent: str = "broker-claude") -> list[Event]:
    spans = [[f"{ago(m).isoformat()}+00:00" for m in span] for span in work]
    return [event(task_id, started, "progress", agent, broker_run={"state": "started", "run_id": number}),
            event(task_id, settled, "progress", agent, broker_run={"state": "settled", "run_id": number, "work": spans})]


def usage(key: str | None, minutes: float, workflow: str = "office-run", tokens: tuple[int, int] = (10, 1),
          event_id: int | None = None, **meter) -> Usage:
    return Usage(provider="example", model="declared", capability="test", workflow=workflow, receipt_key=key,
                 tokens_in=tokens[0], tokens_out=tokens[1], created_at=ago(minutes), event_id=event_id, meter=meter)


async def seed(monkeypatch) -> None:
    """T-full has everything, T-app was made in an app session, T-home is personal, T-old was closed long ago."""
    monkeypatch.setenv("OFFICE_ROOM", "main")
    monkeypatch.setattr(office_telemetry, "utc_naive_now", lambda: NOW)
    own = {"agent": "broker-claude", "counted": True}
    async with get_session() as db:
        db.add_all([card("T-full", refs=[{"kind": "source", "ref": "office_pm:T-full"}]),
                    card("T-app", estimate_hours=1.0), card("T-old", 9 * DAY),
                    card("T-home", personal=True, project="raw-home"), card("T-full", room="other")])
        item = InboxItemRow(source_kind="event", source_ref="22", task_id="T-full", received_at=ago(110))
        db.add(item)
        await db.flush()
        db.add_all([
            event("T-full", 90, "claimed", estimate_hours=1.0), *run("T-full", 7, 90, 45, (75, 55)),
            event("T-full", 45, "qa_rejected"), *run("T-full", 8, 44.5, 10, (38, 22)), event("T-full", 10, "done"),
            event("T-app", 90, "claimed", "dot"), event("T-app", 30, "done", "dot"),
            event("T-old", 9 * DAY, "claimed"), event("T-old", 8 * DAY, "done"),
            event("T-home", 60, "claimed", "broker-home", estimate_hours=0.5),
            *run("T-home", 9, 50, 40, (49, 41), agent="broker-home"),
            event("T-home", 30, "done"),
            usage("run:7", 50, tokens=(100, 5), task="T-full", served="model-a", cache=60, **own),
            usage("run:8", 20, tokens=(200, 5), task="T-full", served="model-b", **own),
            usage("job:1", 105, "server-dispatcher", (30, 3), agent="D1", item=item.id, counted=True),
            usage(None, 109, "media_vision", (7, 1), event_id=22),
            usage("job:2", 95, "office.pm", (40, 4), agent="pm", room="main", task="T-full", counted=True),
            usage("run:9", 40, agent="broker-home", task="T-home", counted=True),
            usage("job:9", 35, "office-qa", agent="otk", room="main", task="T-home", counted=True),
            # Nothing below belongs to the card: another room, another event, a batch.
            usage("job:3", 60, "office.pm", (1000, 1), room="other", task="T-full", counted=True),
            usage("job:4", 60, "media_vision", (1000, 1), event_id=23),
            usage("job:5", 60, "triage", (1000, 1), event_id=22),
        ])


@pytest.mark.asyncio
async def test_a_card_from_the_first_message_to_the_closing(sqlite_db, monkeypatch):
    await seed(monkeypatch)
    async with client(console_app()) as owner:
        reply = await owner.get(f"{PATH}/card", params={"room": "main", "task_id": "T-full"})
    data = reply.json()
    assert data["plan"]["hours"] == 1 and data["plan"]["session"] == "session-1" and data["plan"]["late_seconds"] == 0
    assert data["term_seconds"] == 6000
    assert {p["id"]: p["seconds"] for p in data["parts"]} == {"work": 2160, "held": 2640, "queue": 600, "intake": 600}
    assert [(r["stage"], r["seconds"]) for r in data["work"]["rows"]] == [("rework", 960), ("work", 1200)]
    assert data["deviation_seconds"] == 2160 - 3600 and data["missing"] == []
    assert data["holding"] == {"seconds": 4800, "marked": 2160, "waited": 2610, "unmarked": 30, "at_least": False}
    tokens = data["tokens"]
    assert (tokens["calls"], tokens["input"], tokens["cache"], tokens["output"]) == (5, 377, 60, 18)
    assert (tokens["total"], tokens["partial"]) == (395, False)
    assert [(r["stage"], r["model"], r["input"]) for r in tokens["rows"] if r["stage"] in ("work", "rework")] == [
        ("work", "model-a", 100), ("rework", "model-b", 200)]
    assert sum(r["calls"] for r in tokens["rows"] if r["stage"] == "intake") == 2
    assert "raw-" not in reply.text


@pytest.mark.asyncio
async def test_an_app_session_has_no_data_instead_of_zero(sqlite_db, monkeypatch):
    await seed(monkeypatch)
    async with client(console_app()) as owner:
        data = (await owner.get(f"{PATH}/card", params={"room": "main", "task_id": "T-app"})).json()
    assert data["missing"] == [{"kind": "session", "agent": "Дот"}]
    assert data["work"] == {"seconds": None, "partial": True, "rows": []}
    assert data["deviation_seconds"] is None and data["tokens"]["total"] is None and data["tokens"]["partial"]
    assert data["plan"] == {"hours": 1, "at": None, "session": None, "kind": None, "agent": None, "late_seconds": 0}
    assert {p["id"]: p["seconds"] for p in data["parts"]} == {"queue": 600, "held": 3600}


@pytest.mark.asyncio
async def test_closed_cards_and_filters(sqlite_db, monkeypatch):
    await seed(monkeypatch)
    async with client(console_app()) as owner:
        reply = await owner.get(PATH)
        rework = (await owner.get(PATH, params={"stage": "rework"})).json()
        dot = (await owner.get(PATH, params={"agent": "Дот"})).json()
        assert (await owner.get(PATH, params={"stage": "unknown"})).status_code == 422
    data = reply.json()
    metrics = {m["id"]: m for m in data["metrics"]}
    assert (data["cards"], data["personal"], data["planned"], data["truncated"]) == (2, 1, 2, False)
    assert metrics["term"] == {"id": "term", "p50": 4200, "p95": 6000, "known": 2, "total": 2}
    assert metrics["work"] == {"id": "work", "p50": 2160, "p95": 2160, "known": 1, "total": 2}
    assert (metrics["tokens"]["known"], metrics["tokens"]["p95"]) == (1, 395)
    assert abs(sum(p["share"] for p in data["parts"]) - 1) < 0.001
    assert [(d["task_id"], d["project"], d["deviation_seconds"]) for d in data["deviations"]] == [
        ("T-full", "Vera", -1440)]
    assert "T-home" not in reply.text and "raw-" not in reply.text
    assert rework["cards"] == 1 and rework["tokens"]["input"] == 200
    assert next(m for m in rework["metrics"] if m["id"] == "work")["p50"] == 960
    assert dot["cards"] == 1 and dot["tokens"]["total"] is None
    assert data["filters"] == {"agents": sorted(["Анализ изображений", "Диспетчер", "Менеджер проекта", "Дот", "Claude, сервер"]),
                               "stages": ["intake", "pm", "work", "rework"], "projects": ["Vera"]}


@pytest.mark.asyncio
async def test_only_the_owner_reads_it_and_rooms_are_apart(sqlite_db, monkeypatch):
    await seed(monkeypatch)
    async with client(console_app(), signed_in=False) as stranger:
        for path in (PATH, f"{PATH}/card?room=main&task_id=T-home"):
            assert (await stranger.get(path)).status_code == 401
    async with client(console_app()) as owner:
        other = (await owner.get(f"{PATH}/card", params={"room": "other", "task_id": "T-full"})).json()
        assert other["tokens"]["input"] == 1000 and other["work"]["seconds"] is None and other["term_seconds"] is None
        assert (await owner.get(f"{PATH}/card", params={"room": "other", "task_id": "T-app"})).status_code == 404


def test_percentiles_are_real_values():
    assert percentile(range(1, 21), 0.5) == 10 and percentile(range(1, 21), 0.95) == 19
    assert percentile([7], 0.95) == 7 and percentile([], 0.5) is None


@pytest.mark.asyncio
async def test_a_role_receipt_carries_the_card_and_the_account(sqlite_db, monkeypatch):
    monkeypatch.setenv("OFFICE_ROOM", "main")
    async with get_session() as db:
        question = RoomTaskQuestionRow(room="side", task_id="T-ask", asked_by="dot", question="raw-question")
        db.add(question)
        await db.flush()
        qid = question.qid
    assert await card_of({"data": {"payload": {"room": "main", "task_id": "T", "sha": "a"}}}) == {
        "room": "main", "task_id": "T"}
    assert await card_of({"data": {"payload": {"task_id": "T"}}}) == {"room": "main", "task_id": "T"}
    link = await card_of({"data": {"payload": {"qid": qid}}})
    assert link == {"room": "side", "task_id": "T-ask"}
    assert await card_of({"data": {"payload": {"qid": qid + 1}}}) == await card_of({"data": {}}) == {}
    reply = {"tokens_in": 5, "tokens_out": 1, "key_label": "account-1"}
    for _ in range(2):
        await save_receipt("office.pm", 31, reply, agent="pm", **link)
    await save_receipt("office.pm", 32, reply | {"key_label": "x" * 65}, agent="pm")
    async with get_session() as db:
        rows = list(await db.scalars(select(Usage).order_by(Usage.id)))
    assert [(r.meter.get("room"), r.meter["task"], r.key_label) for r in rows] == [
        ("side", "T-ask", "account-1"), (None, None, None)]


def test_ci_time_needs_both_moments():
    began, ended = "2026-12-23T10:00:00Z", "2026-12-23T10:30:00Z"
    assert _ci_span({"run_started_at": began, "updated_at": ended}) == [began, ended]
    assert _ci_span({"run_started_at": began}) is None and _ci_span({}) is None


def told(data: dict) -> list:
    """Every number of the report that could describe a card."""
    return [*(m[k] for m in data["metrics"] for k in ("p50", "p95", "known") if m[k]), *data["parts"],
            *data["deviations"], *data["tokens"]["models"], *data["tokens"]["stages"], *data["tokens"]["billing"],
            *(data["tokens"][k] for k in ("total", "calls", "usd", "partial_cards", "uncertain_cards")
              if data["tokens"][k])]


@pytest.mark.asyncio
@pytest.mark.parametrize("query", [
    {"project": "Личные карточки"}, {"project": "raw-home"}, {"agent": "broker-home"}, {"stage": "qa"},
    {"agent": "ОТК", "period": "24h"}, {"agent": "broker-home", "stage": "work", "period": "24h"}])
async def test_no_filter_singles_out_a_personal_card(sqlite_db, monkeypatch, query):
    await seed(monkeypatch)
    async with client(console_app()) as owner:
        data = (await owner.get(PATH, params=query)).json()
    assert data["cards"] == 0 and told(data) == []


@pytest.mark.asyncio
async def test_a_short_period_does_not_single_out_a_personal_card(sqlite_db, monkeypatch):
    monkeypatch.setenv("OFFICE_ROOM", "main")
    monkeypatch.setattr(office_telemetry, "utc_naive_now", lambda: NOW)
    async with get_session() as db:
        db.add_all([card("T-week", 4 * DAY), card("T-home", personal=True)])
        await db.flush()
        db.add_all([event("T-week", 4 * DAY, "claimed"), event("T-week", 3 * DAY, "done"),
                    event("T-home", 90, "claimed"), event("T-home", 30, "done")])
    async with client(console_app()) as owner:
        day = (await owner.get(PATH, params={"period": "24h"})).json()
        week = (await owner.get(PATH, params={"period": "7d"})).json()
    assert (day["cards"], day["personal"], told(day)) == (0, 1, [])
    assert week["cards"] == 1 and week["metrics"][0]["p95"] == DAY * 60


async def one(rows: list, **fields) -> dict:
    """The report of the only card T with these rows."""
    async with get_session() as db:
        db.add(card("T", 60, **fields))
        await db.flush()
        db.add_all(rows)
    async with client(console_app()) as owner:
        return (await owner.get(f"{PATH}/card", params={"room": "main", "task_id": "T"})).json()


@pytest.fixture
def office(sqlite_db, monkeypatch):
    monkeypatch.setenv("OFFICE_ROOM", "main")
    monkeypatch.setattr(office_telemetry, "utc_naive_now", lambda: NOW)


@pytest.mark.asyncio
async def test_parallel_runs_around_a_refusal_are_counted_once(office):
    data = await one([event("T", 60, "claimed"), *run("T", 1, 60, 10, (58, 12)), event("T", 40, "qa_rejected"),
                      *run("T", 2, 35, 5, (33, 8)), event("T", 0, "done")])
    assert data["term_seconds"] == 3600 and data["work"]["seconds"] == 3000
    assert {r["stage"]: r["seconds"] for r in data["work"]["rows"]} == {"work": 2760, "rework": 240}


@pytest.mark.asyncio
async def test_a_receipt_of_another_run_does_not_cover_a_lost_one(office):
    own = {"agent": "broker-claude", "task": "T", "counted": True}
    data = await one([event("T", 50, "claimed"), *run("T", 1, 50, 30, (49, 41)), *run("T", 2, 30, 0, (29, 21)),
                      event("T", 0, "done"), usage("run:1", 40, **own), usage("run:99", 20, **own)])
    assert data["missing"] == [{"kind": "receipts", "count": 1}] and data["tokens"]["partial"]


@pytest.mark.asyncio
async def test_a_claude_run_shows_the_cache_it_read_and_a_lower_bound(office):
    data = await one([event("T", 50, "claimed"), *run("T", 1, 50, 40, (49, 41)), event("T", 40, "done"),
                      usage("run:1", 40, tokens=(32, 10), agent="broker-claude", task="T", counted=True, cache=700)])
    assert (data["tokens"]["input"], data["tokens"]["cache"], data["tokens"]["total"]) == (732, 700, 742)
    assert data["missing"] == [{"kind": "cache_write", "count": 1}] and data["tokens"]["partial"]


@pytest.mark.asyncio
async def test_a_brief_without_its_receipt_makes_the_tokens_partial(office):
    data = await one([event("T", 50, "claimed"), *run("T", 1, 50, 40, (49, 41)), event("T", 40, "done"),
                      usage("run:1", 40, agent="broker-claude", task="T", counted=True)],
                     refs=[{"kind": "source", "ref": "office_pm:T"}])
    assert data["missing"] == [{"kind": "pm", "count": 1}] and data["tokens"]["partial"]
    assert data["deviation_seconds"] is None and data["work"]["partial"] is False  # no plan was given


@pytest.mark.asyncio
async def test_every_request_of_pm_and_qa_owes_a_receipt(office):
    async with get_session() as db:
        question = RoomTaskQuestionRow(room="main", task_id="T", asked_by="dot", question="raw-question")
        db.add(question)
        await db.flush()
        turns = [("brief", "pm", {"task_id": "T"}, "done"), ("ask", "pm", {"qid": question.qid}, "error"),
                 ("check", "otk", {"room": "main", "task_id": "T"}, "done"), ("live", "pm", {"task_id": "T"}, "accepted"),
                 ("far", "otk", {"room": "other", "task_id": "T"}, "done")]
        db.add_all([DepartmentRunRow(
            id=key, source="office", kind="test", external_id=key, agent=agent, state="done", priority="batch", rank=2,
            created_at=ago(50), updated_at=ago(40), digest="d", data={"payload": payload}, actions=[], details={})
            for key, agent, payload, _ in turns])
        await db.flush()
        db.add_all([DepartmentCallRow(run_id=key, n=0, ticket=key, state=state, job_id=70 + n, created_at=ago(50))
                    for n, (key, _, _, state) in enumerate(turns)])
    data = await one([event("T", 50, "claimed"), *run("T", 1, 50, 40, (49, 41)), event("T", 40, "done"),
                      usage("run:1", 40, agent="broker-claude", task="T", counted=True),
                      usage("job:70", 45, "office.pm", agent="pm", room="main", task="T", counted=True)])
    assert data["missing"] == [{"kind": "pm", "count": 1}, {"kind": "review", "count": 1}]
    assert data["tokens"]["partial"]
