"""Вход и выход проверки ограничителей: действие исполнителя и решение по нему."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

GuardMode = Literal["off", "observe", "enforce"]
MODES: tuple[GuardMode, ...] = ("off", "observe", "enforce")
DEFAULT_MODE: GuardMode = "observe"

#: Виды действий, о которых исполнитель спрашивает до внешнего эффекта.
ACTION_KINDS = frozenset({
    "deploy", "git_push", "branch_delete", "db_delete", "db_drop", "file_delete",
    "volume_delete", "payment", "secret_read", "credential_change", "send_message",
})


@dataclass(frozen=True)
class GuardAction:
    """facts — свободные признаки действия (project, branch, force, backup_age_s, …).

    as_owner=True — сообщение от имени Димы (СимДима): такие действия ограничители
    не трогают ни в каком режиме (решение Димы, room #8615).
    """
    kind: str
    actor: str
    room: str | None = None
    task_id: str | None = None
    as_owner: bool = False
    facts: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class GuardHit:
    guard_key: str
    mode: GuardMode
    reason: str


@dataclass(frozen=True)
class Decision:
    """allowed=False только если сработал ограничитель в режиме enforce."""
    allowed: bool
    hits: tuple[GuardHit, ...] = ()

    @property
    def blocked_by(self) -> tuple[str, ...]:
        return tuple(h.guard_key for h in self.hits if h.mode == "enforce")
