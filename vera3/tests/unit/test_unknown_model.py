"""A client that does not know its model enters with exactly `unknown`. It gets the work, but no complex cards."""
from types import SimpleNamespace

import pytest
from dashboard.console import agents_screen, executor_passports, office_pm
from dashboard.console.registrations import registrations
from office_pm_helpers import listening
from sqlalchemy import select
from test_inbox_dispatch import add
from test_open_pool import _join
from test_pm_complexity import SONNET
from test_short_tools import office  # noqa: F401
from vera_mcp import room_enrollment
from vera_mcp.auth import CLIENT_SCOPE_KEY, OAUTH_CLIENT_SCOPE_KEY, BearerAuthMiddleware
from vera_shared import telegram_duet as duet
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_office_registry import OfficeExecutorRow as Reg
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow as Instance
from vera_shared.office import fitness, pm_models
from vera_shared.office.agent_names import shown_model, stated_model
from vera_shared.room import task_queue, tasks
from vera_shared.room.lease_instances import (
    OAUTH_CLIENT_KEY,
    SESSION_KEY,
    RegistrationConflict,
)
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
WORDS = "модель неизвестна"


def _ctx(principal="dot", client=None):
    scope = {CLIENT_SCOPE_KEY: principal, **({OAUTH_CLIENT_SCOPE_KEY: client} if client else {})}
    return SimpleNamespace(request_context=SimpleNamespace(request=SimpleNamespace(scope=scope)))


async def _register(principal="dot", client=None, **kw):
    return await room_enrollment.room_executor_register(_ctx(principal, client), **{"model": "unknown", **kw})


async def _card(sqlite_db, key, complexity, project="Vera"):
    row = RoomTaskRow(room="main", task_id=key, title="Проверка", created_by="office_dashboard", project=project,
                      responsible="Server_Dispatcher", auto_pickup=True)
    pm = Item(kind="office_pm", id=key, body={"title": "Проверка", "goal": "Проверка", "project": project,
                                              "access_required": True, "complexity": complexity,
                                              "models": list(pm_models.CLASSES[complexity])})
    await add(sqlite_db, row, pm)


async def _next(session, joined):
    return await task_queue.next_task(room="main", agent="dot", project=None, session=session, account=None,
                                      instance=joined["instance"], lease_seconds=120)


async def test_hello_with_an_unknown_model_leads_to_work_and_is_shown_as_unknown(office, sqlite_db):  # noqa: F811
    await _card(sqlite_db, "hard", "complex")
    await _card(sqlite_db, "usual", "standard")
    async with office() as o:
        entered = await o.call("codex", "hello", model="unknown", client_version="unknown", session="Visit")
        assert entered["ok"] and entered["next"]
        report = await o.call("codex", "room_executor_report", instance=entered["instance"], work=[])
        assert report["pm_briefing"]["model"] == "unknown"
        taken = await o.call("codex", "task_next", instance=entered["instance"])
        assert "usual" in str(taken) and "hard" not in str(taken)
    async with sqlite_db() as db:
        [inst], [reg] = list(await db.scalars(select(Instance))), list(await db.scalars(select(Reg)))
        assert (inst.client_info["executor_model"], inst.client_info["client_version"]) == ("unknown", "unknown")
        assert reg.model["declared"] == "unknown" and OAUTH_CLIENT_KEY not in inst.client_info
        [row] = await registrations(db, utc_naive_now())
        assert row.configured_model == WORDS and "model" in agents_screen.missing_passport(row)
        shown = executor_passports._view(inst.principal, inst.label, "Visit", inst.client_info, reg)
        assert shown.model == WORDS


@pytest.mark.parametrize("model", ["Unknown", "UNKNOWN", "unknown model", "not known", "neizvestno", "gpt", "", "6.1", "модель 6"])
async def test_any_other_text_without_a_version_is_refused_and_the_refusal_names_the_way(office, sqlite_db, model):  # noqa: F811
    async with office() as o:
        for tool in ("hello", "room_executor_register"):
            text = await o.refused("codex", tool, model=model, session="Visit")
            assert "model:" in text and "ровно unknown" in text
        text = await o.refused("codex", "hello", model="gpt-6.1", client_version="latest", session="Visit")
        assert "client_version:" in text and "ровно unknown" in text
    async with sqlite_db() as db:
        assert not list(await db.scalars(select(Instance)))


