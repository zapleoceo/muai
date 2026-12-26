"""Единственное место, где читаются переключатели поведения (docs/flags.md).

Имя без записи в реестре — KeyError. Окружение читается при каждом вызове: значение не запоминается.
"""
from __future__ import annotations

import logging
import os
from collections.abc import Mapping

from vera_shared.flags import finance, inbox, office, platform, room
from vera_shared.flags.spec import Flag

log = logging.getLogger(__name__)
FLAGS: tuple[Flag, ...] = (*office.FLAGS, *inbox.FLAGS, *room.FLAGS, *finance.FLAGS, *platform.FLAGS)
REGISTRY: dict[str, Flag] = {flag.name: flag for flag in FLAGS}
#: о каждом неверном значении пишем один раз: многие переключатели читаются в цикле
_reported: set[tuple[str, str]] = set()


def _value(name: str, kinds: tuple[str, ...], env: Mapping[str, str] | None) -> str:
    flag = REGISTRY[name]
    if flag.kind not in kinds:
        raise TypeError(f"{name} is {flag.kind}, not {' or '.join(kinds)}")
    raw = (os.environ if env is None else env).get(name)
    if raw is None:
        return flag.default
    try:
        return flag.parse(raw)
    except ValueError:
        if flag.strict:
            raise ValueError(f"{name}={raw!r}: ожидается {flag.allowed}") from None
        if (name, raw) not in _reported:
            _reported.add((name, raw))
            log.error("%s=%r: ожидается %s, действует %s", name, raw, flag.allowed, flag.default)
        return flag.default


def on(name: str, env: Mapping[str, str] | None = None) -> bool:
    return _value(name, ("toggle",), env) == "on"


def mode(name: str, env: Mapping[str, str] | None = None) -> str:
    return _value(name, ("mode",), env)


def number(name: str, env: Mapping[str, str] | None = None) -> float:
    return float(_value(name, ("number",), env))


def optional_text(name: str, env: Mapping[str, str] | None = None) -> str | None:
    """Like text(), but distinguishes an absent setting from an explicit empty value."""
    value = text(name, env)
    return value if name in (os.environ if env is None else env) else None


def text(name: str, env: Mapping[str, str] | None = None) -> str:
    """Значение без изменений, и пустое тоже: для части списков пусто значит «никому»."""
    return _value(name, ("text",), env)
