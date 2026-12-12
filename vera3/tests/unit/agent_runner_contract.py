"""Общий контрактный набор порта AgentRunner (E9, версия набора `e9-2`).

Один набор на обе реализации — Вера (muai) и SIM. Файл переносится в SIM ДОСЛОВНО, кроме
строки с меткой `port-import` (у SIM свои типы порта той же формы); расхождение видно по
SUITE_VERSION и по `suite_digest()` (sha256 без этой строки и пустых строк: порядок импортов у
репозиториев разный) — оба в docs/office-agents.md.
Набор не знает бэкенда модели: каждая реализация даёт `make_runner(scripted)`, где её
фейковый бэкенд (ModelGateway у Веры, LlmPort у SIM) записывает вызов в `scripted.calls`
и отвечает по `scripted.reply`.
"""
from __future__ import annotations

import hashlib
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import pytest
from vera_shared.office.ports import agent_runner as port  # port-import

SUITE_VERSION = "e9-2"

ReplyKind = Literal["json", "text", "quota", "fail", "hang"]


@dataclass(frozen=True)
class Reply:
    kind: ReplyKind
    value: Any = None


@dataclass(frozen=True)
class ModelCall:
    """priority/deadline_s — None, если бэкенд реализации их не принимает (SIM LlmPort)."""
    model: str
    priority: str | None
    deadline_s: int | None
    json_schema: dict[str, Any] | None
    messages: tuple[dict[str, str], ...]


@dataclass
class ScriptedModel:
    reply: Reply
    calls: list[ModelCall] = field(default_factory=list)


MakeRunner = Callable[[ScriptedModel], port.AgentRunner]
#: Возможность реализации, объявленная в `runner.capabilities`: полосы брокера.
LANES = "lanes"

SCHEMA = {"type": "object", "required": ["kind", "score"],
          "properties": {"kind": {"type": "string"}, "score": {"type": "integer"}}}
AGENT = port.AgentDef(agent_def_id="triage", version=3, model="codex-sub", connectors=("vera",),
                 persona="Ты разбираешь задачи Офиса.")
JOB = port.Assignment(assignment_id="classify", agent_def_id="triage",
                 prompt="Определи вид задачи.", output_schema=SCHEMA,
                 priority="batch", deadline_s=60)
URGENT = port.Assignment(assignment_id="urgent", agent_def_id="triage", prompt="Срочно.",
                    output_schema=SCHEMA, priority="interactive", deadline_s=60)
SHORT = port.Assignment(assignment_id="short", agent_def_id="triage", prompt="Быстро.",
                   output_schema=SCHEMA, deadline_s=1)
PAYLOAD = {"title": "Почини выкат SIM"}


async def ok_output_passes_schema(make: MakeRunner) -> None:
    model = ScriptedModel(Reply("json", {"kind": "bug", "score": 2}))
    res = await make(model).run(AGENT, JOB, PAYLOAD)
    assert (res.status, res.output) == ("ok", {"kind": "bug", "score": 2})
    assert res.model


async def missing_required_field_is_invalid_output(make: MakeRunner) -> None:
    res = await make(ScriptedModel(Reply("json", {"kind": "bug"}))).run(AGENT, JOB, PAYLOAD)
    assert (res.status, res.output) == ("invalid_output", None)


async def wrong_field_type_is_invalid_output(make: MakeRunner) -> None:
    res = await make(ScriptedModel(Reply("json", {"kind": "bug", "score": "high"}))).run(
        AGENT, JOB, PAYLOAD)
    assert (res.status, res.output) == ("invalid_output", None)


async def non_json_text_is_invalid_output(make: MakeRunner) -> None:
    res = await make(ScriptedModel(Reply("text", "это баг"))).run(AGENT, JOB, PAYLOAD)
    assert (res.status, res.output) == ("invalid_output", None)


async def json_text_is_parsed(make: MakeRunner) -> None:
    res = await make(ScriptedModel(Reply("text", '{"kind": "ops", "score": 1}'))).run(
        AGENT, JOB, PAYLOAD)
    assert (res.status, res.output) == ("ok", {"kind": "ops", "score": 1})


