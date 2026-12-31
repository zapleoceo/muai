"""Дежурный компьютера: кто он, что о нём говорит hello, кого он видит и что происходит, когда он молчит."""
from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from console_kit import client, console_app
from dashboard import machine_watch
from sqlalchemy import select
from test_room_inbox_event import ctx
from vera_mcp import machine_tools, short_tools
from vera_shared.db.models_office_registry import OfficeExecutorRow as Reg
from vera_shared.db.models_room import RoomMessageRow as Message
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow as Instance
from vera_shared.office import live_signal, machine_leads, machine_view
from vera_shared.pult_bridge import VIA_MCP
from vera_shared.room import messages, tasks
from vera_shared.room.lease_instances import register_instance
from vera_shared.room.source_kind import AGENT, writing_as
from vera_shared.room.task_progress import progress
from vera_shared.timeutil import utc_naive_now

ACER_LEAD = "claude_acer_agents_logic"
MODEL = "claude-opus-5-6"
PATH = "/console/api/agents/machine-leads"


async def _enter(db_session, session: str, computer: str | None = "Acer", *, principal: str = "claude",
                 silent: timedelta = timedelta()) -> dict[str, Any]:
    issued = await register_instance(principal=principal, session=session, label=session)
    async with db_session() as db:
        (await db.get(Instance, issued["instance_id"])).last_seen_at = utc_naive_now() - silent
        db.add(Reg(executor_id=issued["instance_id"], principal=principal, runtime="test", machine="desktop",
                   hardware={"name": computer} if computer else None, last_seen_at=utc_naive_now()))
    return issued


async def _seen(db_session, issued: dict[str, Any], ago: timedelta) -> None:
    async with db_session() as db:
        (await db.get(Instance, issued["instance_id"])).last_seen_at = utc_naive_now() - ago


async def _news(db_session) -> list[Message]:
    async with db_session() as db:
        return list(await db.scalars(select(Message).where(Message.from_agent == "watchdog").order_by(Message.id)))


@pytest.mark.parametrize(("principal", "places", "labels", "expected"), [
    ("claude", ["Acer SFG14-75"], [], "acer"), ("claude", ["SFG14-75"], [], "acer"),
    ("dot", ["ZenBook UX363EA_UX363EA"], [], "asus"), ("dot", ["DESKTOP-916PLED"], [], "asus"),
    ("claude", ["Hetzner"], [], "server"), ("broker-codex", [None], [], "server"),
    ("claude", ["Облачный контейнер (не Acer)"], ["claude_acer_qa"], None),
    ("claude", [None, "desktop"], ["claude_acer_qa"], "acer"), ("dot", [], ["Asus_astra"], "asus"),
    ("claude", ["Acer"], ["Asus_astra"], "acer"), ("claude", ["Lenovo"], ["Financier"], None),
])
def test_the_computer_comes_from_the_passport_then_from_the_label(principal, places, labels, expected):
    assert machine_leads.computer_of(principal, places, labels) == expected


@pytest.mark.asyncio
async def test_hello_names_the_lead_of_the_computer(sqlite_db):
    await _enter(sqlite_db, ACER_LEAD)
    await machine_leads.assign("acer", ACER_LEAD)
    with writing_as(AGENT):  # паспорт принимают только от агента
        answer = await short_tools.hello(ctx("claude"), model=MODEL, session="Second", computer="Acer")
    assert answer["duty"] == {
        "computer": "Acer", "lead": ACER_LEAD, "handout": "lead",
        "no_card": f"Нет карточки: возьми верхнюю через task_next или напиши дежурному: post, to={ACER_LEAD}."}
    again = await short_tools.hello(ctx("claude"), model=MODEL, session="Second", resume=answer["instance"])
    assert again["duty"]["lead"] == ACER_LEAD  # компьютер уже в паспорте


@pytest.mark.asyncio
async def test_hello_of_the_lead_of_a_silent_lead_and_of_an_unknown_computer(sqlite_db):
    lead = await _enter(sqlite_db, ACER_LEAD)
    await machine_leads.assign("acer", ACER_LEAD)
    await _seen(sqlite_db, lead, timedelta(minutes=3))
    second = await _enter(sqlite_db, "Second")
    duty = await machine_tools.duty_note("claude", second["instance"])
    assert duty["handout"] == "server_pm" and "серверный PM" in duty["no_card"] and "task_next" in duty["no_card"]
    assert (await machine_tools.duty_note("claude", lead["instance"]))["no_card"] == machine_tools.NO_LEAD
    cloud = await _enter(sqlite_db, "Third", "Cloud")
    duty = await machine_tools.duty_note("claude", cloud["instance"], "Cloud")
    assert "lead" not in duty and duty["handout"] == "server_pm" and "task_next" in duty["no_card"]


