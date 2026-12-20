"""T2: без явного приоритета сохраняется ровно 2 на каждой живой точке входа; явный 0 остаётся 0."""
from __future__ import annotations

from types import SimpleNamespace

import httpx
import pytest
from dashboard.console import office_pm, studio_tasks
from dashboard.console.inbox import dispatch
from office_pm_helpers import subscription
from test_inbox_dispatch import add, event
from test_inbox_routing import here
from vera_mcp.room_intake_tool import room_task_intake
from vera_mcp.room_task_tools import room_task_open
from vera_mcp.server import build_app
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.office import task_intake
from vera_shared.office.acl import OfficePrincipal

pytestmark = pytest.mark.asyncio

ROOM = "main"
TITLE, BODY = "Афиша на завтра", "Проверить афишу на завтра и сообщить результат"
TOKEN = "v" * 40


@pytest.fixture(autouse=True)
def _env(monkeypatch, sqlite_db):
    subscription(monkeypatch)
    monkeypatch.setenv("ROOM_NAMES", ROOM)
    monkeypatch.setenv("OFFICE_ROOM", ROOM)
    monkeypatch.setenv("OWNER_TELEGRAM_ID", "169510539")
    monkeypatch.setenv("OFFICE_SERVICE_TOKENS", f"veranda_bot:Veranda:{TOKEN}")
    return sqlite_db


def _ctx(actor: str) -> SimpleNamespace:
    return SimpleNamespace(request_context=SimpleNamespace(
        request=SimpleNamespace(scope={"mcp_client": actor})))


async def _stored(task_id: str) -> int:
    async with get_session() as s:
        return (await s.get(RoomTaskRow, (ROOM, task_id))).priority


async def _studio(priority, ch="a"):
    data = {"title": "Исправить пульт " + ch, "goal": "Проверить на телефоне", "project": "Vera"}
    if priority is not None:
        data["priority"] = priority
    key = (await studio_tasks.create_office_task(
        studio_tasks.NewTask(**data, client_id=ch * 32)))["task_id"]
    assert await office_pm.tick()
    return key


async def test_studio_without_priority_stores_2(sqlite_db):
    await add(sqlite_db, here("Acer_Panel"))
    assert await _stored(await _studio(None)) == 2


async def test_studio_explicit_zero_stored_as_0(sqlite_db):
    await add(sqlite_db, here("Acer_Panel"))
    assert await _stored(await _studio(0)) == 0


async def test_studio_explicit_values_kept(sqlite_db):
    await add(sqlite_db, here("Acer_Panel"), here("Acer_Vera"))
    assert [await _stored(await _studio(p, c)) for p, c in ((1, "b"), (3, "c"))] == [1, 3]


@pytest.mark.parametrize("importance", [0, 50, 70, 100])
async def test_inbox_stores_2_whatever_the_importance(sqlite_db, importance):
    await add(sqlite_db, event(1, importance=importance))
    made = await dispatch.enqueue(1)
    assert await _stored(made["task_id"]) == 2


async def test_mcp_intake_without_priority_stores_2():
    made = await room_task_intake(client_task_id="p-mcp", title=TITLE, body=BODY,
                                  origin={"channel": "chatgpt", "message": "1"},
                                  result_recipient={"channel": "chatgpt"}, ctx=_ctx("dot"))
    assert await _stored(made["task_id"]) == 2


async def test_telegram_http_intake_without_priority_stores_2():
    payload = {"client_task_id": "p-tg", "title": TITLE, "body": BODY,
               "origin": {"channel": "telegram", "chat": "169510539", "message": "5",
                          "from_id": 169510539},
               "result_recipient": {"channel": "telegram", "chat": "169510539", "reply_to": "5"}}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=build_app()),
                                 base_url="http://t") as c:
        r = await c.post("/office/v1/tasks", json=payload,
                         headers={"Authorization": f"Bearer {TOKEN}"})
    assert r.status_code == 201
    assert await _stored(r.json()["task_id"]) == 2


@pytest.mark.parametrize("priority,expected", [(None, 2), (0, 0), (1, 1)])
async def test_submit_stores_exact_priority(priority, expected):
    made = await task_intake.submit(
        OfficePrincipal(name="office_dashboard", project="Vera"), key=f"p-{priority}",
        title=TITLE, body=BODY, origin={"channel": "console"},
        result_recipient={"channel": "console"}, priority=priority)
    assert await _stored(made["task_id"]) == expected


@pytest.mark.parametrize("priority,expected", [(None, 2), (0, 0)])
async def test_mcp_room_task_open_stores_exact_priority(priority, expected):
    await room_task_open(task_id=f"open-{priority}", ctx=_ctx("claude"), title=TITLE,
                         project="Vera", priority=priority, auto_pickup=True,
                         responsible="Acer_Vera", next_action=BODY)
    assert await _stored(f"open-{priority}") == expected


async def test_no_channel_hardcodes_a_priority_default():
    """Дефолт 2 задаёт только хранилище: каналы не подставляют своих чисел."""
    import re
    from pathlib import Path
    root = Path(__file__).resolve().parents[2]
    for rel in ("services/dashboard/src/dashboard/console/inbox/dispatch.py",
                "services/dashboard/src/dashboard/console/studio_tasks.py"):
        text = (root / rel).read_text(encoding="utf-8")
        assert not re.search(r"priority\s*=\s*\d|if .*importance.* else \d", text), rel
