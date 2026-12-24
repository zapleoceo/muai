"""Осмысление сессии Claude Code: переписка → выжимка. Что делали, а не как.

Раньше синк лил каждую реплику отдельным событием: одна рабочая сессия давала
сотни событий, набитых кодом и выводом команд. В мозге это шум — искать по нему
нечего, а объём вытесняет полезное. Полезно другое: над чем работали, что
решили, что сломалось и чем кончилось.

Механика свёртки — общая, `vera_shared.llm.fold`. Здесь только то, что
специфично для рабочей сессии: как подписаны роли и о чём спрашивать модель.
"""
from __future__ import annotations

from typing import Any

from vera_shared.llm.fold import FoldSpec, fold
from vera_shared.llm.queue_route import SESSION_PARSER_QUEUE
from vera_shared.llm.templates_core import TEMPLATES

FIELDS = ("summary", "topics", "outline", "decisions",
          "changes", "problems", "open_ends", "numbers")

_PART = TEMPLATES["claude-session"]

_MERGE = TEMPLATES["claude-merge"]

SPEC = FoldSpec(
    name="claude_session",
    fields=FIELDS,
    part_prompt=_PART,
    merge_prompt=_MERGE,
    empty_summary="(сессию не удалось осмыслить — сохранён только факт)",
    # Потолок по замеру, а не на глаз: на 2026-08-26 в ~/.claude/projects
    # 26 живых сессий, самая большая — 681 тыс. символов, это 20 окон.
    # Голосовые 12 окон здесь обрезали бы хвост самой длинной работы.
    max_windows=24,
    # Окна независимы, а ждём мы брокер: тройная параллель сокращает
    # 20-оконную сессию с часов до минут.
    parallel=3,
    # Окно — механическая выборка фактов по строгой схеме, и дешёвый пул её
    # тянет: замер 2026-08-27 на живом окне дал у `structured` ту же точность,
    # что у `chat:smart`, за 18с против 126с. А главное — `chat:smart` сидит в
    # постоянном кулдауне по дневному капу брокера, и бэкфилл на нём стоял.
    # Судить, что из фактов важно, всё равно оставляем умному: сборка частей в
    # одну выжимку идёт через `chat:smart`.
    part_capability="structured",
    part_queue=SESSION_PARSER_QUEUE,
)

EMPTY = SPEC.empty


def render(turns: list[Any]) -> list[str]:
    """Реплики → строки переписки. Порядок как пришёл, пустые выброшены."""
    lines = []
    for turn in turns:
        text = (turn.text if hasattr(turn, "text") else turn.get("text", "")).strip()
        if not text:
            continue
        role = turn.role if hasattr(turn, "role") else turn.get("role", "user")
        lines.append(f"[{'Дима' if role == 'user' else 'Claude'}] {text}")
    return lines


async def distill(turns: list[Any], *, project: str | None, branch: str | None,
                  poll_deadline_s: float | None = None,
                  ) -> tuple[dict[str, Any], dict[str, Any]]:
    """Переписка → (выжимка, отчёт о работе). Никогда не бросает."""
    return await fold(render(turns), SPEC,
                      {"project": project or "неизвестно", "branch": branch or "нет"},
                      poll_deadline_s=poll_deadline_s)
