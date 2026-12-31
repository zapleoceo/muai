"""Pick a real tool for a text assignment. No model-supplied URLs, commands or credentials."""
from __future__ import annotations

import asyncio
import json
import logging
import os
from datetime import UTC, datetime

import httpx
from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy.exc import SQLAlchemyError
from vera_shared import outgoing_editor
from vera_shared.hub.connector_reads import read_context
from vera_shared.llm.agent_registry import TEMPLATES
from vera_shared.llm.broker_client import chat_async_via_broker
from vera_shared.llm.broker_errors import BrokerCallFailed
from vera_shared.llm.employee_roles import ROLES, role_for_tool
from vera_shared.outgoing_format import link_parts
from vera_shared.redact_view import redact_view
from vera_shared.search_client import SEARCH_TIMEOUT_S
from vera_shared.text_limits import MAX_TEXT_CHARS
from vera_shared.voice_help.quick_route import QUICK_DECLINE

from dashboard.console.studio_team import state

log = logging.getLogger(__name__)
_TOOLS = {
    "draft": "Составить черновик, сократить или отредактировать переданный текст без отправки.",
    "translate": "Перевести переданный текст на другой язык.",
    "search-quick": "Ответить на короткий справочный вопрос без доступа к памяти.",
    "search": "Найти факты в памяти Веры по смыслу и дать ответ по источникам.",
    "agent-loop": "Сопоставить несколько источников памяти в несколько шагов.",
}
_KIND = "employee_choices"
WAIT_S = 115
_SEARCH_URL = os.environ.get("SEARCH_URL", "http://brain-search:8000")
_INTERNAL_SECRET = os.environ.get("INTERNAL_SECRET", "")


class Assignment(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, strict=True)
    role: str = "auto"
    read_only: bool = False
    tool: str | None = None
    task: str = Field(min_length=1, max_length=MAX_TEXT_CHARS)

    @model_validator(mode="after")
    def validate_role(self) -> Assignment:
        if self.read_only:
            if self.role not in ROLES or (self.tool is not None and role_for_tool(self.tool) != self.role):
                raise ValueError("Выберите должность и её инструмент.")
        elif self.tool is not None or self.role not in {"auto", "translator", "investigator", "secretary"}:
            raise ValueError("Выберите сотрудника для текстового поручения.")
        return self


async def _generate(tool: str, content: str) -> str:
    if tool in {"draft", "translate"}:
        content += (await read_context("tool:vera:" + tool, content)).context()
    answer, _ = await chat_async_via_broker(
        agent=tool, workflow="office.tool-choice" if tool == "choose-tool" else "office." + tool,
        messages=[{"role": "system", "content": TEMPLATES[tool]}, {"role": "user", "content": content}],
        interactive=True, no_shell=True, poll_deadline_s=30, redact_input=True,
    )
    return answer.strip()


async def _choose(job: Assignment) -> tuple[str, str]:
    tools = {k: v for k, v in _TOOLS.items() if job.role == "auto" or role_for_tool(k) == job.role}
    if not tools:
        raise HTTPException(422, "У сотрудника нет инструмента для этого типа поручений.")
    if len(tools) == 1:
        return next(iter(tools)), "Для этой должности доступен один инструмент обработки текста."
    reply = await _generate("choose-tool", json.dumps(
        {"role": job.role, "tools": tools, "task": job.task}, ensure_ascii=False))
    choice = json.loads(reply)
    if not isinstance(choice, dict) or not isinstance(choice.get("tool"), str) or choice["tool"] not in tools:
        raise ValueError
    tool = choice["tool"]
    reason = choice.get("reason")
    if not isinstance(reason, str) or not reason.strip():
        raise ValueError
    return tool, redact_view(" ".join(reason.split()))[:180]


async def _execute(tool: str, task: str) -> str:
    if tool in {"draft", "translate"}:
        return await _generate(tool, task)
    async with httpx.AsyncClient(timeout=SEARCH_TIMEOUT_S) as client:
        result = await client.post(f"{_SEARCH_URL}/search", headers={"X-Internal-Secret": _INTERNAL_SECRET},
                                   json={"q": task, "use_agent": tool == "agent-loop", "quick": tool == "search-quick"})
        result.raise_for_status()
    answer = result.json().get("answer")
    if not isinstance(answer, str) or QUICK_DECLINE in answer:
        raise HTTPException(422, "Быстрого ответа нет. Уточните запрос или выберите поиск по памяти.")
    return answer.strip()


async def _remember(tool: str, ok: bool) -> None:
    # Retain only the tool's purpose. The model's wording may contain names or private content.
    try:
        async with state.atomic():
            old = await state.find(_KIND, "recent") or {}
            count = old.get("n", 0) + 1
            row = {"id": f"choice:{count}", "at": datetime.now(UTC).isoformat(),
                   "agent": tool, "success": ok, "role": role_for_tool(tool), "reason": _TOOLS[tool]}
            await state.put(_KIND, "recent", {"n": count, "choices": [row, *old.get("choices", [])[:23]]})
    except SQLAlchemyError as exc:  # the journal of choices must not cost the paid answer
        log.warning("Choice is not recorded: %s", type(exc).__name__)


async def recent_choices(since: datetime) -> list[dict]:
    rows = await state.find(_KIND, "recent") or {}
    return [row for row in rows.get("choices", []) if datetime.fromisoformat(row["at"]) >= since]


async def assign_employee(job: Assignment) -> dict:
    try:
        async with asyncio.timeout(WAIT_S) as limit:
            if job.read_only:
                subject = "tool:vera:" + job.tool if job.tool else "role:vera:" + job.role
                observation = await read_context(subject, job.task)
                if not observation.text:
                    raise HTTPException(422, "Нет результата чтения. Проверьте доступ к источнику и уточните запрос.")
                return {"role": job.role, "tool": job.tool or "Чтение",
                        "reason": "Источник · " + observation.name, "result": observation.text}
            tool, reason = await _choose(job)
            ok = False
            try:
                result = outgoing_editor.prepare(
                    redact_view(await _execute(tool, job.task)), channel="dashboard", audience="owner",
                    purpose="draft" if tool == "draft" else "reply", markup="markdown", locked=tool == "translate",
                )
                if not result:
                    raise ValueError
                parts = link_parts(result) if tool != "translate" and "](" in result else None
                ok = True
            finally:
                await _remember(tool, ok)
            return {"tool": tool, "role": role_for_tool(tool), "reason": reason, "result": result,
                    "result_parts": parts}
    except (httpx.HTTPError, TimeoutError, BrokerCallFailed, ValueError, AttributeError) as exc:
        if limit.expired():
            raise HTTPException(503, f"Сотрудник не ответил за {WAIT_S} секунд. "
                                     "Сократите поручение или поручите ещё раз.") from exc
        raise HTTPException(503, "Не удалось получить проверяемый результат от инструмента.") from exc
