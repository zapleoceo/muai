"""T2: пять каналов создают карточку одним путём; origin не влияет на обработку."""
from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select
from vera_mcp.room_intake_tool import room_task_intake
from vera_shared.db.engine import get_session
from vera_shared.db.models_office import RoomTaskOriginRow
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.office import task_intake
from vera_shared.office.acl import OfficePrincipal

pytestmark = pytest.mark.asyncio

ROOM = "office-test"
TITLE, BODY = "Афиша на завтра", "Проверить афишу на завтра и сообщить результат"
OWNER = "169510539"


@pytest.fixture(autouse=True)
def _env(monkeypatch, sqlite_db):
    monkeypatch.setenv("ROOM_NAMES", ROOM)
    monkeypatch.setenv("OFFICE_ROOM", ROOM)
    monkeypatch.setenv("OWNER_TELEGRAM_ID", OWNER)
    monkeypatch.setenv("OFFICE_SERVICE_TOKENS", "veranda_bot:Veranda:" + "v" * 40)
    return sqlite_db


def _ctx(actor: str) -> SimpleNamespace:
    return SimpleNamespace(request_context=SimpleNamespace(
        request=SimpleNamespace(scope={"mcp_client": actor})))


async def _card(task_id: str) -> RoomTaskRow:
    async with get_session() as s:
        return await s.get(RoomTaskRow, (ROOM, task_id))


def _shape(task: RoomTaskRow) -> tuple:
    """Всё, что определяет обработку карточки; ссылка-источник — справка по каналу."""
    refs = sorted(r["ref"] for r in task.refs if not r["ref"].startswith("office:"))
    return (task.project, task.title, task.next_action, task.responsible, task.auto_pickup,
            task.waiting_reason, task.priority, refs)


# Один и тот же вход через каждый из пяти каналов: (принципал, origin, получатель результата).
async def _duet(key):  # Duet / Dot и любая сессия Claude или Codex: MCP-инструмент
    made = await room_task_intake(client_task_id=key, title=TITLE, body=BODY,
                                  origin={"channel": "chatgpt", "message": key},
                                  result_recipient={"channel": "chatgpt", "reply_to": key},
                                  ctx=_ctx("dot"))
    return made, "Vera"


async def _session(key):
    made = await room_task_intake(client_task_id=key, title=TITLE, body=BODY,
                                  origin={"channel": "claude-session", "message": key},
                                  result_recipient={"channel": "room", "reply_to": key},
                                  ctx=_ctx("claude"))
    return made, "Vera"


async def _telegram(key):  # бот Veranda → POST /office/v1/tasks → submit; владелец в личном чате
    principal = OfficePrincipal(name="veranda_bot", project="Veranda")
    made = await task_intake.submit(
        principal, key=key, title=TITLE, body=BODY,
        origin={"channel": "telegram", "chat": OWNER, "message": "5", "from_id": int(OWNER)},
        result_recipient={"channel": "telegram", "chat": OWNER, "reply_to": "5"})
    return made, "Veranda"


async def _console(key):
    principal = OfficePrincipal(name="office_dashboard", project="Vera")
    made = await task_intake.submit(principal, key=key, title=TITLE, body=BODY,
                                    origin={"channel": "console"},
                                    result_recipient={"channel": "console"})
    return made, "Vera"


async def _dispatcher(key):
    principal = OfficePrincipal(name="office_dashboard", project="Vera")
    made = await task_intake.submit(principal, key=key, title=TITLE, body=BODY,
                                    origin={"channel": "inbox", "message": "77"},
                                    result_recipient={"channel": "console"})
    return made, "Vera"


CHANNELS = {"duet": _duet, "session": _session, "telegram": _telegram,
            "console": _console, "dispatcher": _dispatcher}


@pytest.mark.parametrize("channel", CHANNELS)
async def test_channel_creates_one_card_through_submit(channel):
    made, project = await CHANNELS[channel](f"key-{channel}")
    again, _ = await CHANNELS[channel](f"key-{channel}")
    assert made["created"] and not again["created"] and made["task_id"] == again["task_id"]
    task = await _card(made["task_id"])
    assert (task.status, task.project, task.title) == ("open", project, TITLE)
    async with get_session() as s:
        origins = (await s.execute(select(func.count()).select_from(RoomTaskOriginRow))).scalar()
    assert origins == 1


async def test_same_input_from_every_channel_gives_same_card_and_route():
    shapes = {}
    for name, send in CHANNELS.items():
        made, _ = await send(f"same-{name}")
        shapes[name] = _shape(await _card(made["task_id"]))
    # Проект принципала у Telegram-бота свой (Veranda); остальное, включая маршрут, общее.
    comparable = {k: v[1:] for k, v in shapes.items()}
    assert len(set(map(repr, comparable.values()))) == 1, comparable
    assert all(v[3] == task_intake.TRIAGE for v in shapes.values())


@pytest.mark.parametrize("origin", [
    {"channel": "telegram", "chat": OWNER, "from_id": int(OWNER)},   # «владелец»
    {"channel": "telegram", "chat": "-100", "from_id": 123456},      # посторонний
    {"channel": "anything-else"},
])
async def test_origin_never_changes_route(origin, monkeypatch):
    monkeypatch.delenv("OFFICE_AUTO_PICKUP", raising=False)
    principal = OfficePrincipal(name="veranda_bot", project="Veranda")
    recipient = {"channel": origin["channel"]}
    made = await task_intake.submit(principal, key="o-" + str(abs(hash(repr(origin)))),
                                    title=TITLE, body=BODY, origin=origin,
                                    result_recipient=recipient)
    task = await _card(made["task_id"])
    assert (task.responsible, task.auto_pickup) == (task_intake.TRIAGE, True)
    assert not any(r["ref"].startswith(("owner_dispatch:", "owner_claim:")) for r in task.refs)