@pytest.mark.asyncio
async def test_the_lead_sees_the_sessions_of_its_computer_with_card_and_progress(sqlite_db):
    lead = await _enter(sqlite_db, ACER_LEAD)
    await machine_leads.assign("acer", ACER_LEAD)
    worker = await _enter(sqlite_db, "Worker")
    await _enter(sqlite_db, "Worker-old", silent=timedelta(days=2))
    await _enter(sqlite_db, "Elsewhere", "Asus", principal="dot")
    card = await tasks.claim(room="main", task_id="work", agent="claude", title="Счёт", lease_seconds=600,
                             session="Worker", instance=worker["instance"])
    await progress(room="main", task_id="work", agent="claude", fencing_token=card["fencing_token"],
                   result="Сверил остатки", instance=worker["instance"])
    async with sqlite_db() as db:
        found = await machine_view.sessions(db, "main", "acer", utc_naive_now())
    assert {row["session"] for row in found} == {ACER_LEAD, "Worker"}
    answer = await machine_tools.machine_sessions(ctx("claude"), instance=lead["instance"])
    assert answer["lead"] == ACER_LEAD and answer["handout"] == "lead"
    row = next(row for row in answer["sessions"] if row["session"] == "Worker")
    assert row["presence"] == "working" and row["heard_at"]
    assert row["cards"][0]["task_id"] == "work" and row["cards"][0]["progress"] == "Сверил остатки"
    assert row["cards"][0]["progress_at"]
    other = await machine_tools.machine_sessions(ctx("claude"), instance=lead["instance"], computer="asus")
    assert [row["session"] for row in other["sessions"]] == ["Elsewhere"] and other["handout"] == "server_pm"


