"""Owner bearer to signed transport to ordinary console APIs, using SQLite and ASGI."""
import json
import secrets
from contextlib import nullcontext
from datetime import timedelta
from unittest.mock import AsyncMock

import httpx
import pytest
from dashboard.console import (
    agent_prompts,
    prompt_catalog,
    prompt_proposals,
    pult_bridge,
    session,
    studio,
)
from dashboard.console.mount import mount_console
from dashboard.console.pult_dispatch import PAGE, console_api
from dashboard.console.pult_operations import OPERATIONS
from fastapi import FastAPI
from mcp.server.mcpserver.exceptions import ToolError
from sqlalchemy import select
from test_mcp_auth import CODEX_TOKEN
from test_mcp_room_auth import (
    OWNER_TOKEN,
    ROOM_CLAUDE,
    _auth,
    _open_client,
    _rpc,
    _tool_names,
)
from vera_mcp import room_tools
from vera_shared import pult_bridge as wire
from vera_shared.db.models_console import ConsoleStudioItemRow
from vera_shared.db.models_room import (
    RoomTaskAnswerRow,
    RoomTaskQuestionRow,
    RoomTaskRow,
)
from vera_shared.office import agent_answer, pm_engine
from vera_shared.room import messages, privacy, questions, tasks
from vera_shared.room.lease_instances import register_instance
from vera_shared.room.task_errors import TaskNotFound
from vera_shared.timeutil import utc_naive_now


@pytest.fixture
def signed(monkeypatch):
    monkeypatch.setenv("PULT_MCP_CLIENTS", "claude,claude-duet,hub/claude-duet,hub/dot")
    monkeypatch.setenv("PULT_MCP_KEY", secrets.token_hex(32))


def test_signed_window(signed, monkeypatch):
    calls = wire.SignedCalls()
    raw, sig = wire.encode_call("claude", {"kind": "catalog"})
    with pytest.raises(PermissionError):
        calls.accept(raw + b" ", sig)
    assert calls.accept(raw, sig) == ("claude", {"kind": "catalog"})
    with pytest.raises(PermissionError):
        calls.accept(raw, sig)
    raw, sig = wire.encode_call("claude", {})
    with monkeypatch.context() as patch:
        patch.setattr(wire.time, "time", lambda: json.loads(raw)["time"] + 31)
        with pytest.raises(PermissionError):
            calls.accept(raw, sig)
    with pytest.raises(ValueError):
        wire.encode_call("claude", {"body": {"access_token": "private"}})
    with pytest.raises(ValueError):
        wire.encode_call("claude", {"x": "a" * wire.MAX_BYTES})
    monkeypatch.delenv("PULT_MCP_KEY")
    with pytest.raises(PermissionError):
        wire.encode_call("claude", {})
    monkeypatch.delenv("PULT_MCP_CLIENTS")
    assert not wire.permitted("claude")


def test_an_older_hub_entry_opens_the_pult_to_the_agent_itself(signed, monkeypatch):
    # `signed` lists DOT only as `hub/dot`, and the hub now passes the name `dot`.
    assert wire.permitted("dot") and wire.permitted("claude-duet") and not wire.permitted("codex")
    monkeypatch.setenv("PULT_MCP_CLIENTS", "hub,hub/")
    assert not any(wire.permitted(name) for name in ("hub", "", "hub/", "unknown"))


@pytest.fixture
def dashboard(signed, monkeypatch):
    # Use a separate public app so any session override leak is caught.
    app = FastAPI()
    mount_console(app)
    app.include_router(pult_bridge.router)
    real_key = secrets.token_hex(32)
    monkeypatch.setenv("PULT_MCP_KEY", real_key)
    monkeypatch.setenv("MCP_TOKENS", f"claude:{OWNER_TOKEN},other:{CODEX_TOKEN},hub:{CODEX_TOKEN}h")
    monkeypatch.setenv("ROOM_TOKENS", f"claude:{ROOM_CLAUDE}")

    async def send(self, request):
        assert str(request.url) == "http://dashboard:8000" + wire.PATH
        assert "authorization" not in request.headers and "cookie" not in request.headers
        assert real_key not in str(request.headers) + str(request.content)
        assert OWNER_TOKEN not in str(request.content)
        return await httpx.ASGITransport(app=app).handle_async_request(request)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    return app


