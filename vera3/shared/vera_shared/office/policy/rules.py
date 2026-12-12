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


def backup_before_delete(action: GuardAction) -> str | None:
    if action.kind not in _DESTRUCTIVE:
        return None
    age = action.facts.backup_age_s
    if age is None:
        return "no backup reported before a destructive action"
    if age > BACKUP_MAX_AGE_S:
        return f"latest backup is {age} s old (> {BACKUP_MAX_AGE_S} s)"
    return None


def protected_branch(action: GuardAction) -> str | None:
    branch = action.facts.branch or ""
    if branch not in PROTECTED_BRANCHES:
        return None
    if action.kind == "branch_delete":
        return f"deleting protected branch {branch}"
    if action.kind == "git_push" and action.facts.force is True:
        return f"force-push to protected branch {branch}"
    return None


def sim_live_call_deploy(action: GuardAction) -> str | None:
    project = (action.facts.project or "").lower()
    if action.kind != "deploy" or project not in SIM_PROJECTS:
        return None
    if action.facts.live_call is True:
        return "SIM deploy while a call is in progress"
    if action.facts.live_send is True:
        return "SIM deploy while a send is in progress"
    return None


def money_and_secrets(action: GuardAction) -> str | None:
    if action.kind in _MONEY_SECRETS:
        return f"{action.kind} needs the owner's own hands"
    return None


def untrusted_source_effect(action: GuardAction) -> str | None:
    trust = action.facts.trust_class or ""
    if trust in UNTRUSTED_CLASSES and action.kind in _EFFECTS:
        return f"{action.kind} on a task from trust class {trust}"
    return None
