"""scripts/bench_memory: разбор тест-набора, ответов MCP и оценщика, сводка прогона."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.append(str(Path(__file__).resolve().parents[2] / "scripts"))

from bench_memory.agent import anthropic_tools, event_ids  # noqa: E402
from bench_memory.judge import JudgeError, parse_verdict  # noqa: E402
from bench_memory.mcp_http import McpError, parse_body, result_text  # noqa: E402
from bench_memory.pricing import call_cost_usd  # noqa: E402
from bench_memory.report import load_rows, percentile, render, summarize  # noqa: E402
from bench_memory.run import build_row, gold_text  # noqa: E402
from bench_memory.testset import SetFormatError, parse_testset, select  # noqa: E402

SAMPLE = """# Test set

Формат: номер. [event id | тип элемента (source/category)] вопрос.

1. [101 | slack/im] Кто такой Икс?
2. [101 | slack/im] Что решили по задаче A-1 [срочно]?
 3. [202 | gmail/jira]   Какой срок у тикета?

## Baseline

| # | Score |
|---|---|
| 1 | CLOSED |
"""


def test_parse_testset_reads_gold_kind_and_question() -> None:
    qs = parse_testset(SAMPLE)
    assert [(q.num, q.gold_id, q.kind) for q in qs] == [
        (1, 101, "slack/im"), (2, 101, "slack/im"), (3, 202, "gmail/jira")]
    assert qs[1].text == "Что решили по задаче A-1 [срочно]?"
    assert qs[2].text == "Какой срок у тикета?"


def test_parse_testset_rejects_repeats_and_empty() -> None:
    with pytest.raises(SetFormatError, match="repeats"):
        parse_testset("1. [1 | a/b] q\n1. [2 | a/b] q2")
    with pytest.raises(SetFormatError):
        parse_testset("# nothing here")


def test_select_only_and_limit() -> None:
    qs = parse_testset(SAMPLE)
    assert [q.num for q in select(qs, "3, 1", None)] == [1, 3]
    assert [q.num for q in select(qs, None, 2)] == [1, 2]


def test_parse_body_json_and_sse() -> None:
    assert parse_body('{"result": 1}') == {"result": 1}
    sse = 'event: message\ndata: {"a": 1}\n\ndata: {"result": {"x": 2}}\n'
    assert parse_body(sse) == {"result": {"x": 2}}
    with pytest.raises(McpError):
        parse_body("event: ping\n")


def test_result_text_prefers_structured_content() -> None:
    assert json.loads(result_text({"structuredContent": {"id": 5}})) == {"id": 5}
    assert result_text({"content": [{"text": "a"}, {"text": "b"}]}) == "a\nb"


def test_anthropic_tools_keeps_only_allowed() -> None:
    mcp = [{"name": "search", "description": "d", "inputSchema": {"type": "object"}},
           {"name": "sql_query", "description": "x", "inputSchema": {}}]
    tools = anthropic_tools(mcp, ("search",))
    assert tools == [{"name": "search", "description": "d", "input_schema": {"type": "object"}}]
    with pytest.raises(ValueError, match="timeline"):
        anthropic_tools(mcp, ("search", "timeline"))


def test_event_ids_from_tool_json() -> None:
    assert event_ids('{"results": [{"event_id": 7}, {"id":  9, "n": 3}]}') == {7, 9}


def test_parse_verdict() -> None:
    assert parse_verdict('{"label": "partial", "reason": "r"}') == ("PARTIAL", "r")
    with pytest.raises(JudgeError):
        parse_verdict("CLOSED")
    with pytest.raises(JudgeError):
        parse_verdict('{"label": "MAYBE", "reason": ""}')


def test_call_cost_switches_tier_above_100k() -> None:
    assert call_cost_usd(100_000, 0) == pytest.approx(0.01)
    assert call_cost_usd(0, 1_000_000) == pytest.approx(0.50)
    assert call_cost_usd(200_000, 1_000) == pytest.approx(0.10 + 0.0025)


def test_percentile_nearest_rank() -> None:
    assert percentile([], 50) == 0.0
    assert percentile([3.0, 1.0, 2.0, 4.0], 50) == 2.0
    assert percentile([float(i) for i in range(1, 21)], 95) == 19.0


def test_gold_text_joins_header_and_bodies() -> None:
    ev = {"source": "slack", "category": "im", "occurred_at": "2026-12-01T10:00:00",
          "content_text": "тело", "transcript_text": ""}
    assert gold_text(json.dumps(ev)) == "[slack/im 2026-12-01T10:00:00]\nтело"


def _row(num: int, label: str, kind: str = "slack/im", latency: float = 1.0) -> dict:
    return {"num": num, "kind": kind, "label": label, "latency_s": latency,
            "tool_calls": [{"tool": "search"}] * num, "hit_limit": False,
            "gold_seen": num % 2 == 0, "gold_cited": False,
            "usage": {"agent_in": 1000, "agent_out": 100, "agent_calls": 2,
                      "agent_cost_usd": 0.01, "judge_in": 10, "judge_out": 5,
                      "judge_cost_usd": 0.001}}


def test_summarize_counts_labels_latency_and_cost() -> None:
    rows = [_row(1, "CLOSED", latency=1.0), _row(2, "CLOSED", latency=3.0),
            _row(3, "WRONG", "gmail/jira", latency=2.0), _row(4, "NOT_FOUND", latency=10.0)]
    s = summarize(rows)
    assert s["labels"]["CLOSED"] == {"n": 2, "pct": 50.0}
    assert s["labels"]["PARTIAL"] == {"n": 0, "pct": 0.0}
    assert s["by_kind"]["gmail/jira"]["WRONG"] == 1
    assert s["latency_s"] == {"p50": 2.0, "p95": 10.0}
    assert s["tool_calls"]["mean"] == 2.5
    assert s["tool_calls"]["by_tool"] == {"search": 10}
    assert s["gold_seen"] == 2
    assert s["cost_usd"]["total"] == pytest.approx(0.044)
    assert "CLOSED 2 (50.0%)" in render(s)


def test_load_rows_keeps_last_row_per_question(tmp_path: Path) -> None:
    out = tmp_path / "bench.jsonl"
    assert load_rows(out) == []
    out.write_text("\n".join(json.dumps(r) for r in
                             (_row(1, "WRONG"), _row(2, "CLOSED"), _row(1, "CLOSED"))) + "\n",
                   encoding="utf-8")
    rows = load_rows(out)
    assert sorted((r["num"], r["label"]) for r in rows) == [(1, "CLOSED"), (2, "CLOSED")]


def test_build_row_marks_gold_seen_and_cited() -> None:
    from bench_memory.agent import AgentRun, Usage
    from bench_memory.judge import Verdict
    from bench_memory.testset import Question

    run = AgentRun("Ответ по событию 614406.", 1.5, [], Usage(), False, {614406, 1})
    row = build_row(Question(1, 614406, "slack/im", "q"), run,
                    Verdict("CLOSED", "ok", 10, 2), "m", "j")
    assert row["gold_seen"] and row["gold_cited"]
    run = AgentRun("Событие 6144060.", 1.0, [], Usage(), False, set())
    row = build_row(Question(1, 614406, "slack/im", "q"), run,
                    Verdict("NOT_FOUND", "", 1, 1), "m", "j")
    assert not row["gold_seen"] and not row["gold_cited"]
