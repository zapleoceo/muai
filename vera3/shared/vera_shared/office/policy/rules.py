"""Правила ограничителей: чистые функции действия → причина срабатывания или None."""
from __future__ import annotations

from vera_shared.office.policy.action import GuardAction

BACKUP_MAX_AGE_S = 24 * 3600
PROTECTED_BRANCHES = frozenset({"master", "main"})
SIM_PROJECTS = frozenset({"sim"})
UNTRUSTED_CLASSES = frozenset({"external"})

_DESTRUCTIVE = frozenset({"db_delete", "db_drop", "file_delete", "volume_delete"})
_MONEY_SECRETS = frozenset({"payment", "secret_read", "credential_change"})
_EFFECTS = frozenset({"deploy", "git_push", "branch_delete", *_DESTRUCTIVE, *_MONEY_SECRETS,
                      "send_message"})

# Причины показываются владельцу в пульте — поэтому по-русски и по-человечески.
KIND_LABELS = {
    "deploy": "выкат", "git_push": "пуш", "branch_delete": "удаление ветки",
    "db_delete": "удаление данных в БД", "db_drop": "удаление таблицы",
    "file_delete": "удаление файлов", "volume_delete": "удаление тома",
    "payment": "платёж", "secret_read": "чтение секрета",
    "credential_change": "смена учётных данных", "send_message": "отправка сообщения",
}


def _label(kind: str) -> str:
    return KIND_LABELS.get(kind, kind)


def _stale_backup(age_s: int) -> str:
    # Целые часы округляют 24 ч 30 мин до «24 ч» — это читалось бы как «ровно сутки, норма».
    hours = age_s // 3600
    if hours <= 24:
        return "бэкап старше суток"
    return f"бэкапу {hours} ч — старше суток"


def backup_before_delete(action: GuardAction) -> str | None:
    if action.kind not in _DESTRUCTIVE:
        return None
    age = action.facts.backup_age_s
    if age is None:
        return "бэкап не подтверждён"
    if age > BACKUP_MAX_AGE_S:
        return _stale_backup(age)
    return None


def protected_branch(action: GuardAction) -> str | None:
    branch = action.facts.branch or ""
    if branch not in PROTECTED_BRANCHES:
        return None
    if action.kind == "branch_delete":
        return f"удаление ветки {branch}"
    if action.kind == "git_push" and action.facts.force is True:
        return f"force-push в {branch}"
    return None


def sim_live_call_deploy(action: GuardAction) -> str | None:
    project = (action.facts.project or "").lower()
    if action.kind != "deploy" or project not in SIM_PROJECTS:
        return None
    if action.facts.live_call is True:
        return "выкат SIM во время звонка"
    if action.facts.live_send is True:
        return "выкат SIM во время отправки"
    return None


def money_and_secrets(action: GuardAction) -> str | None:
    if action.kind in _MONEY_SECRETS:
        return f"{_label(action.kind)} — только руками владельца"
    return None


def untrusted_source_effect(action: GuardAction) -> str | None:
    trust = action.facts.trust_class or ""
    if trust in UNTRUSTED_CLASSES and action.kind in _EFFECTS:
        return f"{_label(action.kind)} по задаче из внешнего источника"
    return None


def server_side_only(action: GuardAction) -> None:
    """Ограничитель серверного прохода (сторож карточек): на действия исполнителя не срабатывает."""
