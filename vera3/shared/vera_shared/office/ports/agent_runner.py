"""Порт AgentRunner: общий контракт запуска агента для Веры и SIM (две реализации).

Контракт запуска и результата, не общий scope: агент получает только свои коннекторы
и задания из agent_def; персона SIM не наследует чужих доступов.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal, Protocol, runtime_checkable

RunStatus = Literal["ok", "invalid_output", "quota_wait", "failed"]


@dataclass(frozen=True)
class AgentDef:
    agent_def_id: str
    version: int
    model: str
    connectors: tuple[str, ...]
    persona: str | None = None


@dataclass(frozen=True)
class Assignment:
    assignment_id: str
    agent_def_id: str
    prompt: str
    output_schema: dict[str, Any]
    priority: Literal["interactive", "batch"] = "batch"
    deadline_s: int = 600


@dataclass(frozen=True)
class RunResult:
    status: RunStatus
    output: dict[str, Any] | None
    model: str | None
    details: dict[str, Any] = field(default_factory=dict)


@runtime_checkable
class AgentRunner(Protocol):
    """status=ok только при output, прошедшем output_schema задания."""

    async def run(self, agent_def: AgentDef, assignment: Assignment,
                  payload: dict[str, Any]) -> RunResult: ...


class AgentRunnerStub:
    async def run(self, agent_def: AgentDef, assignment: Assignment,
                  payload: dict[str, Any]) -> RunResult:
        raise NotImplementedError("Vera and SIM runners land in E9 (P9)")