async def _tool(client, op="", *, name="pult_call", token=OWNER_TOKEN, hub="", **args):
    headers = {**_auth(token), "X-Vera-Hub-Agent": hub}
    rpc = _rpc("tools/call", {"name": name, "arguments": {"operation": op, **args}})
    return (await client.post("/mcp", json=rpc, headers=headers)).json()["result"]


@pytest.mark.asyncio
async def test_owner_and_room_isolation(dashboard, sqlite_db):
    async with _open_client() as c:
        assert {"pult_call", "pult_catalog"} <= await _tool_names(c, OWNER_TOKEN)
        assert not {"pult_call", "pult_catalog"} & await _tool_names(c, ROOM_CLAUDE)
        for token in (CODEX_TOKEN, ROOM_CLAUDE):
            assert (await _tool(c, "GET agents", token=token, hub="claude-duet"))["isError"]
        assert (await _tool(c, "GET agents", token=CODEX_TOKEN + "h"))["isError"]
        result = await _tool(c, name="pult_catalog", token=CODEX_TOKEN + "h",
                             hub="claude-duet", search="settings")
        assert "POST studio/settings/{key}" in result["structuredContent"]["operations"]
        dot = await _tool(c, name="pult_catalog", token=CODEX_TOKEN + "h", hub="dot", search="settings")
        assert "POST studio/settings/{key}" in dot["structuredContent"]["operations"]
        assert (await _tool(c, "GET agents", body={"cookie": "private"}))["isError"]
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=dashboard), base_url="http://t") as c:
        assert (await c.get("/console/api/agents")).status_code == 401
        assert (await c.post(wire.PATH, headers=_auth(OWNER_TOKEN), json={})).status_code == 403
        assert (await c.post(wire.PATH, headers={"X-Pult-Signature": "0"*64}, json={})).status_code == 403


@pytest.mark.asyncio
async def test_projects_settings_and_agent_edits(dashboard, sqlite_db, monkeypatch):
    async with _open_client() as c:
        async def call(op, **kwargs):
            return (await _tool(c, op, **kwargs))["structuredContent"]

        result = await call("GET office-projects")
        project = next(r for r in result["data"]["projects"] if r["rules"])
        scope = next(iter(project["rules"]))
        changes = {"path": {"key": project["key"]}, "query": {"scope": scope},
                       "body": {"description": "Edited", "area": "personal", "rev": 0,
                             "rules": "Instructions", "expected_rules": project["rules"][scope]}}
        assert (await call("PUT office-projects/{key}", **changes))["data"]["rev"] == 1
        assert (await call("PUT office-projects/{key}", **changes))["status"] == 409
        # The production control store uses PostgreSQL ANY and now().
        values = {s.key: s.default for s in studio.control.SETTINGS}
        setter = AsyncMock()
        monkeypatch.setattr(studio.control, "get_settings_values", AsyncMock(return_value=values))
        monkeypatch.setattr(studio.control, "set_control", setter)
        setting = (await call("GET studio/settings"))["data"][0]["key"]
        assert (await call("POST studio/settings/{key}", path={"key": setting}, body={"value": 1}))["ok"]
        assert (await call("POST studio/settings/{key}", path={"key": setting}, body={"value": -1}))["status"] == 422
        setter.assert_awaited_once_with(setting, "1")
        schema = await call("POST agents/prompts", name="pult_catalog")
        assert "expected_version" in schema["body"]["required"]
        saved = AsyncMock(return_value={"id": "test", "name": "Agent", "workflow": "work",
                                        "queue": None, "prompt": "Edited", "version": 3})
        monkeypatch.setattr(agent_prompts.agent_registry, "save_prompt", saved)
        assert (await call("POST agents/prompts", body={"id": "test", "project": "vera",
                                                        "expected_version": 2, "prompt": "Edited"}))["ok"]
        saved.assert_awaited_once_with("test", "Edited", 2)
        role_schema = await call("POST agents/roles", name="pult_catalog")
        assert set(role_schema["body"]["required"]) == {"id", "project", "expected_version", "prompt"}
        role = {"id": "otk", "name": "ОТК", "prompt": "Edited", "version": 3, "tools": []}
        save_role = AsyncMock(return_value=role)
        monkeypatch.setattr(agent_prompts.agent_registry, "save_role", save_role)
        monkeypatch.setattr(agent_prompts.agent_registry, "list_roles", AsyncMock(return_value=[role]))
        assert (await call("POST agents/roles", body={"id": "otk", "project": "vera",
                                                    "expected_version": 2, "prompt": "Edited"}))["ok"]
        save_role.assert_awaited_once_with("otk", "Edited", 2)


