"""Перевод событий прогона брокера в отчёт room_task_progress и чекпоинт освобождения.

Отчёт — только содержательные события (старт, рабочий каталог, инструменты, файлы,
ожидание квоты); `message.delta` и `usage` в задачу не идут. Текст ответа модели в
отчёт не копируется целиком: итог обрезается."""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from vera_shared.office.executors.broker_instructions import reports_incomplete
from vera_shared.office.executors.broker_port import TERMINAL_EVENTS, BrokerEvent

MAX_REPORT_CHARS = 3500
MAX_FINAL_CHARS = 1500
#: пояснение брокера к отказу в отправке: чужой текст, в карточку идёт одной короткой строкой
MAX_BROKER_SAID = 300
PATH_REFUSED = "workspace_path_refused"
UNCONFIRMED = "workspace_publish_unconfirmed"
#: ветка, которую продолжал прогон, удалена или уже на другом коммите: до запуска модели или при отправке
BASE_MOVED = "workspace_base_moved"
#: прогон кончился на лимите подписки, до сброса которого брокер ждать не стал
QUOTA_EXHAUSTED = "quota_exhausted"
_PR_REFUSED = {
    "needs_rework": "нужна доработка по исходному ТЗ, решение о повторе принимает координатор",
    "grant_revoked": "допуск исполнителя к проекту отозван",
    "workspace_revoked": "запись владельца о рабочей папке отозвана",
    "repo_mismatch": "репозиторий для PR не совпал с проверенным",
    "card_taken": "после прогона карточку брал другой исполнитель",
    "card_changed": "текст карточки после постановки прогона изменился",
}
_LOOKED_UP = {
    "other_commit": "на GitHub есть ветка с этим именем, но с другим коммитом",
    "absent": "GitHub проверен: такой ветки нет, правки не отправлены",
}


@dataclass(frozen=True)
class RunOutcome:
    kind: str
    detail: str
    not_before: str | None = None  # сброс лимита, если брокер его назвал
    error_class: str | None = None
    incomplete: bool = False

    @property
    def out_of_quota(self) -> bool:
        return self.kind == "quota" or self.error_class == QUOTA_EXHAUSTED


def _line(e: BrokerEvent) -> str | None:
    p = e.payload
    match e.type:
        case "run.started":
            return "broker: прогон начат"
        case "workspace.ready":
            return (f"broker: рабочий каталог {p.get('project_key')} "
                    f"@ {str(p.get('head_sha') or '?')[:12]}")
        case "workspace.publishing":
            return (f"broker: отправляет ветку {p.get('branch')} "
                    f"@ {str(p.get('head_sha') or '?')[:12]}, результата ещё нет")
        case "workspace.published":
            if p.get("error_class") == UNCONFIRMED:
                return f"broker: неизвестно, дошла ли ветка {p.get('branch')} до GitHub"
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
    # прогон мог дождаться квоты и закончиться: терминал важнее, где бы он ни стоял
    for e in sorted(events, key=lambda e: e.type not in TERMINAL_EVENTS):
        if e.type in TERMINAL_EVENTS:
            p = e.payload
            detail = {"run.completed": str(p.get("final_text") or "")[:MAX_FINAL_CHARS],
                      "run.failed": f"{p.get('error_class')}: {str(p.get('message') or '')[:300]}",
                      "run.timed_out": f"limit={p.get('limit')}"}.get(e.type, "")
            error = str(p.get("error_class") or "") if e.type == "run.failed" else ""
            reset = p.get("reset_at") if error == QUOTA_EXHAUSTED else None
            return RunOutcome(e.type.removeprefix("run."), detail,
                              str(reset) if reset else None, error or None,
                              incomplete=e.type == "run.completed" and reports_incomplete(str(p.get("final_text") or "")))
        if e.type == "run.waiting_quota":
            at = e.payload.get("not_before")
            return RunOutcome("quota", f"not_before={at}", str(at) if at else None)
    return None


def checkpoint_note(run_id: int, last_seq: int, outcome: RunOutcome) -> str:
    return (f"checkpoint: broker run {run_id}, seq {last_seq}, {outcome.kind}"
            + (f" — {outcome.detail}" if outcome.detail else ""))[:4000]


def full_sha(published: dict[str, Any]) -> str | None:
    sha = str(published.get("head_sha") or "")
    return sha if re.fullmatch(r"[0-9a-f]{40}", sha) else None


def _broker_said(published: dict[str, Any]) -> str:
    """Поле `message` (например, отвергнутый путь) шлёт только новый брокер."""
    text = " ".join(str(published.get("message") or "").split())
    if len(text) > MAX_BROKER_SAID:
        text = text[:MAX_BROKER_SAID - 1] + "…"
    return f" Ответ брокера: {text.rstrip('.')}." if text else ""


def publication_line(published: dict[str, Any] | None, pr_url: str | None,
                     pr_reason: str | None, request: str | None,
                     looked_up: str | None = None, notice: str | None = None) -> str | None:
    """Что стало с правками прогона; None — брокер о ветке не сообщил.
    looked_up — что показал GitHub о неподтверждённой ветке (broker_branch.BranchState),
    notice — строка о служебном патче или непроверенном списке файлов (broker_instructions.py)."""
    if published is None:
        return None
    if published.get("error_class") == UNCONFIRMED:
        found = _LOOKED_UP.get(looked_up or "", "проверить GitHub не удалось, ветка может там быть")
        return (f"ОТПРАВКА ПРАВОК НЕ ПОДТВЕРЖДЕНА: ветка {published.get('branch')}, "
                f"SHA {full_sha(published) or 'неизвестен'}. Итог: {found}. PR не открыт")
    if published.get("error_class") == BASE_MOVED:
        return ("ПРАВКИ НЕ ОТПРАВЛЕНЫ: ветка прошлого PR изменилась, пока шёл прогон. Коммит остался в "
                f"хранилище брокера.{_broker_said(published)}")
    if error := published.get("error_class"):
        why = (" Брокер отказал: правки затронули настройки инструментов (.claude/, .codex/, "
               ".vscode/, git hooks и подобные), инструкции агентов (CLAUDE.md, AGENTS.md, "
               "GEMINI.md), office-proposed/, вложенный git-репозиторий или их нельзя передать патчем."
               if error == PATH_REFUSED else "")
        return (f"ПРАВКИ НЕ ОТПРАВЛЕНЫ в GitHub ({str(error)[:100]}): ветки и PR нет.{why}"
                f"{_broker_said(published)} "
                "Задача не выполнена, следующий прогон проекта удалит эти правки")
    if not published.get("branch"):
        return "изменений в репозитории нет"
    head = f"ветка {published['branch']}, SHA {full_sha(published) or 'неизвестен'}"
    if notice:
        head = f"{head}. {notice}"
    if pr_url:
        sent = request or "Запрос на выпуск не отправлен: executor_stopped"
        return f"PR {pr_url}, {head}. {sent}"
    reason = pr_reason or "executor_stopped"
    return f"PR не открыт ({_PR_REFUSED.get(reason, reason)}), {head}"