async def test_route_for_has_no_origin_input():
    import inspect
    assert list(inspect.signature(task_intake.route_for).parameters) == ["assignee"]


async def test_assignee_routes_identically_for_any_channel():
    a = await task_intake.submit(OfficePrincipal(name="office_dashboard", project="Vera"),
                                 key="as-1", title=TITLE, body=BODY, origin={"channel": "console"},
                                 result_recipient={"channel": "console"}, assignee="Acer_Vera")
    b = await task_intake.submit(OfficePrincipal(name="veranda_bot", project="Vera"),
                                 key="as-2", title=TITLE, body=BODY,
                                 origin={"channel": "telegram", "from_id": int(OWNER)},
                                 result_recipient={"channel": "telegram"}, assignee="Acer_Vera")
    ta, tb = await _card(a["task_id"]), await _card(b["task_id"])
    assert _shape(ta) == _shape(tb) and ta.responsible == "Acer_Vera"
    assert not ta.auto_pickup and ta.waiting_reason == task_intake.ASSIGNED


async def test_suggested_recipient_remains_eligible_for_automatic_pickup(monkeypatch):
    monkeypatch.delenv("OFFICE_AUTO_PICKUP", raising=False)
    made = await task_intake.submit(
        OfficePrincipal(name="office_dashboard", project="Vera"), key="suggested-1",
        title=TITLE, body=BODY, origin={"channel": "console"},
        result_recipient={"channel": "console"}, suggested="Acer_Vera")
    task = await _card(made["task_id"])
    assert task.responsible == "Acer_Vera" and task.auto_pickup and task.waiting_reason is None


async def test_owner_assignment_remains_outside_the_pool_after_a_lease_ends():
    from vera_shared.room import task_queue, tasks
    from vera_shared.room.owner_task_actions import continue_by_owner

    made = await task_intake.submit(
        OfficePrincipal(name="office_dashboard", project="Vera"), key="assigned-reopen",
        title=TITLE, body=BODY, origin={"channel": "console"},
        result_recipient={"channel": "console"}, assignee="editor")
    key = made["task_id"]
    leased = await tasks.claim(room=ROOM, task_id=key, agent="editor", lease_seconds=120)
    await tasks.release(room=ROOM, task_id=key, agent="editor",
                        fencing_token=leased["fencing_token"], status="blocked")
    reopened = await continue_by_owner(room=ROOM, task_id=key, reason="Продолжить назначенному исполнителю")
    assert reopened["status"] == "open" and reopened["responsible"] == "editor"
    assert not reopened["auto_pickup"]
    assert not await task_queue.next_task(room=ROOM, project="Vera", agent="other",
                                          lease_seconds=120, session=None, account=None)


def test_no_channel_creates_cards_outside_submit():
    """Структурная защита: каналы не зовут create_task/open_task напрямую."""
    root = Path(__file__).resolve().parents[2]
    channels = ["services/mcp/src/vera_mcp/room_intake_tool.py",
                "services/mcp/src/vera_mcp/office_routes.py",
                "services/dashboard/src/dashboard/console/studio_tasks.py",
                "services/dashboard/src/dashboard/console/inbox/dispatch.py",
                "services/dashboard/src/dashboard/office_files_routes.py"]
    for rel in channels:
        text = (root / rel).read_text(encoding="utf-8")
        assert re.search(r"\bsubmit\(", text), rel
        assert not re.search(r"\b(create_task|open_task)\(", text), rel


async def test_trusted_telegram_http_path_is_addressed_and_acceptable(monkeypatch):
    """Настоящий вход бота Veranda (HTTP): карточка адресована, сообщение в комнате есть,
    исполнитель принимает её захватом (приём = аренда), результат уходит по получателю."""
    import httpx
    from vera_mcp.server import build_app
    from vera_shared.db.models_room import RoomMessageRow
    from vera_shared.room import tasks

    monkeypatch.setenv("OFFICE_AUTO_PICKUP", "1")
    token = "v" * 40
    monkeypatch.setenv("OFFICE_SERVICE_TOKENS", f"veranda_bot:Veranda:{token}")
    payload = {"client_task_id": "tg-owner-1", "title": TITLE, "body": BODY,
               "origin": {"channel": "telegram", "chat": OWNER, "message": "5",
                          "from_id": int(OWNER)},
               "result_recipient": {"channel": "telegram", "chat": OWNER, "reply_to": "5"}}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=build_app()),
                                 base_url="http://t") as c:
        r = await c.post("/office/v1/tasks", json=payload,
                         headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 201
    task_id = r.json()["task_id"]
    task = await _card(task_id)
    assert (task.responsible, task.auto_pickup, task.waiting_reason) == (
        task_intake.TRIAGE, True, None)
    async with get_session() as s:
        msgs = (await s.execute(select(RoomMessageRow).where(
            RoomMessageRow.task_id == task_id))).scalars().all()
    assert [m.status for m in msgs] == ["request"] and msgs[0].body == BODY
    held = await tasks.claim(room=ROOM, task_id=task_id, agent="acer_dispatcher",
                             lease_seconds=300)
    assert (await _card(task_id)).status == "in_progress" and held["fencing_token"] >= 1
    async with get_session() as s:
        origin = (await s.execute(select(RoomTaskOriginRow))).scalars().one()
    assert origin.result_recipient["chat"] == OWNER