@pytest.mark.asyncio
async def test_prompt_proposals_are_decided_through_the_owner_pult(dashboard, sqlite_db):
    key = "tool:vera:translate"
    source = await prompt_catalog.get_prompt(key)
    ident = await prompt_proposals.propose(key=key, rev=source["rev"], after=source["text"] + "\nКратко.",
                                           reason="Уточнение", evidence=["#inbox:5"])
    names = {"GET prompt-proposals", "GET prompt-proposals/accepted", "POST prompt-proposals/{ident}"}
    async with _open_client() as c:
        async def call(op, **kwargs):
            return (await _tool(c, op, **kwargs))["structuredContent"]

        listed = (await call("", name="pult_catalog", search="prompt-proposals"))["operations"]
        assert set(listed) == names
        # Executors of the Room get neither the catalog nor the call.
        assert not {"pult_call", "pult_catalog"} & await _tool_names(c, ROOM_CLAUDE)
        assert (await _tool(c, "GET prompt-proposals", token=ROOM_CLAUDE))["isError"]
        item, = (await call("GET prompt-proposals"))["data"]["items"]
        assert item["id"] == ident and item["stale"] is False
        assert (await call("GET prompt-proposals/accepted"))["data"] == {"items": []}
        path = {"ident": ident}
        assert (await call("POST prompt-proposals/{ident}", path=path, body={"action": "ship"}))["status"] == 422
        done = await call("POST prompt-proposals/{ident}", path=path, body={"action": "accept"})
        assert done["ok"] and done["data"] == {"status": "accepted"}
        assert (await call("POST prompt-proposals/{ident}", path=path, body={"action": "reject"}))["status"] == 409
        assert (await call("GET prompt-proposals"))["data"]["items"] == []
        assert [i["id"] for i in (await call("GET prompt-proposals/accepted"))["data"]["items"]] == [ident]


@pytest.mark.asyncio
async def test_catalog_constraints_and_redaction(dashboard, sqlite_db, monkeypatch):
    assert OPERATIONS - console_api().entries.keys() <= {"GET studio/broker/overview"}
    async with _open_client() as c:
        for op, args in (
                ("POST vera/hub/upstream", {}), ("POST vera/hub/agent", {"body": {}}),
                ("GET http://other", {}), ("GET agents", {"query": {"target": "x"}}),
                ("POST studio/settings/{key}", {"path": {"key": "../admin"}}),
                ("POST studio/plans/{key}/{action}", {"path": {"key": "ok", "action": "run"}}),
                ("POST studio/settings/{key}", {"path": {"key": "ok"}, "offset": 2})):
            assert not (await _tool(c, op, **args))["structuredContent"]["ok"]
        fake = AsyncMock(return_value=[{"secret": "private", "name": "abc", "text": "s" * PAGE}])
        monkeypatch.setattr(studio.builder, "list_agent_defs", fake)
        page = (await _tool(c, "GET studio/agents"))["structuredContent"]
        assert "private" not in page["json_part"]
        last = (await _tool(c, "GET studio/agents", offset=page["next_offset"]))["structuredContent"]
        assert last["next_offset"] is None
        assert json.loads(page["json_part"] + last["json_part"])[0]["name"] == "abc"
        fake.side_effect = RuntimeError("private")
        result = await _tool(c, "GET studio/agents")
        assert not result["structuredContent"]["ok"] and "private" not in str(result)