async def test_an_unknown_model_does_not_open_a_name_of_another_session(sqlite_db):
    first = await _register(session="DOT", model="gpt-6.1", client_version="1.2.3")
    with pytest.raises(RegistrationConflict):
        await _register(session="dot", client="client-1")
    async with sqlite_db() as db:
        [inst] = list(await db.scalars(select(Instance)))
        assert (inst.instance_id, inst.epoch, inst.client_info["executor_model"]) == (first["instance_id"], 1, "gpt-6.1")
        assert OAUTH_CLIENT_KEY not in inst.client_info


async def test_a_new_entry_replaces_the_earlier_model_with_unknown(sqlite_db):
    first = await _register(session="DOT", model="gpt-6.1", client_version="1.2.3", client="client-1")
    await _register(session="DOT", resume=first["instance"])
    async with sqlite_db() as db:
        info = (await db.get(Instance, first["instance_id"])).client_info
    assert info == {"executor_model": "unknown", SESSION_KEY: "DOT"}


async def test_oauth_client_is_recorded_only_from_the_issuer(sqlite_db):
    seen = {}

    async def app(scope, receive, send):
        seen.update(scope)

    async def grant(token):
        return SimpleNamespace(subject="dot", client_id="client-1", resource=f"{duet.OAUTH_ORIGIN}/mcp")

    scope = {"type": "http", "path": "/mcp", "headers": [(b"authorization", b"Bearer synthetic")]}
    await BearerAuthMiddleware(app, SimpleNamespace(load_access_token=grant))(scope, None, None)
    assert (seen[CLIENT_SCOPE_KEY], seen[OAUTH_CLIENT_SCOPE_KEY]) == ("dot", "client-1")
    joined = await room_enrollment.room_executor_register(
        SimpleNamespace(request_context=SimpleNamespace(request=SimpleNamespace(scope=seen))), model="unknown")
    async with sqlite_db() as db:
        assert (await db.get(Instance, joined["instance_id"])).client_info[OAUTH_CLIENT_KEY] == "client-1"


@pytest.mark.parametrize(("model", "complexity", "given"), [
    ("unknown", "complex", False), ("unknown", "standard", True), ("unknown", "simple", True), (SONNET, "complex", True)])
async def test_queue_and_offers_keep_complex_cards_from_an_unknown_model(sqlite_db, model, complexity, given):
    joined = await _register(session="Visit", model=model)
    await _card(sqlite_db, "work", complexity)
    async with sqlite_db() as db:
        row, now = await db.get(RoomTaskRow, ("main", "work")), utc_naive_now()
        assert bool(await pm_models.eligible(db, row, now, (joined["instance_id"],))) is given
        # The passport of the same entry changes nothing. An exact model in it does.
        db.add(Reg(executor_id=joined["instance_id"], principal="dot", epoch=1, model={"declared": model},
                   status="instance_only", last_seen_at=now, runtime="Room MCP", machine="acer"))
        await db.commit()
        assert bool(await fitness.withheld(db, row, joined["instance_id"])) is not given
    assert bool(await _next("Visit", joined)) is given


async def test_a_complex_card_named_by_its_id_is_given_with_a_warning(sqlite_db):
    joined = await _register(session="Visit")
    await _card(sqlite_db, "work", "complex")
    taken = await tasks.claim(room="main", task_id="work", agent="dot", session="Visit", instance=joined["instance"],
                              lease_seconds=120)
    assert taken["lease_holder"] == "dot" and "точную модель" in str(taken)


@pytest.mark.parametrize(("complexity", "found"), [("complex", False), ("standard", True)])
async def test_a_new_brief_does_not_choose_an_unknown_model_for_complex_work(sqlite_db, complexity, found):
    joined = await _join(sqlite_db, "dot", "DOT")
    async with sqlite_db() as db:
        inst = await db.get(Instance, joined["instance_id"])
        inst.client_info = {**inst.client_info, "executor_model": "unknown"}
        listening(inst, utc_naive_now())
        await db.commit()
        live = {"id": "vera-inbox-1", "project": "Vera", "title": "Проверка", "goal": "Проверка", "complexity": complexity}
        assert bool(await office_pm.executor(db, live)) is found
        if not found:
            assert "точную модель" in office_pm.waiting_reason(live)


async def test_an_exact_model_wins_and_nothing_is_guessed():
    assert stated_model("unknown", SONNET) == SONNET and stated_model(None, "unknown") == "unknown"
    assert stated_model(None, "") is None and shown_model("unknown") == WORDS and shown_model(None) is None
