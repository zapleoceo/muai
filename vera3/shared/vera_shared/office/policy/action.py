"""Вход и выход проверки ограничителей: действие исполнителя и решение по нему."""
from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field, fields
from typing import Any, Literal

GuardMode = Literal["off", "observe", "enforce"]
MODES: tuple[GuardMode, ...] = ("off", "observe", "enforce")
DEFAULT_MODE: GuardMode = "observe"
TrustClass = Literal["owner", "agent", "service", "external"]
TRUST_CLASSES: tuple[TrustClass, ...] = ("owner", "agent", "service", "external")

#: Виды действий, о которых исполнитель спрашивает до внешнего эффекта.
ACTION_KINDS = frozenset({
    "deploy", "git_push", "branch_delete", "db_delete", "db_drop", "file_delete",
    "volume_delete", "payment", "secret_read", "credential_change", "send_message",
})
#: Единственное действие, которое бывает «от имени Димы» (СимДима пишет его голосом).
OWNER_VOICE_KIND = "send_message"
MAX_BACKUP_AGE_S = 10 * 365 * 24 * 3600

_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_./-]{0,99}")


class InvalidAction(ValueError):
    pass


@dataclass(frozen=True)
class GuardFacts:
    """Типизированные признаки действия: только они попадают в правила и в журнал (Dot #8691)."""
    project: str | None = None
    branch: str | None = None
    force: bool | None = None
    backup_age_s: int | None = None
    live_call: bool | None = None
    live_send: bool | None = None
    trust_class: TrustClass | None = None

    @classmethod
    def parse(cls, raw: Mapping[str, Any] | None) -> GuardFacts:
        raw = dict(raw or {})
        unknown = set(raw) - {f.name for f in fields(cls)}
        if unknown:
            raise InvalidAction(f"unknown facts: {sorted(unknown)}")
        for key in ("project", "branch"):
            value = raw.get(key)
            if value is not None and not (isinstance(value, str) and _NAME.fullmatch(value)):
                raise InvalidAction(f"{key} must be a short name")
        for key in ("force", "live_call", "live_send"):
            if raw.get(key) is not None and not isinstance(raw[key], bool):
                raise InvalidAction(f"{key} must be a boolean")
        age = raw.get("backup_age_s")
        if age is not None and (isinstance(age, bool) or not isinstance(age, int)
                                or not 0 <= age <= MAX_BACKUP_AGE_S):
            raise InvalidAction("backup_age_s must be a non-negative integer")
        if raw.get("trust_class") not in (None, *TRUST_CLASSES):
            raise InvalidAction(f"trust_class must be one of {TRUST_CLASSES}")
        return cls(**raw)

    def journal(self) -> dict[str, Any]:
        return {k: v for k, v in asdict(self).items() if v is not None}


@dataclass(frozen=True)
class GuardAction:
    """as_owner=True — сообщение от имени Димы (СимДима, room #8615): только send_message,
    только от принципалов голоса владельца; ограничители его не трогают (Dot #8687)."""
    kind: str
    actor: str
    room: str | None = None
    task_id: str | None = None
    as_owner: bool = False
    facts: GuardFacts = field(default_factory=GuardFacts)

    def __post_init__(self) -> None:
        if self.kind not in ACTION_KINDS:
            raise InvalidAction(f"unknown action kind {self.kind!r}")
        if self.as_owner and self.kind != OWNER_VOICE_KIND:
            raise InvalidAction("as_owner applies only to send_message")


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