@pytest.fixture
def asked(sqlite_db):
    async def ask(text="Какой формат даты взять в отчёте?", asked_by="codex", **fields):
        lease = await tasks.claim(room="main", task_id="t", agent="codex", title="Отчёт", lease_seconds=600)
        found = await questions.ask(room="main", task_id="t", agent="codex",
                                    fencing_token=lease["fencing_token"], question=text)
        async with sqlite_db() as db:
            (await db.get(RoomTaskQuestionRow, found["qid"])).asked_by = asked_by
            for key, value in fields.items():
                setattr(await db.get(RoomTaskRow, ("main", "t")), key, value)
        return found["qid"]
    return ask


async def _answer(qid, text="ДД.ММ", **body):
    async with _open_client() as c:
        return (await _tool(c, "POST tasks/{room}/{task_id}/answer", path={"room": "main", "task_id": "t"},
                            body={"qid": qid, "text": text, **body}))["structuredContent"]


async def _answers(sqlite_db):
    async with sqlite_db() as db:
        return [a.answered_by for a in await db.scalars(select(RoomTaskAnswerRow).order_by(RoomTaskAnswerRow.id))]


@pytest.mark.asyncio
@pytest.mark.parametrize("engine", ["on", "drain", "off"])
async def test_an_agent_answers_under_its_own_name(dashboard, sqlite_db, asked, monkeypatch, engine):
    monkeypatch.setenv("PM_ENGINE", engine)
    assert (await _answer(await asked()))["ok"]
    assert await _answers(sqlite_db) == ["claude"]


@pytest.mark.asyncio
async def test_the_name_is_not_taken_from_the_request(dashboard, sqlite_db, asked, monkeypatch):
    monkeypatch.setenv("PM_ENGINE", "on")
    await _answer(await asked(), by="owner", actor="owner")
    assert await _answers(sqlite_db) == ["claude"]


@pytest.mark.asyncio
async def test_agent_then_owner_on_one_question(dashboard, sqlite_db, asked, monkeypatch):
    monkeypatch.setenv("PM_ENGINE", "on")
    qid = await asked()
    await _answer(qid)
    app = FastAPI()
    mount_console(app)
    app.dependency_overrides[session.require_console] = lambda: None
    base = session.console_base_url()
    transport = httpx.ASGITransport(app=app)  # the owner's own login has no signed envelope
    async with httpx.AsyncClient(transport=transport, base_url=base, headers={"Origin": base}) as c:
        response = await c.post("/console/api/tasks/main/t/answer", json={"qid": qid, "text": "ДД.ММ"})
    assert response.status_code == 200 and await _answers(sqlite_db) == ["claude", "owner"]


@pytest.mark.asyncio
@pytest.mark.parametrize("engine", ["on", "off"])
@pytest.mark.parametrize("fields", [
    {"text": "Удалить старую базу?"}, {"text": "Дать доступ коллеге?"},
    {"asked_by": "vera"}, {"waiting_decision_owner": "owner"}])
async def test_an_agent_cannot_close_a_matter_of_the_owner(dashboard, sqlite_db, asked, monkeypatch, fields, engine):
    monkeypatch.setenv("PM_ENGINE", engine)
    qid = await asked(**fields)
    result = await _answer(qid, "Да")
    assert result["status"] == 409 and "решает только Дима" in json.dumps(result, ensure_ascii=False)
    async with sqlite_db() as db:
        assert (await db.get(RoomTaskQuestionRow, qid)).status == "open"
    assert await _answers(sqlite_db) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("owner_only", [True, False])
async def test_a_question_the_model_left_to_the_owner(dashboard, sqlite_db, asked, monkeypatch, owner_only):
    monkeypatch.setenv("PM_ENGINE", "on")
    qid = await asked()
    async with sqlite_db() as db:
        db.add(ConsoleStudioItemRow(kind=pm_engine.MARK, id=str(qid), body={"state": "owner", "owner_only": owner_only}))
    assert (await _answer(qid))["ok"] is not owner_only


@pytest.mark.asyncio
async def test_an_agent_cannot_answer_what_a_curator_left_to_the_owner(dashboard, sqlite_db, asked, monkeypatch):
    monkeypatch.setenv("PM_ENGINE", "on")
    qid = await asked()
    await messages.post_message(room="main", message_id="c", from_agent="dot", task_id="t", status="blocked",
                                from_session="DOT", in_reply_to=pm_engine.request_id(qid, "dot"), body="Выбрать может только он")
    assert (await _answer(qid))["status"] == 409 and await _answers(sqlite_db) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["pm", "owner", "dot-attested", "svc-shop"])
