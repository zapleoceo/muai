"""Сводка по JSONL прогона: метки, задержка агента, вызовы инструментов, токены и цена."""
from __future__ import annotations

import json
import math
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from bench_memory.judge import LABELS


def load_rows(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()]
    return list({r["num"]: r for r in rows}.values())


def percentile(values: list[float], q: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    rank = max(math.ceil(q / 100 * len(ordered)), 1)
    return ordered[rank - 1]


def _labels(rows: list[dict[str, Any]]) -> dict[str, dict[str, float]]:
    counts = Counter(r["label"] for r in rows)
    total = len(rows) or 1
    return {lab: {"n": counts[lab], "pct": round(100 * counts[lab] / total, 1)} for lab in LABELS}


def summarize(rows: list[dict[str, Any]]) -> dict[str, Any]:
    latencies = [r["latency_s"] for r in rows]
    calls = [len(r["tool_calls"]) for r in rows]
    tools = Counter(c["tool"] for r in rows for c in r["tool_calls"])
    by_kind: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in rows:
        by_kind[r["kind"]].append(r)
    tok = {k: sum(r["usage"][k] for r in rows) for k in
           ("agent_in", "agent_out", "judge_in", "judge_out", "agent_calls")}
    agent_cost = sum(r["usage"]["agent_cost_usd"] for r in rows)
    judge_cost = sum(r["usage"]["judge_cost_usd"] for r in rows)
    n = len(rows) or 1
    return {
        "questions": len(rows),
        "labels": _labels(rows),
        "by_kind": {k: {lab: v["n"] for lab, v in _labels(rs).items()}
                    for k, rs in sorted(by_kind.items())},
        "latency_s": {"p50": percentile(latencies, 50), "p95": percentile(latencies, 95)},
        "tool_calls": {"mean": round(sum(calls) / n, 2), "max": max(calls, default=0),
                       "by_tool": dict(tools.most_common())},
        "hit_tool_limit": sum(r["hit_limit"] for r in rows),
        "gold_seen": sum(r["gold_seen"] for r in rows),
        "gold_cited": sum(r["gold_cited"] for r in rows),
        "tokens": tok,
        "cost_usd": {"agent": round(agent_cost, 4), "judge": round(judge_cost, 4),
                     "total": round(agent_cost + judge_cost, 4),
                     "per_question": round((agent_cost + judge_cost) / n, 5)},
    }


def render(s: dict[str, Any]) -> str:
    lab = "  ".join(f"{k} {v['n']} ({v['pct']}%)" for k, v in s["labels"].items())
    kinds = "\n".join(f"  {k}: " + ", ".join(f"{lab} {n}" for lab, n in v.items())
                      for k, v in s["by_kind"].items())
    c, t = s["cost_usd"], s["tokens"]
    return (f"вопросов: {s['questions']}\n{lab}\nпо типу элемента:\n{kinds}\n"
            f"задержка агента: p50 {s['latency_s']['p50']} с, p95 {s['latency_s']['p95']} с\n"
            f"вызовов инструментов на вопрос: в среднем {s['tool_calls']['mean']}, "
            f"макс {s['tool_calls']['max']}; упёрлись в лимит: {s['hit_tool_limit']}\n"
            f"по инструментам: {s['tool_calls']['by_tool']}\n"
            f"эталон в выдаче инструментов: {s['gold_seen']}, процитирован в ответе: "
            f"{s['gold_cited']}\n"
            f"токены: агент {t['agent_in']} in / {t['agent_out']} out, "
            f"оценщик {t['judge_in']} in / {t['judge_out']} out\n"
            f"цена: агент ${c['agent']}, оценщик ${c['judge']}, всего ${c['total']} "
            f"(${c['per_question']} на вопрос)")
