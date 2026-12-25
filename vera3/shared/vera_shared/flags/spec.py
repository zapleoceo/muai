"""Описание одного переключателя поведения и разбор его значения."""
from __future__ import annotations

import math
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Literal

ON = frozenset({"1", "true", "yes", "on"})
OFF = frozenset({"0", "false", "no", "off"})
PERMANENT = "постоянный"
Kind = Literal["toggle", "mode", "number", "text"]


@dataclass(frozen=True)
class Flag:
    """toggle — включён или нет; mode — одно из choices; number — число; text — список или имя, разбирает читатель."""

    name: str
    kind: Kind
    default: str
    purpose: str
    services: tuple[str, ...]
    choices: tuple[str, ...] = ()
    #: дата, к которой временный переключатель пора удалить, или PERMANENT
    until: str = PERMANENT
    #: умолчание в compose, когда оно намеренно не равно умолчанию кода
    deployed: str | None = None
    #: служба читает переключатель, но compose его ей не передаёт: служба → причина
    gaps: Mapping[str, str] = field(default_factory=dict)
    #: незнакомое значение останавливает запуск, а не заменяется умолчанием
    strict: bool = False
    #: значение вне choices, которое тоже допустимо и возвращается как есть
    pattern: str | None = None

    @property
    def allowed(self) -> str:
        if self.kind == "mode":
            return ", ".join(self.choices) + (f", `{self.pattern}`" if self.pattern else "")
        return {"toggle": "on, off", "number": "число", "text": "текст"}[self.kind]

    def parse(self, raw: str) -> str:
        """Приведённое значение; ValueError — незнакомое. text возвращается без изменений."""
        if self.kind == "text":
            return raw
        value = raw.strip()
        if not value:
            return self.default
        if self.kind == "number":
            if not math.isfinite(float(value)):
                raise ValueError(value)
            return value
        low = value.lower()
        choices = ("on", "off") if self.kind == "toggle" else self.choices
        if low in ON and "on" in choices:
            return "on"
        if low in OFF and "off" in choices:
            return "off"
        for choice in choices:
            if low == choice.lower():
                return choice
        if self.pattern and re.fullmatch(self.pattern, value):
            return value
        raise ValueError(value)
