"""Положение и размер окон пульта (K2): настройка `windows` в `console_prefs`.

Хранится только то, что нужно столу: у каждого приложения прямоугольник и «во весь стол».
Всё остальное сервер отвергает, а не молча режет: так в настройку не попадёт ничего лишнего.
Правка с меньшей отметкой `at`, чем у сохранённой, не перезаписывает более позднее решение.
`rev` назначает сервер: +1 при каждой принятой записи. Сброс — это пустая раскладка с новой
`rev`, а не удаление: другие устройства видят его так же, как любую правку.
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
    rev: Annotated[int, Field(ge=0)] = 0
    at: Annotated[int, Field(ge=0)]
    wins: dict[str, WindowBox]


def parse(value: Any) -> Windows:
    """ValidationError, если форма не наша или приложение не из списка."""
    parsed = Windows.model_validate(value)
    unknown = sorted(set(parsed.wins) - set(APPS))
    if unknown:
        raise ValueError(f"неизвестное окно: {', '.join(unknown)[:80]}")
    return parsed


def merge(new: Windows | None, stored: Any, now_ms: int) -> dict[str, Any] | None:
    """Что записать поверх `stored`; None — писать нечего (повтор или более старая правка).

    `new is None` — сброс: пустая раскладка с отметкой не раньше сохранённой.
    Вызывается внутри условного обновления (`prefs_repo.update_pref`), поэтому решение
    принимается по той строке, которую запись действительно заменит.
    """
    try:
        current = None if stored is None else Windows.model_validate(stored)
    except ValueError:
        current = None
    at = max(now_ms, current.at + 1 if current else 0) if new is None else new.at
    wins = {} if new is None else new.wins
    if current is None and not wins:
        return None  # сбрасывать нечего
    if current is not None and (at < current.at or wins == current.wins):
        return None
    return Windows(rev=(current.rev if current else 0) + 1, at=at, wins=wins).model_dump()
