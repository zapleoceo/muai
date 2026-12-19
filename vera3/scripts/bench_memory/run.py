"""Бенчмарк памяти «агент без контекста»: прогон тест-набора, оценка, сводка (только чтение).

    pip install anthropic httpx
    export ANTHROPIC_API_KEY=... VERA_MCP_TOKEN=...      # только из окружения
    PYTHONPATH=vera3/shared:vera3/scripts python -m bench_memory.run \\
        /путь/вне/репо/vera-memory-testset.md --out /путь/вне/репо/bench.jsonl

Повторный запуск с тем же --out пропускает уже оценённые номера вопросов.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import re
import sys
from pathlib import Path
from typing import Any

import httpx

from bench_memory.agent import DEFAULT_TOOLS, AnswerAgent, anthropic_tools
from bench_memory.judge import judge
from bench_memory.mcp_http import McpSession
from bench_memory.report import load_rows, render, summarize
from bench_memory.testset import Question, parse_testset, select

log = logging.getLogger("bench_memory")
DEFAULT_MCP_URL = "https://dima.veranda.my/mcp"
MODEL = "claude-haiku-5-5"


def gold_text(event_json: str) -> str:
    ev = json.loads(event_json)
    head = f"[{ev.get('source')}/{ev.get('category')} {ev.get('occurred_at')}]"
    return "\n".join(p for p in (head, ev.get("content_text"), ev.get("transcript_text")) if p)


def build_row(q: Question, run: Any, verdict: Any, model: str, judge_model: str) -> dict:
    return {
        "num": q.num, "gold_id": q.gold_id, "kind": q.kind, "question": q.text,
        "answer": run.answer, "label": verdict.label, "reason": verdict.reason,
        "latency_s": run.latency_s, "tool_calls": run.tool_calls, "hit_limit": run.hit_limit,
        "gold_seen": q.gold_id in run.seen_ids,
        "gold_cited": re.search(rf"\b{q.gold_id}\b", run.answer) is not None,
        "usage": {"agent_in": run.usage.input_tokens, "agent_out": run.usage.output_tokens,
                  "agent_calls": run.usage.calls, "agent_cost_usd": run.usage.cost_usd,
                  "judge_in": verdict.input_tokens, "judge_out": verdict.output_tokens,
                  "judge_cost_usd": verdict.cost_usd},
        "model": model, "judge_model": judge_model,
    }


class Bench:
    def __init__(self, args: argparse.Namespace, mcp: McpSession, client: Any,
                 agent: AnswerAgent) -> None:
        self._args = args
        self._mcp = mcp
        self._client = client
        self._agent = agent
        self._gold: dict[int, asyncio.Task[str]] = {}
        self._write_lock = asyncio.Lock()
        self._sem = asyncio.Semaphore(args.concurrency)

    async def _fetch_gold(self, event_id: int) -> str:
        text, is_error = await self._mcp.call("get_event", {"event_id": event_id,
                                                            "max_chars": self._args.gold_chars})
        if is_error:
            raise LookupError(f"gold event {event_id}: {text[:200]}")
        return gold_text(text)

    def gold(self, event_id: int) -> asyncio.Task[str]:
        if event_id not in self._gold:
            self._gold[event_id] = asyncio.create_task(self._fetch_gold(event_id))
        return self._gold[event_id]

    async def one(self, q: Question) -> bool:
        async with self._sem:
            try:
                run = await self._agent.answer(q.text)
                verdict = await judge(self._client, self._args.judge_model, q.text, run.answer,
                                      q.gold_id, await self.gold(q.gold_id))
            except Exception:  # noqa: BLE001 — один вопрос не валит прогон; без строки он перезапустится при resume
                log.exception("question %d failed", q.num)
                return False
            row = build_row(q, run, verdict, self._args.model, self._args.judge_model)
            async with self._write_lock:
                with self._args.out.open("a", encoding="utf-8") as f:
                    f.write(json.dumps(row, ensure_ascii=False) + "\n")
            print(f"#{q.num} {verdict.label} {run.latency_s}s tools={len(run.tool_calls)} "
                  f"— {verdict.reason}", flush=True)
            return True


def _client() -> Any:
    from anthropic import AsyncAnthropic
    # SDK сам повторяет 429/5xx с учётом retry-after; 8 попыток переживают минутный лимит.
    return AsyncAnthropic(max_retries=8)


async def main(args: argparse.Namespace) -> int:
    done = {r["num"] for r in load_rows(args.out)}
    if args.summary_only:
        print(render(summarize(load_rows(args.out))))
        return 0
    token = os.environ.get("VERA_MCP_TOKEN", "")
    if not token:
        print("нужен VERA_MCP_TOKEN в окружении", file=sys.stderr)
        return 2
    questions = select(parse_testset(args.testset.read_text(encoding="utf-8")),
                       args.only, args.limit)
    todo = [q for q in questions if q.num not in done]
    print(f"вопросов {len(questions)}, уже оценено {len(questions) - len(todo)}, "
          f"осталось {len(todo)}", flush=True)
    async with httpx.AsyncClient(timeout=120.0) as http:
        mcp = McpSession(os.environ.get("VERA_MCP_URL", DEFAULT_MCP_URL), token, http)
        tools = anthropic_tools(await mcp.list_tools(), args.tools)
        client = _client()
        agent = AnswerAgent(client, tools, mcp, model=args.model,
                            max_tool_rounds=args.max_tool_rounds,
                            max_tool_chars=args.max_tool_chars)
        bench = Bench(args, mcp, client, agent)
        ok = await asyncio.gather(*(bench.one(q) for q in todo))
    summary = summarize(load_rows(args.out))
    args.out.with_suffix(".summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print("\n" + render(summary))
    failed = ok.count(False)
    if failed:
        print(f"\nне оценено из-за ошибок: {failed} — перезапустите ту же команду", file=sys.stderr)
    return 1 if failed else 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("testset", type=Path, help="markdown тест-набора (держать вне git)")
    p.add_argument("--out", type=Path, required=True, help="JSONL результатов (вне git)")
    p.add_argument("--only", help="номера вопросов через запятую")
    p.add_argument("--limit", type=int, help="первые N вопросов")
    p.add_argument("--concurrency", type=int, default=3)
    p.add_argument("--model", default=MODEL)
    p.add_argument("--judge-model", default=MODEL)
    p.add_argument("--tools", type=lambda s: tuple(t.strip() for t in s.split(",") if t.strip()),
                   default=DEFAULT_TOOLS, help="инструменты агента через запятую")
    p.add_argument("--max-tool-rounds", type=int, default=10)
    p.add_argument("--max-tool-chars", type=int, default=12_000)
    p.add_argument("--gold-chars", type=int, default=6_000)
    p.add_argument("--summary-only", action="store_true", help="только пересчитать сводку")
    return p.parse_args(argv)


if __name__ == "__main__":
    # Консоль Windows по умолчанию cp1252 и падает на кириллице в выводе.
    sys.stdout.reconfigure(encoding="utf-8")
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    sys.exit(asyncio.run(main(parse_args())))
