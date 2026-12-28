"""Vera as a ReAct-style agent loop.

Provider-agnostic (we don't use OpenAI native tool_use because not every
provider in our pool supports it identically). Each step the LLM must
emit STRICT JSON:

  {"thought": "...", "action": "tool", "name": "...", "params": {...}}
or
  {"thought": "...", "action": "answer", "text": "..."}

Loop until 'answer', max_steps or the request deadline: the tail of the deadline
is kept for one answer-only step. Telemetry logged per step.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from dataclasses import dataclass, field
from functools import partial
from time import monotonic
from typing import Any

from vera_shared.hub.connector_reads import Observation, read_context
from vera_shared.llm.client import LLMCallFailed, chat_async
from vera_shared.llm.prompt_json import prompt_json
from vera_shared.llm.redact_boundary import MaskedText, masked_json
from vera_shared.llm.templates_search import TEMPLATES
from vera_shared.memory.model import memory_chat
from vera_shared.redact_view import redact_tree
from vera_shared.search_client import SEARCH_DEADLINE_S
from vera_shared.timeutil import utc_naive_now

from brain_search.agent_tools import (
    BUILTIN_SPECS,
    TELEGRAM_TOOLS_URL,
    ToolDescriptor,
    execute_tool,
    load_remote_tool_specs,
)
from brain_search.evidence import evidence_excerpt
from brain_search.prompt_messages import data_tag, masked, owner_message, system_message
from brain_search.query_parse import TZ_OFFSET_H

log = logging.getLogger(__name__)

# Потолок на ОДИН шаг агента — иначе зависший брокер-вызов вешает /search навсегда.
AGENT_STEP_TIMEOUT_S = float(os.environ.get("AGENT_STEP_TIMEOUT_S", "90"))
#: Хвост общего срока на ответ по уже собранному.
FINAL_ANSWER_RESERVE_S = 25.0

_LATE_STEP = "LLM не ответил вовремя (агентный шаг превысил таймаут)."
_OUT_OF_TIME = ("\n\nВремя на поиск вышло, инструменты больше недоступны: ответь по уже "
                "собранному, только action='answer'.")

@dataclass
class AgentTrace:
    steps: list[dict[str, Any]] = field(default_factory=list)
    answer: str = ""
    final_step: int = 0
    cost_usd: float = 0.0
    provider_last: str | None = None


# ─── Loop ─────────────────────────────────────────────────────────────────────


async def collect_tools() -> list[ToolDescriptor]:
    tools = list(BUILTIN_SPECS)
    tools.extend(await load_remote_tool_specs(TELEGRAM_TOOLS_URL))
    return tools


def _render_tools(tools: list[ToolDescriptor]) -> str:
    out = []
    for t in tools:
        out.append(f"### {t.name}\n{t.description}\nparams_schema: "
                   f"{prompt_json(t.params_schema)}")
    return "\n\n".join(out)


SYSTEM_PROMPT = TEMPLATES["agent-loop"] + "\n"


def _observation_text(name: str, obs: Any) -> str:
    """Send complete, attributable search cards within the observation budget."""
    obs = redact_tree(obs)  # маска до любых вырезок ниже
    if name == "search_events" and isinstance(obs, dict) and isinstance(obs.get("events"), list):
        events = obs["events"]
        obs_src = obs
        selected: list[dict[str, Any]] = []
        for event in events[:3]:
            if not isinstance(event, dict):
                continue
            # Only these fields are needed to attribute the quoted excerpt.
            # Bound each field before serializing; never cut serialized JSON.
            card = {
                "event_id": event.get("event_id"),
                "source": str(event.get("source") or "")[:40],
                "preview": evidence_excerpt(event.get("preview"), 650),
                "occurred_at": str(event.get("occurred_at") or "")[:32],
                "author_role": str(event.get("author_role") or "")[:30],
                "author_label": str(event.get("author_label") or "")[:120],
                "direction": str(event.get("direction") or "")[:20],
                "chat_title": str(event.get("chat_title") or "")[:120],
            }
            url = event.get("source_url")
            card["source_url"] = url if isinstance(url, str) and len(url) <= 300 else None
            candidate = {"found": obs.get("found"), "events": selected + [card],
                         "omitted_events": len(events) - len(selected) - 1}
            if len(prompt_json(candidate)) > 3000:
                break
            selected.append(card)
        obs = {"found": obs.get("found"), "events": selected,
               "omitted_events": len(events) - len(selected)}
        if obs_note := str(obs_src.get("identifier_note") or "")[:400]:
            obs["identifier_note"] = obs_note
        return prompt_json(obs)
    rendered = prompt_json(obs)
    return evidence_excerpt(rendered, 3000)


async def run_agent(
    *,
    user_query: str,
    initial_context: str,
    self_context: str,
    history_block: str,
    notes: str = "",
    max_steps: int = 6,
    allow_connectors: bool = True,
    memory_only: bool = False,
    timeout_s: float = SEARCH_DEADLINE_S,
) -> AgentTrace:
    """`memory_only` — модель только по очереди памяти, её отказ уходит вызывающему.
    `timeout_s` — остаток общего срока запроса. `history_block` — данные (в блоке),
    `notes` — указания кода синтеза (после блока)."""
    ends_at = monotonic() + timeout_s
    ask = memory_chat if memory_only else partial(chat_async, capability="chat:smart")
    evidence = await read_context("tool:vera:agent-loop", user_query) if allow_connectors else Observation()
    # A connector observation may only lead to an answer, never to another tool or memory write.
    if evidence.text:
        max_steps = 1
    tools = [] if evidence.text else await collect_tools()
    tools_block = _render_tools(tools)
    tools_by_name = {t.name: t for t in tools}

    trace = AgentTrace(cost_usd=evidence.cost)
    transcript: list[dict[str, str]] = []
    search_results: dict[str, int] = {}
    tool_number = 0

    # Одинаково на всех шагах: шаблон, правило о данных, инструменты, конфигурация, время.
    system = system_message(
        SYSTEM_PROMPT,
        f"### Доступные инструменты:\n{tools_block}",
        f"### Твоя конфигурация:\n{self_context}",
        f"Текущее время: {utc_naive_now().isoformat()}Z, местный часовой пояс UTC{TZ_OFFSET_H:+d}.",
    )
    tag = data_tag()
    found = (f"{masked(history_block)}"
             f"### Начальный контекст из БД событий (top-K FTS):\n{masked(initial_context)}\n\n"
             f"{masked(evidence.context())}")
    ask_json = (("Используй только action='answer'. " if evidence.text else "")
                + "Верни СТРОГО JSON для текущего шага. Только JSON, без префиксов.")

    step = 0
    out_of_time = final = False
    while not final and (step < max_steps or out_of_time):
        left = ends_at - monotonic()
        final = out_of_time or left <= FINAL_ANSWER_RESERVE_S
        # обычный шаг не заходит в хвост, отложенный на последний ответ
        timeout = max(left, 0.0) if final else min(AGENT_STEP_TIMEOUT_S, left - FINAL_ANSWER_RESERVE_S)
        step += 1
        # Свои шаги и наблюдения — тоже данные: в конце того же блока, префикс не меняется.
        data, tail = found, notes.strip() + "\n\n" + ask_json
        if transcript:
            data += "\n\n### История твоих шагов и наблюдений:\n"
            for t in transcript:
                data += f"\n{t['role']}: {masked(t['content'])}\n"
            tail += (
                "\nСледующий шаг — снова СТРОГО ОДИН JSON. Если уже знаешь "
                "ответ — action='answer'."
            )
        if final:
            tail += _OUT_OF_TIME

        try:
            raw, meta = await asyncio.wait_for(ask(
                messages=[system, owner_message(user_query, MaskedText(data), tag, tail)],
                response_format={"type": "json_object"},
                max_tokens=1200,
                temperature=0.2,
                workflow="agent_loop", agent="agent-loop", no_shell=bool(evidence.text),
            ), timeout=timeout)
            trace.provider_last = meta.get("provider")
            trace.cost_usd += float(meta.get("cost_usd") or 0)
        except asyncio.TimeoutError:
            if not final and timeout < AGENT_STEP_TIMEOUT_S:
                out_of_time = True
                step -= 1
                continue
            if memory_only:
                raise
            trace.answer = _LATE_STEP
            return trace
        except LLMCallFailed as e:
            if memory_only:
                raise
            trace.answer = f"LLM недоступен ({e})."
            return trace

        raw = raw.strip()
        if raw.startswith("```"):
            raw = re.sub(r"^```(?:json)?\n?", "", raw)
            raw = re.sub(r"\n?```$", "", raw)

        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            m = re.search(r"\{.*\}", raw, re.DOTALL)
            if not m:
                trace.steps.append({"step": step, "raw": raw, "error": "no JSON"})
                continue
            try:
                parsed = json.loads(m.group(0))
            except json.JSONDecodeError:
                trace.steps.append({"step": step, "raw": raw, "error": "invalid JSON"})
                continue

        if not isinstance(parsed, dict):
            trace.steps.append({"step": step, "raw": raw, "error": "not an object"})
            continue

        action = parsed.get("action")
        if action == "answer":
            text = parsed.get("text")
            trace.answer = (text.strip() if isinstance(text, str) else "") or "(пусто)"
            trace.final_step = step
            trace.steps.append({"step": step, **parsed})
            return trace

        if evidence.text:
            trace.answer = "Не удалось получить ответ по данным коннектора."
            return trace
        if final:
            break

        if action == "tool":
            name = parsed.get("name", "")
            params = parsed.get("params", {}) or {}
            tool = tools_by_name.get(name)
            if tool is None:
                obs = {"error": f"unknown tool: {name}",
                       "available": list(tools_by_name.keys())}
            else:
                try:
                    obs = await asyncio.wait_for(
                        execute_tool(tool, params),
                        max(ends_at - monotonic() - FINAL_ANSWER_RESERVE_S, 0.0))
                except asyncio.TimeoutError:
                    obs = {"error": "tool did not finish in time"}
                    out_of_time = True

            trace.steps.append({"step": step, **parsed, "observation": obs})
            transcript.append({"role": "assistant",
                                "content": masked_json(parsed)[:2000]})
            tool_number += 1
            result = _observation_text(name, obs)
            # Compare only the visible excerpt, after masking and attribution. Always run the tool.
            if tool and tool.invoker == "builtin:search_events" and isinstance(obs, dict) and obs.get("events"):
                first = search_results.setdefault(result, tool_number)
                if first != tool_number:
                    reference = f"показанная часть совпадает с результатом инструмента №{first} выше"
                    if len(reference) < len(result):
                        result = reference
            transcript.append({"role": "tool", "content": f"{name} → {result}"})
            continue

        # Unknown action — record and continue
        trace.steps.append({"step": step, "raw": parsed, "error": "no action"})
        transcript.append({"role": "assistant",
                            "content": masked_json(parsed)[:1000]})

    if not trace.answer and (final or out_of_time):
        trace.answer = _LATE_STEP
    # Out of steps
    if not trace.answer:
        trace.answer = (
            "Я попробовала несколько подходов, но не пришла к точному ответу за "
            f"{max_steps} шагов. Попробуй уточнить вопрос."
        )
    return trace
