"""The model PM chose for the card reaches the run of a Broker executor, or the journal says why not."""
from __future__ import annotations

from unittest.mock import AsyncMock

import httpx
import pytest
from office_broker_fake import FakeBroker
from sqlalchemy import select
from test_office_broker_executor import (  # noqa: F401 - env is a fixture
    MODEL,
    PRINCIPAL,
    _offered,
    _ready,
    env,
)
from test_office_broker_recovery import (
    _crash,
    _grant,
    _next_executor,
    _offer_to_new,
    _reopen,
    _task,
)
from test_office_broker_resume import OTHER, _other
from vera_shared.db.models_console import ConsoleStudioItemRow
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow
from vera_shared.office import batch_quota, pm_executor_profiles
from vera_shared.office.executors import broker_model
from vera_shared.office.executors.broker_config import parse_workers
from vera_shared.office.executors.broker_http import HttpBrokerJobs
from vera_shared.office.executors.broker_port import BrokerRefused
from vera_shared.office.executors.broker_run_state import ModelPick

pytestmark = pytest.mark.asyncio
CATALOG = ("codex-sub/gpt-6-astra", "codex-sub/gpt-6.2-astra", "claude-sub/claude-opus-5-5",
           "claude-sub/claude-opus-5-6", "claude-sub/claude-sonnet-5-6")
OPUS = "claude-opus-5-6"


@pytest.fixture
def chosen(sqlite_db, monkeypatch):
    """PM has prepared card t1 with these models, the preferred one first.

    Every executor passes the rule of the brief (pm_model_fit.judge): its declared model is of the strongest class
    and the Broker has confirmed its quota. What the run launches is the subject here, the rule: test_pm_model_routing."""
    import office_e4_synthetic
    import test_office_broker_executor as kit

    async def profiles(db, _now, **_):
        return {i.instance_id: (i.principal, i.label, OPUS) for i in await db.scalars(select(RoomLeaseInstanceRow))}

    async def share_left(s, instance_id, card):
        return 50.0

    monkeypatch.setattr(batch_quota, "share_left", share_left)

    def choose(*models):
        async def open_task(db, task_id):
            await office_e4_synthetic.open_task(db, task_id)
            async with db() as s:
                (await s.get(RoomTaskRow, ("main", task_id))).created_by = "office_dashboard"
                s.add(ConsoleStudioItemRow(kind="office_pm", id=task_id, body={
                    "models": list(models), "access_required": False}))
        monkeypatch.setattr(kit, "open_task", open_task)
        monkeypatch.setattr(pm_executor_profiles, "profiles", profiles)
    return choose


async def _launch(db, broker):
    ex = await _ready(db, broker)
    await _offered(db, ex)
    async with db() as s:
        task = await s.get(RoomTaskRow, ("main", "t1"))
        marks = [e.data["broker_run"] for e in await s.scalars(select(RoomTaskEventRow).where(
            RoomTaskEventRow.kind == "progress").order_by(RoomTaskEventRow.id))
            if "broker_run" in (e.data or {})]
    return ex, task, marks


async def test_the_choice_of_pm_is_launched(sqlite_db, env, chosen):  # noqa: F811
    chosen("opus", "astra")
    broker = FakeBroker()
    broker.catalog = CATALOG
    _, task, marks = await _launch(sqlite_db, broker)
    assert [r.model for r in broker.submitted] == [OPUS]  # the newest of the family
    assert task.last_progress_text == f"broker: прогон 101 поставлен (agent:claude). PM выбрал opus, запущена {OPUS}"
    assert [m["state"] for m in marks] == ["submitting", "started"]
    assert all(m["model"] == {"launched": OPUS, "chosen": "opus", "why": None} for m in marks)


async def test_a_complex_task_takes_the_second_model_of_pm(sqlite_db, env, chosen):  # noqa: F811
    """broker-claude runs claude-sonnet-5-5, PM chose (astra, opus): astra is of the Codex subscription."""
    chosen("astra", "opus")
    broker = FakeBroker()
    broker.catalog = CATALOG
    _, task, marks = await _launch(sqlite_db, broker)
    why = "вторая модель PM (opus), потому что astra работает по другой подписке"
    assert [r.model for r in broker.submitted] == [OPUS] and task.lease_holder == PRINCIPAL
    assert task.last_progress_text == f"broker: прогон 101 поставлен (agent:claude). PM выбрал astra, запущена {OPUS}: {why}"
    assert all(m["model"] == {"launched": OPUS, "chosen": "astra", "why": why} for m in marks)


@pytest.mark.parametrize(("models", "catalog", "why"), [
    (("astra", "terra"), CATALOG, "astra работает по другой подписке; terra сейчас недоступна в каталоге Брокера"),
    (("astra", "opus"), CATALOG[:2],
     "astra работает по другой подписке; opus сейчас недоступна в каталоге Брокера"),
    (("haiku", "terra"), CATALOG,
     "haiku сейчас недоступна в каталоге Брокера; terra сейчас недоступна в каталоге Брокера"),
    (("opus", "astra"), None, "каталог моделей Брокера не ответил"),
    (("astra", "opus"), None, "каталог моделей Брокера не ответил")])
