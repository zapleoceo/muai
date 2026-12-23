"""Контрактные наборы портов Офиса v2 (E0). Один набор на порт, против каждого адаптера.

Сейчас в списках только заглушки: на них набор обязан падать (strict xfail с
NotImplementedError). Новый адаптер добавляется в список без xfail и считается
подключённым, когда проходит весь набор (docs/office-ports.md).
"""
from __future__ import annotations

from dataclasses import fields

import pytest
from vera_shared.office import ports
from vera_shared.office.ports.agent_runner import AgentDef, AgentRunnerStub, Assignment
from vera_shared.office.ports.executor import (
    LONG_POLL_MAX_S,
    ExecutorStub,
    Hello,
    NotAllowed,
    OfferLost,
)
from vera_shared.office.ports.model_gateway import (
    Completed,
    Completion,
    Failed,
    ModelGatewayStub,
    QuotaWait,
)
from vera_shared.office.ports.notifier import Notice, NotifierStub
from vera_shared.office.ports.task_source import TaskSourceStub, TaskSubmission

STUB = pytest.mark.xfail(raises=NotImplementedError, strict=True,
                         reason="E0: only a stub implements this port")


def adapters(stub: type) -> list:
    return [pytest.param(stub, marks=STUB, id="stub")]


HELLO = Hello(runtime="claude-code", machine="acer", account="main",
              projects_available=("Vera",), max_parallel=1)


def test_contract_version_and_ports_are_frozen():
    assert ports.CONTRACT_VERSION == "e0-2"
    assert [f.name for f in fields(HELLO)] == [
        "runtime", "machine", "account", "projects_available", "max_parallel", "resume",
        "client_info"]
    assert LONG_POLL_MAX_S == 85
    for stub, port in ((TaskSourceStub, ports.TaskSource), (ExecutorStub, ports.Executor),
                       (ModelGatewayStub, ports.ModelGateway),
                       (AgentRunnerStub, ports.AgentRunner), (NotifierStub, ports.Notifier)):
        assert isinstance(stub(), port)


@pytest.mark.asyncio
@pytest.mark.parametrize("make", adapters(TaskSourceStub))
async def test_task_source_is_idempotent_per_client_task_id(make):
    src = make()
    sub = TaskSubmission(client_task_id="c-1", title="t", body="b",
                         origin={"kind": "test"}, trust_class="agent")
    first = await src.submit("veranda", sub)
    again = await src.submit("veranda", sub)
    assert (again.task_id, again.created, first.created) == (first.task_id, False, True)


async def _ready(ex, principal: str = "claude"):
    """Регистрация + успешная серверная проба: единственный путь в ready."""
    me = await ex.office_hello(principal, HELLO)
    assert me.status == "enrolling" and me.epoch == 1
    assert me.executor_id == me.instance.split("~", 1)[0]
    got = await ex.office_wait(principal, me.instance, None, timeout_s=1)
    assert got.status == "enrolling" and got.offers == () and len(got.probes) == 1
    probe = got.probes[0]
    verdict = await ex.office_probe_result(principal, me.instance, probe.probe_id,
                                           probe.challenge)
    assert verdict.passed and verdict.status == "ready" and verdict.ready_until
    return me


@pytest.mark.asyncio
@pytest.mark.parametrize("make", adapters(ExecutorStub))
async def test_probe_is_not_a_task_and_only_a_passed_probe_makes_ready(make):
    ex = make()
    me = await ex.office_hello("claude", HELLO)
    with pytest.raises(NotAllowed):
        await ex.office_state("claude", me.instance, "ready", "ok", None)  # type: ignore[arg-type]
    probe = (await ex.office_wait("claude", me.instance, None, timeout_s=1)).probes[0]
    with pytest.raises(OfferLost):  # проба не принимается как офер и не даёт аренды
        await ex.office_accept("claude", me.instance, probe.probe_id, 1)
    failed = await ex.office_probe_result("claude", me.instance, probe.probe_id, "wrong")
    assert not failed.passed and failed.status == "enrolling"
    assert (await ex.office_wait("claude", me.instance, None, timeout_s=1)).offers == ()


@pytest.mark.asyncio
@pytest.mark.parametrize("make", adapters(ExecutorStub))
async def test_wait_and_state_never_revive_disabled_or_expired(make):
    ex = make()
    me = await _ready(ex)
    assert await ex.office_state("claude", me.instance, "sleeping", "ok", None) == "sleeping"
    got = await ex.office_wait("claude", me.instance, None, timeout_s=1)
    assert got.status != "ready" and got.offers == ()  # ready возвращает только новая проба
    with pytest.raises(ValueError):
        await ex.office_wait("claude", me.instance, None, timeout_s=LONG_POLL_MAX_S + 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("make", adapters(ExecutorStub))
async def test_accept_is_one_cas_with_epoch_and_live_lease_checks(make):
    ex = make()
    a, b = await _ready(ex), await _ready(ex)
    offer = (await ex.office_wait("claude", a.instance, None, timeout_s=1)).offers[0]
    won = await ex.office_accept("claude", a.instance, offer.offer_id, offer.offer_epoch)
    assert won.instance_id == a.executor_id and won.fencing_token >= 1
    replay = await ex.office_accept("claude", a.instance, offer.offer_id, offer.offer_epoch)
    assert replay == won  # потерянный ACK: та же аренда, без второго захвата
    with pytest.raises(OfferLost):
        await ex.office_accept("claude", b.instance, offer.offer_id, offer.offer_epoch)
    with pytest.raises(OfferLost):  # устаревшая эпоха оферов задачи
        await ex.office_accept("claude", a.instance, offer.offer_id, offer.offer_epoch - 1)
    await ex.office_decline("claude", b.instance, offer.offer_id, offer.offer_epoch, "busy")


@pytest.mark.asyncio
@pytest.mark.parametrize("make", adapters(ModelGatewayStub))
async def test_model_gateway_never_falls_back_to_paid(make):
    gw = make()
    assert all(m.subscription for m in await gw.catalog())
    res = await gw.complete("codex-sub", Completion(
        request={"messages": [{"role": "user", "content": "ping"}]},
        priority="interactive", deadline_s=60, label="office-triage"))
    assert isinstance(res, Completed | QuotaWait | Failed)
    assert isinstance(await gw.quota(), dict)


def _vera_runner():
    """E9: первая живая реализация AgentRunner (полный набор — test_agent_runner_vera.py)."""
    from agent_runner_contract import Reply, ScriptedModel
    from test_agent_runner_vera import make_vera
    return make_vera(ScriptedModel(Reply("json", {"kind": "triage"})))


@pytest.mark.asyncio
@pytest.mark.parametrize("make", [*adapters(AgentRunnerStub),
                                  pytest.param(_vera_runner, id="vera")])
async def test_agent_runner_returns_schema_valid_output(make, sqlite_db):
    runner = make()
    agent = AgentDef(agent_def_id="triage", version=1, model="codex-sub", connectors=())
    job = Assignment(assignment_id="a1", agent_def_id="triage", prompt="classify",
                     output_schema={"type": "object", "required": ["kind"]})
    res = await runner.run(agent, job, {"text": "x"})
    assert res.status != "ok" or "kind" in (res.output or {})


@pytest.mark.asyncio
@pytest.mark.parametrize("make", adapters(NotifierStub))
async def test_notifier_replays_receipt_for_same_key(make):
    n = make()
    note = Notice(recipient="owner", kind="status", task_ref=None, text="hi",
                  idempotency_key="k1")
    first = await n.notify(note)
    assert await n.notify(note) == first
