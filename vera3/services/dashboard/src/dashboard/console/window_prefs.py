"""Положение и размер окон пульта (K2): настройка `windows` в `console_prefs`.

Хранится только то, что нужно столу: у каждого приложения прямоугольник и «во весь стол».
Всё остальное сервер отвергает, а не молча режет: так в настройку не попадёт ничего лишнего.
Правка с меньшей отметкой `at`, чем у сохранённой, не перезаписывает более позднее решение.
"""
from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field

KEY = "windows"
# Те же ключи, что у APPS в static/js/apps.js (сверяет test_console_windows).
APPS = ("office", "team", "broker", "finance", "vera")
Coord = Annotated[int, Field(ge=-10_000, le=20_000)]


class WindowBox(BaseModel):
    model_config = ConfigDict(extra="forbid")
    rect: Annotated[list[Coord], Field(min_length=4, max_length=4)]
    max: bool = False


class Windows(BaseModel):
    model_config = ConfigDict(extra="forbid")
    v: Literal[1] = 1
    at: Annotated[int, Field(ge=0)]
    wins: dict[str, WindowBox]


def parse(value: Any) -> Windows:
    """ValidationError, если форма не наша или приложение не из списка."""
    parsed = Windows.model_validate(value)
    unknown = sorted(set(parsed.wins) - set(APPS))
    if unknown:
        raise ValueError(f"неизвестное окно: {', '.join(unknown)[:80]}")
    return parsed


def is_newer_or_same(new: Windows, stored: Any) -> bool:
    """Сохранённое с более поздней отметкой не затираем; нечитаемое сохранённое заменяем."""
    try:
        return new.at >= Windows.model_validate(stored).at
    except ValueError:
        return True