async def test_the_executor_keeps_its_model_and_says_why(sqlite_db, env, chosen, models, catalog, why):  # noqa: F811
    chosen(*models)
    broker = FakeBroker()
    broker.catalog = catalog
    _, task, _ = await _launch(sqlite_db, broker)
    assert [r.model for r in broker.submitted] == [MODEL] and task.lease_holder == PRINCIPAL
    assert task.last_progress_text.endswith(f"PM выбрал {models[0]}, запущена {MODEL}: {why}")


FULL = (*CATALOG, "codex-sub/gpt-6.1-terra", "claude-sub/claude-haiku-5-5", "claude-sub/claude-haiku-5-0")
CODEX = "broker-codex=codex:gpt-6.1-sol@acc-2"
CLAUDE = f"{PRINCIPAL}=claude:{MODEL}@acc-main"
SECOND = "вторая модель PM ({}), потому что {} работает по другой подписке"


@pytest.mark.parametrize(("worker", "models", "launched", "why"), [
    (CLAUDE, ("astra", "opus"), OPUS, SECOND.format("opus", "astra")),
    (CLAUDE, ("sonnet", "sol"), MODEL, None),
    (CLAUDE, ("terra", "haiku"), "claude-haiku-5-5", SECOND.format("haiku", "terra")),
    (CODEX, ("astra", "opus"), "gpt-6.2-astra", None),
    (CODEX, ("sonnet", "sol"), "gpt-6.1-sol", SECOND.format("sol", "sonnet")),
    (CODEX, ("terra", "haiku"), "gpt-6.1-terra", None),
    (CODEX, ("opus", "astra"), "gpt-6.2-astra", SECOND.format("astra", "opus"))])
async def test_each_class_of_pm_on_each_executor(monkeypatch, worker, models, launched, why):
    async def _chosen(room, task_id):
        return models

    monkeypatch.setattr(broker_model, "_chosen", _chosen)
    (w,) = parse_workers(worker)
    broker = FakeBroker()
    broker.catalog = FULL
    assert await broker_model.pick_model(w, broker, "main", "t1") == ModelPick(launched, models[0], why)


@pytest.mark.parametrize("catalog", [None, (), FULL])
async def test_without_a_choice_of_pm_the_model_of_the_settings_runs(monkeypatch, catalog):
    async def _chosen(room, task_id):
        return ()

    monkeypatch.setattr(broker_model, "_chosen", _chosen)
    for worker, model in ((CLAUDE, MODEL), (CODEX, "gpt-6.1-sol")):
        (w,) = parse_workers(worker)
        broker = FakeBroker()
        broker.catalog = catalog
        pick = await broker_model.pick_model(w, broker, "main", "t1")
        assert (pick, pick.note) == (ModelPick(model), "")


async def test_its_own_family_needs_no_catalog(sqlite_db, env, chosen):  # noqa: F811
    chosen("sonnet", "sol")
    broker = FakeBroker()
    broker.catalog = None
    _, task, _ = await _launch(sqlite_db, broker)
    assert broker.submitted[0].model == MODEL
    assert task.last_progress_text.endswith(f"PM выбрал sonnet, запущена {MODEL}")


async def test_a_card_without_a_choice_works_as_before(sqlite_db, env):  # noqa: F811
    broker = FakeBroker()
    broker.catalog = None
    _, task, _ = await _launch(sqlite_db, broker)
    assert broker.submitted[0].model == MODEL
    assert task.last_progress_text == "broker: прогон 101 поставлен (agent:claude)"


async def test_a_model_the_broker_forbids_does_not_return_the_card(sqlite_db, env, chosen):  # noqa: F811
    chosen("opus", "astra")
    broker = FakeBroker()
    broker.catalog, broker.forbidden_models = CATALOG, {OPUS}
    ex, task, marks = await _launch(sqlite_db, broker)
    assert [r.model for r in broker.submitted] == [MODEL] and ex.runs
    assert task.last_progress_text.endswith("Брокер не разрешил исполнителю выбранную модель")
    assert [m["model"]["launched"] for m in marks] == [OPUS, MODEL, MODEL]


async def test_a_repeated_submission_keeps_the_model(sqlite_db, env, chosen):  # noqa: F811
    """The answer was lost, the catalog has changed since. The same key must bring the same run."""
    chosen("opus", "astra")
    broker = FakeBroker()
    broker.catalog, broker.lose_answer = CATALOG, True
    _, task, _ = await _launch(sqlite_db, broker)
    assert task.status == "in_progress"
    broker.catalog, broker.lose_answer = (), False
    run = (await _next_executor(sqlite_db, broker)).runs[("main", "t1")]
    assert (run.run_id, run.pick.launched) == (101, OPUS) and [r.model for r in broker.submitted] == [OPUS]


async def _taken_by_other(db, broker):
    from office_e4_synthetic import router
    from vera_shared.office.dispatch import live

    await _crash(db)
    await _reopen(db)
    other = await _other(broker)
    assert await live.offer_due(router(), "main", "t1") == 1
    await other.tick()
    return other


