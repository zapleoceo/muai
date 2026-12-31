"""Public CI decision fields shared by intake and read-only inbox views."""
from __future__ import annotations

from typing import Any

from vera_shared.office.mail_intake.ci_github import RunFacts

FACTS = "ci_facts"
LINKED = ("notified", "card_opened")
UNCONFIRMED_COPY = "copy_not_confirmed"
UNPROVEN_LEGACY = "legacy_attempt_unproven"
# Checked attempts with no failure to hand over and nothing for the owner: the run is still going,
# it gave no failure, its PR is already closed or shipped, or it is a working branch without a card.
NO_OWNER_ACTION = ("pending", "not_failure", "already_resolved", "branch_without_card")
REASONS = {
    "dispatched": "Поручение записано в Офисе. Приём исполнителем подтверждается отдельно",
    "linked_existing": "Сбой связан с существующей карточкой. Доставка поручения не подтверждена",
    "card_opened": "Инцидент записан в очередь Офиса. Исполнитель ещё не принял его",
    "pending": "Попытка GitHub ещё не завершилась",
    "not_failure": "GitHub вернул итог, который не подтверждает сбой",
    "succeeded": "GitHub подтвердил успешное завершение этой попытки",
    "superseded_by_green": "Исторический сбой заменён проверенным зелёным прогоном",
    "already_resolved": "Исходный PR уже закрыт или выпущен, повторное поручение не нужно",
    "run_unavailable": "Не удалось подтвердить попытку в GitHub",
    UNCONFIRMED_COPY: "Свежая сверка не подтвердила прежнее безопасное решение",
    UNPROVEN_LEGACY: "Старая выдача найдена, но её SHA не подтверждён. Повторная выдача остановлена",
    "branch_without_card": "Сбой подтверждён. Для ветки не найдена исходная карточка",
    "jira_only": "В этом проекте поручения ведутся в Jira",
    "would_notify": "Пробная сверка нашла исходную карточку",
    "would_open_card": "Пробная сверка нашла новый инцидент",
}


def evidence(run: RunFacts, prs: tuple[int, ...], jobs: tuple[str, ...]) -> dict[str, Any]:
    return {"repo": run.repo, "run_id": run.run_id, "attempt": run.run_attempt, "sha": run.head_sha,
            "workflow": run.workflow_id, "status": run.status, "conclusion": run.conclusion,
            "prs": list(prs), "jobs": list(jobs)}


def reason_text(decision: str, reason: str | None) -> str:
    return "CI · " + REASONS.get(reason or decision, "Для этой попытки нет записанного основания решения")
