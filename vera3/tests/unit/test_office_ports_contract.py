"""Контрактные наборы портов Офиса v2 (E0). Один набор на порт, против каждого адаптера.

Сейчас в списках только заглушки: на них набор обязан падать (strict xfail с
NotImplementedError). Новый адаптер добавляется в список без xfail и считается
подключённым, когда проходит весь набор (docs/office-ports.md).
"""
from __future__ import annotations

from dataclasses import fields
from datetime import timedelta

import pytest
from vera_shared.office import ports
from vera_shared.office.ports.agent_runner import AgentDef, AgentRunnerStub, Assignment
from vera_shared.office.ports.executor import (
    LONG_POLL_MAX_S,
    ExecutorStub,
    Hello,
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
from vera_shared.timeutil import utc_naive_now

STUB = pytest.mark.xfail(raises=NotImplementedError, strict=True,
                         reason="E0: only a stub implements this port")


def adapters(stub: type) -> list:
    return [pytest.param(stub, marks=STUB, id="stub")]


HELLO = Hello(runtime="claude-code", machine="acer", account="main",
              projects_available=("Vera",), max_parallel=1)


def test_contract_version_and_ports_are_frozen():
    assert ports.CONTRACT_VERSION == "e0-1"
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


@pytest.mark.asyncio
@pytest.mark.parametrize("make", adapters(ExecutorStub))
async def test_executor_enrolls_then_exactly_one_accept_wins(make):
    ex = make()
    a = await ex.office_hello("claude", HELLO)
    b = await ex.office_hello("claude", HELLO)
    assert a.status == "enrolling" and a.executor_id != b.executor_id
    assert a.executor_id == a.instance.split("~", 1)[0] and a.epoch == 1
    got = await ex.office_wait("claude", a.instance, None, timeout_s=1)
    assert got.ready_ttl_s > 0 and got.cursor
    offer = got.offers[0]
    accepted = await ex.office_accept("claude", a.instance, offer.offer_id, offer.offer_epoch)
    assert accepted.instance_id == a.executor_id and accepted.fencing_token >= 1
    with pytest.raises(OfferLost):
        await ex.office_accept("claude", b.instance, offer.offer_id, offer.offer_epoch)


@pytest.mark.asyncio
@pytest.mark.parametrize("make", adapters(ExecutorStub))
async def test_executor_long_poll_is_bounded(make):
    ex = make()
    a = await ex.office_hello("claude", HELLO)
    with pytest.raises(ValueError):
        await ex.office_wait("claude", a.instance, None, timeout_s=LONG_POLL_MAX_S + 1)
    await ex.office_state("claude", a.instance, "quota", "exhausted",
                          utc_naive_now() + timedelta(hours=1))
    await ex.office_decline("claude", a.instance, "missing", 1, "quota")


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


@pytest.mark.asyncio
@pytest.mark.parametrize("make", adapters(AgentRunnerStub))
async def test_agent_runner_returns_schema_valid_output(make):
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
