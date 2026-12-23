"""Реализация порта AgentRunner для Веры: задание → ModelGateway (брокер) → ответ по схеме.

Промт минимальный (решение Димы #8616): персона агента + текст задания + вход. Никаких
запретительных блоков — политика живёт в ограничителях сервера (office/policy).
Возможности объявлены явно (`capabilities`): у Веры есть полосы брокера (`lanes`), поэтому
interactive-задание идёт в интерактивную полосу. Дедлайн задания держит сам раннер.
"""
from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field, replace
from typing import Any

from vera_shared.inbox.policy import load_policy
from vera_shared.office.agents.output import parse_output, schema_errors
from vera_shared.office.ports.agent_runner import AgentDef, Assignment, RunResult
from vera_shared.office.ports.model_gateway import Completed, Completion, ModelGateway, QuotaWait

LANES = "lanes"


def build_messages(agent_def: AgentDef, assignment: Assignment,
                   payload: dict[str, Any]) -> list[dict[str, str]]:
    messages = [{"role": "system", "content": agent_def.persona}] if agent_def.persona else []
    body = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    messages.append({"role": "user", "content": f"{assignment.prompt}\n\n{body}"})
    return messages


def check_scope(agent_def: AgentDef, assignment: Assignment) -> None:
    """Задание чужого агента не запускается под этим определением (scope не общий)."""
    if assignment.agent_def_id != agent_def.agent_def_id:
        raise ValueError(f"assignment {assignment.assignment_id} belongs to "
                         f"{assignment.agent_def_id}, not {agent_def.agent_def_id}")


def read_answer(raw: Any, schema: dict[str, Any], model: str,
                details: dict[str, Any]) -> RunResult:
    output = parse_output(raw)
    if output is None:
        return RunResult("invalid_output", None, model,
                         {**details, "errors": ["answer is not a JSON object"]})
    if errors := schema_errors(output, schema):
        return RunResult("invalid_output", None, model, {**details, "errors": errors})
    return RunResult("ok", output, model, details)


@dataclass(frozen=True)
class VeraAgentRunner:
    gateway: ModelGateway
    capabilities: frozenset[str] = field(default=frozenset({LANES}))

    async def run(self, agent_def: AgentDef, assignment: Assignment,
                  payload: dict[str, Any]) -> RunResult:
        check_scope(agent_def, assignment)
        project = payload.get("project", "vera")
        scope = await load_policy(project if isinstance(project, str) else None, agent_def.agent_def_id)
        if not scope.allowed:
            return RunResult("failed", None, agent_def.model, {"reason": "unknown_project"})
        agent_def = replace(agent_def, persona="\n".join(filter(None, (agent_def.persona, scope.prompt))))
        call = self.gateway.complete(agent_def.model, Completion(
            request={"messages": build_messages(agent_def, assignment, payload)},
            priority=assignment.priority, deadline_s=assignment.deadline_s,
            json_schema=assignment.output_schema,
            label=f"agent:{agent_def.agent_def_id}:{assignment.assignment_id}"))
        try:
            res = await asyncio.wait_for(call, timeout=assignment.deadline_s)
        except TimeoutError:
            return RunResult("failed", None, agent_def.model,
                             {"reason": "deadline", "retryable": True})
        if isinstance(res, QuotaWait):
            return RunResult("quota_wait", None, agent_def.model,
                             {"reason": res.reason,
                              "retry_at": res.retry_at.isoformat() if res.retry_at else None})
        if not isinstance(res, Completed):
            return RunResult("failed", None, agent_def.model,
                             {"reason": res.reason, "retryable": res.retryable})
        return read_answer(res.output, assignment.output_schema, res.model,
                           {"job_id": res.job_id, "rules": scope.receipt})