async def quota_is_quota_wait_without_fallback(make: MakeRunner) -> None:
    model = ScriptedModel(Reply("quota"))
    res = await make(model).run(AGENT, JOB, PAYLOAD)
    assert (res.status, res.output) == ("quota_wait", None)
    assert [c.model for c in model.calls] == [AGENT.model]


async def failure_is_failed(make: MakeRunner) -> None:
    res = await make(ScriptedModel(Reply("fail"))).run(AGENT, JOB, PAYLOAD)
    assert (res.status, res.output) == ("failed", None)


async def call_carries_agent_model_and_assignment_terms(make: MakeRunner) -> None:
    model = ScriptedModel(Reply("json", {"kind": "bug", "score": 2}))
    await make(model).run(AGENT, JOB, PAYLOAD)
    [call] = model.calls
    assert call.model == "codex-sub" and call.json_schema == SCHEMA
    assert call.priority in (None, "batch") and call.deadline_s in (None, 60)


async def prompt_is_minimal(make: MakeRunner) -> None:
    """Персона + задание + вход и ничего сверх (решение Димы: без запретительных блоков)."""
    model = ScriptedModel(Reply("json", {"kind": "bug", "score": 2}))
    await make(model).run(AGENT, JOB, PAYLOAD)
    [call] = model.calls
    text = "\n".join(m["content"] for m in call.messages)
    assert len(call.messages) <= 2
    for part in (AGENT.persona, JOB.prompt, PAYLOAD["title"]):
        assert part in text
    bare = port.AgentDef(agent_def_id="triage", version=1, model="codex-sub", connectors=())
    model.calls.clear()
    await make(model).run(bare, JOB, PAYLOAD)
    assert "None" not in "\n".join(m["content"] for m in model.calls[0].messages)


async def foreign_assignment_is_refused_before_any_call(make: MakeRunner) -> None:
    model = ScriptedModel(Reply("json", {"kind": "bug", "score": 2}))
    other = port.Assignment(assignment_id="steal", agent_def_id="sim-marina", prompt="x",
                       output_schema=SCHEMA)
    with pytest.raises(ValueError):
        await make(model).run(AGENT, other, PAYLOAD)
    assert model.calls == []


async def fenced_json_is_parsed(make: MakeRunner) -> None:
    """Обе реализации читают ответ одинаково: ограждения ``` и слова вокруг объекта."""
    text = 'Вот:\n```json\n{"kind": "ops", "score": 3}\n```'
    res = await make(ScriptedModel(Reply("text", text))).run(AGENT, JOB, PAYLOAD)
    assert (res.status, res.output) == ("ok", {"kind": "ops", "score": 3})


async def interactive_needs_declared_lanes(make: MakeRunner) -> None:
    """Неподдерживаемый режим выключен явно: без полос interactive не выдаётся за batch."""
    model = ScriptedModel(Reply("json", {"kind": "bug", "score": 2}))
    runner = make(model)
    res = await runner.run(AGENT, URGENT, PAYLOAD)
    if LANES in getattr(runner, "capabilities", frozenset()):
        assert res.status == "ok" and model.calls[0].priority == "interactive"
    else:
        assert (res.status, res.details.get("reason")) == ("failed", "unsupported_priority")
        assert model.calls == []


async def deadline_is_enforced_by_the_runner(make: MakeRunner) -> None:
    res = await make(ScriptedModel(Reply("hang"))).run(AGENT, SHORT, PAYLOAD)
    assert (res.status, res.output, res.details.get("reason")) == ("failed", None, "deadline")


CASES: tuple[Callable[[MakeRunner], Awaitable[None]], ...] = (
    ok_output_passes_schema, missing_required_field_is_invalid_output,
    wrong_field_type_is_invalid_output, non_json_text_is_invalid_output, json_text_is_parsed,
    quota_is_quota_wait_without_fallback, failure_is_failed,
    call_carries_agent_model_and_assignment_terms, prompt_is_minimal,
    foreign_assignment_is_refused_before_any_call, fenced_json_is_parsed,
    interactive_needs_declared_lanes, deadline_is_enforced_by_the_runner,
)


def suite_digest() -> str:
    lines = Path(__file__).read_text(encoding="utf-8").splitlines()
    mark = "# port" + "-import"
    body = "\n".join(ln for ln in lines if ln.strip() and mark not in ln)
    return hashlib.sha256(body.encode("utf-8")).hexdigest()
