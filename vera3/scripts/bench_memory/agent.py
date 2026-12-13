"""Отвечающий агент: Haiku и только инструменты чтения памяти Веры, без прочего контекста."""
from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import Any, Protocol

from bench_memory.pricing import call_cost_usd

DEFAULT_TOOLS = ("search", "get_event", "entity_find", "entity_context", "recent_events",
                 "timeline", "graph_neighbours", "event_participants", "co_occurrence")
SYSTEM_PROMPT = ("Ответь на вопрос, используя эту память (инструменты Веры). "
                 "Ссылайся на id событий, на которых основан ответ.")
FINAL_NUDGE = "Лимит вызовов инструментов исчерпан. Ответь по тому, что уже найдено."
MAX_TOKENS = 16_000


class ToolCaller(Protocol):
    async def call(self, name: str, arguments: dict[str, Any]) -> tuple[str, bool]: ...


@dataclass
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    calls: int = 0
    cost_usd: float = 0.0

    def add(self, usage: Any) -> None:
        self.input_tokens += usage.input_tokens
        self.output_tokens += usage.output_tokens
        self.calls += 1
        self.cost_usd += call_cost_usd(usage.input_tokens, usage.output_tokens)


@dataclass
class AgentRun:
    answer: str
    latency_s: float
    tool_calls: list[dict[str, Any]]
    usage: Usage
    hit_limit: bool
    seen_ids: set[int] = field(default_factory=set)


def anthropic_tools(mcp_tools: list[dict[str, Any]], allowed: tuple[str, ...]) -> list[dict]:
    by_name = {t["name"]: t for t in mcp_tools}
    missing = [n for n in allowed if n not in by_name]
    if missing:
        raise ValueError(f"MCP server has no tools {missing}")
    return [{"name": n, "description": by_name[n].get("description") or n,
             "input_schema": by_name[n].get("inputSchema") or {"type": "object"}}
            for n in allowed]


def event_ids(text: str) -> set[int]:
    return {int(m) for m in re.findall(r'"(?:event_id|id)":\s*(\d+)', text)}


def _text(content: list[Any]) -> str:
    return "\n".join(b.text for b in content if b.type == "text").strip()


class AnswerAgent:
    def __init__(self, client: Any, tools: list[dict], mcp: ToolCaller, *, model: str,
                 max_tool_rounds: int, max_tool_chars: int) -> None:
        self._client = client
        self._tools = tools
        self._mcp = mcp
        self._model = model
        self._max_rounds = max_tool_rounds
        self._max_chars = max_tool_chars

    async def _create(self, messages: list[dict], usage: Usage, final: bool) -> Any:
        extra = {"tool_choice": {"type": "none"}} if final else {}
        resp = await self._client.messages.create(
            model=self._model, max_tokens=MAX_TOKENS, system=SYSTEM_PROMPT,
            tools=self._tools, messages=messages, **extra)
        usage.add(resp.usage)
        return resp

    async def _run_tool(self, block: Any, run: AgentRun) -> dict[str, Any]:
        started = time.monotonic()
        try:
            text, is_error = await self._mcp.call(block.name, dict(block.input))
        except Exception as e:  # noqa: BLE001 — сбой инструмента агент видит как is_error, как в реальном клиенте
            text, is_error = f"{type(e).__name__}: {e}", True
        run.seen_ids |= event_ids(text)
        run.tool_calls.append({"tool": block.name, "args": block.input, "error": is_error,
                               "chars": len(text), "ms": round((time.monotonic() - started) * 1000)})
        if len(text) > self._max_chars:
            text = text[: self._max_chars] + "\n…[обрезано]"
        return {"type": "tool_result", "tool_use_id": block.id, "content": text,
                **({"is_error": True} if is_error else {})}

    async def answer(self, question: str) -> AgentRun:
        started = time.monotonic()
        run = AgentRun("", 0.0, [], Usage(), hit_limit=False)
        messages: list[dict] = [{"role": "user", "content": question}]
        resp = await self._create(messages, run.usage, final=False)
        rounds = 0
        while resp.stop_reason in ("tool_use", "pause_turn"):
            messages.append({"role": "assistant", "content": resp.content})
            if resp.stop_reason == "pause_turn":
                resp = await self._create(messages, run.usage, final=False)
                continue
            results = [await self._run_tool(b, run) for b in resp.content if b.type == "tool_use"]
            rounds += 1
            final = rounds >= self._max_rounds
            if final:
                run.hit_limit = True
                results.append({"type": "text", "text": FINAL_NUDGE})
            messages.append({"role": "user", "content": results})
            resp = await self._create(messages, run.usage, final=final)
        run.answer = _text(resp.content) or f"[нет текста, stop_reason={resp.stop_reason}]"
        run.latency_s = round(time.monotonic() - started, 2)
        return run
