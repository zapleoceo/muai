"""Сводка по закрытым карточкам: p50 и p95, отклонение от плана, доли срока, токены и покрытие данных."""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Iterable
from datetime import datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.room.personal import is_personal
from vera_shared.room.stall_scope import excluded_projects, off_board

from dashboard.console import card_accounting_repo as repo
from dashboard.console.card_accounting import measure_cards
from dashboard.console.card_sessions import agent_time
from dashboard.console.card_tokens import STAGES, merge_rows, token_total

MAX_CARDS = 500
MAX_DEVIATIONS = 10
NO_PROJECT = "Без проекта"
Row = dict[str, Any]


def percentile(values: Iterable[float], share: float) -> float | None:
    """Nearest rank: always a value that really happened."""
    ordered = sorted(values)
    return ordered[max(0, math.ceil(share * len(ordered)) - 1)] if ordered else None


def _metric(ident: str, values: list[float | None]) -> Row:
    known = [v for v in values if v is not None]
    return {"id": ident, "p50": percentile(known, 0.5), "p95": percentile(known, 0.95),
            "known": len(known), "total": len(values)}


def _project(row: Row) -> str:
    return row["project"] or NO_PROJECT


def _agents(row: Row) -> set[str]:
    return ({r["agent"] for r in [*row["work"]["rows"], *row["tokens"]["rows"]]}
            | {m["agent"] for m in row["missing"] if m["kind"] == "session"})


def _stages(row: Row) -> set[str]:
    return {r["stage"] for r in [*row["work"]["rows"], *row["tokens"]["rows"]]}


def summarize(rows: list[Row], agent: str | None = None, stage: str | None = None,
              project: str | None = None) -> Row:
    """`agent` and `stage` narrow both the cards and their work and tokens. The plan is always for the whole card.

    Personal cards are left out before anything is counted: next to other filters even a sum would give one away."""
    personal = sum(row["personal"] for row in rows)
    rows = [row for row in rows if not row["personal"]]
    options = {"agents": sorted({name for row in rows for name in _agents(row)}),
               "stages": [name for name in STAGES if any(name in _stages(row) for row in rows)],
               "projects": sorted({_project(row) for row in rows})}

    def fits(row: Row) -> bool:
        return (agent is None or row["agent"] == agent) and (stage is None or row["stage"] == stage)

    chosen = [row for row in rows if (project is None or _project(row) == project)
              and (agent is None or agent in _agents(row)) and (stage is None or stage in _stages(row))]
    work, tokens, spent, spans = [], [], [], []
    for row in chosen:
        mine = [r["seconds"] for r in row["work"]["rows"] if fits(r)]
        used = [r for r in row["tokens"]["rows"] if fits(r)]
        work.append(sum(mine) if mine and not row["work"]["partial"] else None)
        tokens.append(None if row["tokens"]["partial"] or row["tokens"]["uncertain"] else token_total(used)["total"])
        spent += used
        spans += [s for s in row["spans"] if fits({"agent": s.agent, "stage": s.stage})]
    agents = agent_time(spans)
    timed = [row for row in chosen if row["term_seconds"] is not None]
    parts: Counter[str] = Counter()
    for row in timed:
        parts.update({part["id"]: part["seconds"] for part in row["parts"]})
    term = sum(row["term_seconds"] for row in timed)
    compared = sorted((row for row in chosen if row["deviation_seconds"] is not None),
                      key=lambda row: -abs(row["deviation_seconds"]))
    return {
        "filters": options,
        "cards": len(chosen),
        "personal": personal,
        "planned": sum(row["plan"] is not None for row in chosen),
        "planned_late": sum(bool(row["plan"] and row["plan"]["late_seconds"]) for row in chosen),
        "metrics": [_metric("term", [row["term_seconds"] for row in chosen]), _metric("work", work),
                    _metric("deviation", [row["deviation_seconds"] for row in chosen]), _metric("tokens", tokens)],
        "parts": [{"id": name, "seconds": value, "share": round(value / term, 4)}
                  for name, value in parts.most_common() if term],
        "work": {"seconds": sum(row["seconds"] for row in agents) if agents else None, "agents": agents,
                 "partial_cards": sum(row["work"]["partial"] for row in chosen)},
        "tokens": {**token_total(spent), "partial_cards": sum(row["tokens"]["partial"] for row in chosen),
                   "uncertain_cards": sum(row["tokens"]["uncertain"] for row in chosen),
                   "stages": merge_rows(spent, "stage"), "billing": merge_rows(spent, "billing"),
                   "models": merge_rows(spent, "agent", "model", "account", "billing")},
        "deviations": [{"task_id": row["task_id"], "project": _project(row),
                        "plan_hours": row["plan"]["hours"], "work_seconds": row["work"]["seconds"],
                        "deviation_seconds": row["deviation_seconds"]} for row in compared[:MAX_DEVIATIONS]],
    }


async def office_accounting(db: AsyncSession, room: str, start: datetime, now: datetime, *,
                            agent: str | None, stage: str | None, project: str | None) -> Row:
    cards, truncated = await repo.closed_cards(db, room, start, now, MAX_CARDS)
    excluded = excluded_projects()
    shown = [card for card in cards if not off_board(card.task_id, card.project, card.refs, excluded)]
    done = [card for card in shown if card.status == "done"]
    cancelled = sum(card.status == "cancelled" and not is_personal(card) for card in shown)
    rows = await measure_cards(db, room, done, now)
    return {**summarize(rows, agent, stage, project), "cancelled": cancelled, "truncated": truncated,
            "room": room}