async def test_a_client_cannot_be_named_like_somebody_else(sqlite_db, asked, name):
    with pytest.raises(questions.QuestionState):
        await agent_answer.submit("main", "t", await asked(), "Да", name)


async def _seat(principal, session):
    return (await register_instance(principal=principal, session=session))["instance"]


async def _as(agent, qid, text="Да", instance=None, client=None):
    """Through the hub, which names the agent, or with the shared token of `claude`. Building the server takes
    most of the time, so a test with several calls opens one `client` for them."""
    token, hub = (OWNER_TOKEN, "") if agent == "claude" else (CODEX_TOKEN + "h", agent)
    async with nullcontext(client) if client else _open_client() as c:
        return (await _tool(c, "POST tasks/{room}/{task_id}/answer", token=token, hub=hub,
                            path={"room": "main", "task_id": "t"}, body={"qid": qid, "text": text},
                            **({"instance": instance} if instance else {})))["structuredContent"]


#: The answers that a curator could give before, because only some forms of the verb were known.
OWNERS = ["Даём подрядчику права администратора?", "Сбросить пароль Ивану?", "Should I grant access to Ivan?",
          "Можно ли дать Ивану админку?", "Можно ли удалить пользователя из прода?",
          "Какой вариант: А. выдать Ивану права, Б. нет?", "Дай Ивану права администратора?", "May I add Ivan as admin?"]
#: Money and messages to people need no consent of the owner: any agent answers.
FREE = ["Платим подрядчику 500 долларов?", "Продлеваем подписку на Figma за 45$?", "Пишем клиенту, что задержимся?",
        "Берём платный план?", "Пополнить баланс?", "Перевести Ивану 50?", "Перевести аванс?", "Перевод Ивану сделать?",
        "Берём сервер за 20 баксов в месяц?", "Заказать домен на год?", "Оплатить хостинг?",
        "Отправить письмо клиенту?", "Оформить возврат?", "Снять средства?", "Нужен перевод строк интерфейса?"]
#: The same matters asked in words of consent: Duet answers, the owner is still not asked.
CONSENT = ["Согласовать бюджет 2000 долларов на рекламу?", "Можно ли списать 300 евро с карты?",
           "Can I reply to the client?"]


@pytest.mark.asyncio
@pytest.mark.parametrize("text", OWNERS)
async def test_an_ordinary_agent_does_not_answer_for_the_owner(dashboard, sqlite_db, asked, text):
    result = await _as("claude", await asked(text, asked_by="codex"))
    assert result["status"] == 409 and await _answers(sqlite_db) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("agent", ["claude", "claude-duet"])
@pytest.mark.parametrize("text", FREE)
async def test_money_and_messages_are_answered_without_the_owner(dashboard, sqlite_db, asked, agent, text):
    assert (await _as(agent, await asked(text, asked_by="codex")))["ok"]
    assert await _answers(sqlite_db) == [agent]


@pytest.mark.asyncio
@pytest.mark.parametrize("text", CONSENT)
async def test_words_of_consent_are_answered_by_duet(dashboard, sqlite_db, asked, text):
    qid = await asked(text, asked_by="codex")
    assert (await _as("claude", qid))["status"] == 409 and await _answers(sqlite_db) == []
    assert (await _as("claude-duet", qid))["ok"]
    assert await _answers(sqlite_db) == ["claude-duet"]


@pytest.mark.asyncio
@pytest.mark.parametrize("text,by_owner", [
    ("Закрываем карточку или доделываем?", False), ("Удалить лишний импорт?", False),
    *((text, True) for text in OWNERS),
    ("Какой ключ в конфиге переименовать?", False), ("Удалить старую базу?", True),
    ("Дать доступ коллеге?", True)])
