"""Задачи IT STEP ведутся только в Jira: Офис не заводит по ним новые карточки.

Правило владельца. Решение принимается только по `project` и `task_id`, заголовок не
учитывается: карточка Vera про IT STEP CRM в хабе остаётся законной. Уже заведённые карточки
читаются, отменяются и закрываются как раньше — проверка стоит только на создании карточки
и на смене её проекта.
"""
from __future__ import annotations

#: Проекты IT STEP без учёта регистра и крайних пробелов.
JIRA_ONLY_PROJECTS = frozenset({
    "itstep", "it step", "it-step", "sinos", "sintos", "sintegrum", "sinhrm"})
#: Начало task_id карточек IT STEP без учёта регистра.
JIRA_ONLY_TASK_PREFIXES = ("sinos-", "sintos-", "sintegrum-", "itstep-")
JIRA_ONLY_TEXT = ("Задачи IT STEP ведутся только в Jira. "
                  "Работай по карточке Jira, в Офисе её не заводи")
#: Владельцу о голосовом запросе, без его текста.
JIRA_NOTICE = "Голосовая просьба касается работы IT STEP. Здесь она не выполняется, такие запросы ведутся в Jira."


class JiraOnly(ValueError):
    """Карточка IT STEP в Офисе не заводится; текст уходит клиенту как есть."""

    def __init__(self, text: str = JIRA_ONLY_TEXT) -> None:
        super().__init__(text)


def is_jira_only(project: str | None = None, task_id: str | None = None) -> bool:
    """True — задача IT STEP и ведётся только в Jira."""
    if isinstance(project, str) and project.strip().casefold() in JIRA_ONLY_PROJECTS:
        return True
    return isinstance(task_id, str) and task_id.strip().casefold().startswith(
        JIRA_ONLY_TASK_PREFIXES)


def require_not_jira_only(project: str | None = None, task_id: str | None = None) -> None:
    """Поднять JiraOnly, если по project или task_id это задача IT STEP."""
    if is_jira_only(project, task_id):
        raise JiraOnly()
