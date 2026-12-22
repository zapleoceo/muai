"""Перевод событий прогона брокера в отчёт room_task_progress и чекпоинт освобождения.

Отчёт — только содержательные события (старт, рабочий каталог, инструменты, файлы,
ожидание квоты); `message.delta` и `usage` в задачу не идут. Текст ответа модели в
отчёт не копируется целиком: итог обрезается."""
from __future__ import annotations

from dataclasses import dataclass

from vera_shared.office.executors.broker_port import TERMINAL_EVENTS, BrokerEvent

MAX_REPORT_CHARS = 3500
MAX_FINAL_CHARS = 1500


@dataclass(frozen=True)
class RunOutcome:
    kind: str
    detail: str


def _line(e: BrokerEvent) -> str | None:
    p = e.payload
    match e.type:
        case "run.started":
            return "broker: прогон начат"
        case "workspace.ready":
            return (f"broker: рабочий каталог {p.get('project_key')} "
                    f"@ {str(p.get('head_sha') or '?')[:12]}")
        case "workspace.published":
            if p.get("error_class"):
                return f"broker: ветка не опубликована ({p.get('error_class')})"
            if not p.get("branch"):
                return "broker: изменений в репозитории нет"
            return (f"broker: ветка {p.get('branch')} @ {str(p.get('head_sha') or '?')[:12]}, "
                    f"файлов {p.get('files', 0)}")
        case "tool.call":
            return f"broker: инструмент {str(p.get('name') or '?')[:80]}"
        case "file.changed":
            return f"broker: файл {p.get('action', 'modified')} {str(p.get('path') or '?')[:200]}"
        case "run.waiting_quota":
            return f"broker: ждёт квоту до {p.get('not_before')}"
        case _:
            return None


def progress_text(events: tuple[BrokerEvent, ...] | list[BrokerEvent]) -> str | None:
    lines = [line for e in events if (line := _line(e)) is not None]
    if not lines:
        return None
    text = "\n".join(dict.fromkeys(lines))
    return text if len(text) <= MAX_REPORT_CHARS else text[:MAX_REPORT_CHARS - 1] + "…"


def outcome_of(events: tuple[BrokerEvent, ...] | list[BrokerEvent]) -> RunOutcome | None:
    """Терминал прогона или ожидание квоты (для Офиса тоже конец: задача уходит дальше)."""
    for e in events:
        if e.type in TERMINAL_EVENTS:
            p = e.payload
            detail = {"run.completed": str(p.get("final_text") or "")[:MAX_FINAL_CHARS],
                      "run.failed": f"{p.get('error_class')}: {str(p.get('message') or '')[:300]}",
                      "run.timed_out": f"limit={p.get('limit')}"}.get(e.type, "")
            return RunOutcome(e.type.removeprefix("run."), detail)
        if e.type == "run.waiting_quota":
            return RunOutcome("quota", f"not_before={e.payload.get('not_before')}")
    return None


def checkpoint_note(run_id: int, last_seq: int, outcome: RunOutcome) -> str:
    return (f"checkpoint: broker run {run_id}, seq {last_seq}, {outcome.kind}"
            + (f" — {outcome.detail}" if outcome.detail else ""))[:4000]