@pytest.mark.parametrize("agent", ["dot", "claude-duet"])
async def test_a_curator_closes_what_only_sounds_like_the_owners(dashboard, sqlite_db, asked, agent, text, by_owner):
    qid = await asked(text)
    instance = await _seat("dot", "DOT") if agent == "dot" else None
    async with _open_client() as client:
        if agent == "dot":  # a developer on the same account keeps the wide list of words
            assert (await _as("dot", qid, instance=await _seat("dot", "SintOS"), client=client))["status"] == 409
            assert (await _as("dot", qid, client=client))["status"] == 409
        result = await _as(agent, qid, instance=instance, client=client)
    assert result["ok"] is not by_owner and await _answers(sqlite_db) == ([] if by_owner else [agent])
    async with sqlite_db() as db:
        assert (await db.get(RoomTaskQuestionRow, qid)).status == ("open" if by_owner else "answered")


@pytest.mark.asyncio
@pytest.mark.parametrize("fields", [{"asked_by": "vera"}, {"waiting_decision_owner": "owner"}])
async def test_a_curator_does_not_answer_for_the_owner(dashboard, sqlite_db, asked, fields):
    assert (await _as("claude-duet", await asked(**fields)))["status"] == 409


@pytest.mark.asyncio
async def test_a_personal_card_is_answered_by_duet_and_dot(dashboard, sqlite_db, asked):
    qid = await asked(personal=True)
    assert (await _answer(qid))["status"] == 409
    assert (await _as("dot", qid, instance=await _seat("dot", "SintOS")))["status"] == 409
    assert (await _as("dot", qid, instance=await _seat("dot", "DOT")))["ok"]


@pytest.mark.asyncio
async def test_the_author_does_not_answer_himself(dashboard, sqlite_db):
    mine, other = await _seat("claude", "Worker"), await _seat("claude", "Curator")
    lease = await tasks.claim(room="main", task_id="t", agent="claude", title="Отчёт", lease_seconds=600, instance=mine)
    qid = (await questions.ask(room="main", task_id="t", agent="claude", fencing_token=lease["fencing_token"],
                               question="Какой формат даты?", instance=mine))["qid"]
    async with _open_client() as c:
        for instance in (mine, None):
            result = await _as("claude", qid, instance=instance, client=c)
            assert result["status"] == 409 and "Автор не отвечает" in json.dumps(result, ensure_ascii=False)
        assert (await _tool(c, "GET agents", instance="made-up~handle"))["isError"]
        accepted = await _as("claude", qid, instance=other, client=c)
    assert accepted["ok"] and await _answers(sqlite_db) == ["claude"]


@pytest.mark.asyncio
@pytest.mark.parametrize("seat,counts", [("DOT", True), ("SintOS", False), (None, False)])
async def test_only_the_verified_dot_confirms_the_need_for_the_owner(sqlite_db, asked, monkeypatch, seat, counts):
    """`session` in the call is only a label, everybody on the account of DOT may write it."""
    monkeypatch.setattr(room_tools, "client_of", lambda ctx: "dot")
    monkeypatch.setattr(room_tools, "onboarding", AsyncMock(return_value={}))
    qid = await asked()
    post = room_tools.room_post("Выбрать может только он", None, status="blocked", session="DOT",
                                in_reply_to=pm_engine.request_id(qid, "dot"),
                                instance=await _seat("dot", seat) if seat else None)
    if counts:
        assert (await post)["ok"]
    else:
        with pytest.raises(ToolError, match="instance"):
            await post
    async with sqlite_db() as db:
        found = await db.scalar(select(pm_engine.confirmation()).where(RoomTaskQuestionRow.qid == qid))
    assert (found is not None) is counts


@pytest.fixture
def curator(monkeypatch):
    """A reply in Room, as the named account. DOT has no access to the console."""
    seats = {}

    async def post(qid, body="Доделываем", *, me="dot", seat="DOT", status="done", to=None, **more):
        monkeypatch.setattr(room_tools, "client_of", lambda ctx: me)
        monkeypatch.setattr(room_tools, "onboarding", AsyncMock(return_value={}))
        if seat and (me, seat) not in seats:
            seats[me, seat] = await _seat(me, seat)
        return await room_tools.room_post(body, None, status=status, in_reply_to=to or pm_engine.request_id(qid, me),
                                          instance=seats.get((me, seat)), **more)
    return post