@pytest.mark.asyncio
async def test_one_session_with_two_entries_is_one_row_and_the_fresh_entry_counts(sqlite_db):
    async with sqlite_db() as db:
        now = utc_naive_now()
        for number, minutes in enumerate((40, 1)):
            db.add(Instance(instance_id=f"li_{number}", principal="claude", secret_sha256=str(number), label=ACER_LEAD,
                            client_info={}, last_seen_at=now - timedelta(minutes=minutes)))
        await db.flush()
        assert "acer" not in await machine_leads.leads(db, now)
        assert len(await machine_view.sessions(db, "main", "acer", now)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(("pulse", "silent"), [(1, False), (31, True)])
async def test_a_server_executor_is_heard_by_its_registry_pulse(sqlite_db, pulse, silent):
    """Он обращается к комнате один раз при старте, дальше обновляется только строка реестра."""
    issued = await _enter(sqlite_db, "Claude Sonnet", "Hetzner", principal="broker-claude", silent=timedelta(hours=1))
    await machine_leads.assign("server", "Claude Sonnet")
    now = utc_naive_now()
    async with sqlite_db() as db:
        reg = await db.get(Reg, issued["instance_id"])
        reg.last_seen_at, reg.status = now - timedelta(minutes=pulse), "ready"
        await db.flush()
        assert ("server" not in await machine_leads.leads(db, now)) is silent
        row, = await machine_view.sessions(db, "main", "server", now)
        assert row["heard"] == reg.last_seen_at and (row["presence"] == "offline") is silent


@pytest.mark.asyncio
async def test_loss_of_contact_tells_each_live_session_once(sqlite_db):
    lead = await _enter(sqlite_db, ACER_LEAD)
    await machine_leads.assign("acer", ACER_LEAD)
    await _enter(sqlite_db, "Known")
    await _enter(sqlite_db, "Fresh", principal="codex")
    await _enter(sqlite_db, "Gone", principal="dot", silent=timedelta(hours=3))
    await messages.post_message(room="main", message_id="hi", from_agent="claude", body="Здесь", from_session="Known")
    await machine_watch.check_leads()
    assert not await _news(sqlite_db)
    await _seen(sqlite_db, lead, timedelta(minutes=31))
    await machine_watch.check_leads()
    await machine_watch.check_leads()
    told = await _news(sqlite_db)
    # Fresh ещё не писал в комнату: письмо на метку до него не дошло бы.
    assert sorted(row.to_agent for row in told) == ["Known", "codex"]
    assert all(ACER_LEAD in row.body and "серверный PM" in row.body and row.status == "info" for row in told)


@pytest.mark.asyncio
async def test_returning_does_not_restore_duty_and_flapping_is_not_repeated(sqlite_db, monkeypatch):
    lead = await _enter(sqlite_db, ACER_LEAD)
    await machine_leads.assign("acer", ACER_LEAD)
    await _seen(sqlite_db, lead, timedelta(minutes=3))
    worker = await _enter(sqlite_db, "Known")
    await machine_watch.check_leads()
    assert len(await _news(sqlite_db)) == 1
    await _seen(sqlite_db, lead, timedelta())
    await machine_watch.check_leads()
    assert (await machine_tools.duty_note("claude", worker["instance"]))["handout"] == "server_pm"
    await machine_leads.assign("acer", ACER_LEAD)
    await _seen(sqlite_db, lead, timedelta(minutes=31))
    await machine_watch.check_leads()
    assert len(await _news(sqlite_db)) == 1
    monkeypatch.setattr(machine_watch, "REPEAT_AFTER", timedelta())
    await _seen(sqlite_db, lead, timedelta())
    await machine_leads.assign("acer", ACER_LEAD)
    await _seen(sqlite_db, lead, timedelta(minutes=3))
    await machine_watch.check_leads()
    assert len(await _news(sqlite_db)) == 2


@pytest.mark.asyncio
async def test_the_console_shows_and_changes_the_lead(sqlite_db, monkeypatch):
    await _enter(sqlite_db, "New-lead")
    async with client(console_app()) as api:
        items = {item["computer"]: item for item in (await api.get(PATH)).json()["items"]}
        assert set(items) == {"acer", "asus", "server"} and not any(item["session"] for item in items.values())
        assert items["acer"]["silent"] and items["acer"]["heard_at"] is None and items["acer"]["sessions"] == ["New-lead"]
        saved = await api.put(PATH + "/acer", json={"session": " New-lead "})
        item = next(item for item in saved.json()["items"] if item["computer"] == "acer")
        assert saved.status_code == 200 and item["session"] == "New-lead" and not item["silent"]
        assert (await api.put(PATH + "/acer", json={"session": " "})).status_code == 422
        assert (await api.put(PATH + "/toaster", json={"session": "x"})).status_code == 422
    second = await _enter(sqlite_db, "Second")
    assert (await machine_tools.duty_note("claude", second["instance"]))["lead"] == "New-lead"
    async with client(console_app()) as api:
        marker = VIA_MCP.set(True)
        try:
            assert (await api.put(PATH + "/acer", json={"session": None})).status_code == 403
        finally:
            VIA_MCP.reset(marker)
        assert (await api.put(PATH + "/acer", json={"session": "Missing"})).status_code == 409
        assert (await api.put(PATH + "/asus", json={"session": "Second"})).status_code == 409
        assert (await api.put(PATH + "/acer", json={"session": None})).status_code == 200
    assert (await machine_tools.duty_note("claude", second["instance"]))["handout"] == "server_pm"


@pytest.mark.asyncio
async def test_the_owner_changes_the_silence_limit(sqlite_db):
    lead = await _enter(sqlite_db, ACER_LEAD)
    await machine_leads.assign("acer", ACER_LEAD)
    await _seen(sqlite_db, lead, timedelta(minutes=21))
    async with sqlite_db() as db:
        inst = await db.get(Instance, lead["instance_id"])
        inst.client_info = {**inst.client_info, live_signal.KEY: {"state": "free", "beat": utc_naive_now().isoformat()}}
    second = await _enter(sqlite_db, "Second")
    async with client(console_app()) as api:
        before = (await api.get(PATH)).json()
        assert before["silent_minutes"] == 30 and not before["items"][0]["silent"]
        after = (await api.put(PATH + "/silence", json={"minutes": 20})).json()
        assert after["silent_minutes"] == 20 and after["items"][0]["silent"]
        for wrong in (0, 1441, "20"):
            assert (await api.put(PATH + "/silence", json={"minutes": wrong})).status_code == 422
    assert (await machine_tools.duty_note("claude", second["instance"]))["no_card"] == machine_tools.NO_LEAD
    await machine_watch.check_leads()
    assert len(await _news(sqlite_db)) == 1