@pytest.mark.parametrize(("models", "launched"), [
    (("opus", "astra"), "gpt-6.2-astra"), (("astra", "opus"), "gpt-6.2-astra"),
    (("sonnet", "sol"), "gpt-6.1-sol"), (("opus", "haiku"), "gpt-6.1-sol")])
async def test_another_executor_chooses_the_model_again(
        sqlite_db, env, chosen, monkeypatch, models, launched):  # noqa: F811
    """The request of broker-claude has not reached the Broker, broker-codex takes the card."""
    monkeypatch.setenv("OFFICE_EXECUTOR_TIERS", f"{PRINCIPAL}:primary,{OTHER}:primary")
    chosen(*models)
    broker = FakeBroker()
    broker.catalog, broker.refuse_submit = CATALOG, "unavailable"
    ex = await _ready(sqlite_db, broker)
    await _grant(PRINCIPAL, OTHER)
    await _offered(sqlite_db, ex)
    assert (await _task(sqlite_db)).status == "in_progress" and not broker.submitted
    broker.refuse_submit, broker.forbidden_models = None, {MODEL, OPUS}  # not for the Codex profile
    other = await _taken_by_other(sqlite_db, broker)
    task = await _task(sqlite_db)
    assert [r.model for r in broker.submitted] == [launched], task.note
    assert (task.lease_holder, other.runs[("main", "t1")].run_id) == (OTHER, 101)


async def test_a_card_back_at_the_first_executor_drops_the_model_of_the_second(
        sqlite_db, env, chosen, monkeypatch):  # noqa: F811
    """broker-claude, broker-codex, broker-claude: neither of the first two requests has reached the Broker."""
    monkeypatch.setenv("OFFICE_EXECUTOR_TIERS", f"{PRINCIPAL}:primary,{OTHER}:primary")
    chosen("astra", "opus")
    broker = FakeBroker()
    broker.catalog, broker.refuse_submit = CATALOG, "unavailable"
    ex = await _ready(sqlite_db, broker)
    await _grant(PRINCIPAL, OTHER)
    await _offered(sqlite_db, ex)
    await _taken_by_other(sqlite_db, broker)
    assert (await _task(sqlite_db)).status == "in_progress" and not broker.submitted
    broker.refuse_submit, broker.forbidden_models = None, {"gpt-6.2-astra"}  # not for the Claude profile
    ex = await _next_executor(sqlite_db, broker)
    task = await _task(sqlite_db)
    assert [r.model for r in broker.submitted] == [OPUS], task.note  # its own pick, not gpt-6.2-astra
    assert (task.lease_holder, ex.runs[("main", "t1")].run_id) == (PRINCIPAL, 101)


async def test_a_card_back_at_the_first_executor_finds_its_live_run(
        sqlite_db, env, chosen, monkeypatch):  # noqa: F811
    """No Astra. Return to the original executor without issuing a foreign Opus request."""
    monkeypatch.setenv("OFFICE_EXECUTOR_TIERS", f"{PRINCIPAL}:primary,{OTHER}:primary")
    chosen("opus", "astra")
    broker = FakeBroker()
    broker.catalog, broker.lose_answer = CATALOG, True
    ex = await _ready(sqlite_db, broker)
    await _grant(PRINCIPAL, OTHER)
    await _offered(sqlite_db, ex)
    broker.catalog, broker.lose_answer = (), False
    broker.submit = AsyncMock(wraps=broker.submit)
    await _taken_by_other(sqlite_db, broker)
    broker.submit.assert_not_awaited()
    assert (await _task(sqlite_db)).status == "open" and len(broker.submitted) == 1
    await _crash(sqlite_db)
    ex = await _offer_to_new(sqlite_db, broker)
    task = await _task(sqlite_db)
    assert (task.lease_holder, [r.model for r in broker.submitted]) == (PRINCIPAL, [OPUS]), task.note
    run = ex.runs[("main", "t1")]
    assert (run.run_id, run.pick.launched) == (101, OPUS)


async def test_only_working_subscription_models_are_read_from_the_catalog():
    rows = [{"id": "codex-sub/gpt-6.2-astra", "billing_type": "subscription", "available": True},
            {"id": "codex-sub/gpt-6-astra", "billing_type": "subscription", "available": False},
            {"id": "codex-sub/gpt-6.3-astra", "billing_type": "subscription", "available": True, "offered": False},
            {"id": "codex-sub/gpt-6.2-sol", "billing_type": "subscription", "available": True, "offered": None},
            {"id": "openai/gpt-6.2-astra", "billing_type": "api"}, "x"]
    replies = [{"data": rows}, {"data": None}]
    client = HttpBrokerJobs("http://broker.test", "k", transport=httpx.MockTransport(
        lambda _: httpx.Response(200, json=replies.pop(0))))
    assert await client.models() == ("codex-sub/gpt-6.2-astra", "codex-sub/gpt-6.2-sol")
    with pytest.raises(BrokerRefused):
        await client.models()