@pytest.mark.asyncio
@pytest.mark.parametrize("me,seat", [("dot", "DOT"), ("claude-duet", None)])
async def test_a_curator_closes_a_question_in_room_and_the_card_can_be_taken(sqlite_db, asked, curator, me, seat):
    qid = await asked("Закрываем карточку или доделываем?")
    async with sqlite_db() as db:
        (await db.get(RoomTaskRow, ("main", "t"))).lease_until = utc_naive_now() - timedelta(minutes=1)
    assert not (await curator(qid, me=me, seat=seat, message_id="mine"))["deduped"]
    assert await _answers(sqlite_db) == [me]
    lease = await tasks.claim(room="main", task_id="t", agent="codex", lease_seconds=600)
    await questions.ack(room="main", task_id="t", qid=qid, agent="codex", fencing_token=lease["fencing_token"])
    assert (await curator(qid, me=me, seat=seat, message_id="mine"))["deduped"]  # a retry changes nothing
    assert await _answers(sqlite_db) == [me]


@pytest.mark.asyncio
@pytest.mark.parametrize("fields,how,why", [
    *(({"text": text}, {}, "status=blocked") for text in OWNERS),
    ({"waiting_decision_owner": "owner"}, {}, "решает только Дима"), ({"asked_by": "vera"}, {}, "решает только Дима"),
    ({"asked_by": "dot"}, {}, "Автор не отвечает"),
    ({"text": "Какой вариант взять, А или Б?", "next_action": "Выдать доступ подрядчику"}, {}, "status=blocked"),
    ({}, {"me": "codex"}, "твоей учётной записи"), ({}, {"me": "codex", "to": "pm-question-1-dot"}, "твоей учётной записи"),
    ({}, {"seat": "SintOS"}, "instance"), ({}, {"seat": None}, "instance"), ({}, {"task_id": "other"}, "просьбу о нём"),
    ({}, {"task_id": "other", "status": "blocked"}, "просьбу о нём"),
    ({}, {"to": "pm-question-1-claude-duet"}, "адресованную твоей"), ({}, {"to": "pm-question-99-dot"}, "просьбу о нём")])
async def test_a_refused_reply_leaves_no_answer_and_no_message(sqlite_db, asked, curator, fields, how, why):
    qid = await asked(**fields)
    with pytest.raises((ToolError, TaskNotFound), match=why):
        await curator(qid, message_id="mine", **how)
    assert await _answers(sqlite_db) == [] and not await messages.already_posted("main", "mine")
    async with sqlite_db() as db:
        assert (await db.get(RoomTaskQuestionRow, qid)).status == "open"


@pytest.mark.asyncio
@pytest.mark.parametrize("how", [
    {"to": "some-message"}, {"to": "some-message", "seat": None}, {"status": "info"}, {"status": "info", "seat": None},
    {"me": "codex", "seat": None}, {"to": "task-q-1", "task_id": "t"},
    {"me": "claude-duet", "seat": None, "to": "some-message", "task_id": "t"}])
async def test_every_other_post_is_only_a_message(sqlite_db, asked, curator, how):
    qid = await asked()
    assert (await curator(qid, **how))["ok"] and await _answers(sqlite_db) == []


@pytest.mark.asyncio
async def test_only_the_question_of_the_request_is_closed(sqlite_db, asked, curator):
    first = await asked("Закрываем карточку или доделываем?")
    async with sqlite_db() as db:
        db.add(RoomTaskQuestionRow(room="main", task_id="t", asked_by="codex", question="Какой формат?", status="open",
                                   asked_at=utc_naive_now()))
    await curator(first)
    async with sqlite_db() as db:
        found = await db.execute(select(RoomTaskQuestionRow.qid, RoomTaskQuestionRow.status))
        assert {qid == first: status for qid, status in found} == {True: "answered", False: "open"}


@pytest.mark.asyncio
async def test_a_closed_question_keeps_its_answer(sqlite_db, asked, curator):
    qid = await asked()
    await curator(qid, "ДД.ММ")
    with pytest.raises(ToolError, match="already answered"):
        await curator(qid, "ММ.ДД", message_id="second")
    with pytest.raises(ToolError, match="already answered"):
        await curator(qid, "ММ.ДД", me="claude-duet", seat=None)
    async with sqlite_db() as db:
        assert list(await db.scalars(select(RoomTaskAnswerRow.text))) == ["ДД.ММ"]
    assert not await messages.already_posted("main", "second")


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["done", "blocked", "info"])
async def test_the_answer_of_a_personal_card_is_not_shown_in_the_common_room(sqlite_db, asked, curator, status):
    """The card is found by the question, not by the call, so its mark still hides the text."""
    qid = await asked(personal=True)
    other = {"task_id": "public"} if status == "info" else {}
    view = (await curator(qid, "Тайный ответ", status=status, **other))["message"]
    assert view["task_id"] == "t"
    assert (await privacy.push_view({**view, "to": None}))["body"] == ""
    assert "Тайный ответ" in str(await messages.history(room="main", limit=50))  # Duet and DOT
    with privacy.reading_as(False):
        assert "Тайный ответ" not in str(await messages.history(room="main", limit=50))
        found, _ = await messages.inbox(agent="codex", room="main", consumer="x", limit=50)
        assert "Тайный ответ" not in str(found)


@pytest.mark.asyncio
async def test_owner_reads_exact_ci_proof_through_existing_message_operation(dashboard, sqlite_db, monkeypatch):
    from office_mail_fake import MAILBOX, REPO, SHA, add_mail
    from vera_shared.db.models_mcp import McpAuditRow
    from vera_shared.db.models_office_mail import OfficeMailItemRow

    monkeypatch.setenv("OFFICE_MAIL_ACCOUNTS", MAILBOX)
    monkeypatch.setenv("OFFICE_MAIL_REPOS", REPO)
    ident = await add_mail(sqlite_db, 11, "private-fixture-id")
    key = f"ci:{REPO}:11:1:{SHA}"
    async with sqlite_db() as db:
        db.add(OfficeMailItemRow(key=key, kind="ci", decision="ignored",
                                 reason="already_resolved", task_ids=["project-card"]))
        db.add(McpAuditRow(client="internal/inbox", tool="mark_read", target_kind="gmail_mark_read",
                           target_id=ident, args={"result": "already_read", "account": MAILBOX}))
    op = "GET inbox/{event_id}/message"
    args = {"path": {"event_id": str(ident)}, "query": {"ci_proof": True, "expected_ci_key": key}}
    async with _open_client() as c:
        catalog = (await _tool(c, op, name="pult_catalog"))["structuredContent"]
        assert {"ci_proof", "expected_ci_key"} <= {p["name"] for p in catalog["parameters"]}
        result = (await _tool(c, op, **args))["structuredContent"]
        assert result["ok"] and result["data"]["event_id"] == ident
        assert result["data"]["journal"][0]["found"] and not result["data"]["journal"][0]["bound_to_event"]
        assert result["data"]["callbacks"] == [{"result": "already_read", "tries": 1}]
        assert "private-fixture-id" not in str(result) and MAILBOX not in str(result)
        assert (await _tool(c, op, token=ROOM_CLAUDE, **args))["isError"]


@pytest.mark.asyncio
async def test_dot_dismisses_one_inbox_wait_through_signed_pult(dashboard, sqlite_db):
    from dashboard.console.studio_team import state
    from test_inbox_dispatch import add
    from test_inbox_undecided import message
    from vera_shared.inbox import event_repo

    await add(sqlite_db, *message(1, "reply_needed"))
    async with _open_client() as client:
        caller = {"token": CODEX_TOKEN + "h", "hub": "dot"}
        feed = await _tool(client, "GET inbox", query={"waiting": True, "cards": False}, **caller)
        item = feed["structuredContent"]["data"]["items"][0]
        operation = "POST inbox/{event_id}/dismiss-reply"
        args = {"path": {"event_id": 1}, "body": {"revision": item["reply_revision"]}}
        result = await _tool(client, operation, **args, **caller)
        assert result["structuredContent"]["data"] == {"dismissed": True}
        stale = await _tool(client, operation, **args, **caller)
        assert stale["structuredContent"]["status"] == 409
    receipt = await state.find(event_repo.RECEIPT, "1")
    assert receipt["reply_dismissal"]["by"] == "dot"
